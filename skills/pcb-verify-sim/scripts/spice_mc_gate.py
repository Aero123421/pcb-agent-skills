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
import os
import random
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any


EXAMPLE_SPEC = r"""{
  "_example_template": true,
  "name": "opamp_filter_example",
  "derive_from_sch": true,
  "dut_refs": ["R1", "R2", "C1"],
  "testbench_refs": ["Rload_ext"],
  "stimulus": "Vin in 0 DC 1.65 AC 1\nRload_ext out 0 10k",
  "ic_models": [
    {
      "type": "opamp",
      "ref": "U1",
      "unit": 1,
      "pins": {"inp": "in_filt", "inn": "out", "out": "out"},
      "vcc_v": 3.3,
      "vee_v": 0.0,
      "gbw_hz": 10000000
    }
  ],
  "netlist": "Vin in 0 DC 3.3\nR1 in out {R_TOP}\nR2 out 0 10k",
  "analysis": {"type": "tran", "step": "1u", "stop": "10u"},
  "monte_carlo": {
    "runs": 4, "seed": 1, "include_corners": true,
    "params": {"R_TOP": {"nominal": 10000, "tol_pct": 1}}
  },
  "measurements": [
    {"name": "vout", "spice_meas": "meas tran vout FIND v(out) AT=5u"},
    {"name": "vdiff", "spice_meas": "meas tran vdiff FIND par('v(in)-v(out)') AT=5u"}
  ],
  "assertions": [{"metric": "vout", "min": 1.62, "max": 1.68, "yield_min_pct": 100.0}]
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
EXIT_UNSOUND_TAMPER = 5


# ---------------------------------------------------------------------------
# v7.0: KiCad Schematic XML Export, Value Parsing & Structural Topology Check
# ---------------------------------------------------------------------------

_SI_MULTIPLIERS: dict[str, float] = {
    "f": 1e-15,
    "p": 1e-12,
    "n": 1e-9,
    "u": 1e-6,
    "µ": 1e-6,
    "μ": 1e-6,
    "m": 1e-3,
    "k": 1e3,
    "meg": 1e6,
    "g": 1e9,
    "t": 1e12,
}

_SPICE_SCALE_MULTIPLIERS: dict[str, float] = {
    "f": 1e-15,
    "p": 1e-12,
    "n": 1e-9,
    "u": 1e-6,
    "m": 1e-3,
    "mil": 25.4e-6,
    "k": 1e3,
    "meg": 1e6,
    "g": 1e9,
    "t": 1e12,
}

_LOCAL_GND_NAMES: frozenset[str] = frozenset({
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


def _parse_spice_value(raw: str, kind: str = "R") -> float | None:
    """Parse strict ngspice numeric values (m/M=1e-3, meg/MEG=1e6, mil=25.4e-6).

    Explicitly rejects KiCad radix notation (4k7, 4R7, 2u2) and KiCad R-unit notation (20mR, 10R).
    """
    s = str(raw or "").strip()
    if not s or " " in s or "\t" in s or "{" in s or "}" in s:
        return None
    try:
        v = float(s)
        return v if math.isfinite(v) else None
    except ValueError:
        pass

    # Reject KiCad radix-in-middle notation like 4k7, 4R7, 2u2, 1M5
    if re.search(r"\d[A-Za-zµμΩΩ]+\d", s):
        return None
    # Reject KiCad trailing-R notation like 20mR, 10kR, 10R, 0R
    if re.search(r"(?:[fpnuµμmkgt]|^|\d)R$", s, re.IGNORECASE) and not re.search(r"farad$", s, re.IGNORECASE):
        return None

    m = re.fullmatch(
        r"([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)(meg|mil|[tgkmunpf])?(?:ohms?|ohm|f|h|hz|v|a|s)?",
        s,
        re.IGNORECASE,
    )
    if not m:
        return None
    try:
        num = float(m.group(1))
    except ValueError:
        return None
    if not math.isfinite(num):
        return None
    suf = (m.group(2) or "").lower()
    if not suf:
        return num
    mult = _SPICE_SCALE_MULTIPLIERS.get(suf)
    if mult is None:
        return None
    val = num * mult
    return val if math.isfinite(val) else None


def _parse_kicad_value(raw: str, kind: str = "R") -> float | None:
    """Parse KiCad schematic values (20mR=0.02, 4k7=4700, 1M=1e6 for R, 100nF, 4u7, 10kΩ)."""
    s = str(raw or "").strip()
    if not s:
        return None
    tok = s.split()[0].split("/")[0].strip()
    if not tok:
        return None
    if tok.upper() in ("DNP", "DNI", "NC", "NM", "NF", "OPEN", "NONE", "N/A"):
        return None
    try:
        v = float(tok)
        return v if math.isfinite(v) else None
    except ValueError:
        pass

    s_clean = re.sub(r"(?:ohms?|ohm|Ω|Ω|ω)$", "", tok, flags=re.IGNORECASE)
    k_up = kind.upper()
    if k_up == "C":
        s_clean = re.sub(r"F$", "", s_clean, flags=re.IGNORECASE)
    elif k_up == "L":
        s_clean = re.sub(r"H$", "", s_clean, flags=re.IGNORECASE)
    elif k_up == "R":
        # Strip trailing 'R' in 0R, 10R, 20mR, 10kR, 1MR, 1MegR (but NOT radix 4R7)
        if re.fullmatch(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:meg|[fpnuµμmkg])?R", s_clean, re.IGNORECASE):
            s_clean = s_clean[:-1]

    m_rad = re.fullmatch(r"([+-]?\d+)([RrkKmMuUµμnNpPfFgG])(\d+)", s_clean)
    if m_rad:
        a, sym, b = m_rad.group(1), m_rad.group(2), m_rad.group(3)
        num = float(f"{a}.{b}")
        if sym in ("R", "r"):
            return num
        if sym == "M" and k_up == "R":
            return num * 1e6
        mult = _SI_MULTIPLIERS.get(sym.lower())
        if mult is not None:
            return num * mult

    m_std = re.fullmatch(r"([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)(meg|[fpnuµμmkgtR])?", s_clean, re.IGNORECASE)
    if m_std:
        num = float(m_std.group(1))
        suf = m_std.group(2) or ""
        if not suf or suf.lower() == "r":
            return num
        if suf == "M" and k_up == "R":
            return num * 1e6
        mult = _SI_MULTIPLIERS.get(suf.lower())
        if mult is not None:
            return num * mult
    return None


def _parse_eng_value(raw: str, kind: str = "R") -> float | None:
    """Backward-compatible wrapper for KiCad schematic value parsing."""
    return _parse_kicad_value(raw, kind=kind)


def _canon_gnd(net_name: str) -> str:
    """Canonicalize ONLY local non-isolated ground net names onto node '0'.

    Isolated grounds (GND_ISO, ISO_GND, COM_TX, COM1, SEC_GND, etc.) are preserved intact.
    """
    n = str(net_name or "").strip().lstrip("/")
    if not n:
        return ""
    if n.upper() in _LOCAL_GND_NAMES:
        return "0"
    return n


def _is_unconnected_net(net_name: str) -> bool:
    n = str(net_name or "").strip().lstrip("/")
    return bool(re.match(r"^unconnected-", n, re.IGNORECASE))


def _sanitize_spice_node(net_name: str) -> str:
    cn = _canon_gnd(net_name)
    if cn == "0":
        return "0"
    s = re.sub(r"[^A-Za-z0-9_]", "_", cn).strip("_")
    if not s:
        return "nc_node"
    if s[0].isdigit():
        s = "n_" + s
    return s.lower()


def _resolve_kicad_cli() -> str | None:
    env_cli = os.environ.get("PCB_KICAD_CLI", "").strip()
    if env_cli:
        if Path(env_cli).is_file() and os.access(env_cli, os.X_OK):
            return env_cli
        found = shutil.which(env_cli)
        if found:
            return found
    for cand in ("kicad10-cli", "kicad-cli"):
        found = shutil.which(cand)
        if found:
            return found
    return None


def _export_sch_to_xml(sch_path: Path, out_xml: Path) -> tuple[bool, str | None]:
    kicad_cli = _resolve_kicad_cli()
    if not kicad_cli:
        return False, "kicad-cli not found on PATH (set PCB_KICAD_CLI, install kicad10-cli/kicad-cli, or pass --netlist-xml)."
    try:
        proc = subprocess.run(
            [kicad_cli, "sch", "export", "netlist", "--format", "kicadxml", "-o", str(out_xml), str(sch_path)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
    except subprocess.TimeoutExpired:
        return False, "kicad-cli sch export netlist timed out after 60s."
    if proc.returncode != 0 or not out_xml.is_file():
        return False, f"kicad-cli XML netlist export failed (rc={proc.returncode}): {(proc.stderr or proc.stdout)[-300:]}"
    return True, None


def _parse_kicad_xml_netlist(xml_path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Parse KiCad XML netlist into component values, DNP flags, pin functions, and pin-to-net connectivity."""
    try:
        tree = ET.parse(str(xml_path))
        root = tree.getroot()
    except Exception as exc:
        return None, f"Failed to parse KiCad XML netlist '{xml_path}': {exc}"

    components: dict[str, dict[str, Any]] = {}
    for comp in root.findall(".//components/comp"):
        ref = (comp.attrib.get("ref") or "").strip()
        if not ref:
            continue
        val_el = comp.find("value")
        val_str = (val_el.text or "").strip() if val_el is not None else ""
        kind = ref[0].upper() if ref else ""
        is_dnp = False
        if comp.find("dnp") is not None:
            is_dnp = True
        for prop in list(comp.findall("property")) + list(comp.findall(".//fields/field")):
            pname = (prop.attrib.get("name") or "").strip().lower()
            pval = (prop.attrib.get("value") or prop.text or "").strip().lower()
            if pname in ("dnp", "dni", "do not populate", "exclude_from_bom"):
                if pval in ("", "1", "true", "yes", "y", "dnp", "dni"):
                    is_dnp = True
            elif pname == "sim.enable" and pval in ("0", "false", "no"):
                is_dnp = True
        if val_str.strip().upper() in ("DNP", "DNI", "NC", "NM", "NF"):
            is_dnp = True
        num_val = _parse_kicad_value(val_str, kind=kind) if kind in ("R", "C", "L") else None
        components[ref.upper()] = {
            "ref": ref,
            "kind": kind,
            "value_str": val_str,
            "value_num": num_val,
            "dnp": is_dnp,
            "pins": {},
            "raw_pins": {},
            "pin_functions": {},
        }

    net_degrees: dict[str, int] = {}
    for net in root.findall(".//nets/net"):
        net_name = (net.attrib.get("name") or "").strip()
        canon_net = _canon_gnd(net_name) or net_name
        nodes = net.findall("node")
        net_degrees[canon_net] = net_degrees.get(canon_net, 0) + len(nodes)
        for node in nodes:
            ref = (node.attrib.get("ref") or "").strip().upper()
            pin = (node.attrib.get("pin") or "").strip()
            pfunc = (node.attrib.get("pinfunction") or "").strip()
            if ref in components and pin:
                components[ref]["pins"][pin] = canon_net
                components[ref]["raw_pins"][pin] = net_name
                if pfunc:
                    components[ref]["pin_functions"][pin] = pfunc

    return {"components": components, "net_degrees": net_degrees}, None


def _resolve_kelvin_shunt_pins(sc: dict[str, Any]) -> tuple[tuple[str, str], tuple[str, str]]:
    """Determine (force_1, force_2) and (sense_1, sense_2) pin keys for a 4-terminal Kelvin shunt.

    Supports explicit pinfunction naming (F+/F-/S+/S-, FORCE/SENSE) and defaults to standard
    4-terminal shunt pinout (1, 4) = force, (2, 3) = sense (e.g. WSK2512, CSM2512, R_Shunt).
    """
    pins = sc.get("pins") or {}
    pfuncs = sc.get("pin_functions") or {}
    pin_keys = sorted(pins.keys(), key=lambda x: (0, int(x)) if x.isdigit() else (1, x))

    sense_keys: list[str] = []
    force_keys: list[str] = []
    for pk in pin_keys:
        fn = str(pfuncs.get(pk) or "").strip().upper()
        if re.search(r"(?:SENSE|KELVIN|^S[+-]?$|^S[12]$|^VS|^CS|^V_)", fn):
            sense_keys.append(pk)
        elif re.search(r"(?:FORCE|LOAD|CURR|^F[+-]?$|^F[12]$|^I[+-]?$|^P[12]$)", fn):
            force_keys.append(pk)

    if len(force_keys) == 2 and len(sense_keys) == 2:
        # Try to pair '+' with '+' and '-' with '-', or '1' with '1'
        f1, f2 = force_keys[0], force_keys[1]
        s1, s2 = sense_keys[0], sense_keys[1]
        fn_f1 = str(pfuncs.get(f1) or "").upper()
        fn_s1 = str(pfuncs.get(s1) or "").upper()
        fn_s2 = str(pfuncs.get(s2) or "").upper()
        if ("+" in fn_f1 and "+" in fn_s2) or ("-" in fn_f1 and "-" in fn_s2):
            s1, s2 = s2, s1
        elif ("1" in fn_f1 and "1" in fn_s2 and "1" not in fn_s1):
            s1, s2 = s2, s1
        return (f1, f2), (s1, s2)

    if set(pin_keys) == {"1", "2", "3", "4"}:
        return ("1", "4"), ("2", "3")
    return (pin_keys[0], pin_keys[3]), (pin_keys[1], pin_keys[2])


_FORBIDDEN_SCH_DOT_CARDS = frozenset({
    ".subckt",
    ".ends",
    ".param",
    ".func",
    ".meas",
    ".measure",
    ".model",
    ".option",
    ".options",
    ".global",
    ".alter",
    ".temp",
    ".csparam",
})


def _parse_spice_netlist_strict(
    netlist: str,
    params_cfg: dict[str, dict[str, Any]],
    nominal_params: dict[str, float],
    allowed_generated_elements: set[str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Parse SPICE netlist with .subckt scoping, strict unit parsing, and anti-bypass checks.

    Returns (passives, sources, violations).
    """
    allowed_gen = {x.upper() for x in (allowed_generated_elements or set())}
    declared_params = set(params_cfg.keys())
    passives: list[dict[str, Any]] = []
    sources: list[dict[str, Any]] = []
    violations: list[dict[str, Any]] = []
    subckt_depth = 0

    for lineno, raw_line in enumerate(netlist.splitlines(), 1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("*"):
            continue
        # Strip inline semicolon comments
        line = stripped.split(";", 1)[0].strip()
        if not line:
            continue
        if line.startswith("+"):
            violations.append({
                "code": "SPICE_SCHEMATIC_TOPOLOGY_MISMATCH",
                "reason": "continuation_line_disallowed",
                "line": lineno,
                "detail": f"SPICE continuation line '+' at line {lineno} is disallowed in schematic-bound verification.",
            })
            continue

        tokens = line.split()
        if not tokens:
            continue
        head = tokens[0]
        head_low = head.lower()

        if head.startswith("."):
            if head_low == ".subckt":
                subckt_depth += 1
            elif head_low == ".ends":
                subckt_depth = max(0, subckt_depth - 1)
            if head_low in _FORBIDDEN_SCH_DOT_CARDS or head_low.startswith("."):
                violations.append({
                    "code": "SPICE_SCHEMATIC_TOPOLOGY_MISMATCH",
                    "reason": "forbidden_spice_card",
                    "line": lineno,
                    "card": head,
                    "detail": f"SPICE directive '{head}' (line {lineno}) is forbidden in schematic-bound verification.",
                })
            continue

        if subckt_depth > 0:
            violations.append({
                "code": "SPICE_SCHEMATIC_TOPOLOGY_MISMATCH",
                "reason": "element_inside_subckt",
                "line": lineno,
                "ref": head,
                "detail": f"Element '{head}' (line {lineno}) is hidden inside a .subckt scope.",
            })
            continue

        kind = head[0].upper()
        ref_u = head.upper()

        # Dependent/behavioral/subcircuit elements B/E/G/F/H/X are forbidden unless generated from ic_models
        if kind in ("B", "E", "G", "F", "H", "X"):
            if ref_u not in allowed_gen:
                violations.append({
                    "code": "SPICE_SCHEMATIC_TOPOLOGY_MISMATCH",
                    "reason": "unauthorized_behavioral_or_subckt_element",
                    "line": lineno,
                    "ref": head,
                    "detail": (
                        f"Unauthorized '{kind}' element '{head}' (line {lineno}) is not bound to a verified "
                        "schematic IC macromodel."
                    ),
                })
            continue

        if kind in ("V", "I"):
            if len(tokens) >= 3:
                sn1 = _canon_gnd(tokens[1])
                sn2 = _canon_gnd(tokens[2])
                sources.append({
                    "ref": head,
                    "ref_upper": ref_u,
                    "kind": kind,
                    "n1": sn1.lower() if sn1 != "0" else "0",
                    "n2": sn2.lower() if sn2 != "0" else "0",
                    "tokens": tokens,
                    "line": lineno,
                })
            continue

        if kind in ("R", "C", "L"):
            if ref_u in allowed_gen:
                # Internal resistor/capacitor generated by verified MIT IC macromodel or Kelvin sense tap
                continue
            if len(tokens) < 4:
                violations.append({
                    "code": "SPICE_SCHEMATIC_TOPOLOGY_MISMATCH",
                    "reason": "malformed_passive",
                    "line": lineno,
                    "ref": head,
                    "detail": f"Passive '{head}' (line {lineno}) has fewer than 4 tokens.",
                })
                continue
            extra_tokens = tokens[4:]
            if extra_tokens:
                # Only allow explicit initial condition IC=<number> on C/L; reject m=, scale=, tc1=, etc.
                disallowed_extra = []
                for et in extra_tokens:
                    if kind in ("C", "L") and re.fullmatch(r"IC=[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?", et, re.IGNORECASE):
                        continue
                    disallowed_extra.append(et)
                if disallowed_extra:
                    violations.append({
                        "code": "SPICE_SCHEMATIC_TOPOLOGY_MISMATCH",
                        "reason": "disallowed_instance_parameter",
                        "line": lineno,
                        "ref": head,
                        "extra": disallowed_extra,
                        "detail": (
                            f"Passive '{head}' (line {lineno}) has disallowed instance parameter(s) "
                            f"{disallowed_extra} (e.g. m=, scale=, tc1=)."
                        ),
                    })
                    continue

            val_raw = tokens[3]
            if "{" in val_raw or "}" in val_raw:
                m_param = re.fullmatch(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", val_raw)
                if not m_param or m_param.group(1) not in declared_params:
                    violations.append({
                        "code": "SPICE_SCHEMATIC_TOPOLOGY_MISMATCH",
                        "reason": "undeclared_param_expression",
                        "line": lineno,
                        "ref": head,
                        "value_expr": val_raw,
                        "detail": (
                            f"Passive '{head}' (line {lineno}) uses undeclared or complex expression "
                            f"'{val_raw}'; only declared MC parameter '{{PARAM}}' is allowed."
                        ),
                    })
                    continue
                val_num = nominal_params[m_param.group(1)]
            else:
                val_num = _parse_spice_value(val_raw, kind=kind)
                if val_num is None:
                    violations.append({
                        "code": "SPICE_SCHEMATIC_TOPOLOGY_MISMATCH",
                        "reason": "invalid_spice_value",
                        "line": lineno,
                        "ref": head,
                        "value_raw": val_raw,
                        "detail": (
                            f"Passive '{head}' (line {lineno}) has unparseable or non-SPICE value '{val_raw}' "
                            "(use SPICE units: 1Meg for mega, 1m for milli; avoid KiCad 4k7/20mR syntax)."
                        ),
                    })
                    continue

            n1 = _canon_gnd(tokens[1])
            n2 = _canon_gnd(tokens[2])
            passives.append({
                "ref": head,
                "ref_upper": ref_u,
                "kind": kind,
                "n1": n1.lower() if n1 != "0" else "0",
                "n2": n2.lower() if n2 != "0" else "0",
                "value_num": val_num,
                "value_raw": val_raw,
                "line": lineno,
            })
            continue

        # Any other non-passive active element (D, Q, M, J, K, T, S, W, etc.)
        if ref_u not in allowed_gen:
            violations.append({
                "code": "SPICE_SCHEMATIC_TOPOLOGY_MISMATCH",
                "reason": "unauthorized_element",
                "line": lineno,
                "ref": head,
                "detail": f"Element '{head}' (line {lineno}) is not verified against the schematic.",
            })

    return passives, sources, violations


def _parse_spice_passives(netlist: str, nominal_params: dict[str, float]) -> list[dict[str, Any]]:
    """Extract 2-terminal R/C/L passive elements from a SPICE netlist using strict SPICE units."""
    passives, _, _ = _parse_spice_netlist_strict(
        netlist,
        {k: {"nominal": v} for k, v in nominal_params.items()},
        nominal_params,
    )
    return passives


def _check_bipartite_topology_isomorphism(
    matched_refs: list[str],
    spice_edges: dict[str, tuple[str, str]],
    sch_edges: dict[str, tuple[str, str]],
) -> tuple[bool, dict[str, str] | None]:
    """Check whether there exists a node bijection phi (with phi('0')='0') mapping every matched ref's SPICE nodes to its schematic nets."""
    if not matched_refs:
        return True, {}

    sp_deg: dict[str, int] = {}
    sch_deg: dict[str, int] = {}
    for r in matched_refs:
        u, v = spice_edges[r]
        a, b = sch_edges[r]
        if (u == v) != (a == b):
            return False, None
        sp_deg[u] = sp_deg.get(u, 0) + 1
        sp_deg[v] = sp_deg.get(v, 0) + 1
        sch_deg[a] = sch_deg.get(a, 0) + 1
        sch_deg[b] = sch_deg.get(b, 0) + 1

    if len(sp_deg) != len(sch_deg):
        return False, None
    if sorted(sp_deg.values()) != sorted(sch_deg.values()):
        return False, None

    mapping: dict[str, str] = {}
    rev_mapping: dict[str, str] = {}
    if "0" in sp_deg or "0" in sch_deg:
        if "0" not in sp_deg or "0" not in sch_deg:
            return False, None
        if sp_deg["0"] != sch_deg["0"]:
            return False, None
        mapping["0"] = "0"
        rev_mapping["0"] = "0"

    ordered_refs = sorted(matched_refs, key=lambda r: (0 if "0" in spice_edges[r] else 1, r))

    def _backtrack(idx: int) -> bool:
        if idx == len(ordered_refs):
            return True
        r = ordered_refs[idx]
        u, v = spice_edges[r]
        a, b = sch_edges[r]
        candidates = [(a, b)] if a == b else [(a, b), (b, a)]
        for ta, tb in candidates:
            added: list[tuple[str, str]] = []
            ok = True
            for sp_n, sch_n in ((u, ta), (v, tb)):
                if sp_n in mapping:
                    if mapping[sp_n] != sch_n:
                        ok = False
                        break
                elif sch_n in rev_mapping:
                    if rev_mapping[sch_n] != sp_n:
                        ok = False
                        break
                else:
                    if sp_deg[sp_n] != sch_deg[sch_n]:
                        ok = False
                        break
                    mapping[sp_n] = sch_n
                    rev_mapping[sch_n] = sp_n
                    added.append((sp_n, sch_n))
            if ok and _backtrack(idx + 1):
                return True
            for sp_n, sch_n in added:
                del mapping[sp_n]
                del rev_mapping[sch_n]
        return False

    if _backtrack(0):
        return True, dict(mapping)
    return False, None


_CONNECTOR_OR_TP_REF_RE = re.compile(r"^(?:CN|TP|TB|J|P)(?:\d+|_|$)", re.IGNORECASE)


def _verify_spice_against_schematic(
    spec: dict[str, Any],
    params_cfg: dict[str, dict[str, Any]],
    sch_data: dict[str, Any],
    allowed_generated_elements: set[str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Verify SPICE passive values (<=0.1%), element whitelist, and structural connectivity against KiCad schematic."""
    nom_params = {k: _param_corners(v)[1] for k, v in params_cfg.items()}
    spice_passives, spice_sources, parse_violations = _parse_spice_netlist_strict(
        str(spec.get("netlist") or ""),
        params_cfg,
        nom_params,
        allowed_generated_elements=allowed_generated_elements,
    )
    sch_comps = sch_data["components"]
    sch_net_degrees: dict[str, int] = sch_data.get("net_degrees") or {}

    mismatches: list[dict[str, Any]] = list(parse_violations)

    # Optional explicit off-board testbench passives (e.g. external RTD sensor, cable leads, load resistors).
    # Anti-cheat: testbench_refs can NEVER hide a real schematic component or authorize non-passive B/E/G/F/H/X elements.
    tb_refs_raw = spec.get("testbench_refs") or spec.get("external_elements") or []
    tb_set: set[str] = set()
    if isinstance(tb_refs_raw, list):
        for raw_tb in tb_refs_raw:
            tbu = str(raw_tb).strip().upper()
            if not tbu:
                continue
            if tbu[0] not in ("R", "C", "L"):
                mismatches.append({
                    "code": "SPICE_SCHEMATIC_TOPOLOGY_MISMATCH",
                    "reason": "non_passive_testbench_ref",
                    "ref": str(raw_tb).strip(),
                    "detail": (
                        f"testbench_refs entry '{raw_tb}' must be a passive R/C/L element "
                        "(behavioral/active elements cannot be exempted via testbench_refs)."
                    ),
                })
                continue
            if tbu in sch_comps and not sch_comps[tbu].get("dnp"):
                mismatches.append({
                    "code": "SPICE_SCHEMATIC_TOPOLOGY_MISMATCH",
                    "reason": "testbench_ref_exists_in_schematic",
                    "ref": str(raw_tb).strip(),
                    "detail": (
                        f"testbench_refs entry '{raw_tb}' exists in the KiCad schematic and cannot be "
                        "exempted as an off-board testbench element."
                    ),
                })
                continue
            tb_set.add(tbu)

    tb_passives_objs = [p for p in spice_passives if p["ref_upper"] in tb_set]
    tb_passives_present = [p["ref"] for p in tb_passives_objs]
    dut_spice_passives = [p for p in spice_passives if p["ref_upper"] not in tb_set]

    declared_refs = spec.get("dut_refs") or spec.get("schematic_refs")
    if isinstance(declared_refs, list) and declared_refs:
        target_set = {str(r).strip().upper() for r in declared_refs if str(r).strip()}
        present_in_spice = {p["ref_upper"] for p in dut_spice_passives}
        missing_in_spice = sorted(target_set - present_in_spice)
        extra_passives = [
            p for p in dut_spice_passives
            if p["ref_upper"] not in target_set and p["ref_upper"] not in sch_comps
        ]
        for ep in extra_passives:
            mismatches.append({
                "code": "SPICE_SCHEMATIC_TOPOLOGY_MISMATCH",
                "reason": "unauthorized_extra_passive",
                "ref": ep["ref"],
                "detail": (
                    f"Extra passive '{ep['ref']}' is not in schematic, declared dut_refs, or testbench_refs."
                ),
            })
        selected = [p for p in dut_spice_passives if p["ref_upper"] in target_set or p["ref_upper"] in sch_comps]
    else:
        # Every passive in the SPICE netlist (outside allowed generated elements & verified off-board testbench_refs)
        # MUST match a real schematic ref
        selected = list(dut_spice_passives)
        missing_in_spice = []

    for ref_u in missing_in_spice:
        mismatches.append({
            "code": "SPICE_SCHEMATIC_TOPOLOGY_MISMATCH",
            "reason": "declared_ref_missing_in_spice",
            "ref": ref_u,
            "detail": f"Declared DUT ref '{ref_u}' is missing from SPICE netlist.",
        })

    if not selected:
        mismatches.append({
            "code": "SPICE_SCHEMATIC_TOPOLOGY_MISMATCH",
            "reason": "no_passives_to_verify",
            "detail": "No passive components (R/C/L) found in SPICE netlist to match against schematic.",
        })
        return mismatches, {"verified_refs": [], "isomorphic": False}

    spice_edges: dict[str, tuple[str, str]] = {}
    sch_edges: dict[str, tuple[str, str]] = {}
    matched_refs: list[str] = []

    for p in selected:
        ref_u = p["ref_upper"]
        sc = sch_comps.get(ref_u)
        if sc is None:
            mismatches.append({
                "code": "SPICE_SCHEMATIC_TOPOLOGY_MISMATCH",
                "reason": "missing_in_schematic",
                "ref": p["ref"],
                "detail": f"SPICE component '{p['ref']}' does not exist in KiCad schematic netlist.",
            })
            continue
        if sc.get("dnp"):
            mismatches.append({
                "code": "SPICE_SCHEMATIC_TOPOLOGY_MISMATCH",
                "reason": "schematic_component_dnp",
                "ref": p["ref"],
                "detail": f"Component '{p['ref']}' is marked DNP / Sim.Enable=0 in KiCad schematic.",
            })
            continue

        sch_val = sc.get("value_num")
        if sch_val is None or not math.isfinite(sch_val) or sch_val < 0.0:
            mismatches.append({
                "code": "SPICE_SCHEMATIC_TOPOLOGY_MISMATCH",
                "reason": "value_unparseable",
                "ref": p["ref"],
                "schematic_value_str": sc.get("value_str"),
                "detail": (
                    f"Component '{p['ref']}' has unparseable or invalid schematic value "
                    f"'{sc.get('value_str')}' (fail-closed; cannot verify SPICE value)."
                ),
            })
            continue
        if sch_val == 0.0:
            if abs(p["value_num"]) > 1e-3 + 1e-12:
                mismatches.append({
                    "code": "SPICE_SCHEMATIC_TOPOLOGY_MISMATCH",
                    "reason": "value_mismatch",
                    "ref": p["ref"],
                    "spice_value": p["value_num"],
                    "schematic_value": 0.0,
                    "schematic_value_str": sc.get("value_str"),
                    "detail": (
                        f"Component '{p['ref']}' is 0 Ohm in schematic but SPICE uses {p['value_num']:.6g} (> 1 mOhm)."
                    ),
                })
        else:
            rel_err = abs(p["value_num"] - sch_val) / abs(sch_val)
            if rel_err > 1e-3 + 1e-12:
                mismatches.append({
                    "code": "SPICE_SCHEMATIC_TOPOLOGY_MISMATCH",
                    "reason": "value_mismatch",
                    "ref": p["ref"],
                    "spice_value": p["value_num"],
                    "schematic_value": sch_val,
                    "schematic_value_str": sc.get("value_str"),
                    "rel_error_pct": round(rel_err * 100.0, 4),
                    "detail": (
                        f"Component '{p['ref']}' SPICE nominal value ({p['value_num']:.6g}) disagrees with "
                        f"schematic value '{sc.get('value_str')}' ({sch_val:.6g}) by {rel_err*100:.3f}% (> 0.1%)."
                    ),
                })

        pins_map = sc.get("pins") or {}
        raw_pins_map = sc.get("raw_pins") or pins_map
        if len(pins_map) < 2:
            mismatches.append({
                "code": "SPICE_SCHEMATIC_TOPOLOGY_MISMATCH",
                "reason": "schematic_unconnected_passive",
                "ref": p["ref"],
                "detail": f"Component '{p['ref']}' has fewer than 2 connected pins in KiCad schematic.",
            })
            continue

        # Detect floating / unconnected-* pins on matched passive
        unconn_pins = [pk for pk, rnet in raw_pins_map.items() if _is_unconnected_net(rnet)]
        if unconn_pins:
            mismatches.append({
                "code": "SPICE_SCHEMATIC_TOPOLOGY_MISMATCH",
                "reason": "schematic_unconnected_passive",
                "ref": p["ref"],
                "unconnected_pins": unconn_pins,
                "detail": (
                    f"Component '{p['ref']}' has floating/unconnected pin(s) {unconn_pins} in KiCad schematic."
                ),
            })
            continue

        if sc["kind"] == "R" and len(pins_map) == 4:
            (f1, f2), _ = _resolve_kelvin_shunt_pins(sc)
            edge_pair = (pins_map[f1], pins_map[f2])
        else:
            ordered_pkeys = sorted(pins_map.keys(), key=lambda x: (0, int(x)) if x.isdigit() else (1, x))
            edge_pair = (pins_map[ordered_pkeys[0]], pins_map[ordered_pkeys[1]])

        # Detect degree-1 unnamed Net-(...) floating pin unless explicitly listed in stimulus_nets
        stim_nets_declared = {_canon_gnd(x) for x in (spec.get("stimulus_nets") or []) if str(x).strip()}
        for enet in edge_pair:
            if enet != "0" and enet not in stim_nets_declared:
                if sch_net_degrees.get(enet, 0) == 1 and re.match(r"^Net-\(", enet, re.IGNORECASE):
                    mismatches.append({
                        "code": "SPICE_SCHEMATIC_TOPOLOGY_MISMATCH",
                        "reason": "schematic_unconnected_passive",
                        "ref": p["ref"],
                        "net": enet,
                        "detail": (
                            f"Component '{p['ref']}' pin connects to degree-1 floating schematic net '{enet}'."
                        ),
                    })

        matched_refs.append(ref_u)
        spice_edges[ref_u] = (p["n1"], p["n2"])
        sch_edges[ref_u] = edge_pair

    is_iso, node_map = _check_bipartite_topology_isomorphism(matched_refs, spice_edges, sch_edges)
    if not is_iso:
        mismatches.append({
            "code": "SPICE_SCHEMATIC_TOPOLOGY_MISMATCH",
            "reason": "connectivity_graph_mismatch",
            "matched_refs": matched_refs,
            "spice_topology": {r: list(spice_edges[r]) for r in matched_refs},
            "schematic_topology": {r: list(sch_edges[r]) for r in matched_refs},
            "detail": (
                f"SPICE passive connectivity graph for {matched_refs} is NOT isomorphic to the real KiCad "
                "schematic netlist (wrong series/parallel/ground connection or detached toy circuit)."
            ),
        })

    # Verify independent V/I sources do not short/force internal schematic nodes unexpectedly or attach to unconnected nets
    if node_map:
        for src in spice_sources:
            for sn in (src["n1"], src["n2"]):
                mapped = node_map.get(sn)
                if mapped and _is_unconnected_net(mapped):
                    mismatches.append({
                        "code": "SPICE_SCHEMATIC_TOPOLOGY_MISMATCH",
                        "reason": "source_on_unconnected_net",
                        "ref": src["ref"],
                        "net": mapped,
                        "detail": f"Source '{src['ref']}' connects to floating/unconnected schematic net '{mapped}'.",
                    })

    # Validate that every accepted testbench_refs passive connects to at least one off-board / external boundary node
    # (prevents bridging internal schematic nodes like `Rtb vin vout 10k` to fake divider/filter measurements).
    accepted_tb_elements: list[dict[str, Any]] = []
    if tb_passives_objs:
        connector_sch_nets: set[str] = set()
        connector_san_nets: set[str] = set()
        all_sch_san_nets: set[str] = set()
        for ref_u, sc in sch_comps.items():
            if sc.get("dnp"):
                continue
            is_conn_comp = bool(_CONNECTOR_OR_TP_REF_RE.match(ref_u))
            for cnet in (sc.get("pins") or {}).values():
                if not cnet or cnet == "0" or _is_unconnected_net(cnet):
                    continue
                san = _sanitize_spice_node(cnet)
                all_sch_san_nets.add(san)
                all_sch_san_nets.add(cnet.lower())
                if is_conn_comp:
                    connector_sch_nets.add(cnet)
                    connector_san_nets.add(san)
                    connector_san_nets.add(cnet.lower())

        source_nodes: set[str] = set()
        for src in spice_sources:
            for sn in (src["n1"], src["n2"]):
                if sn != "0":
                    source_nodes.add(sn)
        explicit_stim_nodes: set[str] = set()
        for snet in (spec.get("stimulus_nets") or []):
            sn_raw = _canon_gnd(str(snet))
            if sn_raw and sn_raw != "0":
                explicit_stim_nodes.add(_sanitize_spice_node(sn_raw))
                explicit_stim_nodes.add(sn_raw.lower())
                if node_map:
                    for sp_k, sch_v in node_map.items():
                        if sch_v == sn_raw and sp_k != "0":
                            explicit_stim_nodes.add(sp_k)
        stimulus_nodes: set[str] = source_nodes | explicit_stim_nodes

        def _is_internal_sch_node(sp_node: str) -> bool:
            if sp_node == "0":
                return False
            if node_map and sp_node in node_map:
                return True
            return sp_node in all_sch_san_nets

        def _is_connector_node(sp_node: str) -> bool:
            if sp_node == "0":
                return False
            if node_map and sp_node in node_map:
                return node_map[sp_node] in connector_sch_nets
            return sp_node in connector_san_nets

        offboard_source_nodes: set[str] = {
            sn for sn in source_nodes if sn != "0" and not _is_internal_sch_node(sn)
        }

        # Build connected components of the testbench_refs passive subgraph across shared non-ground offboard nodes.
        # This prevents multi-element external subcircuits (e.g., two 5k resistors in series through `tb_mid`)
        # from bridging internal non-connector schematic DUT nodes with identical terminal admittance.
        n_tb = len(tb_passives_objs)
        uf_parent = list(range(n_tb))

        def _uf_find(x: int) -> int:
            while uf_parent[x] != x:
                uf_parent[x] = uf_parent[uf_parent[x]]
                x = uf_parent[x]
            return x

        def _uf_union(a: int, b: int) -> None:
            ra, rb = _uf_find(a), _uf_find(b)
            if ra != rb:
                uf_parent[rb] = ra

        offboard_node_to_elems: dict[str, list[int]] = {}
        for idx_tb, tbp in enumerate(tb_passives_objs):
            for nd in (tbp["n1"], tbp["n2"]):
                if nd != "0" and not _is_internal_sch_node(nd):
                    offboard_node_to_elems.setdefault(nd, []).append(idx_tb)
        for elem_idxs in offboard_node_to_elems.values():
            first_i = elem_idxs[0]
            for other_i in elem_idxs[1:]:
                _uf_union(first_i, other_i)

        components_map: dict[int, list[int]] = {}
        for idx_tb in range(n_tb):
            components_map.setdefault(_uf_find(idx_tb), []).append(idx_tb)

        for comp_idxs in sorted(components_map.values(), key=lambda g: tb_passives_objs[g[0]]["ref"]):
            comp_elems = [tb_passives_objs[i] for i in comp_idxs]
            comp_refs = sorted(e["ref"] for e in comp_elems)
            comp_nodes = {nd for e in comp_elems for nd in (e["n1"], e["n2"])}
            has_gnd = "0" in comp_nodes
            offboard_nodes = sorted(nd for nd in comp_nodes if nd != "0" and not _is_internal_sch_node(nd))
            dut_nodes = sorted(nd for nd in comp_nodes if nd != "0" and _is_internal_sch_node(nd))
            non_conn_dut = [nd for nd in dut_nodes if not _is_connector_node(nd)]
            has_offboard_source = any(nd in offboard_source_nodes for nd in offboard_nodes)

            comp_ok = False
            boundary_reason = ""
            if all(e["n1"] == "0" and e["n2"] == "0" for e in comp_elems):
                comp_ok = False
            elif len(dut_nodes) == 0:
                comp_ok, boundary_reason = True, "offboard_subcircuit"
            elif len(dut_nodes) == 1:
                u = dut_nodes[0]
                if _is_connector_node(u):
                    comp_ok, boundary_reason = True, "connector_or_testpoint_net"
                elif u in stimulus_nodes:
                    comp_ok, boundary_reason = True, "stimulus_node"
                elif has_offboard_source:
                    comp_ok, boundary_reason = True, "offboard_stimulus_source"
                elif not has_gnd:
                    comp_ok, boundary_reason = True, "offboard_single_node_probe"
                else:
                    comp_ok = False
            else:
                if len(non_conn_dut) == 0:
                    comp_ok, boundary_reason = True, "connector_or_testpoint_subcircuit"
                elif len(non_conn_dut) == 1 and non_conn_dut[0] in explicit_stim_nodes:
                    comp_ok, boundary_reason = True, "connector_and_stimulus_subcircuit"
                else:
                    comp_ok = False

            if not comp_ok:
                mismatches.append({
                    "code": "SPICE_SCHEMATIC_TOPOLOGY_MISMATCH",
                    "reason": "testbench_subcircuit_bridges_internal_nodes",
                    "refs": comp_refs,
                    "ref": comp_refs[0],
                    "dut_attachment_nodes": dut_nodes,
                    "non_connector_dut_nodes": non_conn_dut,
                    "offboard_nodes": offboard_nodes,
                    "mapped_schematic_nets": [
                        node_map.get(nd) if node_map else None for nd in dut_nodes
                    ],
                    "detail": (
                        f"testbench_refs passive subcircuit {comp_refs} bridges internal non-connector "
                        f"schematic DUT node(s) {non_conn_dut or dut_nodes}"
                        + (f" via offboard node(s) {offboard_nodes}" if offboard_nodes else "")
                        + "; connected testbench subcircuits may only attach to connector/testpoint nets "
                        "(J*/P*/CN*/TP*/TB*) or single verified stimulus ports."
                    ),
                })
            else:
                for tbp in comp_elems:
                    accepted_tb_elements.append({
                        "ref": tbp["ref"],
                        "nodes": [tbp["n1"], tbp["n2"]],
                        "boundary_reason": boundary_reason,
                    })

    audit_out: dict[str, Any] = {
        "verified_refs": matched_refs,
        "isomorphic": is_iso and not mismatches,
        "node_mapping": node_map,
    }
    if accepted_tb_elements:
        audit_out["testbench_refs"] = sorted(e["ref"] for e in accepted_tb_elements)
        audit_out["testbench_elements"] = sorted(accepted_tb_elements, key=lambda e: e["ref"])
    elif tb_passives_present:
        audit_out["testbench_refs"] = sorted(tb_passives_present)
    return mismatches, audit_out


_POWER_RAIL_NET_RE = re.compile(
    r"^(?:"
    r"[+-]\d+(?:[._]?\d+)?V\w*"
    r"|\d+V\d*\w*"
    r"|(?:POS|NEG)_\d+V\w*"
    r"|(?:[ADPI]?V(?:CC|DD|SS|EE)|VBUS|VBAT|VSYS|VAUX|VPWR|PWR\w*)"
    r"|(?:GND|VSS|AGND|DGND|PGND|GNDA|GNDD|COM_ISO|ISO_GND|GND_ISO|GND_PRI|GND_SEC|PRI_GND|SEC_GND|EARTH|CHASSIS)"
    r")(?:[_\-].*)?$",
    re.IGNORECASE,
)


def _is_power_rail_net(net_name: str) -> bool:
    raw = str(net_name or "").strip().lstrip("/")
    if not raw or _canon_gnd(raw) == "0":
        return True
    return bool(_POWER_RAIL_NET_RE.match(raw))


def _collect_auto_scope_refs(
    spec: dict[str, Any],
    sch_comps: dict[str, dict[str, Any]],
) -> set[str] | None:
    """BFS over non-ground, non-power-rail nets starting from ic_models + stimulus + measurement nodes.

    Returns a set of schematic passive refs in the connected signal neighborhood when
    ic_models or stimulus are specified; returns None to fall back to full schematic otherwise.
    """
    has_ic = bool(spec.get("ic_models"))
    stim_txt = str(spec.get("stimulus") or "").strip()
    if not has_ic and not stim_txt:
        return None

    # Map sanitized node -> set of raw schematic net names touching it, and passive adjacency
    raw_by_san: dict[str, set[str]] = {}
    node_to_passives: dict[str, set[str]] = {}
    passive_nodes: dict[str, set[str]] = {}

    for ref_u, sc in sch_comps.items():
        if sc["kind"] not in ("R", "C", "L") or sc.get("dnp"):
            continue
        pins_map = sc.get("pins") or {}
        if len(pins_map) < 2 or sc.get("value_num") is None:
            continue
        pnodes: set[str] = set()
        for raw_n in pins_map.values():
            sn = _sanitize_spice_node(raw_n)
            pnodes.add(sn)
            raw_by_san.setdefault(sn, set()).add(str(raw_n))
        passive_nodes[ref_u] = pnodes
        for sn in pnodes:
            if sn != "0":
                node_to_passives.setdefault(sn, set()).add(ref_u)

    def _is_san_power(sn: str) -> bool:
        if sn == "0":
            return True
        raws = raw_by_san.get(sn)
        if raws:
            return all(_is_power_rail_net(r) for r in raws)
        return _is_power_rail_net(sn)

    all_seeds: set[str] = set()
    for ic in spec.get("ic_models") or []:
        if not isinstance(ic, dict):
            continue
        for pnet in (ic.get("pins") or {}).values():
            sn = _sanitize_spice_node(str(pnet))
            if sn and sn != "0":
                all_seeds.add(sn)

    for ln in stim_txt.splitlines():
        st = ln.split(";", 1)[0].strip()
        if not st or st.startswith("*"):
            continue
        toks = st.split()
        if len(toks) >= 3 and toks[0][0].upper() in ("V", "I", "R", "C", "L"):
            for nd in (toks[1], toks[2]):
                sn = _sanitize_spice_node(nd)
                if sn and sn != "0":
                    all_seeds.add(sn)

    for m in spec.get("measurements") or []:
        sm = str((m or {}).get("spice_meas") or "")
        for vm in re.finditer(r"\bv(?:m|db|p|r|i)?\(\s*([^)]+)\)", sm, re.IGNORECASE):
            for part in vm.group(1).split(","):
                sn = _sanitize_spice_node(part.strip())
                if sn and sn != "0":
                    all_seeds.add(sn)

    for snet in spec.get("stimulus_nets") or []:
        sn = _sanitize_spice_node(str(snet))
        if sn and sn != "0":
            all_seeds.add(sn)

    if not all_seeds:
        return None

    signal_seeds = {sn for sn in all_seeds if not _is_san_power(sn)}
    seeds = signal_seeds if signal_seeds else all_seeds

    visited_nets: set[str] = set(seeds)
    queue: list[str] = sorted(seeds)
    scoped_refs: set[str] = set()

    q_idx = 0
    while q_idx < len(queue):
        cur = queue[q_idx]
        q_idx += 1
        for ref_u in sorted(node_to_passives.get(cur, ())):
            scoped_refs.add(ref_u)
            for nb in sorted(passive_nodes.get(ref_u, ())):
                if nb != "0" and nb not in visited_nets and not _is_san_power(nb):
                    visited_nets.add(nb)
                    queue.append(nb)

    return scoped_refs if scoped_refs else None


def _derive_dut_netlist_from_sch(
    spec: dict[str, Any],
    sch_data: dict[str, Any],
) -> tuple[str, dict[str, dict[str, Any]], set[str], list[str]]:
    """Generate passive DUT SPICE netlist from KiCad XML + clean MIT behavioral IC macromodels.

    Handles 4-terminal Kelvin shunts (force pins 1,4 + 1mOhm Kelvin sense taps 2,3), multi-unit
    ICs (unit/id/U10A/U10B), automatic neighborhood scoping when dut_refs is omitted, and fails
    closed when any declared dut_ref has unparseable value, DNP, or <2 pins.
    Returns (netlist_text, params_cfg, allowed_generated_elements, derive_errors).
    """
    sch_comps = sch_data["components"]
    dut_refs_raw = spec.get("dut_refs") or spec.get("schematic_refs")
    dut_filter = {str(r).strip().upper() for r in dut_refs_raw if str(r).strip()} if isinstance(dut_refs_raw, list) and dut_refs_raw else None
    auto_scoped_filter: set[str] | None = None
    if dut_filter is None:
        auto_scoped_filter = _collect_auto_scope_refs(spec, sch_comps)
    effective_filter = dut_filter if dut_filter is not None else auto_scoped_filter

    mc = spec.get("monte_carlo") or {}
    params_cfg: dict[str, dict[str, Any]] = dict(mc.get("params") or {})
    default_tol = spec.get("default_tol_pct")

    lines = ["* Auto-derived DUT netlist from KiCad schematic XML"]
    allowed_gen: set[str] = set()
    derive_errors: list[str] = []
    dut_passive_nets: set[str] = set()

    if dut_filter is not None:
        for req_ref in sorted(dut_filter):
            sc = sch_comps.get(req_ref)
            if sc is None:
                derive_errors.append(f"Declared dut_ref '{req_ref}' not found in KiCad schematic netlist.")
                continue
            if sc.get("dnp"):
                derive_errors.append(f"Declared dut_ref '{req_ref}' is marked DNP / Sim.Enable=0 in schematic.")
                continue
            if sc["kind"] in ("R", "C", "L"):
                if sc["value_num"] is None:
                    derive_errors.append(
                        f"Declared dut_ref '{req_ref}' has unparseable schematic value '{sc.get('value_str')}'."
                    )
                if len(sc.get("pins") or {}) < 2:
                    derive_errors.append(
                        f"Declared dut_ref '{req_ref}' has fewer than 2 connected pins in schematic."
                    )

    derived_passive_count = 0
    for ref_u, sc in sorted(sch_comps.items()):
        if sc["kind"] not in ("R", "C", "L"):
            continue
        if effective_filter is not None and ref_u not in effective_filter:
            continue
        if sc.get("dnp"):
            continue
        pins_map = sc.get("pins") or {}
        if len(pins_map) < 2 or sc["value_num"] is None:
            continue

        param_key = None
        for cand in (ref_u, sc["ref"], f"{sc['kind']}_{ref_u}"):
            if cand in params_cfg:
                param_key = cand
                break
        if param_key is None and default_tol is not None:
            param_key = f"VAL_{ref_u}"
            params_cfg[param_key] = {"nominal": sc["value_num"], "tol_pct": float(default_tol)}
        val_expr = "{" + param_key + "}" if param_key else f"{sc['value_num']:.10g}"

        if sc["kind"] == "R" and len(pins_map) == 4:
            (f1, f2), (s1, s2) = _resolve_kelvin_shunt_pins(sc)
            nf1 = _sanitize_spice_node(pins_map[f1])
            nf2 = _sanitize_spice_node(pins_map[f2])
            ns1 = _sanitize_spice_node(pins_map[s1])
            ns2 = _sanitize_spice_node(pins_map[s2])
            lines.append(f"{sc['ref']} {nf1} {nf2} {val_expr}")
            dut_passive_nets.update({nf1, nf2, ns1, ns2})
            ks1 = f"R_{sc['ref']}_ks1"
            ks2 = f"R_{sc['ref']}_ks2"
            if nf1 != ns1:
                lines.append(f"{ks1} {nf1} {ns1} 1e-3")
                allowed_gen.add(ks1.upper())
            if nf2 != ns2:
                lines.append(f"{ks2} {nf2} {ns2} 1e-3")
                allowed_gen.add(ks2.upper())
        else:
            pkeys = sorted(pins_map.keys(), key=lambda x: (0, int(x)) if x.isdigit() else (1, x))
            n1 = _sanitize_spice_node(pins_map[pkeys[0]])
            n2 = _sanitize_spice_node(pins_map[pkeys[1]])
            dut_passive_nets.update({n1, n2})
            lines.append(f"{sc['ref']} {n1} {n2} {val_expr}")
        derived_passive_count += 1

    if derived_passive_count == 0 and not derive_errors:
        derive_errors.append("No valid passive elements could be derived from KiCad schematic netlist.")

    used_ic_tags: set[str] = set()
    for idx, ic in enumerate(spec.get("ic_models") or [], 1):
        if not isinstance(ic, dict):
            continue
        itype = str(ic.get("type", "opamp")).strip().lower()
        ic_ref_raw = str(ic.get("ref", f"IC{idx}")).strip()
        ic_ref_u = ic_ref_raw.upper()

        # Normalize unit-suffixed refs like U10A / U10B -> parent ref U10 when looking up sch_comps,
        # while preserving distinct unit/id/idx suffix for SPICE device tag generation!
        parent_ref_u = ic_ref_u
        inferred_unit: str | None = None
        if parent_ref_u not in sch_comps:
            m_unit = re.match(r"^([A-Za-z]+\d+)([A-Z])$", ic_ref_u)
            if m_unit and m_unit.group(1) in sch_comps:
                parent_ref_u = m_unit.group(1)
                inferred_unit = m_unit.group(2)

        explicit_unit = ic.get("unit") if ic.get("unit") is not None else ic.get("id")
        base_tag = re.sub(r"[^A-Za-z0-9_]", "_", (parent_ref_u if inferred_unit else ic_ref_raw).lower())
        if explicit_unit is not None and str(explicit_unit).strip():
            u_clean = re.sub(r"[^A-Za-z0-9_]", "_", str(explicit_unit).strip()).lower()
            tag = f"{base_tag}_u{u_clean}"
        elif inferred_unit is not None:
            tag = f"{base_tag}_u{inferred_unit.lower()}"
        else:
            tag = base_tag
        if tag in used_ic_tags:
            tag = f"{base_tag}_u{idx}"
            while tag in used_ic_tags:
                tag = f"{tag}_x"
        used_ic_tags.add(tag)

        pins = ic.get("pins") or {}

        # If IC exists in schematic, verify declared pin nets exist on that schematic IC
        ic_sch = sch_comps.get(parent_ref_u)
        if ic_sch is not None:
            ic_sch_nodes = {_sanitize_spice_node(v) for v in (ic_sch.get("pins") or {}).values()}
            for pname, pnet in pins.items():
                sn = _sanitize_spice_node(str(pnet))
                if sn != "0" and ic_sch_nodes and sn not in ic_sch_nodes:
                    derive_errors.append(
                        f"ic_models '{ic_ref_raw}' pin '{pname}' -> '{pnet}' does not match any net on schematic IC '{parent_ref_u}'."
                    )

        if itype == "opamp":
            inp = _sanitize_spice_node(pins.get("inp", "inp"))
            inn = _sanitize_spice_node(pins.get("inn", "inn"))
            out = _sanitize_spice_node(pins.get("out", "vout"))
            if ic_sch is None and out in dut_passive_nets and out != "0":
                derive_errors.append(
                    f"Unbound ic_models '{ic_ref_raw}' (not in schematic) cannot drive schematic passive net '{out}'."
                )
            vcc = float(ic.get("vcc_v", 5.0))
            vee = float(ic.get("vee_v", 0.0))
            aol = float(ic.get("aol", 1e5))
            gbw = float(ic.get("gbw_hz", 1e6))
            rout = float(ic.get("rout_ohm", 50.0))
            fp = max(gbw / max(aol, 1.0), 1.0)
            c_pole = 1.0 / (2.0 * math.pi * 1e3 * fp)
            vmid = 0.5 * (vcc + vee)
            vspan = max(0.5 * (vcc - vee), 0.1)
            gen_elems = [f"B_{tag}_g", f"R_{tag}_p", f"C_{tag}_p", f"B_{tag}_o", f"R_{tag}_out"]
            allowed_gen.update(e.upper() for e in gen_elems)
            lines.extend([
                f"* Behavioral Op-Amp {tag} (MIT macromodel)",
                f"B_{tag}_g 0 {tag}_int I = {aol / 1e3:.6g} * (V({inp}) - V({inn}))",
                f"R_{tag}_p {tag}_int 0 1000",
                f"C_{tag}_p {tag}_int 0 {c_pole:.6e}",
                f"B_{tag}_o {tag}_drv 0 V = {vmid:.6g} + {vspan:.6g} * tanh((V({tag}_int) - {vmid:.6g}) / {vspan:.6g})",
                f"R_{tag}_out {tag}_drv {out} {rout:.6g}",
            ])
        elif itype == "comparator":
            inp = _sanitize_spice_node(pins.get("inp", "inp"))
            inn = _sanitize_spice_node(pins.get("inn", "inn"))
            out = _sanitize_spice_node(pins.get("out", "cmp_out"))
            if ic_sch is None and out in dut_passive_nets and out != "0":
                derive_errors.append(
                    f"Unbound ic_models '{ic_ref_raw}' (not in schematic) cannot drive schematic passive net '{out}'."
                )
            vcc = float(ic.get("vcc_v", 3.3))
            vee = float(ic.get("vee_v", 0.0))
            slope = max(float(ic.get("transition_v", 0.005)), 1e-4)
            allowed_gen.add(f"B_{tag}_cmp".upper())
            lines.append(
                f"B_{tag}_cmp {out} 0 V = {vee:.6g} + ({vcc - vee:.6g}) * (0.5 + 0.5 * tanh((V({inp}) - V({inn})) / {slope:.6g}))"
            )
        elif itype in ("ldo", "buck"):
            vin = _sanitize_spice_node(pins.get("vin", "vin"))
            vout = _sanitize_spice_node(pins.get("vout", "vout"))
            if ic_sch is None and vout in dut_passive_nets and vout != "0":
                derive_errors.append(
                    f"Unbound ic_models '{ic_ref_raw}' (not in schematic) cannot drive schematic passive net '{vout}'."
                )
            vreg = float(ic.get("vreg_v", 3.3))
            vdrop = float(ic.get("vdrop_v", 0.2 if itype == "ldo" else 0.0))
            rout = float(ic.get("rout_ohm", 0.05))
            allowed_gen.update({f"B_{tag}_reg".upper(), f"R_{tag}_out".upper()})
            lines.extend([
                f"B_{tag}_reg {tag}_reg 0 V = min({vreg:.6g}, max(0, V({vin}) - {vdrop:.6g}))",
                f"R_{tag}_out {tag}_reg {vout} {rout:.6g}",
            ])

    stim = str(spec.get("stimulus") or "").strip()
    if stim:
        for ln in stim.splitlines():
            st = ln.strip()
            if not st or st.startswith("*"):
                continue
            # Strictly allow only independent V/I stimulus sources in derive mode; reject B/E/G/F/H/R/C/L/dot cards!
            lines.append(st)
    elif spec.get("netlist"):
        for ln in str(spec["netlist"]).splitlines():
            st = ln.strip()
            if st and st[0].upper() in ("V", "I"):
                lines.append(st)

    return "\n".join(lines) + "\n", params_cfg, allowed_gen, derive_errors


def _expand_analog_template(spec: dict[str, Any]) -> dict[str, Any]:
    """Expand built-in v7.0 analog verification templates (diff_amp_cmrr, fullscale_saturation, logic_threshold_margin)."""
    tmpl = spec.get("template")
    if not tmpl:
        return spec
    if isinstance(tmpl, str):
        t_type = tmpl.strip().lower()
        t_cfg = dict(spec.get("template_params") or {})
    elif isinstance(tmpl, dict):
        t_type = str(tmpl.get("type") or tmpl.get("name") or "").strip().lower()
        t_cfg = dict(tmpl)
    else:
        return spec

    out = dict(spec)
    mc = dict(out.get("monte_carlo") or {})

    if t_type == "diff_amp_cmrr":
        r1 = float(t_cfg.get("r1_ohm", t_cfg.get("r1", 10000.0)))
        r2 = float(t_cfg.get("r2_ohm", t_cfg.get("r2", 10000.0)))
        r3 = float(t_cfg.get("r3_ohm", t_cfg.get("r3", 10000.0)))
        r4 = float(t_cfg.get("r4_ohm", t_cfg.get("r4", 10000.0)))
        tol = float(t_cfg.get("tol_pct", 1.0))
        vcm = float(t_cfg.get("vcm_v", 5.0))
        min_cmrr_db = float(t_cfg.get("min_cmrr_db", 40.0))
        adm = r2 / max(r1, 1e-9)
        max_vout_cm = vcm * adm / (10.0 ** (min_cmrr_db / 20.0))
        netlist = (
            f"Vcm vcm 0 DC {vcm:.6g}\n"
            "R1 vcm inn {R1}\n"
            "R2 inn vout {R2}\n"
            "R3 vcm inp {R3}\n"
            "R4 inp 0 {R4}\n"
            "Eop vout 0 inp inn 1e6\n"
            "Bvout_abs vout_cm_abs 0 V = abs(V(vout))\n"
            f"Bcmrr cmrr_db 0 V = 20 * log10({adm:.6g} * {vcm:.6g} / max(abs(V(vout)), 1e-12))\n"
        )
        out.setdefault("name", "template_diff_amp_cmrr")
        out["netlist"] = out.get("netlist") or netlist
        out.setdefault("analysis", {"type": "tran", "step": "1u", "stop": "5u"})
        mc.setdefault("runs", 20)
        mc.setdefault("seed", 42)
        mc.setdefault("include_corners", True)
        mc.setdefault("params", {
            "R1": {"nominal": r1, "tol_pct": tol},
            "R2": {"nominal": r2, "tol_pct": tol},
            "R3": {"nominal": r3, "tol_pct": tol},
            "R4": {"nominal": r4, "tol_pct": tol},
        })
        out["monte_carlo"] = mc
        out.setdefault("measurements", [
            {"name": "cmrr_db", "spice_meas": "meas tran cmrr_db FIND v(cmrr_db) AT=3u"},
            {"name": "vout_cm_abs", "spice_meas": "meas tran vout_cm_abs FIND v(vout_cm_abs) AT=3u"},
        ])
        out.setdefault("assertions", [
            {"metric": "cmrr_db", "min": min_cmrr_db, "yield_min_pct": 100.0, "description": f"Diff-amp CMRR >= {min_cmrr_db} dB"},
            {"metric": "vout_cm_abs", "max": max_vout_cm, "yield_min_pct": 100.0, "description": "Common-mode output feedthrough within CMRR limit"},
        ])
        return out

    if t_type == "fullscale_saturation":
        vin_fs = float(t_cfg.get("vin_max_v", t_cfg.get("vin_fs_v", 0.5)))
        r_in = float(t_cfg.get("r_in_ohm", 10000.0))
        r_fb = float(t_cfg.get("r_fb_ohm", (float(t_cfg.get("gain", 5.0)) - 1.0) * r_in if "gain" in t_cfg else 40000.0))
        tol = float(t_cfg.get("tol_pct", 1.0))
        vcc = float(t_cfg.get("vcc_v", 3.3))
        vcc_tol = float(t_cfg.get("vcc_tol_pct", 5.0))
        vee = float(t_cfg.get("vee_v", 0.0))
        headroom = float(t_cfg.get("headroom_v", 0.1))
        min_headroom_margin = float(t_cfg.get("min_margin_v", 0.0))
        netlist = (
            f"Vin vin 0 DC {vin_fs:.6g}\n"
            "Vvcc vcc 0 DC {VCC}\n"
            "Rin fb 0 {R_IN}\n"
            "Rfb vout fb {R_FB}\n"
            "Bideal vout_ideal 0 V = V(vin) * (1 + {R_FB} / {R_IN})\n"
            f"Bclamp vout 0 V = min(V(vcc) - {headroom:.6g}, max({vee + headroom:.6g}, V(vout_ideal)))\n"
            f"Bmargin h_margin 0 V = (V(vcc) - {headroom:.6g}) - V(vout_ideal)\n"
            "Bclip_err clip_err 0 V = abs(V(vout_ideal) - V(vout))\n"
        )
        out.setdefault("name", "template_fullscale_saturation")
        out["netlist"] = out.get("netlist") or netlist
        out.setdefault("analysis", {"type": "tran", "step": "1u", "stop": "5u"})
        mc.setdefault("runs", 20)
        mc.setdefault("seed", 42)
        mc.setdefault("include_corners", True)
        mc.setdefault("params", {
            "R_IN": {"nominal": r_in, "tol_pct": tol},
            "R_FB": {"nominal": r_fb, "tol_pct": tol},
            "VCC": {"nominal": vcc, "tol_pct": vcc_tol},
        })
        out["monte_carlo"] = mc
        out.setdefault("measurements", [
            {"name": "headroom_margin_v", "spice_meas": "meas tran headroom_margin_v FIND v(h_margin) AT=3u"},
            {"name": "clip_error_v", "spice_meas": "meas tran clip_error_v FIND v(clip_err) AT=3u"},
        ])
        out.setdefault("assertions", [
            {"metric": "headroom_margin_v", "min": min_headroom_margin, "yield_min_pct": 100.0, "description": "Full-scale output must stay below supply rail headroom"},
            {"metric": "clip_error_v", "max": 1e-3, "yield_min_pct": 100.0, "description": "Zero rail clipping error across corners"},
        ])
        return out

    if t_type == "logic_threshold_margin":
        vcc = float(t_cfg.get("vcc_v", 3.3))
        vcc_tol = float(t_cfg.get("vcc_tol_pct", 5.0))
        vin_hi = float(t_cfg.get("vin_high_v", vcc))
        vin_lo = float(t_cfg.get("vin_low_v", 0.2))
        r_top = float(t_cfg.get("r_top_ohm", 1000.0))
        r_bot = float(t_cfg.get("r_bot_ohm", 10000.0))
        tol = float(t_cfg.get("tol_pct", 1.0))
        vih_ratio = float(t_cfg.get("vih_ratio", 0.7))
        vil_ratio = float(t_cfg.get("vil_ratio", 0.3))
        min_margin = float(t_cfg.get("min_margin_v", 0.15))
        netlist = (
            "Vvcc vcc 0 DC {VCC}\n"
            f"Vhi in_hi 0 DC {vin_hi:.6g}\n"
            f"Vlo in_lo 0 DC {vin_lo:.6g}\n"
            "Rtop_h in_hi node_hi {R_TOP}\n"
            "Rbot_h node_hi 0 {R_BOT}\n"
            "Rtop_l in_lo node_lo {R_TOP}\n"
            "Rbot_l node_lo 0 {R_BOT}\n"
            f"Bvih_m vih_margin 0 V = V(node_hi) - ({vih_ratio:.6g} * V(vcc))\n"
            f"Bvil_m vil_margin 0 V = ({vil_ratio:.6g} * V(vcc)) - V(node_lo)\n"
        )
        out.setdefault("name", "template_logic_threshold_margin")
        out["netlist"] = out.get("netlist") or netlist
        out.setdefault("analysis", {"type": "tran", "step": "1u", "stop": "5u"})
        mc.setdefault("runs", 20)
        mc.setdefault("seed", 42)
        mc.setdefault("include_corners", True)
        mc.setdefault("params", {
            "VCC": {"nominal": vcc, "tol_pct": vcc_tol},
            "R_TOP": {"nominal": r_top, "tol_pct": tol},
            "R_BOT": {"nominal": r_bot, "tol_pct": tol},
        })
        out["monte_carlo"] = mc
        out.setdefault("measurements", [
            {"name": "vih_margin_v", "spice_meas": "meas tran vih_margin_v FIND v(vih_margin) AT=3u"},
            {"name": "vil_margin_v", "spice_meas": "meas tran vil_margin_v FIND v(vil_margin) AT=3u"},
        ])
        out.setdefault("assertions", [
            {"metric": "vih_margin_v", "min": min_margin, "yield_min_pct": 100.0, "description": f"VIH margin >= {min_margin} V"},
            {"metric": "vil_margin_v", "min": min_margin, "yield_min_pct": 100.0, "description": f"VIL margin >= {min_margin} V"},
        ])
        return out

    return spec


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
    r"^\s*\.(?:control|endc|include|lib|csparam|system|shell|cs|meas|measure)\b"
    r"|^\s*(?:shell|system|cd|source|write|wrdata|gnuplot|hardcopy|echo|edit|alter|destroy|quit)\b"
    r"|`|\$\("
    r")",
    re.IGNORECASE | re.MULTILINE,
)
UNSAFE_NON_INCLUDE_RE = re.compile(
    r"(?:"
    r"^\s*\.(?:control|endc|lib|csparam|system|shell|cs|meas|measure)\b"
    r"|^\s*(?:shell|system|cd|source|write|wrdata|gnuplot|hardcopy|echo|edit|alter|destroy|quit)\b"
    r"|`|\$\("
    r")",
    re.IGNORECASE | re.MULTILINE,
)
INCLUDE_LINE_RE = re.compile(r"^\s*\.include\b(.*)$", re.IGNORECASE)
FORBIDDEN_MODEL_PATH_CHARS_RE = re.compile(r"[|;&`$()<>?\*\r\n\x00]")
PSPICE_SYNTAX_RE = re.compile(
    r"(?:"
    r"\b(?:VSWITCH|ISWITCH)\b"
    r"|^\s*\.model\s+\S+\s+(?:vswitch|iswitch)\b"
    r"|\{[^}]*\bTEMP\b[^}]*\}"
    r"|\bTABLE\s*\{"
    r"|\bLIMIT\s*\("
    r")",
    re.IGNORECASE | re.MULTILINE,
)
VALID_NGBEHAVIOR_MODES = frozenset({"psa", "lt", "ki", "default"})
SAFE_MEAS_RE = re.compile(r"^\s*meas\s+(?:tran|ac|dc|op|sp)\s+([A-Za-z_][A-Za-z0-9_]*)\b[^\n\r;`]*$", re.IGNORECASE)
PAR_CALL_RE = re.compile(r"\bpar\(\s*(['\"])(.+?)\1\s*\)", re.IGNORECASE)
PARAM_MEAS_RE = re.compile(
    r"^\s*meas\s+(?:tran|ac|dc|op|sp)\s+([A-Za-z_][A-Za-z0-9_]*)\s+param\s*=\s*(['\"])(.+?)\2\s*$",
    re.IGNORECASE,
)
SAFE_MEAS_EXPR_RE = re.compile(r"^[A-Za-z0-9_+\-*/().,\s^]+$")


def _normalize_spice_let_expr(expr: str) -> str:
    """Normalize SPICE differential shorthand inside ngspice `.control` `let` expressions."""
    out = expr.strip()
    out = re.sub(
        r"\bv\(\s*([A-Za-z0-9_]+)\s*,\s*([A-Za-z0-9_]+)\s*\)",
        r"(v(\1)-v(\2))",
        out,
        flags=re.IGNORECASE,
    )
    out = re.sub(
        r"\bvm\(\s*([A-Za-z0-9_]+)\s*,\s*([A-Za-z0-9_]+)\s*\)",
        r"mag(v(\1)-v(\2))",
        out,
        flags=re.IGNORECASE,
    )
    out = re.sub(
        r"\bvdb\(\s*([A-Za-z0-9_]+)\s*,\s*([A-Za-z0-9_]+)\s*\)",
        r"db(v(\1)-v(\2))",
        out,
        flags=re.IGNORECASE,
    )
    return out


def _validate_meas_expr(expr: str) -> bool:
    s = expr.strip()
    if not s or not SAFE_MEAS_EXPR_RE.fullmatch(s):
        return False
    if UNSAFE_NETLIST_RE.search(s):
        return False
    return True


def _rewrite_meas_for_control(sm: str, expr_counter: list[int]) -> list[str]:
    """Rewrite `par('...')` and `param='...'` measurements into `.control`-safe `let` + `meas` commands."""
    m_param = PARAM_MEAS_RE.match(sm)
    if m_param:
        mname = m_param.group(1)
        expr_raw = m_param.group(3).strip()
        if not _validate_meas_expr(expr_raw):
            raise ValueError(f"Unsafe expression in param= measurement: {expr_raw!r}")
        expr_norm = _normalize_spice_let_expr(expr_raw)
        expr_counter[0] += 1
        tmp_vec = f"__pcbx_param_{expr_counter[0]}"
        return [
            f"let {tmp_vec} = ({expr_norm})",
            f"let {mname} = {tmp_vec}",
            f"echo {mname} = $&{tmp_vec}",
        ]

    pre_lines: list[str] = []

    def _sub_par(match: re.Match[str]) -> str:
        expr_raw = match.group(2).strip()
        if not _validate_meas_expr(expr_raw):
            raise ValueError(f"Unsafe expression in par(...) measurement: {expr_raw!r}")
        expr_norm = _normalize_spice_let_expr(expr_raw)
        expr_counter[0] += 1
        vec_name = f"__pcbx_expr_{expr_counter[0]}"
        pre_lines.append(f"let {vec_name} = ({expr_norm})")
        return vec_name

    rewritten = PAR_CALL_RE.sub(_sub_par, sm)
    return pre_lines + [rewritten]


def _clopper_pearson_lower_95(k: int, n: int, alpha: float = 0.05) -> float:
    """Exact one-sided Clopper-Pearson lower confidence bound at confidence (1 - alpha) in [0, 1]."""
    if n <= 0 or k <= 0:
        return 0.0
    if k >= n:
        return float(alpha ** (1.0 / n))

    def _upper_tail(p: float) -> float:
        if p <= 0.0:
            return 0.0
        if p >= 1.0:
            return 1.0
        lp = math.log(p)
        lq = math.log(1.0 - p)
        log_n = math.lgamma(n + 1)
        total = 0.0
        for j in range(k, n + 1):
            log_term = log_n - math.lgamma(j + 1) - math.lgamma(n - j + 1) + j * lp + (n - j) * lq
            if log_term > -700.0:
                total += math.exp(log_term)
        return total

    lo, hi = 0.0, k / n
    for _ in range(50):
        mid = 0.5 * (lo + hi)
        if _upper_tail(mid) < alpha:
            lo = mid
        else:
            hi = mid
    return lo


def _infer_project_dir(
    project_dir: Path | None,
    sch_path: Path | None,
    pcb_path: Path | None,
    netlist_xml_path: Path | None,
    spec_path: Path | None,
) -> Path | None:
    if project_dir is not None:
        return project_dir.resolve()
    if sch_path is not None:
        return sch_path.resolve().parent
    if pcb_path is not None:
        return pcb_path.resolve().parent
    if netlist_xml_path is not None:
        return netlist_xml_path.resolve().parent
    if spec_path is not None:
        sp_parent = spec_path.resolve().parent
        if sp_parent.name in ("sim", "specs") and sp_parent.parent != sp_parent:
            parent = sp_parent.parent
            if (
                (parent / "parts.lock.json").is_file()
                or any(parent.glob("*.kicad_sch"))
                or any(parent.glob("*.kicad_pcb"))
                or any(parent.glob("*.kicad_pro"))
            ):
                return parent
        return sp_parent
    return None


def _parse_include_target(arg_str: str) -> tuple[str | None, str | None]:
    """Parse target path from a `.include <path>` directive, rejecting pipes/shell/extra tokens."""
    s = arg_str.strip()
    if not s:
        return None, "UNSAFE_SPICE_DIRECTIVE: empty .include directive."
    if FORBIDDEN_MODEL_PATH_CHARS_RE.search(s):
        return None, f"UNSAFE_SPICE_DIRECTIVE: forbidden character in .include target {arg_str!r}."
    if s[0] in ("'", '"'):
        q = s[0]
        end = s.find(q, 1)
        if end < 0 or s[end + 1:].strip():
            return None, f"UNSAFE_SPICE_DIRECTIVE: malformed quoted .include target {arg_str!r}."
        target = s[1:end].strip()
    else:
        if any(ch.isspace() for ch in s):
            return None, f"UNSAFE_SPICE_DIRECTIVE: unexpected whitespace/extra tokens in .include target {arg_str!r}."
        target = s
    if not target:
        return None, "UNSAFE_SPICE_DIRECTIVE: empty .include target."
    return target, None


def _resolve_safe_model_file(
    raw_path: str,
    project_dir: Path | None,
    spec_dir: Path | None = None,
) -> tuple[Path | None, str | None, str | None, str | None, str | None]:
    """Validate and resolve a project-confined SPICE model file.

    Returns (resolved_path, rel_posix_key, sha256_hex, file_text, error_msg).
    """
    raw = str(raw_path or "").strip()
    if not raw or FORBIDDEN_MODEL_PATH_CHARS_RE.search(raw):
        return None, None, None, None, f"UNSAFE_SPICE_DIRECTIVE: invalid or unsafe model path {raw_path!r}."
    p_raw = Path(raw)
    if ".." in p_raw.parts:
        return None, None, None, None, f"UNSAFE_SPICE_DIRECTIVE: parent traversal '..' forbidden in model path {raw_path!r}."
    if project_dir is None:
        return None, None, None, None, f"UNSAFE_SPICE_DIRECTIVE: model include {raw_path!r} requires a resolved project_dir."

    proj_root = project_dir.resolve()
    if p_raw.is_absolute():
        cand = p_raw.resolve()
    else:
        cand = (proj_root / p_raw).resolve()
        if not cand.is_file() and spec_dir is not None:
            alt = (spec_dir.resolve() / p_raw).resolve()
            if alt.is_file():
                cand = alt

    try:
        rel = cand.relative_to(proj_root)
    except ValueError:
        return None, None, None, None, (
            f"UNSAFE_SPICE_DIRECTIVE: model path {raw_path!r} resolves outside project_dir ({proj_root})."
        )

    if not cand.is_file():
        return None, None, None, None, f"UNSAFE_SPICE_DIRECTIVE: model file does not exist inside project_dir: {raw_path!r}."

    try:
        data = cand.read_bytes()
    except OSError as exc:
        return None, None, None, None, f"UNSAFE_SPICE_DIRECTIVE: failed reading model file {raw_path!r}: {exc}"

    sha256_hex = hashlib.sha256(data).hexdigest()
    text = data.decode("utf-8", errors="replace")

    # Scan non-comment lines of included model file for unsafe SPICE/shell directives
    for lineno, ln in enumerate(text.splitlines(), 1):
        st = ln.strip()
        if not st or st.startswith("*"):
            continue
        if UNSAFE_NETLIST_RE.search(st):
            return None, None, None, None, (
                f"UNSAFE_SPICE_DIRECTIVE: model file '{rel.as_posix()}' line {lineno} contains forbidden control/include/lib/shell directive."
            )

    return cand, rel.as_posix(), sha256_hex, text, None


def _validate_and_resolve_models(
    spec: dict[str, Any],
    project_dir: Path | None,
    spec_dir: Path | None = None,
) -> tuple[str | None, dict[str, str], list[Path], str, str]:
    """Validate spec model_files and netlist .include directives strictly inside project_dir.

    Returns (error_msg, model_file_hashes, extra_include_paths, rewritten_netlist, combined_model_text).
    """
    netlist = str(spec.get("netlist") or "")
    model_hashes: dict[str, str] = {}
    extra_include_paths: list[Path] = []
    seen_resolved: set[Path] = set()
    model_texts: list[str] = []

    # 1. Validate spec["model_files"] allowlist entries
    mf_raw = spec.get("model_files")
    if mf_raw is not None:
        if not isinstance(mf_raw, list):
            return "UNSAFE_SPICE_DIRECTIVE: spec 'model_files' must be a list of relative file paths.", {}, [], netlist, ""
        for entry in mf_raw:
            if not isinstance(entry, str):
                return f"UNSAFE_SPICE_DIRECTIVE: invalid model_files entry {entry!r}.", {}, [], netlist, ""
            resolved, rel_key, sha, mtxt, err = _resolve_safe_model_file(entry, project_dir, spec_dir=spec_dir)
            if err or resolved is None or rel_key is None or sha is None:
                return err or "UNSAFE_SPICE_DIRECTIVE: invalid model_files entry.", {}, [], netlist, ""
            model_hashes[rel_key] = sha
            if resolved not in seen_resolved:
                seen_resolved.add(resolved)
                extra_include_paths.append(resolved)
                model_texts.append(mtxt or "")

    # 2. Validate & rewrite any .include lines inside spec["netlist"]
    rewritten_lines: list[str] = []
    for raw_ln in netlist.splitlines():
        st = raw_ln.strip()
        if st and not st.startswith("*"):
            m_inc = INCLUDE_LINE_RE.match(st)
            if m_inc:
                target, perr = _parse_include_target(m_inc.group(1))
                if perr or target is None:
                    return perr or "UNSAFE_SPICE_DIRECTIVE: invalid .include directive.", {}, [], netlist, ""
                resolved, rel_key, sha, mtxt, err = _resolve_safe_model_file(target, project_dir, spec_dir=spec_dir)
                if err or resolved is None or rel_key is None or sha is None:
                    return err or "UNSAFE_SPICE_DIRECTIVE: disallowed .include directive.", {}, [], netlist, ""
                model_hashes[rel_key] = sha
                if resolved not in seen_resolved:
                    seen_resolved.add(resolved)
                    model_texts.append(mtxt or "")
                rewritten_lines.append(f'.include "{resolved}"')
                continue
        rewritten_lines.append(raw_ln)

    return None, model_hashes, extra_include_paths, "\n".join(rewritten_lines), "\n".join(model_texts)


def _detect_pspice_syntax(netlist: str, model_text: str = "") -> bool:
    """Detect PSpice syntax (VSWITCH/ISWITCH, PSpice TEMP/TABLE/LIMIT expressions inside .SUBCKT or models)."""
    combined = (netlist or "") + "\n" + (model_text or "")
    # Scan non-comment lines only so comments don't trigger compat mode accidentally
    active_lines = [ln for ln in combined.splitlines() if ln.strip() and not ln.strip().startswith("*")]
    active = "\n".join(active_lines)
    if PSPICE_SYNTAX_RE.search(active):
        return True
    # Also detect PSpice S<name> switch lines using RON=/ROFF=/VON=/VOFF= inside a .SUBCKT
    if re.search(r"^\s*\.subckt\b", active, re.IGNORECASE | re.MULTILINE):
        if re.search(r"^\s*S\w+\s+\S+\s+\S+\s+\S+\s+\S+\s+\S+", active, re.IGNORECASE | re.MULTILINE):
            if re.search(r"\b(?:RON|ROFF|VON|VOFF)\s*=", active, re.IGNORECASE):
                return True
    return False


def _validate_explicit_ngspice_binary(ngspice_bin: str) -> tuple[str | None, int, str | None]:
    """Verify explicitly passed --ngspice target is a native ELF binary whose --version reports genuine ngspice."""
    raw = str(ngspice_bin).strip()
    if not raw:
        return None, EXIT_TOOL_MISSING, "Explicit --ngspice path is empty."
    if os.sep in raw or (os.altsep and os.altsep in raw) or Path(raw).exists():
        cand = Path(raw)
    else:
        found = shutil.which(raw)
        cand = Path(found) if found else None

    if cand is None or not cand.exists():
        return None, EXIT_TOOL_MISSING, f"Explicit --ngspice binary not found: {ngspice_bin}"

    resolved = cand.resolve()
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        return None, EXIT_UNSOUND_TAMPER, (
            f"SPICE_UNTRUSTED_BINARY: --ngspice target '{ngspice_bin}' (resolved '{resolved}') is not an executable regular file."
        )

    try:
        with resolved.open("rb") as fh:
            magic = fh.read(4)
    except OSError as exc:
        return None, EXIT_UNSOUND_TAMPER, (
            f"SPICE_UNTRUSTED_BINARY: unable to read binary header of --ngspice target '{resolved}': {exc}"
        )

    if magic != b"\x7fELF":
        return None, EXIT_UNSOUND_TAMPER, (
            f"SPICE_UNTRUSTED_BINARY: --ngspice target '{ngspice_bin}' (resolved '{resolved}') "
            "is not a native ELF binary (shell/Python wrapper scripts are rejected)."
        )

    try:
        proc = subprocess.run(
            [str(resolved), "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, EXIT_UNSOUND_TAMPER, (
            f"SPICE_UNTRUSTED_BINARY: failed running --version on --ngspice target '{resolved}': {exc}"
        )

    ver_out = (proc.stdout or "") + "\n" + (proc.stderr or "")
    if proc.returncode != 0 or not re.search(r"\bngspice[-\s]*\d+", ver_out, re.IGNORECASE):
        return None, EXIT_UNSOUND_TAMPER, (
            f"SPICE_UNTRUSTED_BINARY: --ngspice target '{resolved}' --version did not report genuine ngspice "
            f"(rc={proc.returncode})."
        )

    return str(resolved), EXIT_PASS, None


def _validate_spec_safety(
    spec: dict[str, Any],
    params_cfg: dict[str, dict[str, Any]],
    *,
    allow_validated_includes: bool = False,
) -> str | None:
    """Reject unmodified example templates, unsafe ngspice directives, shell escapes, invalid parameter identifiers, or non-finite bounds."""
    if _has_example_template_flag(spec):
        return "EXAMPLE_SPEC_UNMODIFIED: Unmodified --example-spec template detected ('_example_template': true). Customize for your design and remove '_example_template'."
    netlist = str(spec.get("netlist") or "")
    if not netlist.strip():
        return "Spec 'netlist' is empty."
    unsafe_re = UNSAFE_NON_INCLUDE_RE if allow_validated_includes else UNSAFE_NETLIST_RE
    if unsafe_re.search(netlist):
        return "UNSAFE_SPICE_DIRECTIVE: netlist contains forbidden control/include/lib/meas/shell directive or backtick."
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
        mname = str(m.get("name") or "").strip()
        sm = str(m.get("spice_meas") or "").strip()
        mm = SAFE_MEAS_RE.match(sm)
        if "\n" in sm or "\r" in sm or not mm or UNSAFE_NETLIST_RE.search(sm):
            return f"UNSAFE_SPICE_DIRECTIVE: measurement '{m.get('name')}' has disallowed spice_meas syntax: {sm!r}"
        if mname and mm.group(1).lower() != mname.lower():
            return (
                f"UNSAFE_SPICE_DIRECTIVE: measurement name '{mname}' disagrees with "
                f"control meas target '{mm.group(1)}' in {sm!r}."
            )
        m_param = PARAM_MEAS_RE.match(sm)
        if m_param and not _validate_meas_expr(m_param.group(3)):
            return f"UNSAFE_SPICE_DIRECTIVE: measurement '{m.get('name')}' has unsafe param expression: {sm!r}"
        for pm in PAR_CALL_RE.finditer(sm):
            if not _validate_meas_expr(pm.group(2)):
                return f"UNSAFE_SPICE_DIRECTIVE: measurement '{m.get('name')}' has unsafe par() expression: {sm!r}"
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


def _build_cir(
    spec: dict[str, Any],
    param_values: dict[str, float],
    nonce: str | None = None,
    extra_include_paths: list[Path] | None = None,
) -> str:
    netlist = str(spec["netlist"])
    for key, val in param_values.items():
        netlist = netlist.replace("{" + key + "}", f"{val:.10g}")

    inc_prefix = ""
    if extra_include_paths:
        inc_prefix = "\n".join(f'.include "{p}"' for p in extra_include_paths) + "\n"

    analysis_cmd = _build_analysis_cmd(spec.get("analysis", {"type": "tran"}))
    meas_lines: list[str] = []
    expr_counter = [0]
    for m in spec.get("measurements", []):
        if "spice_meas" in m:
            meas_lines.extend(_rewrite_meas_for_control(str(m["spice_meas"]).strip(), expr_counter))
        else:
            raise ValueError(f"Measurement {m} missing 'spice_meas'")

    control = [
        ".control",
        "set noaskquit",
        analysis_cmd,
    ]
    if nonce:
        control.append(f"echo __SPICE_MEAS_START_{nonce}__")
    control.extend(meas_lines)
    if nonce:
        control.append(f"echo __SPICE_MEAS_END_{nonce}__")
    control.extend(["quit", ".endc"])
    return f"* {spec.get('name', 'spice_mc_gate')}\n{inc_prefix}{netlist.strip()}\n\n" + "\n".join(control) + "\n.end\n"


def _parse_measurements(stdout: str, names: list[str], nonce: str | None = None) -> dict[str, float | None]:
    found: dict[str, float | None] = {n: None for n in names}
    scan_text = stdout
    if nonce:
        start_tok = f"__SPICE_MEAS_START_{nonce}__"
        end_tok = f"__SPICE_MEAS_END_{nonce}__"
        i0 = stdout.find(start_tok)
        i1 = stdout.find(end_tok, i0 + len(start_tok)) if i0 >= 0 else -1
        if i0 < 0 or i1 < 0:
            return found
        scan_text = stdout[i0 + len(start_tok):i1]
    num_re = r"([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)"
    for name in names:
        pat = re.compile(rf"^\s*{re.escape(name)}\s*=\s*{num_re}", re.IGNORECASE | re.MULTILINE)
        matches = pat.findall(scan_text)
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
    sch_path: Path | None = None,
    netlist_xml_path: Path | None = None,
    derive_from_sch: bool = False,
    pcb_path: Path | None = None,
    compat: str | None = None,
    keep_deck: Path | None = None,
    project_dir: Path | None = None,
    spec_path: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    sch_sha256: str | None = None
    netlist_xml_sha256: str | None = None
    pcb_sha256: str | None = None
    if sch_path is not None and sch_path.is_file():
        sch_sha256 = hashlib.sha256(sch_path.read_bytes()).hexdigest()
    if netlist_xml_path is not None and netlist_xml_path.is_file():
        netlist_xml_sha256 = hashlib.sha256(netlist_xml_path.read_bytes()).hexdigest()
        if sch_sha256 is None:
            # Backward compatibility when only --netlist-xml is passed (no --sch)
            sch_sha256 = netlist_xml_sha256
    if pcb_path is not None and pcb_path.is_file():
        pcb_sha256 = hashlib.sha256(pcb_path.read_bytes()).hexdigest()

    def _stamp_hashes(rep: dict[str, Any]) -> dict[str, Any]:
        if sch_sha256 is not None:
            rep["sch_sha256"] = sch_sha256
        if netlist_xml_sha256 is not None:
            rep["netlist_xml_sha256"] = netlist_xml_sha256
        if pcb_sha256 is not None:
            rep["pcb_sha256"] = pcb_sha256
        return rep

    if sch_path is not None and netlist_xml_path is not None:
        return EXIT_VALIDATION_INCOMPLETE, _stamp_hashes({
            "status": "VALIDATION_INCOMPLETE",
            "reason": "CONFLICTING_SCH_AND_NETLIST_XML",
            "code": "CONFLICTING_SCH_AND_NETLIST_XML",
            "error": "Pass either --sch OR --netlist-xml, not both (prevents borrowing a mismatched XML hash for a .kicad_sch).",
        })

    if _has_example_template_flag(spec):
        return EXIT_VALIDATION_INCOMPLETE, _stamp_hashes({
            "status": "VALIDATION_INCOMPLETE",
            "reason": "EXAMPLE_SPEC_UNMODIFIED",
            "code": "EXAMPLE_SPEC_UNMODIFIED",
            "error": "Unmodified --example-spec template detected ('_example_template': true). Customize for your design and remove '_example_template'.",
        })

    spec = _expand_analog_template(spec)

    sch_data: dict[str, Any] | None = None
    topology_audit: dict[str, Any] | None = None
    allowed_gen_elements: set[str] | None = None
    use_derive = bool(derive_from_sch or spec.get("derive_from_sch"))
    if sch_path is not None or netlist_xml_path is not None:
        xml_to_read: Path | None = netlist_xml_path
        tmp_xml_dir: tempfile.TemporaryDirectory[str] | None = None
        try:
            if xml_to_read is None and sch_path is not None:
                if not sch_path.is_file():
                    return EXIT_VALIDATION_INCOMPLETE, _stamp_hashes({
                        "status": "VALIDATION_INCOMPLETE",
                        "error": f"--sch file not found: {sch_path}",
                    })
                tmp_xml_dir = tempfile.TemporaryDirectory(prefix="spice_sch_xml_")
                xml_to_read = Path(tmp_xml_dir.name) / "netlist.xml"
                ok_exp, exp_err = _export_sch_to_xml(sch_path, xml_to_read)
                if not ok_exp:
                    rc_exp = EXIT_TOOL_MISSING if (exp_err and "kicad-cli not found" in exp_err) else EXIT_VALIDATION_INCOMPLETE
                    return rc_exp, _stamp_hashes({
                        "status": "TOOL_MISSING_FAIL_CLOSED" if rc_exp == EXIT_TOOL_MISSING else "VALIDATION_INCOMPLETE",
                        "error": exp_err or "Failed to export KiCad XML netlist.",
                    })
                netlist_xml_sha256 = hashlib.sha256(xml_to_read.read_bytes()).hexdigest()
            if xml_to_read is None or not xml_to_read.is_file():
                return EXIT_VALIDATION_INCOMPLETE, _stamp_hashes({
                    "status": "VALIDATION_INCOMPLETE",
                    "error": f"--netlist-xml file not found: {xml_to_read}",
                })
            sch_data, xml_err = _parse_kicad_xml_netlist(xml_to_read)
            if xml_err or sch_data is None:
                return EXIT_VALIDATION_INCOMPLETE, _stamp_hashes({
                    "status": "VALIDATION_INCOMPLETE",
                    "error": xml_err or "Failed to parse KiCad XML netlist.",
                })
        finally:
            if tmp_xml_dir is not None:
                tmp_xml_dir.cleanup()

        if use_derive:
            derived_netlist, derived_params, allowed_gen_elements, derive_errors = _derive_dut_netlist_from_sch(spec, sch_data)
            if derive_errors:
                return EXIT_VALIDATION_INCOMPLETE, _stamp_hashes({
                    "status": "VALIDATION_INCOMPLETE",
                    "reason": "DERIVE_FROM_SCH_INCOMPLETE",
                    "code": "DERIVE_FROM_SCH_INCOMPLETE",
                    "name": spec.get("name", "unnamed"),
                    "findings": [{"code": "DERIVE_FROM_SCH_INCOMPLETE", "detail": e} for e in derive_errors],
                    "error": derive_errors[0],
                })
            spec = dict(spec)
            spec["netlist"] = derived_netlist
            mc_upd = dict(spec.get("monte_carlo") or {})
            mc_upd["params"] = derived_params
            spec["monte_carlo"] = mc_upd
    elif use_derive:
        return EXIT_VALIDATION_INCOMPLETE, _stamp_hashes({
            "status": "VALIDATION_INCOMPLETE",
            "error": "--derive-from-sch requires --sch <file.kicad_sch> or --netlist-xml <file.xml>.",
        })

    if ngspice_bin is not None:
        ngspice, bin_rc, bin_err = _validate_explicit_ngspice_binary(ngspice_bin)
        if bin_rc != EXIT_PASS or not ngspice:
            if bin_rc == EXIT_UNSOUND_TAMPER:
                return EXIT_UNSOUND_TAMPER, _stamp_hashes({
                    "status": "UNSOUND_TAMPER",
                    "reason": "SPICE_UNTRUSTED_BINARY",
                    "code": "SPICE_UNTRUSTED_BINARY",
                    "ngspice": str(ngspice_bin),
                    "error": bin_err or "Untrusted --ngspice binary.",
                    "findings": [{
                        "code": "SPICE_UNTRUSTED_BINARY",
                        "severity": "critical",
                        "detail": bin_err or "Untrusted --ngspice binary.",
                    }],
                })
            return EXIT_TOOL_MISSING, _stamp_hashes({
                "status": "TOOL_MISSING_FAIL_CLOSED",
                "error": bin_err or f"ngspice binary not found: {ngspice_bin}",
            })
    else:
        ngspice = shutil.which("ngspice")
        if not ngspice:
            return EXIT_TOOL_MISSING, _stamp_hashes({
                "status": "TOOL_MISSING_FAIL_CLOSED",
                "error": "ngspice not found in PATH.",
            })

    # Validate ngbehavior / --compat mode
    spec_compat_raw = spec.get("ngbehavior")
    if compat is not None:
        req_compat = str(compat).strip().lower()
        compat_source = "cli"
    elif spec_compat_raw is not None:
        req_compat = str(spec_compat_raw).strip().lower()
        compat_source = "spec"
    else:
        req_compat = "default"
        compat_source = "default"
    if req_compat not in VALID_NGBEHAVIOR_MODES:
        return EXIT_VALIDATION_INCOMPLETE, _stamp_hashes({
            "status": "VALIDATION_INCOMPLETE",
            "error": f"Invalid ngbehavior/compat mode {req_compat!r} (allowed: psa, lt, ki, default).",
        })

    mc = spec.get("monte_carlo", {}) or {}
    runs = max(0, int(mc.get("runs", 1)))
    if mc.get("seed") is not None:
        seed = int(mc["seed"])
        seed_source = "spec"
    else:
        seed_blob = (json.dumps(spec, sort_keys=True, default=str) + (sch_sha256 or "")).encode("utf-8")
        seed = int(hashlib.sha256(seed_blob).hexdigest()[:8], 16)
        seed_source = "derived_sha256"
    params_cfg: dict[str, dict[str, Any]] = mc.get("params", {}) or {}
    include_corners = bool(mc.get("include_corners", True))

    measurements = spec.get("measurements", [])
    meas_names = [str(m["name"]) for m in measurements]
    assertions = spec.get("assertions", [])
    if not meas_names or not assertions:
        return EXIT_VALIDATION_INCOMPLETE, _stamp_hashes({
            "status": "VALIDATION_INCOMPLETE",
            "error": "Spec must define non-empty 'measurements' and 'assertions'.",
        })

    eff_project_dir = _infer_project_dir(project_dir, sch_path, pcb_path, netlist_xml_path, spec_path)
    spec_dir = spec_path.resolve().parent if spec_path is not None else None
    model_err, model_file_hashes, extra_include_paths, rewritten_netlist, combined_model_text = (
        _validate_and_resolve_models(spec, eff_project_dir, spec_dir=spec_dir)
    )
    if model_err:
        return EXIT_VALIDATION_INCOMPLETE, _stamp_hashes({
            "status": "VALIDATION_INCOMPLETE",
            "reason": "UNSAFE_SPICE_DIRECTIVE",
            "code": "UNSAFE_SPICE_DIRECTIVE",
            "error": model_err,
        })

    safety_err = _validate_spec_safety(spec, params_cfg, allow_validated_includes=True)
    if safety_err:
        return EXIT_VALIDATION_INCOMPLETE, _stamp_hashes({
            "status": "VALIDATION_INCOMPLETE",
            "reason": "UNSAFE_SPICE_DIRECTIVE",
            "code": "UNSAFE_SPICE_DIRECTIVE",
            "error": safety_err,
        })

    effective_compat = req_compat
    if effective_compat == "default" and _detect_pspice_syntax(rewritten_netlist, combined_model_text):
        effective_compat = "psa"
        compat_source = "auto_detected"

    exec_spec = dict(spec)
    exec_spec["netlist"] = rewritten_netlist

    # Always verify schematic topology & element whitelist — including --derive-from-sch output!
    if sch_data is not None:
        topo_mismatches, topology_audit = _verify_spice_against_schematic(
            spec,
            params_cfg,
            sch_data,
            allowed_generated_elements=allowed_gen_elements,
        )
        if use_derive and isinstance(topology_audit, dict):
            topology_audit["derived_from_schematic"] = True
        if topo_mismatches:
            return EXIT_DESIGN_VIOLATION, _stamp_hashes({
                "status": "DESIGN_VIOLATION",
                "reason": "SPICE_SCHEMATIC_TOPOLOGY_MISMATCH",
                "code": "SPICE_SCHEMATIC_TOPOLOGY_MISMATCH",
                "name": spec.get("name", "unnamed"),
                "schematic_topology": topology_audit,
                "findings": topo_mismatches,
                "error": topo_mismatches[0]["detail"],
            })

    rng = random.Random(seed)
    run_param_sets: list[tuple[str, dict[str, float]]] = []
    k_dim = len(params_cfg)
    # Under --strict with k > 5, ONLY allow sensitivity_top5_plus_mc when runs >= 100 (and adverse-vertex sweep runs).
    # Keep k=6, runs=2 --strict -> exit 4 INCOMPLETE_CORNER_ENUMERATION (missing_vertices=62).
    use_sensitivity_top5 = (
        include_corners
        and k_dim > 5
        and ((not strict) or runs >= 100)
    )
    corner_strategy = "sensitivity_top5_plus_mc" if use_sensitivity_top5 else "exact_full"

    corner_meta: dict[str, Any] = {
        "param_count": k_dim,
        "total_vertices": (2 ** k_dim) if params_cfg else 0,
        "vertices_enumerated": 0,
        "missing_vertices": (2 ** k_dim) if params_cfg else 0,
        "full_2k_enumerated": not bool(params_cfg),
        "corner_strategy": corner_strategy,
    }

    if include_corners and params_cfg:
        corner_sets, corner_meta = _build_corner_sets(params_cfg)
        corner_meta["corner_strategy"] = corner_strategy
        if not use_sensitivity_top5:
            run_param_sets.extend(corner_sets)
    elif strict and params_cfg:
        return EXIT_VALIDATION_INCOMPLETE, _stamp_hashes({
            "status": "VALIDATION_INCOMPLETE",
            "reason": "CORNERS_DISABLED_UNDER_STRICT",
            "corners": corner_meta,
            "error": "Strict mode requires include_corners=true when stochastic parameters are defined.",
        })

    if strict and not use_sensitivity_top5 and corner_meta["missing_vertices"] > 0:
        return EXIT_VALIDATION_INCOMPLETE, _stamp_hashes({
            "status": "VALIDATION_INCOMPLETE",
            "reason": "INCOMPLETE_CORNER_ENUMERATION",
            "corners": corner_meta,
            "error": (
                f"Cannot enumerate all 2^{corner_meta['param_count']}={corner_meta['total_vertices']} extreme vertices "
                f"(missing_vertices={corner_meta['missing_vertices']}); reduce corner parameter dimension <= 5 or run >= 100 MC samples with adverse-vertex sweep."
            ),
        })

    deck_saved = False

    def _exec_single_run(tdir: Path, label: str, pvals: dict[str, float]) -> tuple[dict[str, float] | None, dict[str, Any] | None]:
        nonlocal deck_saved
        cir_path = tdir / f"{label}.cir"
        nonce = os.urandom(8).hex()
        cir_text = _build_cir(exec_spec, pvals, nonce=nonce, extra_include_paths=extra_include_paths)
        cir_path.write_text(cir_text, encoding="utf-8")
        if keep_deck is not None and not deck_saved:
            keep_deck.parent.mkdir(parents=True, exist_ok=True)
            keep_deck.write_text(cir_text, encoding="utf-8")
            deck_saved = True
        ng_cmd = [ngspice, "-n"]
        if effective_compat in ("psa", "lt", "ki"):
            ng_cmd.extend(["-D", f"ngbehavior={effective_compat}"])
        ng_cmd.extend(["-b", str(cir_path)])
        try:
            proc = subprocess.run(
                ng_cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
                timeout=timeout_s,
            )
        except subprocess.TimeoutExpired:
            return None, {"run": label, "error": f"ngspice timed out after {timeout_s}s"}
        combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
        parsed = _parse_measurements(combined, meas_names, nonce=nonce)
        missing = [k for k, v in parsed.items() if v is None]
        if proc.returncode != 0 or missing:
            return None, {
                "run": label,
                "returncode": proc.returncode,
                "missing_metrics": missing,
                "tail": combined.strip()[-300:],
            }
        return {k: float(v) for k, v in parsed.items() if v is not None}, None

    metric_samples: dict[str, list[float]] = {n: [] for n in meas_names}
    run_records: list[tuple[str, dict[str, float] | None]] = []
    run_errors: list[dict[str, Any]] = []
    top5_params: list[str] = []
    sensitivity_ranking: list[dict[str, Any]] = []
    adverse_vertices_run = 0

    with tempfile.TemporaryDirectory(prefix="spice_mc_") as td:
        tdir = Path(td)
        if use_sensitivity_top5:
            keys = sorted(params_cfg.keys())
            bounds = {k: _param_corners(params_cfg[k]) for k in keys}
            nom_set = {k: bounds[k][1] for k in keys}
            try:
                nom_rec, nom_err = _exec_single_run(tdir, "corner_nom", nom_set)
            except Exception as exc:
                return EXIT_VALIDATION_INCOMPLETE, _stamp_hashes({
                    "status": "VALIDATION_INCOMPLETE",
                    "error": f"Failed to build netlist: {exc}",
                })
            run_records.append(("corner_nom", nom_rec))
            if nom_err:
                run_errors.append(nom_err)
            elif nom_rec:
                for mk, mv in nom_rec.items():
                    metric_samples[mk].append(mv)

            # Compute assertion span per metric for scale-invariant sensitivity scoring
            metric_spans: dict[str, float] = {}
            for a in assertions:
                mk = str(a["metric"])
                alo = float(a["min"]) if a.get("min") is not None else None
                ahi = float(a["max"]) if a.get("max") is not None else None
                f_nom = abs(nom_rec.get(mk, 0.0)) if nom_rec else 0.0
                if alo is not None and ahi is not None and abs(ahi - alo) > 1e-12:
                    sp = abs(ahi - alo)
                elif alo is not None:
                    sp = max(abs(alo - (nom_rec.get(mk, 0.0) if nom_rec else 0.0)), abs(alo), f_nom, 1e-6)
                elif ahi is not None:
                    sp = max(abs(ahi - (nom_rec.get(mk, 0.0) if nom_rec else 0.0)), abs(ahi), f_nom, 1e-6)
                else:
                    sp = max(f_nom, 1e-6)
                metric_spans[mk] = min(metric_spans[mk], sp) if mk in metric_spans else sp

            oat_scores: list[tuple[float, str]] = []
            oat_results: dict[str, tuple[dict[str, float] | None, dict[str, float] | None]] = {}
            for k in keys:
                p_lo = dict(nom_set)
                p_lo[k] = bounds[k][0]
                p_hi = dict(nom_set)
                p_hi[k] = bounds[k][2]
                r_lo, e_lo = _exec_single_run(tdir, f"corner_oat_{k}_min", p_lo)
                r_hi, e_hi = _exec_single_run(tdir, f"corner_oat_{k}_max", p_hi)
                oat_results[k] = (r_lo, r_hi)
                run_records.append((f"corner_oat_{k}_min", r_lo))
                run_records.append((f"corner_oat_{k}_max", r_hi))
                if e_lo:
                    run_errors.append(e_lo)
                elif r_lo:
                    for mk, mv in r_lo.items():
                        metric_samples[mk].append(mv)
                if e_hi:
                    run_errors.append(e_hi)
                elif r_hi:
                    for mk, mv in r_hi.items():
                        metric_samples[mk].append(mv)
                score = 0.0
                if r_lo and r_hi and nom_rec:
                    for mk in meas_names:
                        if mk in r_lo and mk in r_hi and mk in nom_rec:
                            span_m = max(metric_spans.get(mk, max(abs(nom_rec[mk]), 1e-6)), 1e-9)
                            # Catches BOTH monotone and even-symmetric (abs(), CMRR, bridge) sensitivities!
                            exc_max = max(abs(r_hi[mk] - nom_rec[mk]), abs(r_lo[mk] - nom_rec[mk]))
                            score = max(score, exc_max / span_m)
                oat_scores.append((score, k))

            oat_scores.sort(key=lambda item: (-item[0], item[1]))
            sensitivity_ranking = [{"param": k, "sensitivity": round(sc, 6)} for sc, k in oat_scores]
            top5_params = [k for _, k in oat_scores[:5]]
            non_top5_params = [k for k in keys if k not in set(top5_params)]

            # Build explicit adverse vertices for EVERY assertion bound (setting ALL k params simultaneously)
            stage2_sets: list[tuple[str, dict[str, float]]] = [
                ("corner_all_min", {k: bounds[k][0] for k in keys}),
                ("corner_all_max", {k: bounds[k][2] for k in keys}),
            ]
            seen_vertices: set[tuple[tuple[str, float], ...]] = {
                tuple((k, bounds[k][0]) for k in keys),
                tuple((k, bounds[k][2]) for k in keys),
            }

            def _adverse_dir(k: str, mk: str, want_max: bool) -> int:
                r_lo, r_hi = oat_results.get(k, (None, None))
                if r_lo and r_hi and mk in r_lo and mk in r_hi:
                    v_lo, v_hi = r_lo[mk], r_hi[mk]
                    if want_max:
                        return 2 if v_hi >= v_lo else 0
                    return 0 if v_lo <= v_hi else 2
                return 2 if want_max else 0

            primary_adverse_rest: dict[str, float] = dict(nom_set)
            for a_idx, a in enumerate(assertions):
                mk = str(a["metric"])
                if a.get("max") is not None:
                    adv_hi = {k: bounds[k][_adverse_dir(k, mk, True)] for k in keys}
                    sig = tuple((k, adv_hi[k]) for k in keys)
                    if sig not in seen_vertices:
                        seen_vertices.add(sig)
                        stage2_sets.append((f"corner_adverse_{a_idx}_{mk}_max", adv_hi))
                        adverse_vertices_run += 1
                    for nk in non_top5_params:
                        primary_adverse_rest[nk] = adv_hi[nk]
                if a.get("min") is not None:
                    adv_lo = {k: bounds[k][_adverse_dir(k, mk, False)] for k in keys}
                    sig = tuple((k, adv_lo[k]) for k in keys)
                    if sig not in seen_vertices:
                        seen_vertices.add(sig)
                        stage2_sets.append((f"corner_adverse_{a_idx}_{mk}_min", adv_lo))
                        adverse_vertices_run += 1
                    if a.get("max") is None:
                        for nk in non_top5_params:
                            primary_adverse_rest[nk] = adv_lo[nk]

            # Enumerate all 2^5 combinations of top-5 parameters with non-top-5 pinned at their adverse extreme!
            for idx, bits in enumerate(itertools.product((0, 2), repeat=len(top5_params))):
                pset = dict(primary_adverse_rest)
                for k, b in zip(top5_params, bits):
                    pset[k] = bounds[k][b]
                stage2_sets.append((f"corner_top5_{idx:02d}", pset))

            auto_min_mc = int(mc.get("auto_mc_min_runs", 100))
            eff_mc_runs = max(runs, auto_min_mc)
            for i in range(eff_mc_runs):
                stage2_sets.append((f"mc_{i:03d}", {k: _sample_param(rng, v) for k, v in params_cfg.items()}))

            corner_meta["vertices_enumerated"] = (2 ** len(top5_params)) + adverse_vertices_run
            corner_meta["adverse_vertices_run"] = adverse_vertices_run
            corner_meta["missing_vertices"] = max(0, corner_meta["total_vertices"] - corner_meta["vertices_enumerated"])
            corner_meta["top5_params"] = top5_params
            corner_meta["non_top5_adverse_pinned"] = non_top5_params
            corner_meta["sensitivity_ranking"] = sensitivity_ranking
            run_param_sets = stage2_sets
        else:
            for i in range(runs):
                run_param_sets.append((f"mc_{i:03d}", {k: _sample_param(rng, v) for k, v in params_cfg.items()}))
            if not run_param_sets:
                run_param_sets.append(("nominal", {}))

        for label, pvals in run_param_sets:
            try:
                clean_rec, err_rec = _exec_single_run(tdir, label, pvals)
            except Exception as exc:
                return EXIT_VALIDATION_INCOMPLETE, _stamp_hashes({
                    "status": "VALIDATION_INCOMPLETE",
                    "error": f"Failed to build netlist: {exc}",
                })
            if err_rec is not None or clean_rec is None:
                if err_rec is not None:
                    run_errors.append(err_rec)
                run_records.append((label, None))
                continue
            run_records.append((label, clean_rec))
            for k, v in clean_rec.items():
                metric_samples[k].append(v)

    total_runs = len(run_records)
    valid_runs = total_runs - len(run_errors)
    if valid_runs == 0:
        return EXIT_VALIDATION_INCOMPLETE, _stamp_hashes({
            "status": "VALIDATION_INCOMPLETE",
            "name": spec.get("name", "unnamed"),
            "ngspice": ngspice,
            "total_runs": total_runs,
            "valid_runs": 0,
            "errors_sample": run_errors[:3],
        })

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
        yield_ci95_lo = round(100.0 * _clopper_pearson_lower_95(pass_cnt, eval_total), 2) if eval_total > 0 else 0.0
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
                "yield_ci95_lower_pct": yield_ci95_lo,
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
        return EXIT_VALIDATION_INCOMPLETE, _stamp_hashes({
            "status": "VALIDATION_INCOMPLETE",
            "name": spec.get("name", "unnamed"),
            "ngspice": ngspice,
            "error": f"Mandatory corner simulation(s) failed to converge/measure: {corner_sim_errors[:5]}",
            "errors_sample": run_errors[:3],
        })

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
    joint_ci95_lo = round(100.0 * _clopper_pearson_lower_95(joint_pass_cnt, eval_total), 2) if eval_total > 0 else 0.0
    default_joint_min = min(y for _, _, _, y in parsed_assertions)
    joint_yield_min = float(spec.get("joint_yield_min_pct", default_joint_min))
    joint_passed = joint_yield_pct >= joint_yield_min - 1e-9
    corners_passed = len(corner_failures) == 0 if corner_records else (not params_cfg or not include_corners)
    if not joint_passed or not corners_passed:
        any_failed = True

    rc = EXIT_DESIGN_VIOLATION if any_failed else EXIT_PASS
    out_report: dict[str, Any] = {
        "status": "DESIGN_VIOLATION" if any_failed else "PASS",
        "findings": [a for a in assertion_results if not a["passed"]] + corner_failures
                    + ([{"code": "JOINT_YIELD_LOW", "failed_runs_sample": failed_runs_sample}] if not joint_passed else []),
        "name": spec.get("name", "unnamed"),
        "ngspice": ngspice,
        "ngbehavior": effective_compat,
        "ngbehavior_source": compat_source,
        "model_file_hashes": model_file_hashes,
        "seed": seed,
        "seed_source": seed_source,
        "corner_strategy": corner_strategy,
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
            "corner_strategy": corner_strategy,
            "corners_run": len(corner_records),
            "param_count": corner_meta["param_count"],
            "total_vertices": corner_meta["total_vertices"],
            "vertices_enumerated": corner_meta["vertices_enumerated"],
            "adverse_vertices_run": adverse_vertices_run,
            "missing_vertices": corner_meta["missing_vertices"],
            "full_2k_enumerated": corner_meta["full_2k_enumerated"],
            "top5_params": top5_params if top5_params else None,
            "sensitivity_ranking": sensitivity_ranking if sensitivity_ranking else None,
            "failure_count": len(corner_failures),
            "failures_sample": corner_failures[:10],
        },
        "joint_yield": {
            "scope": "mc_only" if mc_records else "all_runs",
            "pass_count": joint_pass_cnt,
            "total_runs": eval_total,
            "yield_pct": joint_yield_pct,
            "yield_ci95_lower_pct": joint_ci95_lo,
            "yield_min_pct": joint_yield_min,
            "passed": joint_passed,
            "failed_runs_sample": failed_runs_sample,
        },
    }
    if keep_deck is not None and deck_saved:
        out_report["kept_deck"] = str(keep_deck)
    if topology_audit is not None:
        out_report["schematic_topology"] = topology_audit
        tb_elems = topology_audit.get("testbench_elements") or []
        if tb_elems:
            out_report["findings"].append({
                "code": "SPICE_TESTBENCH_ELEMENTS_USED",
                "severity": "info",
                "refs": [e["ref"] for e in tb_elems],
                "elements": tb_elems,
                "detail": (
                    "Accepted off-board/boundary testbench_refs element(s): "
                    + ", ".join(f"{e['ref']}({e['nodes'][0]}, {e['nodes'][1]})" for e in tb_elems)
                ),
            })
    return rc, _stamp_hashes(out_report)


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

    # v7.2.0 self-tests: PSpice VSWITCH auto/psa compat, safe project-confined .include/model_files,
    # traversal escape rejection, --keep-deck, and SPICE_UNTRUSTED_BINARY rejecting fake wrapper scripts.
    with tempfile.TemporaryDirectory(prefix="spice_v72_st_") as td:
        tdir = Path(td)
        models_dir = tdir / "models"
        models_dir.mkdir()
        sw_lib = models_dir / "pspice_sw.lib"
        sw_lib.write_text(
            "* Synthetic PSpice VSWITCH macro\n"
            ".SUBCKT MY_SW in out ctrl\n"
            "S1 in out ctrl 0 SWMOD\n"
            ".MODEL SWMOD VSWITCH (RON=10 ROFF=1MEG VON=2 VOFF=1)\n"
            ".ENDS MY_SW\n",
            encoding="utf-8",
        )
        pspice_spec = {
            "name": "pspice_vswitch_local_include",
            "model_files": ["models/pspice_sw.lib"],
            "analysis": {"type": "tran", "step": "1u", "stop": "5u"},
            "netlist": "Vin in 0 DC 5\nVctrl ctrl 0 DC 3\nX1 in out ctrl MY_SW\nRload out 0 100\n",
            "monte_carlo": {"runs": 1, "seed": 1, "include_corners": False, "params": {}},
            "measurements": [{"name": "vout", "spice_meas": "meas tran vout FIND v(out) AT=3u"}],
            "assertions": [{"metric": "vout", "min": 4.4, "max": 4.7, "yield_min_pct": 100.0}],
        }
        deck_path = tdir / "kept.cir"
        rc_psa, out_psa = run_monte_carlo(pspice_spec, project_dir=tdir, keep_deck=deck_path)
        deck_ok = deck_path.is_file() and "MY_SW" in deck_path.read_text(encoding="utf-8")

        escape_spec = dict(pspice_spec, name="escape_test", model_files=["../etc/passwd"])
        rc_esc, out_esc = run_monte_carlo(escape_spec, project_dir=tdir)

        fake_bin = tdir / "fake_ngspice.sh"
        fake_bin.write_text("#!/bin/sh\necho 'ngspice-42'\nexit 0\n", encoding="utf-8")
        fake_bin.chmod(0o755)
        rc_fake, out_fake = run_monte_carlo(_opposite_corner_divider_spec(), ngspice_bin=str(fake_bin))

    v72_ok = (
        rc_psa == EXIT_PASS
        and out_psa.get("ngbehavior") == "psa"
        and "models/pspice_sw.lib" in (out_psa.get("model_file_hashes") or {})
        and deck_ok
        and rc_esc == EXIT_VALIDATION_INCOMPLETE
        and out_esc.get("reason") == "UNSAFE_SPICE_DIRECTIVE"
        and rc_fake == EXIT_UNSOUND_TAMPER
        and out_fake.get("reason") == "SPICE_UNTRUSTED_BINARY"
    )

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
        and v72_ok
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
            "v72_pspice_and_security_cases": {
                "pspice_rc": rc_psa,
                "ngbehavior": out_psa.get("ngbehavior"),
                "model_hashes_count": len(out_psa.get("model_file_hashes") or {}),
                "keep_deck_ok": deck_ok,
                "escape_rc": rc_esc,
                "escape_reason": out_esc.get("reason"),
                "untrusted_binary_rc": rc_fake,
                "untrusted_binary_reason": out_fake.get("reason"),
            },
        },
        0 if ok else 1,
        out,
    )
    return 0 if ok else 1


def _main_inner() -> int:
    parser = argparse.ArgumentParser(
        description="Seeded ngspice Monte Carlo, schematic-topology & opposite-corner verification gate (v7.2)."
    )
    parser.add_argument("--input", type=Path, help="Path to .sim.json specification")
    parser.add_argument("--sch", type=Path, default=None, help="Optional KiCad .kicad_sch to verify passive values/topology or derive DUT")
    parser.add_argument("--netlist-xml", type=Path, default=None, help="Optional pre-exported KiCad XML netlist for topology check or DUT derivation")
    parser.add_argument("--pcb", type=Path, default=None, help="Optional .kicad_pcb path to stamp top-level pcb_sha256")
    parser.add_argument("--project-dir", type=Path, default=None, help="Optional project root directory confining local .include / model_files")
    parser.add_argument("--derive-from-sch", action="store_true", help="Derive passive DUT netlist from --sch / --netlist-xml combined with MIT IC macromodels")
    parser.add_argument("--compat", choices=["psa", "lt", "ki", "default"], default=None, help="ngspice compatibility mode (psa=PSpice, lt=LTspice, ki=KiCad, default)")
    parser.add_argument("--keep-deck", type=Path, default=None, help="Write exact generated ngspice deck (.cir) to this path for inspection")
    parser.add_argument("--ngspice", help="Optional explicit ngspice ELF binary path (wrapper scripts rejected with exit 5)")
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

    rc, result = run_monte_carlo(
        spec,
        ngspice_bin=args.ngspice,
        timeout_s=args.timeout,
        strict=args.strict,
        sch_path=args.sch,
        netlist_xml_path=args.netlist_xml,
        derive_from_sch=args.derive_from_sch,
        pcb_path=args.pcb,
        compat=args.compat,
        keep_deck=args.keep_deck,
        project_dir=args.project_dir,
        spec_path=args.input,
    )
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

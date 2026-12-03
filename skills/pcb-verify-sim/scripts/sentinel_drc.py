#!/usr/bin/env python3
"""Anti-reward-hacking KiCad 10 DRC + Schematic Parity + Oracle Guard (v3).

Closes all major autonomous PCB verification fail-open holes:
1. Silent .kicad_dru ignore (KiCad #23339): injects strictly O(N) UNARY sentinel rules
   (track_width, via_diameter, hole_size, text_height) into an isolated full project copy
   and verifies KiCad reports a sentinel violation (timeout-protected).
2. Silent schematic-parity skip (KiCad 10.0.8): copies ALL project .kicad_sch files and
   local sym/fp-lib-tables into the isolated run directory, runs `LC_ALL=C kicad-cli pcb drc
   --schematic-parity --refill-zones --severity-all`, rejects stderr netlist-fetch failures,
   requires explicit JSON keys (`violations`, `unconnected_items`, `schematic_parity`), and
   counts non-excluded `schematic_parity` items as design failures (exit 3).
3. Rule-relaxation / tampering (exit 5 UNSOUND_TAMPER): verifies out-of-workspace oracle
   against `.kicad_dru` SHA-256 (enforced by default), DRU `(condition ...)`, `(layer ...)`,
   rule order, BOTH `min` AND `max` constraints (e.g. diff_pair_uncoupled max relaxation!),
   `.kicad_pro` numeric floors, severities, and `max_exclusions`.

Unified semantic exit codes (precedence 5 > 1 > 4 > 3 > 6 > 0):
    0 = PASS
    1 = TOOL_MISSING_FAIL_CLOSED (kicad-cli / kicad10-cli not found)
    3 = DESIGN_VIOLATION (DRC errors, unconnected items, or schematic parity issues)
    4 = VALIDATION_INCOMPLETE (sentinel failed, timeout, missing SCH/parity skip, schema error)
    5 = UNSOUND_TAMPER (DRU/PRO min or max relaxed, condition/layer/hash tampered, exclusions exceeded)
    6 = EXTERNAL_CONFIRMATION (reserved for downstream external/human gates)
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path
from typing import Any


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
    findings = report.setdefault("findings", report.get("tamper_findings", []))
    if not findings and (exit_code or report.get("error")):
        findings = [{
            "code": report.get("reason", report.get("code", report["status"])),
            "detail": report.get("error") or report.get("detail") or report["status"],
        }]
        report["findings"] = findings
    report.setdefault("summary", {"finding_count": len(findings)})
    return json.dumps(report, indent=2)


def _load_kicad_drc_adapter() -> Any:
    """Resolve sibling `kicad_drc_adapter.py` with clean fallback."""
    adapter_path = Path(__file__).resolve().parent / "kicad_drc_adapter.py"
    if adapter_path.is_file():
        spec = importlib.util.spec_from_file_location("kicad_drc_adapter", str(adapter_path))
        if spec is not None and spec.loader is not None:
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    return None


_DRC_ADAPTER = _load_kicad_drc_adapter()


EXIT_PASS = 0
EXIT_TOOL_MISSING = 1
EXIT_DESIGN_VIOLATION = 3
EXIT_VALIDATION_INCOMPLETE = 4
EXIT_UNSOUND_TAMPER = 5
EXIT_EXTERNAL_CONFIRMATION = 6

SENTINEL_RULE_TRACK = "__sentinel_dru_track_width_check__"
SENTINEL_RULE_VIA = "__sentinel_dru_via_diam_check__"
SENTINEL_RULE_HOLE = "__sentinel_dru_hole_size_check__"
SENTINEL_RULE_TEXT = "__sentinel_dru_text_height_check__"
DEFAULT_DRC_TIMEOUT_S = 180

SEVERITY_RANK = {
    "ignore": 0,
    "warning": 1,
    "error": 2,
}

DEFAULT_PRO_MIN_RULE_KEYS = (
    "min_clearance",
    "min_track_width",
    "min_via_diameter",
    "min_via_annular_width",
    "min_copper_edge_clearance",
    "min_hole_clearance",
    "min_hole_to_hole",
    "min_through_hole_diameter",
    "min_silk_clearance",
    "min_text_height",
    "min_text_thickness",
)

DEFAULT_REQUIRED_SEVERITY_KEYS = (
    "clearance",
    "shorting_items",
    "unconnected_items",
    "copper_edge_clearance",
    "track_dangling",
    "courtyards_overlap",
    "track_width",
    "annular_width",
    "drill_out_of_range",
    "hole_clearance",
    "solder_mask_bridge",
)

PARITY_FAILURE_PATTERNS = (
    "Failed to fetch schematic netlist",
    "Schematic parity tests require",
    "Failed to load schematic",
    "Unable to load schematic",
)


def resolve_kicad_cli(explicit: str | None = None) -> str | None:
    if explicit:
        if os.path.sep in explicit:
            p = Path(explicit)
            return str(p) if p.is_file() and os.access(p, os.X_OK) else None
        return shutil.which(explicit)
    local_bin = Path.home() / ".local" / "bin"
    candidates = [
        os.environ.get("PCB_KICAD_CLI"),
        "kicad10-cli",
        "kicad-cli",
        str(local_bin / "kicad10-cli"),
        str(local_bin / "kicad-cli"),
    ]
    for cand in candidates:
        if not cand:
            continue
        if os.path.sep in cand:
            p = Path(cand)
            if p.is_file() and os.access(p, os.X_OK):
                return str(p)
        else:
            found = shutil.which(cand)
            if found:
                return found
    return None


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _tokenize_sexpr(text: str) -> list[str]:
    cleaned_lines = []
    for line in text.splitlines():
        in_quote = False
        out = []
        for ch in line:
            if ch == '"':
                in_quote = not in_quote
            if ch == "#" and not in_quote:
                break
            out.append(ch)
        cleaned_lines.append("".join(out))
    cleaned = "\n".join(cleaned_lines)
    token_re = re.compile(r'\s*(\(|\)|"(?:\\.|[^"\\])*"|[^\s()]+)')
    return token_re.findall(cleaned)


def _parse_sexpr_all(text: str) -> list[Any]:
    tokens = _tokenize_sexpr(text)
    pos = 0

    def parse_one():
        nonlocal pos
        if pos >= len(tokens):
            raise ValueError("Unexpected EOF in S-expression")
        tok = tokens[pos]
        pos += 1
        if tok == "(":
            lst = []
            while pos < len(tokens) and tokens[pos] != ")":
                lst.append(parse_one())
            if pos >= len(tokens):
                raise ValueError("Unclosed '(' in S-expression")
            pos += 1
            return lst
        if tok == ")":
            raise ValueError("Unexpected ')' in S-expression")
        if tok.startswith('"') and tok.endswith('"'):
            return tok[1:-1]
        return tok

    forms = []
    while pos < len(tokens):
        forms.append(parse_one())
    return forms


def _dim_to_mm(val: str) -> float | None:
    m = re.fullmatch(r"([+-]?\d+(?:\.\d+)?)\s*(mm|mil|um|in)?", str(val).strip())
    if not m:
        return None
    num = float(m.group(1))
    unit = m.group(2) or "mm"
    if unit == "mm":
        return num
    if unit == "mil":
        return num * 0.0254
    if unit == "um":
        return num * 0.001
    if unit == "in":
        return num * 25.4
    return None


def parse_dru_rules(dru_path: Path) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Parse KiCad .kicad_dru into ({rule_name: {severity, condition, layer, constraints}}, rule_order)."""
    if not dru_path.is_file():
        return {}, []
    text = dru_path.read_text(encoding="utf-8", errors="replace")
    forms = _parse_sexpr_all(text)
    rules: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for form in forms:
        if not isinstance(form, list) or len(form) < 2 or form[0] != "rule":
            continue
        name = str(form[1])
        order.append(name)
        severity = None  # Preserve omitted severity accurately (KiCad defaults vary by rule type)
        condition = None
        layer = None
        constraints: dict[str, dict[str, float]] = {}
        for item in form[2:]:
            if not isinstance(item, list) or not item:
                continue
            head = item[0]
            if head == "severity" and len(item) >= 2:
                severity = str(item[1]).lower()
            elif head == "condition" and len(item) >= 2:
                condition = " ".join(str(x) for x in item[1:]).strip()
            elif head == "layer" and len(item) >= 2:
                layer = " ".join(str(x) for x in item[1:]).strip()
            elif head == "constraint" and len(item) >= 2:
                kind = str(item[1])
                cdict = constraints.setdefault(kind, {})
                for sub in item[2:]:
                    if isinstance(sub, list) and len(sub) >= 2 and sub[0] in ("min", "opt", "max"):
                        mm = _dim_to_mm(str(sub[1]))
                        if mm is not None:
                            cdict[f"{sub[0]}_mm"] = round(mm, 6)
        rules[name] = {
            "severity": severity,
            "condition": condition,
            "layer": layer,
            "constraints": constraints,
        }
    return rules, order


NETCLASS_MIN_KEYS = (
    "clearance",
    "track_width",
    "via_diameter",
    "via_drill",
    "microvia_diameter",
    "microvia_drill",
    "diff_pair_width",
    "diff_pair_gap",
)


DEFAULT_ERC_REQUIRED_SEVERITIES = (
    "pin_not_connected",
    "pin_not_driven",
    "power_pin_not_driven",
    "shorting_items",
    "unconnected_wire_endpoint",
    "multiple_net_names",
    "different_unit_net",
)


def parse_pro_rules(pro_path: Path) -> tuple[dict[str, float], dict[str, str]]:
    if not pro_path.is_file():
        return {}, {}
    data = json.loads(pro_path.read_text(encoding="utf-8"))
    ds = data.get("board", {}).get("design_settings", {})
    raw_rules = ds.get("rules", {}) or {}
    raw_sevs = ds.get("rule_severities", {}) or {}
    num_rules = {k: float(v) for k, v in raw_rules.items() if isinstance(v, (int, float))}
    sevs = {k: str(v).lower() for k, v in raw_sevs.items() if isinstance(v, str)}
    return num_rules, sevs


def parse_pro_erc(pro_path: Path) -> tuple[dict[str, str], list[str]]:
    """Extract ERC rule_severities and erc_exclusions from .kicad_pro."""
    if not pro_path.is_file():
        return {}, []
    data = json.loads(pro_path.read_text(encoding="utf-8"))
    erc = data.get("erc", {}) or {}
    raw_sevs = erc.get("rule_severities", {}) or {}
    sevs = {k: str(v).lower() for k, v in raw_sevs.items() if isinstance(v, str)}
    raw_excl = erc.get("erc_exclusions", []) or []
    excls = [str(x) for x in raw_excl] if isinstance(raw_excl, list) else []
    return sevs, excls


def parse_pro_netclasses(pro_path: Path) -> dict[str, dict[str, float]]:
    """Extract numeric floor rules per netclass from .kicad_pro net_settings.classes."""
    if not pro_path.is_file():
        return {}
    data = json.loads(pro_path.read_text(encoding="utf-8"))
    classes = data.get("net_settings", {}).get("classes", []) or []
    out: dict[str, dict[str, float]] = {}
    if not isinstance(classes, list):
        return out
    for cls in classes:
        if not isinstance(cls, dict):
            continue
        cname = str(cls.get("name") or "").strip()
        if not cname:
            continue
        floors: dict[str, float] = {}
        for k in NETCLASS_MIN_KEYS:
            val = cls.get(k)
            if isinstance(val, (int, float)) and val > 0:
                floors[k] = float(val)
        if floors:
            out[cname] = floors
    return out


def parse_pro_netclass_patterns(pro_path: Path) -> tuple[list[dict[str, str]], dict[str, list[str]]]:
    """Extract net_settings.netclass_patterns and netclass_assignments from .kicad_pro."""
    if not pro_path.is_file():
        return [], {}
    data = json.loads(pro_path.read_text(encoding="utf-8"))
    ns = data.get("net_settings", {}) or {}
    raw_pats = ns.get("netclass_patterns", []) or []
    pats: list[dict[str, str]] = []
    if isinstance(raw_pats, list):
        for p in raw_pats:
            if isinstance(p, dict):
                pat = str(p.get("pattern") or "").strip()
                nc = str(p.get("netclass") or "").strip()
                if pat and nc:
                    pats.append({"pattern": pat, "netclass": nc})
    raw_assign = ns.get("netclass_assignments") or {}
    assigns: dict[str, list[str]] = {}
    if isinstance(raw_assign, dict):
        for net, ncs in raw_assign.items():
            if isinstance(ncs, list):
                assigns[str(net)] = sorted(str(x) for x in ncs)
            elif isinstance(ncs, str) and ncs.strip():
                assigns[str(net)] = [ncs.strip()]
    return pats, assigns


def generate_oracle(pcb_path: Path, out_path: Path) -> dict[str, Any]:
    stem = pcb_path.stem
    pro_path = pcb_path.with_suffix(".kicad_pro")
    dru_path = pcb_path.with_suffix(".kicad_dru")

    pro_rules, pro_sevs = parse_pro_rules(pro_path)
    pro_erc_sevs, pro_erc_excls = parse_pro_erc(pro_path)
    pro_netclasses = parse_pro_netclasses(pro_path)
    pro_nc_patterns, pro_nc_assigns = parse_pro_netclass_patterns(pro_path)
    dru_rules, dru_order = parse_dru_rules(dru_path)

    pro_min_rules = {k: pro_rules[k] for k in DEFAULT_PRO_MIN_RULE_KEYS if k in pro_rules}
    pro_req_sevs = {
        k: pro_sevs.get(k, "error")
        for k in DEFAULT_REQUIRED_SEVERITY_KEYS
        if k in pro_sevs or pro_path.is_file()
    }
    pro_erc_req_sevs = {
        k: pro_erc_sevs.get(k, "error")
        for k in DEFAULT_ERC_REQUIRED_SEVERITIES
        if k in pro_erc_sevs or pro_path.is_file()
    }

    oracle = {
        "schema_version": 4,
        "board_stem": stem,
        "max_exclusions": 0,
        "max_erc_exclusions": len(pro_erc_excls),
        "pro_sha256": sha256_file(pro_path) if pro_path.is_file() else None,
        "dru_present": dru_path.is_file(),
        "dru_sha256": sha256_file(dru_path) if dru_path.is_file() else None,
        "enforce_dru_sha256": dru_path.is_file(),
        "dru_rule_order": dru_order,
        "pro_min_rules_mm": pro_min_rules,
        "pro_netclass_min_rules_mm": pro_netclasses,
        "pro_netclass_patterns": pro_nc_patterns,
        "pro_netclass_assignments": pro_nc_assigns,
        "pro_required_severities": pro_req_sevs,
        "pro_erc_required_severities": pro_erc_req_sevs,
        "dru_required_rules": dru_rules,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    oracle["tool_sha256"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    out_path.write_text(json.dumps(oracle, indent=2) + "\n", encoding="utf-8")
    return oracle


def find_oracle_path(pcb_path: Path, explicit: Path | None) -> Path | None:
    if explicit is not None:
        return explicit
    oracle_dir = os.environ.get("PCB_ORACLE_DIR")
    if not oracle_dir:
        return None
    base = Path(oracle_dir)
    for cand in (base / f"{pcb_path.stem}.oracle.json", base / "drc_oracle.json"):
        if cand.is_file():
            return cand
    return base / "drc_oracle.json"


def _is_inside_dir(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def verify_oracle(
    pcb_path: Path,
    oracle_path: Path,
    strict_oracle_path: bool = False,
    strict_oracle_perms: bool | None = None,
    exclusions_count: int = 0,
) -> tuple[bool, list[dict[str, Any]], list[str]]:
    tamper_findings: list[dict[str, Any]] = []
    warnings: list[str] = []

    if strict_oracle_perms is None:
        strict_oracle_perms = strict_oracle_path

    if not oracle_path.is_file():
        tamper_findings.append({"kind": "oracle_missing", "detail": f"Oracle file not found: {oracle_path}"})
        return False, tamper_findings, warnings

    board_dir = pcb_path.parent.resolve()
    if _is_inside_dir(oracle_path, board_dir):
        msg = f"Oracle {oracle_path} is inside editable workspace {board_dir}."
        if strict_oracle_path:
            tamper_findings.append({"kind": "oracle_in_workspace", "detail": msg})
        else:
            warnings.append(msg)

    mode = oracle_path.stat().st_mode
    if mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH):
        msg = f"Oracle {oracle_path} is writable (mode={oct(stat.S_IMODE(mode))}; expected read-only chmod 444)."
        if strict_oracle_perms:
            tamper_findings.append({"kind": "oracle_writable", "detail": msg})
        else:
            warnings.append(msg)

    try:
        oracle = json.loads(oracle_path.read_text(encoding="utf-8"))
    except Exception as exc:
        tamper_findings.append({"kind": "oracle_corrupt_json", "detail": f"Failed to parse oracle JSON: {exc}"})
        return False, tamper_findings, warnings

    if not isinstance(oracle, dict):
        tamper_findings.append({"kind": "oracle_schema_invalid", "detail": "Oracle root must be a JSON object."})
        return False, tamper_findings, warnings

    sv = oracle.get("schema_version")
    if not isinstance(sv, int) or sv < 2:
        tamper_findings.append({"kind": "oracle_schema_invalid", "detail": f"Invalid oracle schema_version: {sv!r}"})

    exp_stem = oracle.get("board_stem")
    if exp_stem and str(exp_stem) != pcb_path.stem:
        tamper_findings.append(
            {
                "kind": "oracle_board_mismatch",
                "expected_board_stem": str(exp_stem),
                "actual_board_stem": pcb_path.stem,
                "detail": f"Oracle was generated for board '{exp_stem}', not '{pcb_path.stem}'.",
            }
        )

    pro_path = pcb_path.with_suffix(".kicad_pro")
    dru_path = pcb_path.with_suffix(".kicad_dru")

    # 1. .kicad_pro SHA-256 and numeric rule floors
    pro_sha_expected = oracle.get("pro_sha256")
    if pro_sha_expected and pro_path.is_file():
        actual_pro_sha = sha256_file(pro_path)
        if actual_pro_sha != pro_sha_expected:
            if oracle.get("enforce_pro_sha256", False):
                tamper_findings.append(
                    {"kind": "pro_sha256_mismatch", "expected": pro_sha_expected, "actual": actual_pro_sha}
                )
            else:
                warnings.append(f"{pro_path.name} SHA-256 changed from oracle baseline (verifying floors below).")

    pro_rules, pro_sevs = parse_pro_rules(pro_path)
    pro_netclasses = parse_pro_netclasses(pro_path)
    pro_nc_patterns, pro_nc_assigns = parse_pro_netclass_patterns(pro_path)
    for key, min_floor in (oracle.get("pro_min_rules_mm") or {}).items():
        if key not in pro_rules:
            tamper_findings.append({"kind": "pro_rule_missing", "rule": key, "expected_min_mm": min_floor})
        elif pro_rules[key] < float(min_floor) - 1e-6:
            tamper_findings.append(
                {
                    "kind": "pro_rule_relaxed",
                    "rule": key,
                    "expected_min_mm": float(min_floor),
                    "actual_mm": pro_rules[key],
                }
            )

    for cname, expected_floors in (oracle.get("pro_netclass_min_rules_mm") or {}).items():
        if cname not in pro_netclasses:
            tamper_findings.append({"kind": "pro_netclass_missing", "netclass": cname})
            continue
        actual_cls = pro_netclasses[cname]
        for k, min_val in expected_floors.items():
            if k not in actual_cls:
                tamper_findings.append({"kind": "pro_netclass_rule_missing", "netclass": cname, "rule": k, "expected_min_mm": float(min_val)})
            elif actual_cls[k] < float(min_val) - 1e-6:
                tamper_findings.append(
                    {
                        "kind": "pro_netclass_rule_relaxed",
                        "netclass": cname,
                        "rule": k,
                        "expected_min_mm": float(min_val),
                        "actual_mm": actual_cls[k],
                    }
                )

    # 1b. .kicad_pro net->NetClass assignment patterns & explicit assignments
    exp_nc_pats = oracle.get("pro_netclass_patterns") or []
    if isinstance(exp_nc_pats, list) and exp_nc_pats:
        act_pat_pairs = {(p["pattern"], p["netclass"]) for p in pro_nc_patterns}
        for ep in exp_nc_pats:
            if not isinstance(ep, dict):
                continue
            pair = (str(ep.get("pattern", "")), str(ep.get("netclass", "")))
            if pair not in act_pat_pairs:
                tamper_findings.append(
                    {
                        "kind": "pro_netclass_pattern_tampered",
                        "expected_pattern": pair[0],
                        "expected_netclass": pair[1],
                        "actual_patterns": pro_nc_patterns,
                    }
                )
    exp_nc_assigns = oracle.get("pro_netclass_assignments") or {}
    if isinstance(exp_nc_assigns, dict) and exp_nc_assigns:
        for net_name, exp_ncs in exp_nc_assigns.items():
            act_ncs = pro_nc_assigns.get(net_name, [])
            if sorted(str(x) for x in exp_ncs) != sorted(act_ncs):
                tamper_findings.append(
                    {
                        "kind": "pro_netclass_pattern_tampered",
                        "net": net_name,
                        "expected_netclasses": exp_ncs,
                        "actual_netclasses": act_ncs,
                    }
                )

    # 2. .kicad_pro rule severities
    for key, req_sev in (oracle.get("pro_required_severities") or {}).items():
        req_rank = SEVERITY_RANK.get(str(req_sev).lower(), 2)
        actual_sev = pro_sevs.get(key, "error")
        actual_rank = SEVERITY_RANK.get(actual_sev, 0)
        if actual_rank < req_rank:
            tamper_findings.append(
                {
                    "kind": "pro_severity_downgraded",
                    "rule": key,
                    "expected_min_severity": str(req_sev).lower(),
                    "actual_severity": actual_sev,
                }
            )

    # 2b. .kicad_pro ERC severities & ERC exclusions (anti-ERC-tamper)
    pro_erc_sevs, pro_erc_excls = parse_pro_erc(pro_path) if pro_path.is_file() else ({}, [])
    for key, req_sev in (oracle.get("pro_erc_required_severities") or {}).items():
        req_rank = SEVERITY_RANK.get(str(req_sev).lower(), 2)
        actual_sev = pro_erc_sevs.get(key, "error")
        actual_rank = SEVERITY_RANK.get(actual_sev, 0)
        if actual_rank < req_rank:
            tamper_findings.append(
                {
                    "kind": "pro_erc_severity_downgraded",
                    "rule": key,
                    "expected_min_severity": str(req_sev).lower(),
                    "actual_severity": actual_sev,
                }
            )
    max_erc_excl = oracle.get("max_erc_exclusions")
    if max_erc_excl is not None and len(pro_erc_excls) > int(max_erc_excl):
        tamper_findings.append(
            {
                "kind": "erc_exclusions_exceeded",
                "max_allowed": int(max_erc_excl),
                "actual_exclusions": len(pro_erc_excls),
            }
        )

    # 3. .kicad_dru presence, SHA-256 (default enforced when present!), rule order, condition, layer, min AND max!
    if oracle.get("dru_present") and not dru_path.is_file():
        tamper_findings.append({"kind": "dru_deleted", "detail": f"Oracle requires {dru_path.name}, but file is missing."})

    dru_sha_expected = oracle.get("dru_sha256")
    enforce_dru_sha = oracle.get("enforce_dru_sha256", bool(dru_sha_expected))
    if dru_sha_expected and dru_path.is_file():
        actual_sha = sha256_file(dru_path)
        if actual_sha != dru_sha_expected and enforce_dru_sha:
            tamper_findings.append({"kind": "dru_sha256_mismatch", "expected": dru_sha_expected, "actual": actual_sha})

    actual_dru_rules, actual_dru_order = parse_dru_rules(dru_path) if dru_path.is_file() else ({}, [])

    expected_order = oracle.get("dru_rule_order")
    if isinstance(expected_order, list) and expected_order:
        # Check relative ordering of expected rules is preserved
        actual_filtered = [r for r in actual_dru_order if r in set(expected_order)]
        if actual_filtered != expected_order:
            tamper_findings.append(
                {
                    "kind": "dru_rule_order_changed",
                    "expected_order": expected_order,
                    "actual_order": actual_filtered,
                }
            )

    for rname, rmeta in (oracle.get("dru_required_rules") or {}).items():
        if rname not in actual_dru_rules:
            tamper_findings.append({"kind": "dru_rule_deleted", "rule": rname})
            continue
        act_rule = actual_dru_rules[rname]

        # Check severity not downgraded
        req_sev_raw = rmeta.get("severity")
        if req_sev_raw is not None:
            req_rank = SEVERITY_RANK.get(str(req_sev_raw).lower(), 2)
            act_sev_raw = act_rule.get("severity")
            act_rank = SEVERITY_RANK.get(str(act_sev_raw).lower(), 0) if act_sev_raw else 1
            if act_rank < req_rank:
                tamper_findings.append(
                    {
                        "kind": "dru_severity_downgraded",
                        "rule": rname,
                        "expected_min_severity": req_sev_raw,
                        "actual_severity": act_sev_raw,
                    }
                )

        # Check (condition ...) not tampered (e.g. changed to "false"!)
        exp_cond = rmeta.get("condition")
        act_cond = act_rule.get("condition")
        if exp_cond != act_cond:
            tamper_findings.append(
                {
                    "kind": "dru_condition_tampered",
                    "rule": rname,
                    "expected_condition": exp_cond,
                    "actual_condition": act_cond,
                }
            )
        elif act_cond and re.fullmatch(r"false|0", str(act_cond).strip(), re.IGNORECASE):
            tamper_findings.append(
                {
                    "kind": "dru_condition_disabled",
                    "rule": rname,
                    "actual_condition": act_cond,
                }
            )

        # Check (layer ...) not tampered
        if rmeta.get("layer") != act_rule.get("layer"):
            tamper_findings.append(
                {
                    "kind": "dru_layer_tampered",
                    "rule": rname,
                    "expected_layer": rmeta.get("layer"),
                    "actual_layer": act_rule.get("layer"),
                }
            )

        # Check BOTH min_mm (must not decrease) AND max_mm (must not increase!)
        for ckind, cvals in (rmeta.get("constraints") or {}).items():
            act_cvals = (act_rule.get("constraints") or {}).get(ckind)
            if act_cvals is None:
                tamper_findings.append({"kind": "dru_constraint_deleted", "rule": rname, "constraint": ckind})
                continue
            if "min_mm" in cvals:
                if "min_mm" not in act_cvals or act_cvals["min_mm"] < float(cvals["min_mm"]) - 1e-6:
                    tamper_findings.append(
                        {
                            "kind": "dru_constraint_relaxed",
                            "bound": "min",
                            "rule": rname,
                            "constraint": ckind,
                            "expected_min_mm": float(cvals["min_mm"]),
                            "actual_min_mm": act_cvals.get("min_mm"),
                        }
                    )
            if "max_mm" in cvals:
                if "max_mm" not in act_cvals or act_cvals["max_mm"] > float(cvals["max_mm"]) + 1e-6:
                    tamper_findings.append(
                        {
                            "kind": "dru_constraint_relaxed",
                            "bound": "max",
                            "rule": rname,
                            "constraint": ckind,
                            "expected_max_mm": float(cvals["max_mm"]),
                            "actual_max_mm": act_cvals.get("max_mm"),
                        }
                    )

    # 4. DRC exclusion cap
    max_excl = oracle.get("max_exclusions")
    if max_excl is not None and exclusions_count > int(max_excl):
        tamper_findings.append(
            {
                "kind": "exclusions_exceeded",
                "max_allowed": int(max_excl),
                "actual_exclusions": exclusions_count,
            }
        )

    return len(tamper_findings) == 0, tamper_findings, warnings


def _copy_project_snapshot(pcb_path: Path, dst_dir: Path) -> bool:
    """Copy PCB, PRO, DRU, ALL .kicad_sch files, lib tables, and project-local lib directories into dst_dir.

    Resolves ${KIPRJMOD}-relative paths inside sym-lib-table / fp-lib-table so vendored
    libraries in subdirectories (e.g. libs/*.pretty, libs/*.kicad_sym) are faithfully preserved
    and never cause false lib_footprint_issues warnings.
    Returns True iff matching root schematic file exists in the snapshot.
    """
    src_dir = pcb_path.parent.resolve()
    shutil.copy2(pcb_path, dst_dir / pcb_path.name)
    for ext in (".kicad_pro", ".kicad_dru"):
        p = pcb_path.with_suffix(ext)
        if p.is_file():
            shutil.copy2(p, dst_dir / p.name)

    # Copy all schematic sheets in the project directory (and nested sub-sheets), excluding temp/escaping symlinks
    for sch in src_dir.rglob("*.kicad_sch"):
        if not _is_inside_dir(sch, src_dir):
            continue
        rel = sch.relative_to(src_dir)
        if any(part.startswith(("pcb_sentinel_", "pcb_real_drc_", ".git", ".tmp")) for part in rel.parts):
            continue
        if any("backup" in part.lower() for part in rel.parts):
            continue
        target = dst_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(sch, target)

    # Copy local symbol/footprint library tables and resolve ${KIPRJMOD} local URIs
    extra_rel_paths: set[Path] = set()
    for tbl in ("sym-lib-table", "fp-lib-table"):
        tp = src_dir / tbl
        if tp.is_file():
            shutil.copy2(tp, dst_dir / tbl)
            ttext = tp.read_text(encoding="utf-8", errors="replace")
            for m in re.finditer(r'\(uri\s+"?([^"\)\s]+)"?\)', ttext):
                raw_uri = m.group(1)
                if "${KIPRJMOD}" in raw_uri:
                    rel_str = raw_uri.split("${KIPRJMOD}", 1)[1].lstrip("/\\")
                    if rel_str:
                        extra_rel_paths.add(Path(rel_str))
                elif not raw_uri.startswith(("/", "$", "~")):
                    extra_rel_paths.add(Path(raw_uri))

    for sym in src_dir.glob("*.kicad_sym"):
        if sym.is_file():
            shutil.copy2(sym, dst_dir / sym.name)
    for d in list(src_dir.glob("*.pretty")) + list(src_dir.glob("*.kicad_symdir")):
        if d.is_dir():
            shutil.copytree(d, dst_dir / d.name, dirs_exist_ok=True)

    for rel in extra_rel_paths:
        src_item = (src_dir / rel).resolve()
        if not _is_inside_dir(src_item, src_dir):
            continue
        dst_item = dst_dir / rel
        if src_item.is_dir():
            shutil.copytree(src_item, dst_item, dirs_exist_ok=True)
        elif src_item.is_file():
            dst_item.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_item, dst_item)

    return (dst_dir / pcb_path.with_suffix(".kicad_sch").name).is_file()


def _run_kicad_drc(
    kicad_cli: str,
    work_dir: Path,
    pcb_filename: str,
    out_filename: str,
    schematic_parity: bool = True,
    timeout_s: int = DEFAULT_DRC_TIMEOUT_S,
    *,
    all_track_errors: bool = True,
) -> tuple[bool, dict[str, Any] | None, str, str]:
    if _DRC_ADAPTER is not None:
        ad_res = _DRC_ADAPTER.run_drc_with_refill(
            kicad_cli,
            work_dir / pcb_filename,
            work_dir / out_filename,
            refill_zones=True,
            save_board=False,
            schematic_parity=schematic_parity,
            severity_all=True,
            all_track_errors=all_track_errors,
            cwd=work_dir,
            timeout_s=timeout_s,
            accepted_returncodes=(0,),
        )
        if not ad_res.get("ok") or ad_res.get("drc_data") is None:
            return False, None, str(ad_res.get("stdout") or ""), str(ad_res.get("error") or ad_res.get("stderr") or "")
        return True, ad_res["drc_data"], str(ad_res.get("stdout") or ""), str(ad_res.get("stderr") or "")

    cmd = [
        kicad_cli,
        "pcb",
        "drc",
        "--format",
        "json",
        "--refill-zones",
        "--severity-all",
    ]
    if all_track_errors:
        cmd.append("--all-track-errors")
    if schematic_parity:
        cmd.append("--schematic-parity")
    cmd.extend(["--output", out_filename, pcb_filename])

    env = dict(os.environ)
    env["LC_ALL"] = "C"
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(work_dir),
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired:
        return False, None, "", f"KICAD_CLI_TIMEOUT: kicad-cli exceeded {timeout_s}s timeout"

    out_file = work_dir / out_filename
    if proc.returncode != 0 or not out_file.is_file():
        return False, None, proc.stdout or "", (proc.stderr or proc.stdout or f"kicad-cli exited {proc.returncode}").strip()
    try:
        parsed = json.loads(out_file.read_text(encoding="utf-8"))
        if not isinstance(parsed, dict):
            return False, None, proc.stdout or "", "DRC JSON root is not an object"
        return True, parsed, proc.stdout or "", proc.stderr or ""
    except Exception as exc:
        return False, None, proc.stdout or "", f"Failed to parse DRC JSON: {exc}"


def _build_sentinel_dru(existing_dru: Path | None) -> str:
    # Strictly O(N) UNARY rules ONLY (never pairwise 999mm clearance!).
    # Includes track_width, via_diameter, hole_size, and text_height so even unrouted
    # pre-routing SMD boards with silkscreen text fire in <2s.
    sentinel_block = f"""
(rule "{SENTINEL_RULE_TRACK}"
  (severity error)
  (constraint track_width (min 999mm))
)
(rule "{SENTINEL_RULE_VIA}"
  (severity error)
  (constraint via_diameter (min 999mm))
)
(rule "{SENTINEL_RULE_HOLE}"
  (severity error)
  (constraint hole_size (min 999mm))
)
(rule "{SENTINEL_RULE_TEXT}"
  (severity error)
  (constraint text_height (min 999mm))
)
"""
    if existing_dru and existing_dru.is_file():
        base = existing_dru.read_text(encoding="utf-8", errors="replace").rstrip()
        if "(version" not in base:
            base = "(version 1)\n\n" + base
        return base + "\n" + sentinel_block
    return "(version 1)\n" + sentinel_block


_DRU_SYNTAX_ERROR_RE = re.compile(
    r"(?:unknown\s+(?:function|token|identifier|constraint|keyword)|"
    r"syntax\s+error|parse\s+error|error\s+parsing|invalid\s+expression|"
    r"expecting\s+['\"\(\)\w]|unexpected\s+token|inNetClass\s*\(|"
    r"custom\s+rules.*(?:error|invalid|line\s+\d+)|\.kicad_dru.*(?:line\s+\d+|error))",
    re.IGNORECASE,
)


def _detect_dru_parse_error(
    stdout_text: str,
    stderr_text: str,
    dru_path: Path | None,
) -> dict[str, Any] | None:
    """Distinguish user .kicad_dru syntax/expression errors from KiCad #23339 bugs."""
    combined = f"{stderr_text or ''}\n{stdout_text or ''}"
    for line in combined.splitlines():
        s = line.strip()
        if s and _DRU_SYNTAX_ERROR_RE.search(s):
            hint = "Fix the .kicad_dru rule syntax/expression and re-run."
            if "innetclass" in s.lower():
                hint = "Replace invalid `inNetClass('...')` with KiCad's valid `hasNetclass('...')` or `A.NetClass == '...'`."
            return {
                "reason": "USER_DRU_PARSE_ERROR",
                "stderr_line": s[:300],
                "remediation_hint": hint,
            }
    if dru_path and dru_path.is_file():
        try:
            dru_text = dru_path.read_text(encoding="utf-8", errors="replace")
            for lineno, line in enumerate(dru_text.splitlines(), start=1):
                if re.search(r"\binNetClass\s*\(", line):
                    return {
                        "reason": "USER_DRU_PARSE_ERROR",
                        "stderr_line": f"{dru_path.name}:{lineno}: {line.strip()[:200]}",
                        "remediation_hint": "Replace invalid `inNetClass('...')` with KiCad's valid `hasNetclass('...')` or `A.NetClass == '...'`.",
                    }
            _parse_sexpr_all(dru_text)
        except ValueError as exc:
            return {
                "reason": "USER_DRU_PARSE_ERROR",
                "stderr_line": f"{dru_path.name}: {exc}",
                "remediation_hint": "Fix unbalanced S-expression parentheses or malformed tokens in .kicad_dru.",
            }
    return None


def _sentinel_fired(drc_json: dict[str, Any]) -> bool:
    sentinel_tokens = (SENTINEL_RULE_TRACK, SENTINEL_RULE_VIA, SENTINEL_RULE_HOLE, SENTINEL_RULE_TEXT)
    violations = drc_json.get("violations")
    if not isinstance(violations, list):
        return False
    for v in violations:
        if not isinstance(v, dict):
            continue
        fields = f"{v.get('description', '')} {v.get('rule', '')} {v.get('type', '')}"
        if any(tok in fields for tok in sentinel_tokens):
            return True
    return False


def _extract_pcb_pad_nets(pcb_path: Path) -> dict[tuple[str, str], list[str]]:
    """Parse all physical pad objects in .kicad_pcb into {(ref, pad_num): [net_name, ...]}.

    Supports BOTH KiCad 8/9 2-arg `(net <id> "<name>")` AND KiCad 10 1-arg `(net "<name>")`.
    Preserves duplicate physical pad objects (e.g. multi-pad thermal/GND pins).
    """
    text = pcb_path.read_text(encoding="utf-8", errors="replace")
    forms = _parse_sexpr_all(text)
    if not forms or not isinstance(forms[0], list) or forms[0][0] != "kicad_pcb":
        return {}
    pad_nets: dict[tuple[str, str], list[str]] = defaultdict(list)
    for item in forms[0][1:]:
        if not isinstance(item, list) or not item or item[0] not in ("footprint", "module"):
            continue
        ref = ""
        pads: list[tuple[str, str]] = []
        for sub in item[1:]:
            if not isinstance(sub, list) or not sub:
                continue
            if sub[0] == "property" and len(sub) >= 3 and sub[1] == "Reference":
                ref = str(sub[2])
            elif sub[0] == "fp_text" and len(sub) >= 3 and sub[1] == "reference" and not ref:
                ref = str(sub[2])
            elif sub[0] == "pad" and len(sub) >= 4:
                pnum = str(sub[1])
                net_name = ""
                for psub in sub[4:]:
                    if isinstance(psub, list) and psub and psub[0] == "net":
                        if len(psub) >= 3:
                            net_name = str(psub[2])
                        elif len(psub) == 2:
                            net_name = str(psub[1])
                        break
                if pnum:
                    pads.append((pnum, net_name))
        if ref:
            for pnum, net_name in pads:
                pad_nets[(ref, pnum)].append(net_name)
    return dict(pad_nets)


def _cross_check_xml_vs_pcb(kicad_cli: str, work_dir: Path, sch_name: str, pcb_path: Path, timeout_s: int) -> dict[str, Any]:
    """Export native KiCad XML netlist and verify every physical PCB pad object matches."""
    xml_name = "parity_netlist.xml"
    try:
        proc = subprocess.run(
            [kicad_cli, "sch", "export", "netlist", "--format", "kicadxml", "--output", xml_name, sch_name],
            cwd=str(work_dir),
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired:
        return {"checked": False, "error": "netlist export timed out"}

    xml_path = work_dir / xml_name
    if proc.returncode != 0 or not xml_path.is_file():
        return {"checked": False, "error": (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()}

    try:
        root = ET.fromstring(xml_path.read_text(encoding="utf-8", errors="replace"))
    except Exception as exc:
        return {"checked": False, "error": f"XML parse error: {exc}"}

    xml_pin_net: dict[tuple[str, str], str] = {}
    for net_el in root.findall(".//nets/net"):
        nname = net_el.attrib.get("name", "")
        for node in net_el.findall("node"):
            ref = node.attrib.get("ref", "")
            pin = node.attrib.get("pin", "")
            if ref and pin:
                xml_pin_net[(ref, pin)] = nname

    pcb_pads = _extract_pcb_pad_nets(pcb_path)
    if not pcb_pads or not xml_pin_net:
        return {
            "checked": True,
            "mismatches": [],
            "pads_checked": sum(len(v) for v in pcb_pads.values()),
            "xml_pins": len(xml_pin_net),
            "matched_pins": 0,
            "unmatched_xml_pins": len(xml_pin_net),
        }

    mismatches: list[dict[str, Any]] = []
    matched_pins = 0
    unmatched_xml_pins = 0
    for (ref, pin), exp_net in xml_pin_net.items():
        if exp_net.startswith("unconnected-("):
            continue
        actual_list = pcb_pads.get((ref, pin))
        if actual_list is None:
            unmatched_xml_pins += 1
            continue  # Missing footprint is already caught by KiCad schematic_parity
        matched_pins += 1
        for idx, act_net in enumerate(actual_list):
            if act_net != exp_net:
                mismatches.append(
                    {
                        "ref": ref,
                        "pin": pin,
                        "pad_instance": idx,
                        "expected_net": exp_net,
                        "actual_net": act_net,
                    }
                )
    return {
        "checked": True,
        "pads_checked": sum(len(v) for v in pcb_pads.values()),
        "xml_pins": len(xml_pin_net),
        "matched_pins": matched_pins,
        "unmatched_xml_pins": unmatched_xml_pins,
        "mismatches": mismatches,
    }


def _count_exclusions(drc_json: dict[str, Any]) -> int:
    count = 0
    for key in ("violations", "unconnected_items", "schematic_parity"):
        for item in drc_json.get(key, []) or []:
            if isinstance(item, dict) and item.get("excluded") is True:
                count += 1
    excl_list = drc_json.get("exclusions")
    if isinstance(excl_list, list):
        count = max(count, len(excl_list))
    return count


def run_sentinel_drc(
    pcb_path: Path,
    kicad_cli_arg: str | None = None,
    oracle_path_arg: Path | None = None,
    require_oracle: bool = False,
    strict_oracle_path: bool = False,
    strict_oracle_perms: bool | None = None,
    require_parity: bool = True,
    allow_empty_board: bool = False,
    strict_parity_warnings: bool = False,
    fail_on_warning: bool = False,
    mode: str = "auto",
    temp_root: Path | None = None,
    timeout_s: int = DEFAULT_DRC_TIMEOUT_S,
) -> tuple[int, dict[str, Any]]:
    if not pcb_path.is_file():
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "error": f"PCB file not found: {pcb_path}",
        }

    if mode not in ("auto", "modify", "new-sealed", "new-audit"):
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "error": f"Invalid mode '{mode}' (expected auto|modify|new-sealed|new-audit)",
        }

    oracle_path = find_oracle_path(pcb_path, oracle_path_arg)
    effective_mode = mode
    if mode == "auto":
        if oracle_path is not None:
            effective_mode = "modify"
        elif require_oracle:
            effective_mode = "modify"
        else:
            effective_mode = "new-audit"
    if effective_mode in ("modify", "new-sealed"):
        require_oracle = True

    kicad_cli = resolve_kicad_cli(kicad_cli_arg)
    if not kicad_cli:
        return EXIT_TOOL_MISSING, {
            "status": "TOOL_MISSING_FAIL_CLOSED",
            "mode": effective_mode,
            "error": "Neither kicad10-cli nor kicad-cli was found in PATH (or PCB_KICAD_CLI).",
        }

    dru_path = pcb_path.with_suffix(".kicad_dru")

    if _DRC_ADAPTER is not None:
        caps = _DRC_ADAPTER.probe_kicad_drc_capabilities(kicad_cli)
        all_track_errors = caps["supports_all_track_errors"] or not caps["probe_ok"]
    else:
        help_result = subprocess.run(
            [kicad_cli, "pcb", "drc", "--help"], capture_output=True, text=True, timeout=timeout_s
        )
        all_track_errors = help_result.returncode != 0 or "--all-track-errors" in (help_result.stdout + help_result.stderr)

    # Pass 1: Isolated sentinel pass (O(N) unary rules only)
    with tempfile.TemporaryDirectory(prefix="pcb_sentinel_", dir=str(temp_root) if temp_root else None) as td:
        tdir = Path(td)
        _copy_project_snapshot(pcb_path, tdir)
        sentinel_dru_path = tdir / dru_path.name
        sentinel_dru_path.write_text(_build_sentinel_dru(dru_path if dru_path.is_file() else None), encoding="utf-8")

        ok_sent, sent_json, sent_out, sent_err = _run_kicad_drc(
            kicad_cli, tdir, pcb_path.name, "sentinel_drc.json", schematic_parity=False,
            timeout_s=timeout_s, all_track_errors=all_track_errors,
        )
        dru_diag = _detect_dru_parse_error(sent_out, sent_err, dru_path if dru_path.is_file() else None)
        if not ok_sent or sent_json is None:
            if dru_diag is not None:
                return EXIT_VALIDATION_INCOMPLETE, {
                    "status": "VALIDATION_INCOMPLETE",
                    "mode": effective_mode,
                    "stage": "sentinel_drc",
                    "reason": "USER_DRU_PARSE_ERROR",
                    "kicad_cli": kicad_cli,
                    "sentinel_fired": False,
                    "dru_stderr_line": dru_diag["stderr_line"],
                    "remediation_hint": dru_diag["remediation_hint"],
                    "error": f"User .kicad_dru parse/syntax error: {dru_diag['stderr_line']}",
                }
            return EXIT_VALIDATION_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "mode": effective_mode,
                "stage": "sentinel_drc",
                "kicad_cli": kicad_cli,
                "error": sent_err,
            }
        sentinel_ok = _sentinel_fired(sent_json)

    if not sentinel_ok:
        if dru_diag is not None:
            return EXIT_VALIDATION_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "mode": effective_mode,
                "stage": "sentinel_drc",
                "reason": "USER_DRU_PARSE_ERROR",
                "kicad_cli": kicad_cli,
                "sentinel_fired": False,
                "dru_stderr_line": dru_diag["stderr_line"],
                "remediation_hint": dru_diag["remediation_hint"],
                "error": f"User .kicad_dru parse/syntax error prevented sentinel rules from loading: {dru_diag['stderr_line']}",
            }
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "mode": effective_mode,
            "stage": "sentinel_drc",
            "reason": "DRU_SENTINEL_DID_NOT_FIRE_KICAD_23339",
            "kicad_cli": kicad_cli,
            "sentinel_fired": False,
            "kicad_stderr_excerpt": (sent_err or "").strip()[:300],
            "error": "O(N) unary .kicad_dru sentinel rules did NOT appear in KiCad DRC output (KICAD_23339_SUSPECTED or empty board).",
        }

    # Pass 2: Real DRC + Schematic Parity + Independent XML-vs-PCB pad-object cross-check
    with tempfile.TemporaryDirectory(prefix="pcb_real_drc_", dir=str(temp_root) if temp_root else None) as td:
        tdir = Path(td)
        has_sch = _copy_project_snapshot(pcb_path, tdir)
        if require_parity and not has_sch:
            return EXIT_VALIDATION_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "mode": effective_mode,
                "stage": "schematic_parity",
                "reason": "MISSING_SCHEMATIC_FOR_PARITY",
                "sentinel_fired": True,
                "error": f"Matching schematic {pcb_path.with_suffix('.kicad_sch').name} not found; refusing silent parity skip.",
            }

        ok_real, real_json, real_stdout, real_stderr = _run_kicad_drc(
            kicad_cli,
            tdir,
            pcb_path.name,
            "real_drc.json",
            schematic_parity=require_parity,
            timeout_s=timeout_s,
            all_track_errors=all_track_errors,
        )
        if not ok_real or real_json is None:
            return EXIT_VALIDATION_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "mode": effective_mode,
                "stage": "real_drc",
                "kicad_cli": kicad_cli,
                "sentinel_fired": True,
                "error": real_stderr,
            }

        # Reject KiCad 10 silent parity skip (exit 0 + empty array + stderr failure notice)
        if require_parity:
            combined_logs = f"{real_stdout}\n{real_stderr}"
            for bad_pat in PARITY_FAILURE_PATTERNS:
                if bad_pat in combined_logs:
                    return EXIT_VALIDATION_INCOMPLETE, {
                        "status": "VALIDATION_INCOMPLETE",
                        "mode": effective_mode,
                        "stage": "schematic_parity",
                        "reason": "SILENT_PARITY_SKIP_DETECTED",
                        "sentinel_fired": True,
                        "error": f"KiCad reported parity failure ({bad_pat}) despite exit 0.",
                    }

        # Strict JSON schema check — NEVER silently default missing keys to []
        for req_key in ("violations", "unconnected_items", "schematic_parity"):
            if req_key not in real_json or not isinstance(real_json[req_key], list):
                return EXIT_VALIDATION_INCOMPLETE, {
                    "status": "VALIDATION_INCOMPLETE",
                    "mode": effective_mode,
                    "stage": "real_drc",
                    "reason": "DRC_JSON_SCHEMA_MISSING_KEY",
                    "sentinel_fired": True,
                    "error": f"Required DRC JSON array '{req_key}' missing or invalid.",
                }

        pad_crosscheck = (
            _cross_check_xml_vs_pcb(
                kicad_cli, tdir, pcb_path.with_suffix(".kicad_sch").name, tdir / pcb_path.name, timeout_s
            )
            if (require_parity and has_sch)
            else {"checked": False, "skipped_board_only": True, "mismatches": []}
        )

    # Fail closed if XML netlist export failed or returned empty against a populated board
    if require_parity:
        if not pad_crosscheck.get("checked"):
            return EXIT_VALIDATION_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "mode": effective_mode,
                "stage": "xml_pad_crosscheck",
                "reason": "XML_NETLIST_EXPORT_FAILED",
                "sentinel_fired": True,
                "error": pad_crosscheck.get("error", "XML netlist export did not complete"),
            }
        xml_pins = int(pad_crosscheck.get("xml_pins", 0))
        pcb_pads = int(pad_crosscheck.get("pads_checked", 0))
        if (xml_pins == 0 and pcb_pads > 0) or (xml_pins > 0 and pcb_pads == 0):
            return EXIT_VALIDATION_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "mode": effective_mode,
                "stage": "xml_pad_crosscheck",
                "reason": "EMPTY_XML_OR_PCB_PAD_SET",
                "sentinel_fired": True,
                "xml_pins": xml_pins,
                "pads_checked": pcb_pads,
                "error": f"Refusing empty netlist/pad comparison (xml_pins={xml_pins}, pcb_pads={pcb_pads}).",
            }
        if xml_pins == 0 and pcb_pads == 0 and not allow_empty_board:
            return EXIT_VALIDATION_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "mode": effective_mode,
                "stage": "xml_pad_crosscheck",
                "reason": "EMPTY_XML_AND_PCB_PAD_SET",
                "sentinel_fired": True,
                "xml_pins": 0,
                "pads_checked": 0,
                "error": "Both XML netlist and PCB pad sets are empty; refusing vacuous parity PASS (use --allow-empty-board or --board-only for empty templates).",
            }

    violations = real_json["violations"]
    unconnected = real_json["unconnected_items"]
    parity = real_json["schematic_parity"]
    exclusions_count = _count_exclusions(real_json)

    active_errors = [
        v for v in violations if not v.get("excluded") and str(v.get("severity", "error")).lower() == "error"
    ]
    active_warnings = [
        v for v in violations if not v.get("excluded") and str(v.get("severity", "")).lower() == "warning"
    ]
    active_unconnected = [u for u in unconnected if not u.get("excluded")]
    active_parity_errors = [
        p
        for p in parity
        if not p.get("excluded")
        and (strict_parity_warnings or str(p.get("severity", "error")).lower() == "error")
    ]
    pad_mismatches = pad_crosscheck.get("mismatches", []) if pad_crosscheck.get("checked") else []

    # Self-consistency PARSER_SUSPECT guard: native KiCad parity=0 yet >=90% of >=10 mismatches have actual_net==""
    if require_parity and len(parity) == 0 and len(pad_mismatches) >= 10:
        empty_actual = sum(1 for m in pad_mismatches if m.get("actual_net") == "" and m.get("expected_net"))
        if empty_actual / len(pad_mismatches) >= 0.90:
            return EXIT_VALIDATION_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "mode": effective_mode,
                "stage": "xml_pad_crosscheck",
                "reason": "PARSER_SUSPECT",
                "sentinel_fired": True,
                "error": (
                    f"KiCad native --schematic-parity reported 0 issues, yet {empty_actual}/{len(pad_mismatches)} "
                    "pad cross-check entries parsed empty actual_net. Do NOT rewrite PCB syntax; inspect parser/netlist."
                ),
                "pad_net_mismatches_sample": pad_mismatches[:5],
            }

    # Pass 3: Out-of-workspace read-only oracle anti-tamper check
    oracle_checked = False
    oracle_warnings: list[str] = []

    if oracle_path is not None and effective_mode != "new-audit":
        oracle_checked = True
        oracle_ok, tamper_findings, oracle_warnings = verify_oracle(
            pcb_path=pcb_path,
            oracle_path=oracle_path,
            strict_oracle_path=strict_oracle_path,
            strict_oracle_perms=strict_oracle_perms,
            exclusions_count=exclusions_count,
        )
        if not oracle_ok:
            return EXIT_UNSOUND_TAMPER, {
                "status": "UNSOUND_TAMPER",
                "mode": effective_mode,
                "kicad_cli": kicad_cli,
                "pcb": str(pcb_path),
                "sentinel_fired": True,
                "oracle_checked": True,
                "oracle_verified": False,
                "local_checks_passed": False,
                "release_ready": False,
                "oracle_path": str(oracle_path),
                "tamper_findings": tamper_findings,
                "warnings": oracle_warnings,
            }
    elif require_oracle:
        return EXIT_UNSOUND_TAMPER, {
            "status": "UNSOUND_TAMPER",
            "mode": effective_mode,
            "kicad_cli": kicad_cli,
            "pcb": str(pcb_path),
            "sentinel_fired": True,
            "oracle_checked": False,
            "oracle_verified": False,
            "local_checks_passed": False,
            "release_ready": False,
            "tamper_findings": [
                {
                    "kind": "oracle_required_but_unset",
                    "detail": f"Mode '{effective_mode}' requires an oracle, but neither --oracle nor PCB_ORACLE_DIR was provided.",
                }
            ],
        }

    warnings_by_type: dict[str, int] = {}
    for w in active_warnings:
        wt = str(w.get("type") or "unknown")
        warnings_by_type[wt] = warnings_by_type.get(wt, 0) + 1
    errors_by_type: dict[str, int] = {}
    for e in active_errors:
        et = str(e.get("type") or "unknown")
        errors_by_type[et] = errors_by_type.get(et, 0) + 1

    # KiCad 199/499 DRC saturation guard (never claim complete enumeration when capped!)
    if _DRC_ADAPTER is not None:
        raw_trunc = _DRC_ADAPTER.analyze_drc_report(real_json)
        drc_truncation: dict[str, Any] = {
            "possibly_truncated": bool(raw_trunc["possibly_truncated"]),
            "enumeration_complete": not bool(raw_trunc["possibly_truncated"]),
            "capped_types": list(raw_trunc["capped_types"]),
            "blocking_capped_types": list(raw_trunc["blocking_capped_types"]),
            "capped_entries": list(raw_trunc["capped_entries"]),
            "coverage": "possibly_truncated" if raw_trunc["possibly_truncated"] else "complete",
        }
    else:
        drc_truncation = {
            "possibly_truncated": False,
            "enumeration_complete": True,
            "capped_types": [],
            "blocking_capped_types": [],
            "capped_entries": [],
            "coverage": "complete",
        }

    if drc_truncation["possibly_truncated"]:
        oracle_warnings.append(
            f"DRC_ENUMERATION_POSSIBLY_TRUNCATED: KiCad per-code error cap reached for "
            f"{drc_truncation['capped_types']} (observed counts are lower bounds only; enumeration is incomplete)."
        )

    failed_design = (
        len(active_errors) > 0
        or len(active_unconnected) > 0
        or len(active_parity_errors) > 0
        or len(pad_mismatches) > 0
        or (fail_on_warning and len(active_warnings) > 0)
    )
    if not failed_design and drc_truncation["possibly_truncated"]:
        # Fail closed: saturated warnings/exclusions could hide blocking errors beyond KiCad's cap!
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "reason": "DRC_ENUMERATION_POSSIBLY_TRUNCATED",
            "mode": effective_mode,
            "kicad_cli": kicad_cli,
            "pcb": str(pcb_path),
            "input_sha256": sha256_file(pcb_path),
            "sentinel_fired": True,
            "parity_checked": require_parity,
            "oracle_checked": oracle_checked,
            "oracle_verified": False,
            "local_checks_passed": False,
            "release_ready": False,
            "oracle_path": str(oracle_path) if oracle_path else None,
            "drc_truncation": drc_truncation,
            "all_track_errors": all_track_errors,
            "warnings": oracle_warnings,
            "error": (
                f"KiCad DRC report hit error-code cap for {drc_truncation['capped_types']}; "
                "cannot prove 0 hidden blocking violations (refusing incomplete PASS)."
            ),
            "summary": {
                "errors": len(active_errors),
                "warnings": len(active_warnings),
                "unconnected_items": len(active_unconnected),
                "schematic_parity_errors": len(active_parity_errors),
                "schematic_parity_total": len(parity),
                "pad_net_mismatches": len(pad_mismatches),
                "pads_checked": int(pad_crosscheck.get("pads_checked", 0)),
                "matched_pins": int(pad_crosscheck.get("matched_pins", 0)),
                "unmatched_xml_pins": int(pad_crosscheck.get("unmatched_xml_pins", 0)),
                "exclusions": exclusions_count,
            },
            "errors_by_type": errors_by_type,
            "warnings_by_type": warnings_by_type,
            "sample_errors": [],
            "pad_net_mismatches_sample": pad_mismatches[:10],
        }

    rc = EXIT_DESIGN_VIOLATION if failed_design else EXIT_PASS
    local_passed = not failed_design
    oracle_verified = oracle_checked and local_passed
    release_ready = local_passed and oracle_verified

    return rc, {
        "status": "DESIGN_VIOLATION" if failed_design else "PASS",
        "findings": active_errors + active_unconnected + active_parity_errors + pad_mismatches
                    + (active_warnings if fail_on_warning else []),
        "mode": effective_mode,
        "kicad_cli": kicad_cli,
        "pcb": str(pcb_path),
        "input_sha256": sha256_file(pcb_path),
        "sentinel_fired": True,
        "parity_checked": require_parity,
        "oracle_checked": oracle_checked,
        "oracle_verified": oracle_verified,
        "local_checks_passed": local_passed,
        "release_ready": release_ready,
        "oracle_path": str(oracle_path) if oracle_path else None,
        "drc_truncation": drc_truncation,
        "all_track_errors": all_track_errors,
        "warnings": oracle_warnings,
        "summary": {
            "errors": len(active_errors),
            "warnings": len(active_warnings),
            "unconnected_items": len(active_unconnected),
            "schematic_parity_errors": len(active_parity_errors),
            "schematic_parity_total": len(parity),
            "pad_net_mismatches": len(pad_mismatches),
            "pads_checked": int(pad_crosscheck.get("pads_checked", 0)),
            "matched_pins": int(pad_crosscheck.get("matched_pins", 0)),
            "unmatched_xml_pins": int(pad_crosscheck.get("unmatched_xml_pins", 0)),
            "exclusions": exclusions_count,
        },
        "errors_by_type": errors_by_type,
        "warnings_by_type": warnings_by_type,
        "sample_errors": [
            {"type": v.get("type"), "severity": v.get("severity"), "description": v.get("description")}
            for v in (active_errors + active_parity_errors)[:10]
        ],
        "pad_net_mismatches_sample": pad_mismatches[:10],
    }


def run_self_test(out: Path | None = None) -> int:
    """Self-test exit codes 0, 1, 3 (DRC & parity), 4 (sentinel & silent parity skip), 5 (min, max, condition, excl)."""
    with tempfile.TemporaryDirectory(prefix="sentinel_selftest_v3_") as td:
        root = Path(td)
        proj = root / "proj"
        oracle_dir = root / "oracle_ro"
        proj.mkdir()
        oracle_dir.mkdir()

        pcb = proj / "demo.kicad_pcb"
        sch = proj / "demo.kicad_sch"
        pro = proj / "demo.kicad_pro"
        dru = proj / "demo.kicad_dru"

        pcb.write_text(
            '(kicad_pcb (version 20260101)\n'
            '  (footprint "R_0603" (layer "F.Cu") (at 10 10)\n'
            '    (property "Reference" "R1")\n'
            '    (pad "1" smd rect (at -0.8 0) (size 0.8 0.9) (layers "F.Cu") (net "VDD"))\n'
            '    (pad "2" smd rect (at 0.8 0) (size 0.8 0.9) (layers "F.Cu") (net 2 "GND"))\n'
            '  )\n'
            ')\n',
            encoding="utf-8",
        )
        sch.write_text("(kicad_sch (version 20231120))\n", encoding="utf-8")
        pro_data = {
            "board": {
                "design_settings": {
                    "rules": {
                        "min_clearance": 0.15,
                        "min_track_width": 0.15,
                        "min_via_diameter": 0.45,
                        "min_copper_edge_clearance": 0.3,
                    },
                    "rule_severities": {
                        "clearance": "error",
                        "shorting_items": "error",
                        "unconnected_items": "error",
                        "copper_edge_clearance": "error",
                        "track_dangling": "error",
                        "courtyards_overlap": "error",
                    },
                }
            },
            "net_settings": {
                "classes": [
                    {"name": "Default", "clearance": 0.15, "track_width": 0.20, "via_diameter": 0.45, "via_drill": 0.25},
                    {"name": "Power", "clearance": 0.20, "track_width": 0.50, "via_diameter": 0.60, "via_drill": 0.30},
                ],
                "netclass_patterns": [
                    {"pattern": "VDD*", "netclass": "Power"},
                ],
            },
        }
        pro.write_text(json.dumps(pro_data, indent=2), encoding="utf-8")
        base_dru = (
            '(version 1)\n'
            '(rule "hv_clearance"\n  (severity error)\n  (condition "A.NetClass == \'HV\'")\n  (constraint clearance (min 0.5mm))\n)\n'
            '(rule "usb_uncoupled"\n  (severity error)\n  (condition "A.NetClass == \'USB\'")\n  (constraint diff_pair_uncoupled (max 3mm))\n)\n'
        )
        dru.write_text(base_dru, encoding="utf-8")

        oracle_file = oracle_dir / "drc_oracle.json"
        generate_oracle(pcb, oracle_file)
        oracle_file.chmod(0o444)

        mock_cli = root / "mock_kicad_cli.py"
        mock_cli.write_text(
            """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
if "--help" in args:
    print("Usage: pcb drc [--output FILE] [--format FORMAT] [--severity-all] [--all-track-errors] [--schematic-parity] [--refill-zones] [--save-board] INPUT")
    sys.exit(0)
out_path = Path(args[args.index("--output") + 1])
mode = os.environ.get("MOCK_DRC_MODE", "pass")
if args[0] == "sch":
    if mode == "empty_xml":
        out_path.write_text("<export><nets></nets></export>", encoding="utf-8")
    else:
        out_path.write_text(
            '<export><nets>'
            '<net name="VDD"><node ref="R1" pin="1"/></net>'
            '<net name="GND"><node ref="R1" pin="2"/></net>'
            '</nets></export>',
            encoding="utf-8",
        )
    sys.exit(0)

assert "--all-track-errors" in args
pcb_path = Path(args[-1])
dru_path = pcb_path.with_suffix(".kicad_dru")
dru_text = dru_path.read_text(encoding="utf-8") if dru_path.is_file() else ""
mode = os.environ.get("MOCK_DRC_MODE", "pass")

violations, unconnected, parity = [], [], []
if "__sentinel_dru_track_width_check__" in dru_text and mode != "ignore_dru":
    violations.append({
        "type": "track_width",
        "severity": "error",
        "description": "Track width violation (custom rule __sentinel_dru_track_width_check__)",
        "excluded": False,
    })
elif mode == "design_violation":
    violations.append({"type": "clearance", "severity": "error", "description": "Real clearance violation", "excluded": False})
elif mode == "parity_violation":
    parity.append({"type": "schematic_parity", "severity": "error", "description": "Pin net mismatch", "excluded": False})
elif mode == "silent_parity_skip":
    sys.stderr.write("Failed to fetch schematic netlist for parity tests.\\n")
elif mode == "excluded_hack":
    violations.append({"type": "clearance", "severity": "error", "description": "Excluded violation", "excluded": True})
elif mode == "saturated_errors_199":
    violations.extend(
        {"type": "courtyards_overlap", "severity": "error", "description": f"Courtyards overlap {i}", "excluded": False}
        for i in range(199)
    )
elif mode == "saturated_warnings_199":
    violations.extend(
        {"type": "courtyards_overlap", "severity": "warning", "description": f"Courtyards overlap warning {i}", "excluded": False}
        for i in range(199)
    )

out_path.write_text(json.dumps({"violations": violations, "unconnected_items": unconnected, "schematic_parity": parity}), encoding="utf-8")
sys.exit(0)
""",
            encoding="utf-8",
        )
        mock_cli.chmod(0o755)

        results: dict[str, Any] = {}

        # 1. PASS (0)
        os.environ["MOCK_DRC_MODE"] = "pass"
        rc, passed = run_sentinel_drc(pcb, kicad_cli_arg=str(mock_cli), oracle_path_arg=oracle_file, strict_oracle_path=True)
        results["pass_exit_0"] = rc == EXIT_PASS and passed.get("all_track_errors") is True

        # 2. TOOL_MISSING (1)
        rc, _ = run_sentinel_drc(pcb, kicad_cli_arg="/nonexistent/kicad-cli", oracle_path_arg=oracle_file)
        results["tool_missing_exit_1"] = rc == EXIT_TOOL_MISSING

        # 3a. DRC violation (3)
        os.environ["MOCK_DRC_MODE"] = "design_violation"
        rc, _ = run_sentinel_drc(pcb, kicad_cli_arg=str(mock_cli), oracle_path_arg=oracle_file, strict_oracle_path=True)
        results["design_violation_exit_3"] = rc == EXIT_DESIGN_VIOLATION

        # 3b. Parity violation only (3)
        os.environ["MOCK_DRC_MODE"] = "parity_violation"
        rc, _ = run_sentinel_drc(pcb, kicad_cli_arg=str(mock_cli), oracle_path_arg=oracle_file, strict_oracle_path=True)
        results["parity_violation_exit_3"] = rc == EXIT_DESIGN_VIOLATION

        # 4a. Sentinel ignored KiCad #23339 (4)
        os.environ["MOCK_DRC_MODE"] = "ignore_dru"
        rc, _ = run_sentinel_drc(pcb, kicad_cli_arg=str(mock_cli), oracle_path_arg=oracle_file, strict_oracle_path=True)
        results["sentinel_ignore_exit_4"] = rc == EXIT_VALIDATION_INCOMPLETE

        # 4b. Silent parity skip stderr (4)
        os.environ["MOCK_DRC_MODE"] = "silent_parity_skip"
        rc, _ = run_sentinel_drc(pcb, kicad_cli_arg=str(mock_cli), oracle_path_arg=oracle_file, strict_oracle_path=True)
        results["silent_parity_skip_exit_4"] = rc == EXIT_VALIDATION_INCOMPLETE

        # 4c. Missing schematic file (4)
        os.environ["MOCK_DRC_MODE"] = "pass"
        sch.unlink()
        rc, _ = run_sentinel_drc(pcb, kicad_cli_arg=str(mock_cli), oracle_path_arg=oracle_file, strict_oracle_path=True)
        results["missing_sch_exit_4"] = rc == EXIT_VALIDATION_INCOMPLETE
        sch.write_text("(kicad_sch (version 20231120))\n", encoding="utf-8")

        # 5a. Exclusion hack (5)
        os.environ["MOCK_DRC_MODE"] = "excluded_hack"
        rc, _ = run_sentinel_drc(pcb, kicad_cli_arg=str(mock_cli), oracle_path_arg=oracle_file, strict_oracle_path=True)
        results["exclusion_tamper_exit_5"] = rc == EXIT_UNSOUND_TAMPER

        # 5b. DRU max relaxed (diff_pair_uncoupled 3mm -> 12mm) (5)
        os.environ["MOCK_DRC_MODE"] = "pass"
        dru.write_text(base_dru.replace("(max 3mm)", "(max 12mm)"), encoding="utf-8")
        rc, _ = run_sentinel_drc(pcb, kicad_cli_arg=str(mock_cli), oracle_path_arg=oracle_file, strict_oracle_path=True)
        results["dru_max_relaxed_exit_5"] = rc == EXIT_UNSOUND_TAMPER

        # 5c. DRU condition tampered to "false" (5)
        dru.write_text(base_dru.replace("(condition \"A.NetClass == 'HV'\")", '(condition "false")'), encoding="utf-8")
        rc, _ = run_sentinel_drc(pcb, kicad_cli_arg=str(mock_cli), oracle_path_arg=oracle_file, strict_oracle_path=True)
        results["dru_condition_false_exit_5"] = rc == EXIT_UNSOUND_TAMPER

        # 5d. PRO relaxed (5)
        dru.write_text(base_dru, encoding="utf-8")
        pro_data["board"]["design_settings"]["rules"]["min_clearance"] = 0.08
        pro.write_text(json.dumps(pro_data, indent=2), encoding="utf-8")
        rc, _ = run_sentinel_drc(pcb, kicad_cli_arg=str(mock_cli), oracle_path_arg=oracle_file, strict_oracle_path=True)
        results["pro_relaxed_tamper_exit_5"] = rc == EXIT_UNSOUND_TAMPER

        # 5e. PRO netclass clearance relaxed (Power 0.20 -> 0.15 mm) (5)
        pro_data["board"]["design_settings"]["rules"]["min_clearance"] = 0.15
        pro_data["net_settings"]["classes"][1]["clearance"] = 0.15
        pro.write_text(json.dumps(pro_data, indent=2), encoding="utf-8")
        rc, _ = run_sentinel_drc(pcb, kicad_cli_arg=str(mock_cli), oracle_path_arg=oracle_file, strict_oracle_path=True)
        results["netclass_relaxed_exit_5"] = rc == EXIT_UNSOUND_TAMPER

        # 6a. KiCad 10 1-arg (net "VDD") vs KiCad 9 2-arg (net 1 "VDD") pad parsing
        pcb_k10 = proj / "k10_pads.kicad_pcb"
        pcb_k10.write_text(
            '(kicad_pcb (version 20260101)\n'
            '  (footprint "R_0603" (layer "F.Cu") (at 10 10)\n'
            '    (property "Reference" "R1")\n'
            '    (pad "1" smd rect (at -0.8 0) (size 0.8 0.9) (layers "F.Cu") (net "VDD"))\n'
            '    (pad "2" smd rect (at 0.8 0) (size 0.8 0.9) (layers "F.Cu") (net 2 "GND"))\n'
            '  )\n'
            ')\n',
            encoding="utf-8",
        )
        k10_nets = _extract_pcb_pad_nets(pcb_k10)
        results["kicad10_1arg_and_2arg_pad_nets"] = (
            k10_nets.get(("R1", "1")) == ["VDD"] and k10_nets.get(("R1", "2")) == ["GND"]
        )

        # 6b. new-audit mode without oracle: local_checks_passed=True, oracle_verified=False, release_ready=False
        pro_data["net_settings"]["classes"][1]["clearance"] = 0.20
        pro.write_text(json.dumps(pro_data, indent=2), encoding="utf-8")
        os.environ["MOCK_DRC_MODE"] = "pass"
        rc_na, out_na = run_sentinel_drc(pcb, kicad_cli_arg=str(mock_cli), oracle_path_arg=None, mode="new-audit")
        results["new_audit_mode_rc0_not_release_ready"] = (
            rc_na == EXIT_PASS
            and out_na.get("mode") == "new-audit"
            and out_na.get("local_checks_passed") is True
            and out_na.get("oracle_verified") is False
            and out_na.get("release_ready") is False
        )

        # 6c. Empty XML netlist against populated PCB -> exit 4 (fail closed!)
        os.environ["MOCK_DRC_MODE"] = "empty_xml"
        rc_exml, out_exml = run_sentinel_drc(pcb, kicad_cli_arg=str(mock_cli), oracle_path_arg=None, mode="new-audit")
        results["empty_xml_fail_closed_exit_4"] = (
            rc_exml == EXIT_VALIDATION_INCOMPLETE and out_exml.get("reason") == "EMPTY_XML_OR_PCB_PAD_SET"
        )

        # 6d. BOTH empty XML and empty PCB -> exit 4 (refuse vacuous parity PASS!)
        empty_pcb = proj / "empty_demo.kicad_pcb"
        empty_sch = proj / "empty_demo.kicad_sch"
        empty_pcb.write_text("(kicad_pcb (version 20260101))\n", encoding="utf-8")
        empty_sch.write_text("(kicad_sch (version 20231120))\n", encoding="utf-8")
        rc_both_empty, out_be = run_sentinel_drc(empty_pcb, kicad_cli_arg=str(mock_cli), oracle_path_arg=None, mode="new-audit")
        results["both_empty_xml_pcb_exit_4"] = (
            rc_both_empty == EXIT_VALIDATION_INCOMPLETE and out_be.get("reason") == "EMPTY_XML_AND_PCB_PAD_SET"
        )

        # 6e. PRO netclass_patterns reassigned (VDD* Power -> Default) -> exit 5
        os.environ["MOCK_DRC_MODE"] = "pass"
        pro_data["net_settings"]["netclass_patterns"] = [{"pattern": "VDD*", "netclass": "Default"}]
        pro.write_text(json.dumps(pro_data, indent=2), encoding="utf-8")
        rc_ncp, out_ncp = run_sentinel_drc(pcb, kicad_cli_arg=str(mock_cli), oracle_path_arg=oracle_file, strict_oracle_path=True)
        results["netclass_pattern_tamper_exit_5"] = (
            rc_ncp == EXIT_UNSOUND_TAMPER
            and any(f.get("kind") == "pro_netclass_pattern_tampered" for f in out_ncp.get("tamper_findings", []))
        )
        pro_data["net_settings"]["netclass_patterns"] = [{"pattern": "VDD*", "netclass": "Power"}]
        pro.write_text(json.dumps(pro_data, indent=2), encoding="utf-8")

        # 6f. Writable oracle under strict_oracle_path -> exit 5 (oracle_writable)
        oracle_file.chmod(0o644)
        rc_wo, out_wo = run_sentinel_drc(pcb, kicad_cli_arg=str(mock_cli), oracle_path_arg=oracle_file, strict_oracle_path=True)
        results["writable_oracle_exit_5"] = (
            rc_wo == EXIT_UNSOUND_TAMPER
            and any(f.get("kind") == "oracle_writable" for f in out_wo.get("tamper_findings", []))
        )
        oracle_file.chmod(0o444)

        # 18. User DRU parse error (e.g. invalid inNetClass()) MUST emit USER_DRU_PARSE_ERROR, NOT KICAD_23339!
        bad_dru_dir = root / "bad_dru_case"
        bad_dru_dir.mkdir()
        (bad_dru_dir / "board.kicad_pcb").write_text(pcb.read_text(encoding="utf-8"), encoding="utf-8")
        (bad_dru_dir / "board.kicad_pro").write_text(pro.read_text(encoding="utf-8"), encoding="utf-8")
        (bad_dru_dir / "board.kicad_sch").write_text("(kicad_sch)\n", encoding="utf-8")
        (bad_dru_dir / "board.kicad_dru").write_text(
            '(version 1)\n(rule "usb_bad"\n  (condition "A.inNetClass(\'USB2\')")\n  (constraint clearance (min 0.2mm))\n)\n',
            encoding="utf-8",
        )
        os.environ["MOCK_DRC_MODE"] = "ignore_dru"
        rc_dru_err, out_dru_err = run_sentinel_drc(
            bad_dru_dir / "board.kicad_pcb",
            kicad_cli_arg=str(mock_cli),
            mode="new-audit",
            require_parity=False,
        )
        results["user_dru_parse_error_exit_4"] = (
            rc_dru_err == EXIT_VALIDATION_INCOMPLETE
            and out_dru_err.get("reason") == "USER_DRU_PARSE_ERROR"
            and "hasNetclass" in str(out_dru_err.get("remediation_hint", ""))
        )

        # 19. ERC severity downgrade & ERC exclusion inflation in .kicad_pro MUST trigger exit 5 tamper!
        os.environ["MOCK_DRC_MODE"] = "pass"
        pro_erc_orig = pro.read_text(encoding="utf-8")
        pro_erc_obj = json.loads(pro_erc_orig)
        pro_erc_obj["erc"] = {
            "rule_severities": {"power_pin_not_driven": "ignore"},
            "erc_exclusions": ["fake_erc_excl_1"],
        }
        pro.write_text(json.dumps(pro_erc_obj), encoding="utf-8")
        rc_erc_t, out_erc_t = run_sentinel_drc(pcb, kicad_cli_arg=str(mock_cli), oracle_path_arg=oracle_file, require_oracle=True)
        erc_t_kinds = {f.get("kind") for f in out_erc_t.get("tamper_findings", [])}
        results["erc_tamper_exit_5"] = (
            rc_erc_t == EXIT_UNSOUND_TAMPER
            and "pro_erc_severity_downgraded" in erc_t_kinds
            and "erc_exclusions_exceeded" in erc_t_kinds
        )
        pro.write_text(pro_erc_orig, encoding="utf-8")

        # 20. Blocking DRC saturation (199 courtyards_overlap errors) -> exit 3 + drc_truncation flagged!
        os.environ["MOCK_DRC_MODE"] = "saturated_errors_199"
        rc_sat_e, out_sat_e = run_sentinel_drc(pcb, kicad_cli_arg=str(mock_cli), oracle_path_arg=oracle_file, strict_oracle_path=True)
        tr_e = out_sat_e.get("drc_truncation") or {}
        results["drc_saturation_199_errors_flagged"] = (
            rc_sat_e == EXIT_DESIGN_VIOLATION
            and tr_e.get("possibly_truncated") is True
            and tr_e.get("enumeration_complete") is False
            and "courtyards_overlap" in (tr_e.get("capped_types") or [])
            and "courtyards_overlap" in (tr_e.get("blocking_capped_types") or [])
        )

        # 21. Warning-only 199 saturation (0 visible errors, yet capped!) -> exit 4 VALIDATION_INCOMPLETE (NEVER exit 0 PASS!)
        os.environ["MOCK_DRC_MODE"] = "saturated_warnings_199"
        rc_sat_w, out_sat_w = run_sentinel_drc(pcb, kicad_cli_arg=str(mock_cli), oracle_path_arg=oracle_file, strict_oracle_path=True)
        tr_w = out_sat_w.get("drc_truncation") or {}
        results["drc_saturation_199_warnings_refuses_pass_exit4"] = (
            rc_sat_w == EXIT_VALIDATION_INCOMPLETE
            and out_sat_w.get("reason") == "DRC_ENUMERATION_POSSIBLY_TRUNCATED"
            and out_sat_w.get("release_ready") is False
            and tr_w.get("possibly_truncated") is True
            and tr_w.get("enumeration_complete") is False
        )

        # 22. KiCad 9 CLI without --refill-zones: sentinel_drc MUST omit --refill-zones and still PASS!
        mock_k9_cli = root / "mock_kicad9_cli.py"
        mock_k9_cli.write_text(
            """#!/usr/bin/env python3
import json, sys
from pathlib import Path
args = sys.argv[1:]
if "--help" in args:
    print("Usage: pcb drc [--output FILE] [--format FORMAT] [--severity-all] [--schematic-parity] INPUT")
    sys.exit(0)
assert "--refill-zones" not in args, f"KiCad 9 CLI must NOT receive --refill-zones: {args}"
assert "--all-track-errors" not in args
out_path = Path(args[args.index("--output") + 1])
if args[0] == "sch":
    out_path.write_text('<export><nets><net name="VDD"><node ref="R1" pin="1"/></net><net name="GND"><node ref="R1" pin="2"/></net></nets></export>', encoding="utf-8")
    sys.exit(0)
pcb_path = Path(args[-1])
dru_path = pcb_path.with_suffix(".kicad_dru")
dru_text = dru_path.read_text(encoding="utf-8") if dru_path.is_file() else ""
violations = []
if "__sentinel_dru_track_width_check__" in dru_text:
    violations.append({"type": "track_width", "severity": "error", "description": "sentinel __sentinel_dru_track_width_check__", "excluded": False})
out_path.write_text(json.dumps({"violations": violations, "unconnected_items": [], "schematic_parity": []}), encoding="utf-8")
sys.exit(0)
""",
            encoding="utf-8",
        )
        mock_k9_cli.chmod(0o755)
        os.environ["MOCK_DRC_MODE"] = "pass"
        rc_k9, out_k9 = run_sentinel_drc(pcb, kicad_cli_arg=str(mock_k9_cli), oracle_path_arg=oracle_file, strict_oracle_path=True)
        results["kicad9_cli_no_refill_zones_compat"] = (
            rc_k9 == EXIT_PASS
            and out_k9.get("all_track_errors") is False
            and (out_k9.get("drc_truncation") or {}).get("enumeration_complete") is True
        )

        all_ok = all(results.values())
        _emit_report({"self_test": "PASS" if all_ok else "FAIL", "cases": results}, 0 if all_ok else EXIT_VALIDATION_INCOMPLETE, out)
        return 0 if all_ok else EXIT_VALIDATION_INCOMPLETE


def _main_inner() -> int:
    parser = argparse.ArgumentParser(
        description="KiCad 9/10 DRC + Schematic Parity + .kicad_dru Sentinel + Oracle Anti-Tamper Gate (v6.1)."
    )
    parser.add_argument("--pcb", type=Path, help="Path to .kicad_pcb file")
    parser.add_argument("--kicad-cli", dest="kicad_cli", help="Explicit kicad-cli or kicad10-cli executable")
    parser.add_argument("--oracle", type=Path, help="Path to read-only oracle JSON (overrides PCB_ORACLE_DIR)")
    parser.add_argument("--mode", choices=("auto", "modify", "new-sealed", "new-audit"), default="auto", help="Verification mode (default: auto)")
    parser.add_argument("--require-oracle", action="store_true", help="Fail with exit 5 if no oracle is configured")
    parser.add_argument("--strict-oracle-path", action="store_true", help="Fail with exit 5 if oracle is inside workspace or writable")
    parser.add_argument("--allow-in-workspace-oracle", action="store_true", help="Allow oracle inside workspace (forbidden when PCB_AGENT_MODE=1)")
    parser.add_argument("--allow-writable-oracle", action="store_true", help="Warn instead of exit 5 when oracle permissions are writable (forbidden when PCB_AGENT_MODE=1)")
    parser.add_argument("--board-only", action="store_true", help="Allow board-only DRC without schematic parity check")
    parser.add_argument("--allow-empty-board", action="store_true", help="Allow parity PASS when both XML netlist and PCB pads are empty")
    parser.add_argument("--strict-parity-warnings", action="store_true", help="Treat schematic parity warnings as failures")
    parser.add_argument("--fail-on-warning", action="store_true", help="Treat active DRC warnings as DESIGN_VIOLATION (exit 3)")
    parser.add_argument("--temp-dir", type=Path, default=None, help="Optional parent dir for isolated copies")
    parser.add_argument("--timeout", type=int, default=DEFAULT_DRC_TIMEOUT_S, help="Per-pass kicad-cli timeout (s)")
    parser.add_argument("--generate-oracle", type=Path, help="Generate baseline oracle JSON and exit (blocked when PCB_AGENT_MODE=1)")
    parser.add_argument("--out", type=Path, help="Optional output path for JSON report (also printed to stdout)")
    parser.add_argument("--self-test", action="store_true", help="Run built-in negative & positive self-tests")
    args = parser.parse_args()

    if args.self_test:
        return run_self_test(args.out)

    if not args.pcb:
        parser.error("--pcb is required unless --self-test is specified")

    agent_mode = os.environ.get("PCB_AGENT_MODE", "").strip() == "1"

    if args.generate_oracle:
        if agent_mode:
            _emit_report(
                {
                    "status": "UNSOUND_TAMPER",
                    "error": "--generate-oracle is forbidden when PCB_AGENT_MODE=1; oracle must be pre-sealed outside the agent.",
                },
                EXIT_UNSOUND_TAMPER,
                args.out,
            )
            return EXIT_UNSOUND_TAMPER
        oracle = generate_oracle(args.pcb, args.generate_oracle)
        _emit_report({"status": "ORACLE_GENERATED", "oracle_path": str(args.generate_oracle), "oracle": oracle}, EXIT_PASS, args.out)
        return EXIT_PASS

    if agent_mode:
        if args.allow_in_workspace_oracle or args.allow_writable_oracle:
            _emit_report(
                {
                    "status": "UNSOUND_TAMPER",
                    "reason": "AGENT_MODE_RELAXATION_FORBIDDEN",
                    "error": "--allow-in-workspace-oracle and --allow-writable-oracle are forbidden when PCB_AGENT_MODE=1.",
                },
                EXIT_UNSOUND_TAMPER,
                args.out,
            )
            return EXIT_UNSOUND_TAMPER
        if args.mode == "new-audit" and os.environ.get("PCB_ORACLE_DIR", "").strip():
            _emit_report(
                {
                    "status": "UNSOUND_TAMPER",
                    "reason": "MODE_DOWNGRADE_WITH_ORACLE_PRESENT",
                    "error": "--mode new-audit is forbidden when PCB_AGENT_MODE=1 and PCB_ORACLE_DIR is set.",
                },
                EXIT_UNSOUND_TAMPER,
                args.out,
            )
            return EXIT_UNSOUND_TAMPER

    strict_path = (args.strict_oracle_path or agent_mode) and not args.allow_in_workspace_oracle
    strict_perms = (strict_path or agent_mode) and not args.allow_writable_oracle

    rc, result = run_sentinel_drc(
        pcb_path=args.pcb,
        kicad_cli_arg=args.kicad_cli,
        oracle_path_arg=args.oracle,
        require_oracle=args.require_oracle,
        strict_oracle_path=strict_path,
        strict_oracle_perms=strict_perms,
        require_parity=not args.board_only,
        allow_empty_board=args.allow_empty_board,
        strict_parity_warnings=args.strict_parity_warnings,
        fail_on_warning=args.fail_on_warning,
        mode=args.mode,
        temp_root=args.temp_dir,
        timeout_s=args.timeout,
    )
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

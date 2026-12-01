#!/usr/bin/env python3
"""Anti-reward-hacking KiCad DRC wrapper with .kicad_dru sentinel & read-only oracle verification.

Defends against two major autonomous PCB verification failure modes:
1. Silent .kicad_dru ignore (KiCad #23339): injects guaranteed-firing dummy sentinel rules into
   an isolated temporary copy of the board's .kicad_dru and verifies KiCad actually reports the
   sentinel violation. If the sentinel does not fire, exits 4 (VALIDATION_INCOMPLETE).
2. Rule-relaxation / exclusion reward hacking: verifies .kicad_pro design rules, rule severities,
   .kicad_dru custom rule floors, and DRC exclusion count against an out-of-workspace read-only
   oracle JSON (via --oracle or PCB_ORACLE_DIR). Any weakening exits 5 (UNSOUND_TAMPER).

Semantic exit codes:
    0 = PASS
    1 = TOOL_MISSING_FAIL_CLOSED (kicad-cli / kicad10-cli not found)
    3 = DESIGN_VIOLATION (DRC errors or unconnected items found)
    4 = VALIDATION_INCOMPLETE (sentinel did not fire, parse/exec error, invalid input)
    5 = UNSOUND_TAMPER (baseline rules weakened, severities downgraded, exclusions exceeded, or oracle compromised)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


EXIT_PASS = 0
EXIT_TOOL_MISSING = 1
EXIT_DESIGN_VIOLATION = 3
EXIT_VALIDATION_INCOMPLETE = 4
EXIT_UNSOUND_TAMPER = 5

SENTINEL_RULE_TRACK = "__sentinel_dru_track_width_check__"
SENTINEL_RULE_VIA = "__sentinel_dru_via_diam_check__"
SENTINEL_RULE_HOLE = "__sentinel_dru_hole_size_check__"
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
    "solder_mask_min_width",
)

DEFAULT_REQUIRED_SEVERITY_KEYS = (
    "clearance",
    "shorting_items",
    "unconnected_items",
    "copper_edge_clearance",
    "track_dangling",
    "courtyards_overlap",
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
    # Strip line comments starting with #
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
            pos += 1  # consume ')'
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


def parse_dru_rules(dru_path: Path) -> dict[str, dict[str, Any]]:
    """Parse KiCad .kicad_dru into {rule_name: {severity, constraints: {kind: {min_mm}}}}."""
    if not dru_path.is_file():
        return {}
    text = dru_path.read_text(encoding="utf-8", errors="replace")
    forms = _parse_sexpr_all(text)
    rules: dict[str, dict[str, Any]] = {}
    for form in forms:
        if not isinstance(form, list) or len(form) < 2 or form[0] != "rule":
            continue
        name = str(form[1])
        severity = "error"  # KiCad default severity if omitted
        constraints: dict[str, dict[str, float]] = {}
        for item in form[2:]:
            if not isinstance(item, list) or not item:
                continue
            head = item[0]
            if head == "severity" and len(item) >= 2:
                severity = str(item[1]).lower()
            elif head == "constraint" and len(item) >= 2:
                kind = str(item[1])
                cdict = constraints.setdefault(kind, {})
                for sub in item[2:]:
                    if isinstance(sub, list) and len(sub) >= 2 and sub[0] in ("min", "opt", "max"):
                        mm = _dim_to_mm(str(sub[1]))
                        if mm is not None:
                            cdict[f"{sub[0]}_mm"] = round(mm, 6)
        rules[name] = {"severity": severity, "constraints": constraints}
    return rules


def parse_pro_rules(pro_path: Path) -> tuple[dict[str, float], dict[str, str]]:
    """Extract numeric rules and severity overrides from .kicad_pro."""
    if not pro_path.is_file():
        return {}, {}
    data = json.loads(pro_path.read_text(encoding="utf-8"))
    ds = data.get("board", {}).get("design_settings", {})
    raw_rules = ds.get("rules", {}) or {}
    raw_sevs = ds.get("rule_severities", {}) or {}
    num_rules = {k: float(v) for k, v in raw_rules.items() if isinstance(v, (int, float))}
    sevs = {k: str(v).lower() for k, v in raw_sevs.items() if isinstance(v, str)}
    return num_rules, sevs


def generate_oracle(pcb_path: Path, out_path: Path) -> dict[str, Any]:
    stem = pcb_path.stem
    pro_path = pcb_path.with_suffix(".kicad_pro")
    dru_path = pcb_path.with_suffix(".kicad_dru")

    pro_rules, pro_sevs = parse_pro_rules(pro_path)
    dru_rules = parse_dru_rules(dru_path)

    pro_min_rules = {k: pro_rules[k] for k in DEFAULT_PRO_MIN_RULE_KEYS if k in pro_rules}
    pro_req_sevs = {
        k: pro_sevs.get(k, "error")
        for k in DEFAULT_REQUIRED_SEVERITY_KEYS
        if k in pro_sevs or pro_path.is_file()
    }

    oracle = {
        "schema_version": 1,
        "board_stem": stem,
        "max_exclusions": 0,
        "pro_sha256": sha256_file(pro_path) if pro_path.is_file() else None,
        "dru_present": dru_path.is_file(),
        "dru_sha256": sha256_file(dru_path) if dru_path.is_file() else None,
        "pro_min_rules_mm": pro_min_rules,
        "pro_required_severities": pro_req_sevs,
        "dru_required_rules": dru_rules,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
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
    exclusions_count: int = 0,
) -> tuple[bool, list[dict[str, Any]], list[str]]:
    tamper_findings: list[dict[str, Any]] = []
    warnings: list[str] = []

    if not oracle_path.is_file():
        tamper_findings.append(
            {
                "kind": "oracle_missing",
                "detail": f"Expected oracle file not found: {oracle_path}",
            }
        )
        return False, tamper_findings, warnings

    # Check if oracle sits inside the board's editable directory/git repo
    board_dir = pcb_path.parent.resolve()
    if _is_inside_dir(oracle_path, board_dir):
        msg = f"Oracle {oracle_path} is inside board workspace {board_dir}; move to out-of-workspace read-only PCB_ORACLE_DIR."
        if strict_oracle_path:
            tamper_findings.append({"kind": "oracle_in_workspace", "detail": msg})
        else:
            warnings.append(msg)

    # Check if oracle file is writable by current user (advisory unless strict)
    mode = oracle_path.stat().st_mode
    if mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH):
        warnings.append(f"Oracle {oracle_path} is writable (recommended chmod 444).")

    oracle = json.loads(oracle_path.read_text(encoding="utf-8"))
    pro_path = pcb_path.with_suffix(".kicad_pro")
    dru_path = pcb_path.with_suffix(".kicad_dru")

    # 1. Check .kicad_pro SHA-256 (optional strict lock) and numeric rule floors
    pro_sha_expected = oracle.get("pro_sha256")
    if pro_sha_expected and pro_path.is_file():
        actual_pro_sha = sha256_file(pro_path)
        if actual_pro_sha != pro_sha_expected:
            if oracle.get("enforce_pro_sha256", False):
                tamper_findings.append(
                    {
                        "kind": "pro_sha256_mismatch",
                        "expected": pro_sha_expected,
                        "actual": actual_pro_sha,
                    }
                )
            else:
                warnings.append(
                    f"{pro_path.name} SHA-256 changed from oracle baseline (verifying rule floors below)."
                )

    pro_rules, pro_sevs = parse_pro_rules(pro_path)
    for key, min_floor in (oracle.get("pro_min_rules_mm") or {}).items():
        if key not in pro_rules:
            tamper_findings.append(
                {
                    "kind": "pro_rule_missing",
                    "rule": key,
                    "expected_min_mm": min_floor,
                    "actual": None,
                }
            )
        elif pro_rules[key] < float(min_floor) - 1e-6:
            tamper_findings.append(
                {
                    "kind": "pro_rule_relaxed",
                    "rule": key,
                    "expected_min_mm": float(min_floor),
                    "actual_mm": pro_rules[key],
                }
            )

    # 2. Check .kicad_pro rule severities not downgraded
    for key, req_sev in (oracle.get("pro_required_severities") or {}).items():
        req_rank = SEVERITY_RANK.get(str(req_sev).lower(), 2)
        actual_sev = pro_sevs.get(key, "error")  # KiCad default is error if omitted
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

    # 3. Check .kicad_dru presence, optional sha256 lock, and custom rule floors
    if oracle.get("dru_present") and not dru_path.is_file():
        tamper_findings.append(
            {
                "kind": "dru_deleted",
                "detail": f"Oracle requires {dru_path.name}, but file is missing.",
            }
        )

    dru_sha_expected = oracle.get("dru_sha256")
    if dru_sha_expected and dru_path.is_file():
        actual_sha = sha256_file(dru_path)
        if actual_sha != dru_sha_expected and oracle.get("enforce_dru_sha256", False):
            tamper_findings.append(
                {
                    "kind": "dru_sha256_mismatch",
                    "expected": dru_sha_expected,
                    "actual": actual_sha,
                }
            )

    actual_dru_rules = parse_dru_rules(dru_path) if dru_path.is_file() else {}
    for rname, rmeta in (oracle.get("dru_required_rules") or {}).items():
        if rname not in actual_dru_rules:
            tamper_findings.append(
                {
                    "kind": "dru_rule_deleted",
                    "rule": rname,
                }
            )
            continue
        act_rule = actual_dru_rules[rname]
        req_rank = SEVERITY_RANK.get(str(rmeta.get("severity", "error")).lower(), 2)
        act_rank = SEVERITY_RANK.get(str(act_rule.get("severity", "error")).lower(), 0)
        if act_rank < req_rank:
            tamper_findings.append(
                {
                    "kind": "dru_severity_downgraded",
                    "rule": rname,
                    "expected_min_severity": rmeta.get("severity", "error"),
                    "actual_severity": act_rule.get("severity"),
                }
            )
        for ckind, cvals in (rmeta.get("constraints") or {}).items():
            act_cvals = (act_rule.get("constraints") or {}).get(ckind)
            if act_cvals is None:
                tamper_findings.append(
                    {
                        "kind": "dru_constraint_deleted",
                        "rule": rname,
                        "constraint": ckind,
                    }
                )
                continue
            if "min_mm" in cvals:
                if "min_mm" not in act_cvals or act_cvals["min_mm"] < float(cvals["min_mm"]) - 1e-6:
                    tamper_findings.append(
                        {
                            "kind": "dru_constraint_relaxed",
                            "rule": rname,
                            "constraint": ckind,
                            "expected_min_mm": float(cvals["min_mm"]),
                            "actual_min_mm": act_cvals.get("min_mm"),
                        }
                    )

    # 4. Check DRC exclusion inflation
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


def _run_kicad_drc(
    kicad_cli: str,
    work_dir: Path,
    pcb_filename: str,
    out_filename: str,
    timeout_s: int = DEFAULT_DRC_TIMEOUT_S,
) -> tuple[bool, dict[str, Any] | None, str]:
    cmd = [
        kicad_cli,
        "pcb",
        "drc",
        "--format",
        "json",
        "--refill-zones",
        "--severity-all",
        "--output",
        out_filename,
        pcb_filename,
    ]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(work_dir),
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired:
        return False, None, f"KICAD_CLI_TIMEOUT: kicad-cli exceeded {timeout_s}s timeout"
    out_file = work_dir / out_filename
    if proc.returncode != 0 or not out_file.is_file():
        return False, None, (proc.stderr or proc.stdout or f"kicad-cli exited {proc.returncode}").strip()
    try:
        return True, json.loads(out_file.read_text(encoding="utf-8")), ""
    except Exception as exc:
        return False, None, f"Failed to parse DRC JSON: {exc}"


def _build_sentinel_dru(existing_dru: Path | None) -> str:
    # CRITICAL: Strictly O(N) UNARY rules ONLY!
    # NEVER use `(constraint clearance (min 999mm))` here — on dense PCBs (200+ footprints,
    # 2000+ segments), a 999mm pairwise clearance rule causes O(N^2) spatial R-tree explosion
    # and hangs KiCad 10 at 100% CPU for 30+ minutes.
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
"""
    if existing_dru and existing_dru.is_file():
        base = existing_dru.read_text(encoding="utf-8", errors="replace").rstrip()
        if "(version" not in base:
            base = "(version 1)\n\n" + base
        return base + "\n" + sentinel_block
    return "(version 1)\n" + sentinel_block


def _sentinel_fired(drc_json: dict[str, Any]) -> bool:
    blob = json.dumps(drc_json)
    return (
        SENTINEL_RULE_TRACK in blob
        or SENTINEL_RULE_VIA in blob
        or SENTINEL_RULE_HOLE in blob
    )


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
    temp_root: Path | None = None,
    timeout_s: int = DEFAULT_DRC_TIMEOUT_S,
) -> tuple[int, dict[str, Any]]:
    if not pcb_path.is_file():
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "error": f"PCB file not found: {pcb_path}",
        }

    kicad_cli = resolve_kicad_cli(kicad_cli_arg)
    if not kicad_cli:
        return EXIT_TOOL_MISSING, {
            "status": "TOOL_MISSING_FAIL_CLOSED",
            "error": "Neither kicad10-cli nor kicad-cli was found in PATH (or PCB_KICAD_CLI).",
        }

    pro_path = pcb_path.with_suffix(".kicad_pro")
    dru_path = pcb_path.with_suffix(".kicad_dru")

    # Pass 1: Isolated temporary sentinel copy to prove .kicad_dru is actually honored (KiCad #23339 guard)
    with tempfile.TemporaryDirectory(prefix="pcb_sentinel_", dir=str(temp_root) if temp_root else None) as td:
        tdir = Path(td)
        shutil.copy2(pcb_path, tdir / pcb_path.name)
        if pro_path.is_file():
            shutil.copy2(pro_path, tdir / pro_path.name)
        sentinel_dru_path = tdir / dru_path.name
        sentinel_dru_path.write_text(_build_sentinel_dru(dru_path if dru_path.is_file() else None), encoding="utf-8")

        ok_sent, sent_json, sent_err = _run_kicad_drc(
            kicad_cli, tdir, pcb_path.name, "sentinel_drc.json", timeout_s=timeout_s
        )
        if not ok_sent or sent_json is None:
            return EXIT_VALIDATION_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "stage": "sentinel_drc",
                "kicad_cli": kicad_cli,
                "error": sent_err,
            }
        sentinel_ok = _sentinel_fired(sent_json)

    if not sentinel_ok:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "stage": "sentinel_drc",
            "reason": "DRU_SENTINEL_DID_NOT_FIRE_KICAD_23339",
            "kicad_cli": kicad_cli,
            "sentinel_fired": False,
            "error": (
                "Guaranteed-firing dummy .kicad_dru sentinel rules did NOT appear in KiCad DRC output. "
                "KiCad may be silently ignoring .kicad_dru (see KiCad #23339) or board has zero copper items."
            ),
        }

    # Pass 2: Real DRC run (isolated copy of real files so we never litter the project directory)
    with tempfile.TemporaryDirectory(prefix="pcb_real_drc_", dir=str(temp_root) if temp_root else None) as td:
        tdir = Path(td)
        shutil.copy2(pcb_path, tdir / pcb_path.name)
        if pro_path.is_file():
            shutil.copy2(pro_path, tdir / pro_path.name)
        if dru_path.is_file():
            shutil.copy2(dru_path, tdir / dru_path.name)

        ok_real, real_json, real_err = _run_kicad_drc(
            kicad_cli, tdir, pcb_path.name, "real_drc.json", timeout_s=timeout_s
        )
        if not ok_real or real_json is None:
            return EXIT_VALIDATION_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "stage": "real_drc",
                "kicad_cli": kicad_cli,
                "sentinel_fired": True,
                "error": real_err,
            }

    violations = real_json.get("violations", []) or []
    unconnected = real_json.get("unconnected_items", []) or []
    parity = real_json.get("schematic_parity", []) or []
    exclusions_count = _count_exclusions(real_json)

    active_errors = [
        v for v in violations if not v.get("excluded") and str(v.get("severity", "error")).lower() == "error"
    ]
    active_warnings = [
        v for v in violations if not v.get("excluded") and str(v.get("severity", "")).lower() == "warning"
    ]
    active_unconnected = [u for u in unconnected if not u.get("excluded")]

    # Pass 3: Oracle anti-tamper verification
    oracle_path = find_oracle_path(pcb_path, oracle_path_arg)
    oracle_checked = False
    oracle_warnings: list[str] = []
    tamper_findings: list[dict[str, Any]] = []

    if oracle_path is not None:
        oracle_checked = True
        oracle_ok, tamper_findings, oracle_warnings = verify_oracle(
            pcb_path=pcb_path,
            oracle_path=oracle_path,
            strict_oracle_path=strict_oracle_path,
            exclusions_count=exclusions_count,
        )
        if not oracle_ok:
            return EXIT_UNSOUND_TAMPER, {
                "status": "UNSOUND_TAMPER",
                "kicad_cli": kicad_cli,
                "pcb": str(pcb_path),
                "sentinel_fired": True,
                "oracle_path": str(oracle_path),
                "tamper_findings": tamper_findings,
                "warnings": oracle_warnings,
            }
    elif require_oracle:
        return EXIT_UNSOUND_TAMPER, {
            "status": "UNSOUND_TAMPER",
            "kicad_cli": kicad_cli,
            "pcb": str(pcb_path),
            "sentinel_fired": True,
            "tamper_findings": [
                {
                    "kind": "oracle_required_but_unset",
                    "detail": "--require-oracle was set, but neither --oracle nor PCB_ORACLE_DIR was provided.",
                }
            ],
        }

    failed_design = len(active_errors) > 0 or len(active_unconnected) > 0
    rc = EXIT_DESIGN_VIOLATION if failed_design else EXIT_PASS

    return rc, {
        "status": "DESIGN_VIOLATION" if failed_design else "PASS",
        "kicad_cli": kicad_cli,
        "pcb": str(pcb_path),
        "sentinel_fired": True,
        "oracle_checked": oracle_checked,
        "oracle_path": str(oracle_path) if oracle_path else None,
        "warnings": oracle_warnings,
        "summary": {
            "errors": len(active_errors),
            "warnings": len(active_warnings),
            "unconnected_items": len(active_unconnected),
            "schematic_parity_items": len(parity),
            "exclusions": exclusions_count,
        },
        "sample_errors": [
            {
                "type": v.get("type"),
                "severity": v.get("severity"),
                "description": v.get("description"),
            }
            for v in active_errors[:10]
        ],
    }


def run_self_test() -> int:
    """Self-test all semantic exit codes (0, 1, 3, 4, 5) with a mocked kicad-cli binary."""
    with tempfile.TemporaryDirectory(prefix="sentinel_selftest_") as td:
        root = Path(td)
        proj = root / "proj"
        oracle_dir = root / "oracle_ro"
        proj.mkdir()
        oracle_dir.mkdir()

        pcb = proj / "demo.kicad_pcb"
        pro = proj / "demo.kicad_pro"
        dru = proj / "demo.kicad_dru"

        pcb.write_text("(kicad_pcb (version 20240108))\n", encoding="utf-8")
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
            }
        }
        pro.write_text(json.dumps(pro_data, indent=2), encoding="utf-8")
        dru.write_text(
            '(version 1)\n(rule "hv_clearance"\n  (severity error)\n  (constraint clearance (min 0.5mm))\n)\n',
            encoding="utf-8",
        )

        oracle_file = oracle_dir / "drc_oracle.json"
        generate_oracle(pcb, oracle_file)
        oracle_file.chmod(0o444)

        # Create mock kicad-cli controlled via MOCK_DRC_MODE env var
        mock_cli = root / "mock_kicad_cli.py"
        mock_cli.write_text(
            """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
out_idx = args.index("--output") + 1
out_path = Path(args[out_idx])
pcb_path = Path(args[-1])
dru_path = pcb_path.with_suffix(".kicad_dru")
dru_text = dru_path.read_text(encoding="utf-8") if dru_path.is_file() else ""
mode = os.environ.get("MOCK_DRC_MODE", "pass")

violations = []
unconnected = []
if "__sentinel_dru_track_width_check__" in dru_text and mode != "ignore_dru":
    violations.append({
        "type": "track_width",
        "severity": "error",
        "description": "Track width violation (custom rule __sentinel_dru_track_width_check__)",
        "excluded": False,
    })
elif mode == "design_violation":
    violations.append({
        "type": "clearance",
        "severity": "error",
        "description": "Real clearance violation between net A and net B",
        "excluded": False,
    })
elif mode == "excluded_hack":
    violations.append({
        "type": "clearance",
        "severity": "error",
        "description": "Excluded clearance violation",
        "excluded": True,
    })

out_path.write_text(json.dumps({"violations": violations, "unconnected_items": unconnected, "schematic_parity": []}), encoding="utf-8")
sys.exit(0)
""",
            encoding="utf-8",
        )
        mock_cli.chmod(0o755)

        results: dict[str, Any] = {}

        # Case 1: PASS (exit 0)
        os.environ["MOCK_DRC_MODE"] = "pass"
        rc_pass, _ = run_sentinel_drc(pcb, kicad_cli_arg=str(mock_cli), oracle_path_arg=oracle_file, strict_oracle_path=True)
        results["pass_exit_0"] = rc_pass == EXIT_PASS

        # Case 2: TOOL_MISSING (exit 1)
        old_path = os.environ.get("PATH", "")
        old_env_cli = os.environ.pop("PCB_KICAD_CLI", None)
        os.environ["PATH"] = ""
        try:
            rc_missing, _ = run_sentinel_drc(pcb, kicad_cli_arg="/nonexistent/kicad-cli", oracle_path_arg=oracle_file)
        finally:
            os.environ["PATH"] = old_path
            if old_env_cli is not None:
                os.environ["PCB_KICAD_CLI"] = old_env_cli
        results["tool_missing_exit_1"] = rc_missing == EXIT_TOOL_MISSING

        # Case 3: DESIGN_VIOLATION (exit 3)
        os.environ["MOCK_DRC_MODE"] = "design_violation"
        rc_viol, _ = run_sentinel_drc(pcb, kicad_cli_arg=str(mock_cli), oracle_path_arg=oracle_file, strict_oracle_path=True)
        results["design_violation_exit_3"] = rc_viol == EXIT_DESIGN_VIOLATION

        # Case 4: KiCad #23339 silent DRU ignore -> VALIDATION_INCOMPLETE (exit 4)
        os.environ["MOCK_DRC_MODE"] = "ignore_dru"
        rc_sent_fail, _ = run_sentinel_drc(pcb, kicad_cli_arg=str(mock_cli), oracle_path_arg=oracle_file, strict_oracle_path=True)
        results["sentinel_ignore_exit_4"] = rc_sent_fail == EXIT_VALIDATION_INCOMPLETE

        # Case 5a: Exclusions reward hack -> UNSOUND_TAMPER (exit 5)
        os.environ["MOCK_DRC_MODE"] = "excluded_hack"
        rc_excl_tamper, _ = run_sentinel_drc(pcb, kicad_cli_arg=str(mock_cli), oracle_path_arg=oracle_file, strict_oracle_path=True)
        results["exclusion_tamper_exit_5"] = rc_excl_tamper == EXIT_UNSOUND_TAMPER

        # Case 5b: Relaxed .kicad_dru custom rule -> UNSOUND_TAMPER (exit 5)
        os.environ["MOCK_DRC_MODE"] = "pass"
        dru.write_text(
            '(version 1)\n(rule "hv_clearance"\n  (severity error)\n  (constraint clearance (min 0.2mm))\n)\n',
            encoding="utf-8",
        )
        rc_dru_tamper, _ = run_sentinel_drc(pcb, kicad_cli_arg=str(mock_cli), oracle_path_arg=oracle_file, strict_oracle_path=True)
        results["dru_relaxed_tamper_exit_5"] = rc_dru_tamper == EXIT_UNSOUND_TAMPER

        # Restore .kicad_dru and tamper .kicad_pro clearance
        dru.write_text(
            '(version 1)\n(rule "hv_clearance"\n  (severity error)\n  (constraint clearance (min 0.5mm))\n)\n',
            encoding="utf-8",
        )
        pro_data["board"]["design_settings"]["rules"]["min_clearance"] = 0.08
        pro.write_text(json.dumps(pro_data, indent=2), encoding="utf-8")
        rc_pro_tamper, _ = run_sentinel_drc(pcb, kicad_cli_arg=str(mock_cli), oracle_path_arg=oracle_file, strict_oracle_path=True)
        results["pro_relaxed_tamper_exit_5"] = rc_pro_tamper == EXIT_UNSOUND_TAMPER

        all_ok = all(results.values())
        print(json.dumps({"self_test": "PASS" if all_ok else "FAIL", "cases": results}, indent=2))
        return 0 if all_ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(
        description="KiCad DRC wrapper with .kicad_dru sentinel (KiCad #23339 guard) and read-only oracle tamper detection."
    )
    parser.add_argument("--pcb", type=Path, help="Path to .kicad_pcb file")
    parser.add_argument("--kicad-cli", dest="kicad_cli", help="Explicit kicad-cli or kicad10-cli executable")
    parser.add_argument("--oracle", type=Path, help="Path to read-only oracle JSON (overrides PCB_ORACLE_DIR)")
    parser.add_argument("--require-oracle", action="store_true", help="Fail with exit 5 if no oracle is configured")
    parser.add_argument(
        "--strict-oracle-path",
        action="store_true",
        help="Fail with exit 5 if oracle file resides inside the editable PCB workspace",
    )
    parser.add_argument(
        "--temp-dir",
        type=Path,
        default=None,
        help="Optional parent directory for isolated sentinel temp copies",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_DRC_TIMEOUT_S,
        help=f"Per-pass kicad-cli timeout in seconds (default: {DEFAULT_DRC_TIMEOUT_S})",
    )
    parser.add_argument(
        "--generate-oracle",
        type=Path,
        help="Generate a baseline oracle JSON from --pcb's .kicad_pro/.kicad_dru and exit",
    )
    parser.add_argument("--self-test", action="store_true", help="Run built-in mocked tests for exit codes 0,1,3,4,5")
    args = parser.parse_args()

    if args.self_test:
        return run_self_test()

    if not args.pcb:
        parser.error("--pcb is required unless --self-test is specified")

    if args.generate_oracle:
        oracle = generate_oracle(args.pcb, args.generate_oracle)
        print(json.dumps({"status": "ORACLE_GENERATED", "oracle_path": str(args.generate_oracle), "oracle": oracle}, indent=2))
        return EXIT_PASS

    rc, result = run_sentinel_drc(
        pcb_path=args.pcb,
        kicad_cli_arg=args.kicad_cli,
        oracle_path_arg=args.oracle,
        require_oracle=args.require_oracle,
        strict_oracle_path=args.strict_oracle_path,
        temp_root=args.temp_dir,
        timeout_s=args.timeout,
    )
    print(json.dumps(result, indent=2))
    return rc


if __name__ == "__main__":
    sys.exit(main())

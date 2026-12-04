#!/usr/bin/env python3
"""Shared KiCad 9/10 DRC adapter, saturation guard, and multiset violation diff (v6.0.0).

MIT-clean shared module used by `sentinel_drc.py` and `staged_route.py`:
  1. KiCad 9/10 CLI Capability Probe:
     - Probes `<kicad-cli> pcb drc --help` once (cached per binary path + stat) to detect
       `--refill-zones` and `--save-board` (present in KiCad 10, absent in KiCad 9 CLI).
     - `run_drc_with_refill(...)` uses native `--refill-zones` / `--save-board` on KiCad 10
       and an isolated `pcbnew.ZONE_FILLER` + `SaveBoard(..., aSkipSettings=True)` worker
       prior to plain `kicad-cli pcb drc` on KiCad 9.
  2. KiCad `ERROR_LIMIT=199` / `EXTENDED_ERROR_LIMIT=499` Saturation Guard (`analyze_drc_report`):
     - KiCad 9/10 `drc_engine.cpp` caps `clearance` and `unconnected_items` at 499 and all
       other error codes at 199 across ALL severities + exclusions combined.
     - Counts raw occurrences per `(array, type)` across `violations`, `unconnected_items`,
       and `schematic_parity`, flagging any type at or above its cap as
       `possibly_truncated: true` with `count_lower_bound` and `count_upper_bound: null`.
  3. Violation Multiset Diff (`compare_drc_reports(baseline, candidate)`):
     - Builds normalized multiset signatures per violation without relying on unstable track
       UUIDs: `(type, severity, rule_or_desc_key, layer, sorted_stable_item_refs_or_nets, quantized_pos_0.1mm)`.
     - Computes `added_violations`, `removed_violations`, `added_critical_types`, and
       fail-closed `no_new_violations` (`True` | `False` | `"unknown"`).

Unified Semantic Exit Codes (CLI `--self-test` / standalone checks):
    0 = PASS
    1 = TOOL_MISSING
    3 = DESIGN_VIOLATION
    4 = VALIDATION_INCOMPLETE / INTERNAL_ERROR
    5 = UNSOUND_TAMPER
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any


EXIT_PASS = 0
EXIT_TOOL_MISSING = 1
EXIT_DESIGN_VIOLATION = 3
EXIT_VALIDATION_INCOMPLETE = 4
EXIT_UNSOUND_TAMPER = 5

# KiCad 9/10 drc_engine.cpp per-error-code budgets (across all severities + exclusions)
ERROR_LIMIT = 199
EXTENDED_ERROR_LIMIT = 499
EXTENDED_LIMIT_TYPES = frozenset({"clearance", "unconnected_items"})

DRC_ARRAYS = ("violations", "unconnected_items", "schematic_parity")

CRITICAL_VIOLATION_TYPES = frozenset(
    {
        "shorting_items",
        "clearance",
        "solder_mask_bridge",
        "malformed_outline",
        "unconnected_items",
        "copper_edge_clearance",
        "hole_clearance",
        "drill_out_of_range",
        "via_dangling",
        "track_dangling",
        "schematic_parity",
        "items_not_allowed",
    }
)

# Purely cosmetic warning-only silkscreen DRC types exempt from errors-only saturation blocking
# when no active error-severity record is present. All error-capable types (including excluded
# clearance / shorting_items / etc., which share KiCad's per-code budget) fail closed!
WARNING_ONLY_SILK_TYPES = frozenset(
    {
        "silk_over_copper",
        "silk_overlap",
        "silk_edge_clearance",
    }
)

# Cache keyed by (resolved_path_str, mtime_ns, size) -> capability dict
_CAPABILITY_CACHE: dict[tuple[str, int, int], dict[str, Any]] = {}

_LAYER_TOKEN_RE = re.compile(
    r"\bon\s+([A-Za-z0-9_.*]+(?:\.[A-Za-z0-9_]+)?(?:\s*-\s*[A-Za-z0-9_.*]+(?:\.[A-Za-z0-9_]+)?)?)"
)
_NET_BRACKET_RE = re.compile(r"\[([^\]]*)\]")
_PAD_DESC_RE = re.compile(
    r"^(?:(PTH|NPTH|SMD)\s+)?pad(?:\s+([^\s\[]+))?(?:\s+\[([^\]]*)\])?\s+of\s+([^\s,]+)",
    re.IGNORECASE,
)
_FP_DESC_RE = re.compile(r"^footprint\s+([^\s,]+)", re.IGNORECASE)
_ZONE_DESC_RE = re.compile(r"^zone\s*(?:'([^']*)')?(?:\s*\[([^\]]*)\])?", re.IGNORECASE)
_TRACK_VIA_DESC_RE = re.compile(r"^(track|arc|via)\b(?:\s*\[([^\]]*)\])?", re.IGNORECASE)
_CUSTOM_RULE_RE = re.compile(r"custom\s+rule\s+['\"]([^'\"]+)['\"]", re.IGNORECASE)
_KEEPOUT_RULE_RE = re.compile(r"keepout\s+area\s+['\"]([^'\"]+)['\"]", re.IGNORECASE)
_NETCLASS_RULE_RE = re.compile(r"netclass\s+['\"]([^'\"]+)['\"]", re.IGNORECASE)


def clear_capability_cache() -> None:
    """Clear the cached KiCad CLI capability probe results."""
    _CAPABILITY_CACHE.clear()


def _flag_in_help(help_text: str, flag: str) -> bool:
    pat = r"(?:^|[\s\[,=(])" + re.escape(flag) + r"(?:$|[\s\],=)])"
    return re.search(pat, help_text, re.MULTILINE) is not None


def parse_drc_help_capabilities(help_text: str) -> dict[str, bool]:
    """Parse `kicad-cli pcb drc --help` text into supported CLI flags."""
    return {
        "supports_refill_zones": _flag_in_help(help_text, "--refill-zones"),
        "supports_save_board": _flag_in_help(help_text, "--save-board"),
        "supports_schematic_parity": _flag_in_help(help_text, "--schematic-parity"),
        "supports_all_track_errors": _flag_in_help(help_text, "--all-track-errors"),
        "supports_severity_all": _flag_in_help(help_text, "--severity-all"),
        "supports_exit_code_violations": _flag_in_help(help_text, "--exit-code-violations"),
    }


def _resolve_cli_cache_key(kicad_cli: str) -> tuple[str, int, int]:
    p = Path(kicad_cli)
    if not p.is_file():
        found = shutil.which(kicad_cli)
        if found:
            p = Path(found)
    try:
        st = p.stat()
        return (str(p.resolve()), int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return (str(kicad_cli), -1, -1)


def resolve_kicad_python(explicit: str | None = None) -> str | None:
    """Resolve a Python executable providing `pcbnew` (env `PCB_KICAD_PYTHON` or PATH)."""
    candidates: list[str] = []
    if explicit:
        candidates.append(explicit)
    env_py = os.environ.get("PCB_KICAD_PYTHON", "").strip()
    if env_py:
        candidates.append(env_py)
    candidates.extend(["kicad10-python", "kicad9-python", "kicad-python"])
    for cand in candidates:
        p = Path(cand)
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
        found = shutil.which(cand)
        if found:
            return found
    return None


def probe_kicad_drc_capabilities(
    kicad_cli: str,
    *,
    force_refresh: bool = False,
    timeout_s: int = 15,
) -> dict[str, Any]:
    """Probe `<kicad-cli> pcb drc --help` once per binary path to detect KiCad 9 vs 10 flags."""
    cache_key = _resolve_cli_cache_key(kicad_cli)
    if not force_refresh and cache_key in _CAPABILITY_CACHE:
        return dict(_CAPABILITY_CACHE[cache_key])

    env = dict(os.environ)
    env["LC_ALL"] = "C"
    try:
        proc = subprocess.run(
            [kicad_cli, "pcb", "drc", "--help"],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout_s,
            env=env,
        )
    except FileNotFoundError as exc:
        res = {
            "ok": False,
            "probe_ok": False,
            "tool_missing": True,
            "kicad_cli": kicad_cli,
            "error": str(exc),
            "supports_refill_zones": False,
            "supports_save_board": False,
            "supports_schematic_parity": False,
            "supports_all_track_errors": False,
            "supports_severity_all": False,
            "supports_exit_code_violations": False,
        }
        return res
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "probe_ok": False,
            "tool_missing": False,
            "kicad_cli": kicad_cli,
            "error": f"Capability probe timed out after {timeout_s}s",
            "supports_refill_zones": False,
            "supports_save_board": False,
            "supports_schematic_parity": False,
            "supports_all_track_errors": False,
            "supports_severity_all": False,
            "supports_exit_code_violations": False,
        }

    combined = f"{proc.stdout or ''}\n{proc.stderr or ''}"
    probe_ok = proc.returncode == 0 and ("--output" in combined or "usage" in combined.lower())
    flags = parse_drc_help_capabilities(combined)
    res = {
        "ok": True,
        "probe_ok": probe_ok,
        "tool_missing": False,
        "kicad_cli": kicad_cli,
        "rc": proc.returncode,
        **flags,
    }
    _CAPABILITY_CACHE[cache_key] = dict(res)
    return res


def _board_has_copper_zones(pcb_path: Path) -> bool:
    """Lightweight S-expression scan to check whether a PCB declares any non-keepout copper zone."""
    try:
        text = pcb_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return True  # fail closed: assume zones may exist
    if "(zone" not in text:
        return False
    # Scan top-level (zone ...) blocks without full AST overhead
    idx = 0
    n = len(text)
    while idx < n:
        pos = text.find("(zone", idx)
        if pos == -1:
            break
        if pos + 5 < n and text[pos + 5] not in " \t\r\n(":
            idx = pos + 5
            continue
        depth = 0
        in_str = False
        esc = False
        end = pos
        while end < n:
            ch = text[end]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        end += 1
                        break
            end += 1
        block = text[pos:end]
        if "(keepout" not in block:
            # Check if zone is on a copper layer (or unspecified layer -> assume copper)
            m_lyr = re.search(r'\(layers?\s+([^)]+)\)', block)
            if not m_lyr or ".Cu" in m_lyr.group(1) or "*.Cu" in m_lyr.group(1):
                return True
        idx = max(end, pos + 5)
    return False


def run_pcbnew_zone_refill(
    kicad_python: str | None,
    pcb_path: Path,
    *,
    timeout_s: int = 120,
) -> dict[str, Any]:
    """Run isolated `pcbnew.ZONE_FILLER` + `SaveBoard(..., aSkipSettings=True)` worker for KiCad 9."""
    py_exe = resolve_kicad_python(kicad_python)
    if not py_exe:
        return {
            "ok": False,
            "tool_missing": True,
            "method": "pcbnew_zone_filler_skip_settings",
            "error": (
                "KiCad CLI lacks --refill-zones/--save-board and no pcbnew Python worker "
                "(PCB_KICAD_PYTHON / kicad10-python / kicad9-python / kicad-python) was found"
            ),
        }

    py_snippet = (
        "import pcbnew, sys; "
        "b = pcbnew.LoadBoard(sys.argv[1]); "
        "ok_fill = pcbnew.ZONE_FILLER(b).Fill(b.Zones()); "
        "assert ok_fill, 'ZONE_FILLER.Fill failed'; "
        "ok_save = pcbnew.SaveBoard(sys.argv[1], b, True); "
        "assert ok_save, 'SaveBoard(aSkipSettings=True) failed'"
    )
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    try:
        proc = subprocess.run(
            [py_exe, "-c", py_snippet, str(pcb_path)],
            cwd=str(pcb_path.parent),
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout_s,
            env=env,
        )
    except FileNotFoundError as exc:
        return {
            "ok": False,
            "tool_missing": True,
            "method": "pcbnew_zone_filler_skip_settings",
            "error": str(exc),
        }
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "tool_missing": False,
            "timed_out": True,
            "method": "pcbnew_zone_filler_skip_settings",
            "error": f"pcbnew ZONE_FILLER worker timed out after {timeout_s}s",
        }

    if proc.returncode != 0:
        return {
            "ok": False,
            "tool_missing": False,
            "rc": proc.returncode,
            "method": "pcbnew_zone_filler_skip_settings",
            "error": (proc.stderr or proc.stdout or f"pcbnew worker exited {proc.returncode}").strip(),
        }
    return {
        "ok": True,
        "tool_missing": False,
        "rc": 0,
        "method": "pcbnew_zone_filler_skip_settings",
        "kicad_python": py_exe,
    }


def _stage_isolated_pcb_copy(src_pcb: Path, dst_dir: Path) -> Path:
    """Create a fast isolated directory with a writable copy of `src_pcb` and sibling project links."""
    src_dir = src_pcb.parent
    dst_pcb = dst_dir / src_pcb.name
    shutil.copy2(src_pcb, dst_pcb)
    for item in src_dir.iterdir():
        if item.name == src_pcb.name:
            continue
        dst_item = dst_dir / item.name
        if dst_item.exists() or dst_item.is_symlink():
            continue
        try:
            os.symlink(item, dst_item)
        except OSError:
            if item.is_file():
                shutil.copy2(item, dst_item)
    return dst_pcb


def run_drc_with_refill(
    kicad_cli: str,
    pcb_path: Path,
    out_json: Path,
    *,
    refill_zones: bool = True,
    save_board: bool = False,
    schematic_parity: bool = False,
    severity_all: bool = True,
    all_track_errors: bool = True,
    kicad_python: str | None = None,
    cwd: Path | None = None,
    timeout_s: int = 180,
    extra_args: list[str] | None = None,
    accepted_returncodes: tuple[int, ...] = (0, 5),
) -> dict[str, Any]:
    """Run KiCad 9/10 DRC with capability-aware zone refill & optional board save.

    - KiCad 10 (CLI supports `--refill-zones` and, when `save_board=True`, `--save-board`):
      invokes native `kicad-cli pcb drc --refill-zones [--save-board]`.
    - KiCad 9 (CLI lacks `--refill-zones` or `--save-board`):
      runs isolated `pcbnew.ZONE_FILLER` + `SaveBoard(..., aSkipSettings=True)` worker
      before plain `kicad-cli pcb drc`. When `save_board=False`, refills an isolated copy
      so `pcb_path` is never mutated.
    """
    pcb_path = Path(pcb_path)
    out_json = Path(out_json)
    caps = probe_kicad_drc_capabilities(kicad_cli)
    if caps.get("tool_missing"):
        return {
            "ok": False,
            "tool_missing": True,
            "rc": 127,
            "timed_out": False,
            "stdout": "",
            "stderr": caps.get("error", f"Executable not found: {kicad_cli}"),
            "error": caps.get("error", f"Executable not found: {kicad_cli}"),
            "capabilities": caps,
            "drc_data": None,
            "truncation": None,
        }

    use_cli_refill = bool(refill_zones and caps.get("supports_refill_zones"))
    use_cli_save = bool(save_board and use_cli_refill and caps.get("supports_save_board"))
    need_pcbnew_refill = False
    if refill_zones:
        if save_board and not use_cli_save:
            need_pcbnew_refill = True
            use_cli_refill = False
        elif not use_cli_refill:
            need_pcbnew_refill = True

    refill_method = "none"
    if use_cli_save:
        refill_method = "kicad_cli_save_board"
    elif use_cli_refill:
        refill_method = "kicad_cli_refill_zones"

    temp_ctx: tempfile.TemporaryDirectory[str] | None = None
    target_pcb = pcb_path
    run_cwd = cwd if cwd is not None else pcb_path.parent

    try:
        if need_pcbnew_refill:
            has_zones = _board_has_copper_zones(pcb_path)
            if has_zones or save_board:
                if not save_board:
                    temp_ctx = tempfile.TemporaryDirectory(prefix="kicad9_refill_")
                    target_pcb = _stage_isolated_pcb_copy(pcb_path, Path(temp_ctx.name))
                    run_cwd = Path(temp_ctx.name)
                ref_res = run_pcbnew_zone_refill(kicad_python, target_pcb, timeout_s=timeout_s)
                if not ref_res.get("ok"):
                    return {
                        "ok": False,
                        "tool_missing": bool(ref_res.get("tool_missing")),
                        "rc": ref_res.get("rc", -1),
                        "timed_out": bool(ref_res.get("timed_out")),
                        "stdout": "",
                        "stderr": ref_res.get("error", "pcbnew zone refill failed"),
                        "error": ref_res.get("error", "pcbnew zone refill failed"),
                        "refill_method": ref_res.get("method", "pcbnew_zone_filler_skip_settings"),
                        "capabilities": caps,
                        "drc_data": None,
                        "truncation": None,
                    }
                refill_method = "pcbnew_save_board_skip_settings"
            else:
                refill_method = "kicad9_no_copper_zones_noop"

        cmd: list[str] = [kicad_cli, "pcb", "drc", "--format", "json"]
        if severity_all:
            cmd.append("--severity-all")
        if all_track_errors:
            cmd.append("--all-track-errors")
        if use_cli_refill:
            cmd.append("--refill-zones")
        if use_cli_save:
            cmd.append("--save-board")
        if schematic_parity:
            cmd.append("--schematic-parity")
        if extra_args:
            cmd.extend(extra_args)

        out_arg = str(out_json.resolve())
        pcb_arg = target_pcb.name if run_cwd == target_pcb.parent else str(target_pcb)
        cmd.extend(["--output", out_arg, pcb_arg])

        env = dict(os.environ)
        env["LC_ALL"] = "C"
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(run_cwd),
                capture_output=True,
                text=True,
                check=False,
                timeout=timeout_s,
                env=env,
            )
            rc = proc.returncode
            stdout = proc.stdout or ""
            stderr = proc.stderr or ""
            timed_out = False
        except subprocess.TimeoutExpired as exc:
            stdout = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            stderr = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            return {
                "ok": False,
                "tool_missing": False,
                "rc": 124,
                "timed_out": True,
                "stdout": stdout,
                "stderr": stderr,
                "error": f"KICAD_CLI_TIMEOUT: kicad-cli exceeded {timeout_s}s timeout",
                "refill_method": refill_method,
                "capabilities": caps,
                "cmd": cmd,
                "drc_data": None,
                "truncation": None,
            }
        except FileNotFoundError as exc:
            return {
                "ok": False,
                "tool_missing": True,
                "rc": 127,
                "timed_out": False,
                "stdout": "",
                "stderr": str(exc),
                "error": str(exc),
                "refill_method": refill_method,
                "capabilities": caps,
                "cmd": cmd,
                "drc_data": None,
                "truncation": None,
            }

        if rc not in accepted_returncodes or not out_json.is_file() or out_json.stat().st_size == 0:
            err_msg = (stderr.strip() or stdout.strip() or f"kicad-cli exited {rc} without DRC JSON")
            return {
                "ok": False,
                "tool_missing": False,
                "rc": rc,
                "timed_out": timed_out,
                "stdout": stdout,
                "stderr": stderr,
                "error": err_msg,
                "refill_method": refill_method,
                "capabilities": caps,
                "cmd": cmd,
                "drc_data": None,
                "truncation": None,
            }

        try:
            data = json.loads(out_json.read_text(encoding="utf-8"))
            trunc = analyze_drc_report(data)
        except (OSError, ValueError) as exc:
            return {
                "ok": False,
                "tool_missing": False,
                "rc": rc,
                "timed_out": False,
                "stdout": stdout,
                "stderr": stderr,
                "error": f"Failed to parse DRC JSON: {exc}",
                "refill_method": refill_method,
                "capabilities": caps,
                "cmd": cmd,
                "drc_data": None,
                "truncation": None,
            }

        return {
            "ok": True,
            "tool_missing": False,
            "rc": rc,
            "timed_out": False,
            "stdout": stdout,
            "stderr": stderr,
            "error": None,
            "refill_method": refill_method,
            "all_track_errors": all_track_errors or "--all-track-errors" in (extra_args or []),
            "capabilities": caps,
            "cmd": cmd,
            "drc_data": data,
            "truncation": trunc,
        }
    finally:
        if temp_ctx is not None:
            temp_ctx.cleanup()


# ---------------------------------------------------------------------------
# KiCad 199 / 499 Saturation Guard
# ---------------------------------------------------------------------------

def error_limit_for_type(vtype: str, array_name: str = "violations") -> int:
    """Return KiCad's per-code report cap (499 for clearance/unconnected_items, 199 otherwise)."""
    vt = (vtype or "").strip().lower()
    if vt in EXTENDED_LIMIT_TYPES or array_name == "unconnected_items":
        return EXTENDED_ERROR_LIMIT
    return ERROR_LIMIT


def analyze_drc_report(drc_json: dict[str, Any]) -> dict[str, Any]:
    """Analyze a raw KiCad DRC JSON report for per-code 199/499 saturation across all arrays.

    Counts ALL occurrences (errors + warnings + exclusions) per `(array, type)` across
    `violations`, `unconnected_items`, and `schematic_parity`, because KiCad's
    `DRC_ENGINE::ReportViolation` decrements the same per-code budget regardless of
    severity or exclusion status.
    """
    counts_all: Counter[tuple[str, str]] = Counter()
    counts_err: Counter[tuple[str, str]] = Counter()
    counts_warn: Counter[tuple[str, str]] = Counter()
    counts_excl: Counter[tuple[str, str]] = Counter()
    total_raw: dict[str, int] = {}

    if not isinstance(drc_json, dict):
        raise ValueError("DRC JSON root must be an object")
    for arr_name in DRC_ARRAYS:
        raw_items = drc_json.get(arr_name)
        if not isinstance(raw_items, list):
            raise ValueError(f"DRC JSON requires an array named '{arr_name}'")
        total_raw[arr_name] = len(raw_items)
        for index, item in enumerate(raw_items):
            if not isinstance(item, dict):
                raise ValueError(f"DRC JSON '{arr_name}[{index}]' must be an object")
            default_type = "unconnected_items" if arr_name == "unconnected_items" else (
                "schematic_parity" if arr_name == "schematic_parity" else "unknown"
            )
            vtype = str(item.get("type") or default_type).strip().lower()
            key = (arr_name, vtype)
            counts_all[key] += 1
            sev = str(item.get("severity") or "error").strip().lower()
            is_excl = bool(item.get("excluded")) or sev == "exclusion"
            if is_excl:
                counts_excl[key] += 1
            elif sev == "warning":
                counts_warn[key] += 1
            else:
                counts_err[key] += 1

    # Also guard total unconnected_items array length even if entries carry mixed subtypes
    unc_total = total_raw.get("unconnected_items", 0)
    if unc_total >= EXTENDED_ERROR_LIMIT and ("unconnected_items", "unconnected_items") not in counts_all:
        counts_all[("unconnected_items", "unconnected_items")] = unc_total

    entries: list[dict[str, Any]] = []
    capped_entries: list[dict[str, Any]] = []
    by_array_type: dict[str, dict[str, Any]] = {}
    blocking_capped: list[str] = []

    for (arr_name, vtype) in sorted(counts_all.keys()):
        obs = counts_all[(arr_name, vtype)]
        limit = error_limit_for_type(vtype, arr_name)
        is_capped = obs >= limit
        active_err = counts_err[(arr_name, vtype)]
        active_warn = counts_warn[(arr_name, vtype)]
        excl = counts_excl[(arr_name, vtype)]
        entry = {
            "array": arr_name,
            "type": vtype,
            "observed_count": obs,
            "active_error_count": active_err,
            "active_warning_count": active_warn,
            "excluded_count": excl,
            "limit": limit,
            "possibly_truncated": is_capped,
            "count_lower_bound": obs,
            "count_upper_bound": None if is_capped else obs,
            "coverage": "possibly_truncated" if is_capped else "complete",
        }
        entries.append(entry)
        by_array_type[f"{arr_name}:{vtype}"] = entry
        if is_capped:
            capped_entries.append(entry)
            is_warning_only_silk = (
                arr_name == "violations"
                and vtype in WARNING_ONLY_SILK_TYPES
                and active_err == 0
            )
            if not is_warning_only_silk:
                blocking_capped.append(vtype)

    unconnected_truncated = any(
        e["possibly_truncated"] and (e["array"] == "unconnected_items" or e["type"] == "unconnected_items")
        for e in entries
    )

    return {
        "possibly_truncated": bool(capped_entries),
        "blocking_possibly_truncated": bool(blocking_capped),
        "capped_types": sorted({e["type"] for e in capped_entries}),
        "blocking_capped_types": sorted(set(blocking_capped)),
        "capped_entries": capped_entries,
        "unconnected_possibly_truncated": unconnected_truncated,
        "by_array_type": by_array_type,
        "total_raw_counts": total_raw,
        "error_limit": ERROR_LIMIT,
        "extended_error_limit": EXTENDED_ERROR_LIMIT,
    }


# ---------------------------------------------------------------------------
# Violation Normalization & Multiset Diff
# ---------------------------------------------------------------------------

def _quantize_pos_01mm(pos: Any) -> tuple[int, int] | None:
    if not isinstance(pos, dict):
        return None
    if "x" not in pos or "y" not in pos:
        return None
    try:
        qx = int(round(float(pos["x"]) * 10.0))
        qy = int(round(float(pos["y"]) * 10.0))
        return (qx, qy)
    except (TypeError, ValueError):
        return None


def _extract_rule_or_desc_key(item: dict[str, Any]) -> str:
    rule = str(item.get("rule") or "").strip()
    if rule:
        return f"rule:{rule}"
    desc = str(item.get("description") or "").strip()
    if not desc:
        return ""
    m_cr = _CUSTOM_RULE_RE.search(desc)
    if m_cr:
        return f"custom_rule:{m_cr.group(1).strip()}"
    m_ko = _KEEPOUT_RULE_RE.search(desc)
    if m_ko:
        return f"keepout:{m_ko.group(1).strip()}"
    m_nc = _NETCLASS_RULE_RE.search(desc)
    if m_nc:
        # Preserve violation class + netclass without volatile actual distance
        head = desc.split("(", 1)[0].strip().lower()
        return f"{head}|netclass:{m_nc.group(1).strip()}"
    # Strip volatile numeric measurements like "; actual 0.1234 mm"
    cleaned = re.sub(r";\s*actual\s+[^)]+", "", desc, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip().lower()
    return cleaned


def _stable_item_ref(sub: dict[str, Any]) -> tuple[str, str]:
    """Return `(stable_ref_or_net, layer_token)` for a violation sub-item without track UUIDs."""
    desc = str(sub.get("description") or "").strip()
    layer = ""
    m_lyr = _LAYER_TOKEN_RE.search(desc)
    if m_lyr:
        layer = re.sub(r"\s+", "", m_lyr.group(1))
    elif sub.get("layer"):
        layer = str(sub["layer"]).strip()

    m_pad = _PAD_DESC_RE.match(desc)
    if m_pad:
        pnum = (m_pad.group(2) or "").strip()
        net = (m_pad.group(3) or "").strip()
        ref = (m_pad.group(4) or "").strip()
        return f"pad:{ref}:{pnum}[{net}]", layer

    m_fp = _FP_DESC_RE.match(desc)
    if m_fp:
        return f"fp:{m_fp.group(1).strip()}", layer

    m_zn = _ZONE_DESC_RE.match(desc)
    if m_zn:
        zname = (m_zn.group(1) or "").strip()
        net = (m_zn.group(2) or "").strip()
        return f"zone:{zname}[{net}]", layer

    m_tv = _TRACK_VIA_DESC_RE.match(desc)
    if m_tv:
        kind = m_tv.group(1).lower()
        net = (m_tv.group(2) or "").strip()
        return f"{kind}[{net}]", layer

    m_net = _NET_BRACKET_RE.search(desc)
    if m_net:
        prefix = desc.split("[", 1)[0].strip().lower()
        prefix = re.sub(r"\s+", "_", prefix)[:24]
        return f"{prefix}[{m_net.group(1).strip()}]", layer

    # Fallback: normalized description without volatile lengths (NEVER raw track UUID if desc exists)
    if desc:
        norm_desc = re.sub(r",?\s*length\s+[\d.]+\s*(?:mm|in|mil)s?", "", desc, flags=re.IGNORECASE)
        norm_desc = re.sub(r"\s+", " ", norm_desc).strip().lower()
        return norm_desc, layer
    return str(sub.get("uuid") or "").strip(), layer


def normalize_violation_signature(
    item: dict[str, Any],
    *,
    array_name: str = "violations",
) -> tuple[str, str, str, str, tuple[str, ...], tuple[tuple[int, int], ...]]:
    """Build a UUID-independent normalized signature for multiset comparison.

    Tuple fields:
      `(type, severity, rule_or_desc_key, layer, sorted_stable_item_refs_or_nets, quantized_pos_0.1mm)`
    """
    default_type = "unconnected_items" if array_name == "unconnected_items" else (
        "schematic_parity" if array_name == "schematic_parity" else "unknown"
    )
    vtype = str(item.get("type") or default_type).strip().lower()
    sev = str(item.get("severity") or "error").strip().lower()
    rule_key = _extract_rule_or_desc_key(item)

    layers: set[str] = set()
    if item.get("layer"):
        layers.add(str(item["layer"]).strip())

    item_refs: list[str] = []
    positions: list[tuple[int, int]] = []
    raw_sub = item.get("items")
    if isinstance(raw_sub, list):
        for sub in raw_sub:
            if not isinstance(sub, dict):
                continue
            ref_tok, lyr_tok = _stable_item_ref(sub)
            if ref_tok:
                item_refs.append(ref_tok)
            if lyr_tok:
                layers.add(lyr_tok)
            qpos = _quantize_pos_01mm(sub.get("pos"))
            if qpos is not None:
                positions.append(qpos)

    if not positions:
        qtop = _quantize_pos_01mm(item.get("pos"))
        if qtop is not None:
            positions.append(qtop)

    layer_key = ",".join(sorted(layers))
    return (
        vtype,
        sev,
        rule_key,
        layer_key,
        tuple(sorted(item_refs)),
        tuple(sorted(positions)),
    )


def _extract_unconnected_net(item: dict[str, Any]) -> str:
    for sub in item.get("items", []) or []:
        if isinstance(sub, dict):
            m = _NET_BRACKET_RE.search(str(sub.get("description") or ""))
            if m:
                return m.group(1).strip()
    m_top = _NET_BRACKET_RE.search(str(item.get("description") or ""))
    if m_top:
        return m_top.group(1).strip()
    return "UNSPECIFIED_OPEN"


def _signature_to_dict(sig: tuple[Any, ...], count: int) -> dict[str, Any]:
    return {
        "type": sig[0],
        "severity": sig[1],
        "rule_or_desc_key": sig[2],
        "layer": sig[3],
        "items": list(sig[4]),
        "quantized_pos_0_1mm": [[p[0] / 10.0, p[1] / 10.0] for p in sig[5]],
        "count": count,
    }


def compare_drc_reports(
    baseline: dict[str, Any],
    candidate: dict[str, Any],
    *,
    errors_only: bool = False,
    check_unconnected_net_regressions: bool = True,
) -> dict[str, Any]:
    """Compare baseline vs candidate KiCad DRC JSON via normalized multiset diff & saturation guard.

    Returns:
      - `added_violations`: list of newly introduced violation signature dicts
      - `removed_violations`: list of resolved violation signature dicts
      - `added_count`, `removed_count`
      - `added_types`, `added_critical_types`
      - `no_new_violations`:
          * `False` if any new violation (or per-net open regression) appeared
          * `"unknown"` if truncation prevents proving zero new violations (e.g. 499->499 or 199->199)
          * `True` ONLY when NOT unresolved-truncated AND zero new violations appeared
      - `baseline_truncation`, `candidate_truncation`, `unresolved_truncated_types`
    """
    base_trunc = analyze_drc_report(baseline)
    cand_trunc = analyze_drc_report(candidate)

    def _build_multiset(report: dict[str, Any]) -> Counter[tuple[Any, ...]]:
        ms: Counter[tuple[Any, ...]] = Counter()
        for arr_name in ("violations", "schematic_parity"):
            for item in report[arr_name]:
                if item.get("excluded") is True:
                    continue
                sev = str(item.get("severity") or "error").strip().lower()
                if errors_only and sev != "error":
                    continue
                ms[normalize_violation_signature(item, array_name=arr_name)] += 1
        return ms

    base_ms = _build_multiset(baseline)
    cand_ms = _build_multiset(candidate)

    added_ms = cand_ms - base_ms
    removed_ms = base_ms - cand_ms

    added_list = [_signature_to_dict(sig, cnt) for sig, cnt in sorted(added_ms.items())]
    removed_list = [_signature_to_dict(sig, cnt) for sig, cnt in sorted(removed_ms.items())]

    added_types = sorted({sig[0] for sig in added_ms.keys()})
    added_critical = sorted({t for t in added_types if t in CRITICAL_VIOLATION_TYPES})

    # Per-net unconnected_items regression check (routing one pair on a net must not be penalized
    # for shifting remaining ratline endpoints on the same net, while adding opens on any net IS caught!)
    base_unc_nets = Counter(_extract_unconnected_net(u) for u in baseline["unconnected_items"] if not u.get("excluded"))
    cand_unc_nets = Counter(_extract_unconnected_net(u) for u in candidate["unconnected_items"] if not u.get("excluded"))
    regressed_open_nets: dict[str, dict[str, int]] = {}
    if check_unconnected_net_regressions:
        for net, c_cnt in sorted(cand_unc_nets.items()):
            b_cnt = base_unc_nets.get(net, 0)
            if c_cnt > b_cnt:
                regressed_open_nets[net] = {"baseline": b_cnt, "candidate": c_cnt}
        if regressed_open_nets:
            if "unconnected_items" not in added_types:
                added_types = sorted(set(added_types) | {"unconnected_items"})
            if "unconnected_items" not in added_critical:
                added_critical = sorted(set(added_critical) | {"unconnected_items"})

    # Identify any error code whose truncation prevents proving no_new_violations.
    # If candidate is capped on type T, hidden violations #cap+1.. could exist.
    # If baseline is capped on type T AND candidate did not drop below T's cap, it is also unresolved.
    # When errors_only=True (e.g. pre-silkscreen routing acceptance), determine saturation STRICTLY
    # from blocking error-severity types (`blocking_capped_types`) — never warning-only caps like
    # `silk_over_copper` or `silk_overlap`! Keep errors_only=False strict across all severities.
    if errors_only:
        cand_capped_set = set(cand_trunc["blocking_capped_types"])
        base_capped_set = set(base_trunc["blocking_capped_types"])
        base_is_trunc = bool(base_capped_set)
        cand_is_trunc = bool(cand_capped_set)
    else:
        cand_capped_set = set(cand_trunc["capped_types"])
        base_capped_set = set(base_trunc["capped_types"])
        base_is_trunc = bool(base_trunc["possibly_truncated"])
        cand_is_trunc = bool(cand_trunc["possibly_truncated"])

    unresolved_truncated: set[str] = set(cand_capped_set)
    for t in base_capped_set:
        # Check whether candidate count for type t dropped strictly below its cap
        cand_obs = sum(
            e["observed_count"]
            for e in cand_trunc["by_array_type"].values()
            if e["type"] == t
            and (
                not errors_only
                or not (
                    e["array"] == "violations"
                    and e["type"] in WARNING_ONLY_SILK_TYPES
                    and e["active_error_count"] == 0
                )
            )
        )
        lim = error_limit_for_type(t)
        if cand_obs >= lim:
            unresolved_truncated.add(t)

    added_count = sum(added_ms.values()) + sum(
        v["candidate"] - v["baseline"] for v in regressed_open_nets.values()
    )
    removed_count = sum(removed_ms.values())

    # Determine fail-closed no_new_violations verdict
    if added_count > 0:
        no_new: bool | str = False
    elif not any(cand_trunc["total_raw_counts"].values()):
        # An empty candidate has no new violations even if baseline counts were lower bounds.
        no_new = True
    elif unresolved_truncated or base_is_trunc or cand_is_trunc:
        # Keep the conservative saturation guard for nonempty candidates.
        no_new = "unknown"
    else:
        no_new = True

    return {
        "no_new_violations": no_new,
        "added_count": added_count,
        "removed_count": removed_count,
        "added_violations": added_list,
        "removed_violations": removed_list,
        "added_types": added_types,
        "added_critical_types": added_critical,
        "regressed_open_nets": regressed_open_nets,
        "unresolved_truncated_types": sorted(unresolved_truncated),
        "baseline_possibly_truncated": base_is_trunc,
        "candidate_possibly_truncated": cand_is_trunc,
        "baseline_truncation": base_trunc,
        "candidate_truncation": cand_trunc,
    }


# ---------------------------------------------------------------------------
# Built-in Adversarial Self-Test Suite
# ---------------------------------------------------------------------------

def run_self_test() -> tuple[int, dict[str, Any]]:
    tests: list[dict[str, Any]] = []

    # 1. 198 / 199 / 200 saturation detection for standard error codes (e.g. courtyards_overlap)
    rep_198 = {"violations": [{"type": "courtyards_overlap", "severity": "error"} for _ in range(198)], "unconnected_items": [], "schematic_parity": []}
    rep_199 = {"violations": [{"type": "courtyards_overlap", "severity": "warning"} for _ in range(198)] + [{"type": "courtyards_overlap", "severity": "error", "excluded": True}], "unconnected_items": [], "schematic_parity": []}
    rep_200 = {"violations": [{"type": "courtyards_overlap", "severity": "error"} for _ in range(200)], "unconnected_items": [], "schematic_parity": []}
    a198 = analyze_drc_report(rep_198)
    a199 = analyze_drc_report(rep_199)
    a200 = analyze_drc_report(rep_200)
    e199 = a199["by_array_type"]["violations:courtyards_overlap"]
    tests.append(
        {
            "name": "saturation_198_199_200_mixed_severity_exclusions",
            "passed": (
                a198["possibly_truncated"] is False
                and a199["possibly_truncated"] is True
                and e199["count_lower_bound"] == 199
                and e199["count_upper_bound"] is None
                and "courtyards_overlap" in a199["capped_types"]
                and a200["possibly_truncated"] is True
            ),
        }
    )

    # 2. 498 / 499 / 500 saturation detection for clearance & unconnected_items
    rep_c498 = {"violations": [{"type": "clearance", "severity": "error"} for _ in range(498)], "unconnected_items": [], "schematic_parity": []}
    rep_c499 = {"violations": [{"type": "clearance", "severity": "error"} for _ in range(499)], "unconnected_items": [], "schematic_parity": []}
    rep_u499 = {"violations": [], "unconnected_items": [{"type": "unconnected_items", "severity": "error"} for _ in range(499)], "schematic_parity": []}
    rep_c500 = {"violations": [{"type": "clearance", "severity": "error"} for _ in range(500)], "unconnected_items": [], "schematic_parity": []}
    ac498 = analyze_drc_report(rep_c498)
    ac499 = analyze_drc_report(rep_c499)
    au499 = analyze_drc_report(rep_u499)
    ac500 = analyze_drc_report(rep_c500)
    tests.append(
        {
            "name": "saturation_498_499_500_clearance_and_unconnected",
            "passed": (
                ac498["possibly_truncated"] is False
                and ac499["possibly_truncated"] is True
                and ac499["by_array_type"]["violations:clearance"]["count_upper_bound"] is None
                and au499["possibly_truncated"] is True
                and au499["unconnected_possibly_truncated"] is True
                and ac500["possibly_truncated"] is True
            ),
        }
    )

    # 3. Equal-count swap: track_width(1) -> shorting_items(1) MUST be no_new_violations=False!
    base_swap = {
        "violations": [
            {
                "type": "track_width",
                "severity": "error",
                "description": "Track width violation",
                "items": [{"description": "Track [SIG_A] on F.Cu, length 3.2 mm", "pos": {"x": 10.0, "y": 20.0}, "uuid": "old-uuid"}],
            }
        ],
        "unconnected_items": [],
        "schematic_parity": [],
    }
    cand_swap = {
        "violations": [
            {
                "type": "shorting_items",
                "severity": "error",
                "description": "Items shorting two nets (nets SIG_A and GND)",
                "items": [
                    {"description": "Track [SIG_A] on F.Cu, length 1.1 mm", "pos": {"x": 10.0, "y": 20.0}, "uuid": "new-uuid-1"},
                    {"description": "Pad 1 [GND] of U1 on F.Cu", "pos": {"x": 10.0, "y": 20.0}, "uuid": "new-uuid-2"},
                ],
            }
        ],
        "unconnected_items": [],
        "schematic_parity": [],
    }
    diff_swap = compare_drc_reports(base_swap, cand_swap)
    tests.append(
        {
            "name": "track_width_to_shorting_items_swap_rejected",
            "passed": (
                diff_swap["no_new_violations"] is False
                and "shorting_items" in diff_swap["added_critical_types"]
                and diff_swap["added_count"] == 1
                and diff_swap["removed_count"] == 1
            ),
            "no_new_violations": diff_swap["no_new_violations"],
            "added_critical_types": diff_swap["added_critical_types"],
        }
    )

    # 4. UUID-change invariance: same track violation re-routed with different track UUID -> no_new_violations=True
    cand_same_uuid_changed = {
        "violations": [
            {
                "type": "track_width",
                "severity": "error",
                "description": "Track width violation",
                "items": [{"description": "Track [SIG_A] on F.Cu, length 2.8 mm", "pos": {"x": 10.02, "y": 19.98}, "uuid": "completely-new-uuid"}],
            }
        ],
        "unconnected_items": [],
        "schematic_parity": [],
    }
    diff_same = compare_drc_reports(base_swap, cand_same_uuid_changed)
    tests.append(
        {
            "name": "uuid_change_invariance_no_false_positive",
            "passed": (diff_same["no_new_violations"] is True and diff_same["added_count"] == 0),
        }
    )

    # 5. 499 -> 499 clearance saturation MUST return "unknown" (NEVER True!)
    base_499 = {
        "violations": [
            {
                "type": "clearance",
                "severity": "error",
                "description": "Clearance violation",
                "items": [{"description": f"Pad {i} [N{i}] of U1 on F.Cu", "pos": {"x": float(i), "y": 1.0}}],
            }
            for i in range(499)
        ],
        "unconnected_items": [
            {"type": "unconnected_items", "items": [{"description": "Pad 1 [SIG] of U1"}, {"description": "Pad 2 [SIG] of U2"}]},
            {"type": "unconnected_items", "items": [{"description": "Pad 2 [SIG] of U2"}, {"description": "Pad 3 [SIG] of U3"}]},
        ],
        "schematic_parity": [],
    }
    cand_499 = {
        "violations": list(base_499["violations"]),
        "unconnected_items": [base_499["unconnected_items"][0]],
        "schematic_parity": [],
    }
    diff_499 = compare_drc_reports(base_499, cand_499)
    clean = {key: [] for key in DRC_ARRAYS}
    tests.append({
        "name": "empty_candidate_proves_complete_repair_after_saturation",
        "passed": all(compare_drc_reports(baseline, clean)["no_new_violations"] is True
                      for baseline in (rep_199, rep_c499, rep_u499)),
    })
    tests.append(
        {
            "name": "saturation_499_to_499_returns_unknown",
            "passed": (
                diff_499["no_new_violations"] == "unknown"
                and "clearance" in diff_499["unresolved_truncated_types"]
            ),
            "no_new_violations": diff_499["no_new_violations"],
        }
    )

    # 5b. Pre-silkscreen warning-only saturation (199 silk_over_copper + 199 silk_overlap warnings)
    # MUST allow errors_only=True to prove no_new_violations=True while keeping errors_only=False strict ("unknown")!
    silk_warns = [
        {"type": "silk_over_copper", "severity": "warning", "description": "Silkscreen clipped", "items": []}
        for _ in range(199)
    ] + [
        {"type": "silk_overlap", "severity": "warning", "description": "Silkscreen overlap", "items": []}
        for _ in range(199)
    ]
    base_presilk = {
        "violations": silk_warns + [
            {"type": "hole_clearance", "severity": "error", "description": "Hole clearance", "items": [{"description": "Pad 1 [GND] of H1", "pos": {"x": 5.0, "y": 5.0}}]}
        ],
        "unconnected_items": [
            {"type": "unconnected_items", "items": [{"description": "Pad 1 [SIG] of U1"}, {"description": "Pad 2 [SIG] of U2"}]},
            {"type": "unconnected_items", "items": [{"description": "Pad 2 [SIG] of U2"}, {"description": "Pad 3 [SIG] of U3"}]},
        ],
        "schematic_parity": [],
    }
    cand_presilk = {
        "violations": list(base_presilk["violations"]),
        "unconnected_items": [base_presilk["unconnected_items"][0]],
        "schematic_parity": [],
    }
    diff_presilk_err_only = compare_drc_reports(base_presilk, cand_presilk, errors_only=True)
    diff_presilk_all = compare_drc_reports(base_presilk, cand_presilk, errors_only=False)
    diff_499_err_only = compare_drc_reports(base_499, cand_499, errors_only=True)
    tests.append(
        {
            "name": "presilk_warning_saturation_ignored_under_errors_only_strict_under_all",
            "passed": (
                diff_presilk_err_only["no_new_violations"] is True
                and diff_presilk_err_only["unresolved_truncated_types"] == []
                and diff_presilk_err_only["baseline_possibly_truncated"] is False
                and diff_presilk_err_only["candidate_possibly_truncated"] is False
                and diff_presilk_all["no_new_violations"] == "unknown"
                and "silk_over_copper" in diff_presilk_all["unresolved_truncated_types"]
                and diff_499_err_only["no_new_violations"] == "unknown"
                and "clearance" in diff_499_err_only["unresolved_truncated_types"]
            ),
            "err_only": diff_presilk_err_only["no_new_violations"],
            "all_sev": diff_presilk_all["no_new_violations"],
            "err_499": diff_499_err_only["no_new_violations"],
        }
    )

    # 6. KiCad 9 vs KiCad 10 capability parsing
    k9_help = (
        "Usage: pcb drc [--help] [--output OUTPUT_FILE] [--format FORMAT] "
        "[--all-track-errors] [--schematic-parity] [--severity-all] [--exit-code-violations] INPUT_FILE\n"
    )
    k10_help = (
        "Usage: pcb drc [--help] [--output OUTPUT_FILE] [--format FORMAT] "
        "[--all-track-errors] [--schematic-parity] [--severity-all] [--exit-code-violations] "
        "[--refill-zones] [--save-board] INPUT_FILE\n"
    )
    caps_k9 = parse_drc_help_capabilities(k9_help)
    caps_k10 = parse_drc_help_capabilities(k10_help)
    tests.append(
        {
            "name": "kicad9_vs_kicad10_capability_parsing",
            "passed": (
                caps_k9["supports_refill_zones"] is False
                and caps_k9["supports_save_board"] is False
                and caps_k9["supports_schematic_parity"] is True
                and caps_k10["supports_refill_zones"] is True
                and caps_k10["supports_save_board"] is True
                and caps_k10["supports_schematic_parity"] is True
            ),
        }
    )

    # 7. Live KiCad 9 fallback orchestration (mock kicad9-cli without --refill-zones + mock kicad9-python)
    with tempfile.TemporaryDirectory(prefix="kicad_drc_adapter_st_") as td_str:
        td = Path(td_str)
        mock_k9 = td / "mock_kicad9_cli"
        mock_k9.write_text(
            f"""#!{sys.executable}
import json, sys
from pathlib import Path
args = sys.argv[1:]
if "--help" in args:
    print("Usage: pcb drc [--output FILE] [--format FORMAT] [--severity-all] [--all-track-errors] INPUT")
    sys.exit(0)
assert "--all-track-errors" in args
assert "--refill-zones" not in args, f"KiCad 9 CLI must NOT receive --refill-zones: {{args}}"
assert "--save-board" not in args, f"KiCad 9 CLI must NOT receive --save-board: {{args}}"
out_p = Path(args[args.index("--output") + 1])
pcb_p = Path(args[-1])
txt = pcb_p.read_text(encoding="utf-8")
assert "(filled_polygon" in txt, "KiCad 9 pcbnew worker should have filled the zone before DRC"
out_p.write_text(json.dumps({{"violations": [], "unconnected_items": [], "schematic_parity": []}}), encoding="utf-8")
sys.exit(0)
""",
            encoding="utf-8",
        )
        mock_k9.chmod(0o755)

        mock_py = td / "mock_kicad9_python"
        mock_py.write_text(
            f"""#!{sys.executable}
import sys
from pathlib import Path
pcb_p = Path(sys.argv[-1])
txt = pcb_p.read_text(encoding="utf-8")
if "(filled_polygon" not in txt:
    txt = txt.replace("(polygon (pts (xy 0 0) (xy 10 0) (xy 10 10)))", "(polygon (pts (xy 0 0) (xy 10 0) (xy 10 10)))\\n  (filled_polygon (layer \\"In1.Cu\\") (pts (xy 0 0) (xy 10 0) (xy 10 10)))")
    pcb_p.write_text(txt, encoding="utf-8")
sys.exit(0)
""",
            encoding="utf-8",
        )
        mock_py.chmod(0o755)

        pcb_file = td / "test.kicad_pcb"
        orig_pcb_txt = (
            '(kicad_pcb (version 20241229)\n'
            '  (zone (net_name "GND") (layer "In1.Cu")\n'
            '    (polygon (pts (xy 0 0) (xy 10 0) (xy 10 10)))\n'
            '  )\n'
            ')\n'
        )
        pcb_file.write_text(orig_pcb_txt, encoding="utf-8")

        # save_board=False MUST NOT mutate original pcb_file!
        res_nosave = run_drc_with_refill(
            str(mock_k9), pcb_file, td / "drc1.json", refill_zones=True, save_board=False, kicad_python=str(mock_py)
        )
        nosave_unmutated = pcb_file.read_text(encoding="utf-8") == orig_pcb_txt

        # save_board=True MUST save filled_polygon to pcb_file!
        res_save = run_drc_with_refill(
            str(mock_k9), pcb_file, td / "drc2.json", refill_zones=True, save_board=True, kicad_python=str(mock_py)
        )
        save_filled = "(filled_polygon" in pcb_file.read_text(encoding="utf-8")

        tests.append(
            {
                "name": "kicad9_pcbnew_refill_fallback_isolated_and_save",
                "passed": (
                    res_nosave["ok"] is True
                    and res_nosave["all_track_errors"] is True
                    and res_nosave["refill_method"] == "pcbnew_save_board_skip_settings"
                    and nosave_unmutated is True
                    and res_save["ok"] is True
                    and save_filled is True
                ),
            }
        )

    # 8. Uncaught exception trap in main() -> JSON stdout + exit 4
    import contextlib
    import io

    with tempfile.TemporaryDirectory(prefix="kicad_drc_trap_st_") as td_trap:
        bad_json = Path(td_trap) / "corrupt.json"
        bad_json.write_text("{not valid json", encoding="utf-8")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            trap_rc = main(["--analyze-drc", str(bad_json)])
        trap_parsed = None
        try:
            trap_parsed = json.loads(buf.getvalue())
        except Exception:
            trap_parsed = None
        tests.append(
            {
                "name": "uncaught_exception_trap_json_exit4",
                "passed": (
                    trap_rc == EXIT_VALIDATION_INCOMPLETE
                    and isinstance(trap_parsed, dict)
                    and trap_parsed.get("exit_code") == EXIT_VALIDATION_INCOMPLETE
                    and trap_parsed.get("status") == "VALIDATION_INCOMPLETE"
                ),
                "rc": trap_rc,
            }
        )
        valid = Path(td_trap) / "clean.json"
        valid.write_text(json.dumps(clean), encoding="utf-8")
        for key in DRC_ARRAYS:
            invalid = clean.copy()
            del invalid[key]
            for problem, report in (("missing", invalid), ("nonlist", {**clean, key: {}})):
                bad_json.write_text(json.dumps(report), encoding="utf-8")
                with contextlib.redirect_stdout(io.StringIO()):
                    codes = [main(args) for args in (
                        ["--analyze-drc", str(bad_json)],
                        ["--compare", str(valid), str(bad_json)],
                        ["--compare", str(bad_json), str(valid)],
                    )]
                tests.append({"name": f"{problem}_{key}", "passed": codes == [EXIT_VALIDATION_INCOMPLETE] * 3})

    all_passed = all(t["passed"] for t in tests)
    return (EXIT_PASS if all_passed else EXIT_DESIGN_VIOLATION), {
        "status": "PASS" if all_passed else "FAIL",
        "self_test": True,
        "tests_passed": sum(1 for t in tests if t["passed"]),
        "tests_total": len(tests),
        "tests": tests,
    }


def main(argv: list[str] | None = None) -> int:
    try:
        parser = argparse.ArgumentParser(
            description="Shared KiCad 9/10 DRC capability adapter, saturation guard, and violation diff (v6.0.0)."
        )
        parser.add_argument("--self-test", action="store_true", help="Run built-in self-tests and exit")
        parser.add_argument("--analyze-drc", type=Path, help="Analyze a KiCad DRC JSON file for 199/499 saturation")
        parser.add_argument("--compare", nargs=2, type=Path, metavar=("BASE_JSON", "CAND_JSON"), help="Diff two DRC JSON files")
        parser.add_argument("--probe-cli", type=str, help="Probe KiCad CLI DRC capabilities")
        args = parser.parse_args(argv)

        if args.self_test:
            rc, rep = run_self_test()
            print(json.dumps(rep, indent=2))
            return rc

        if args.probe_cli:
            caps = probe_kicad_drc_capabilities(args.probe_cli, force_refresh=True)
            print(json.dumps(caps, indent=2))
            return EXIT_TOOL_MISSING if caps.get("tool_missing") else (EXIT_PASS if caps.get("ok") else EXIT_VALIDATION_INCOMPLETE)

        if args.analyze_drc:
            if not args.analyze_drc.is_file():
                print(json.dumps({"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_VALIDATION_INCOMPLETE, "error": f"File not found: {args.analyze_drc}"}, indent=2))
                return EXIT_VALIDATION_INCOMPLETE
            data = json.loads(args.analyze_drc.read_text(encoding="utf-8"))
            rep = analyze_drc_report(data)
            print(json.dumps(rep, indent=2))
            return EXIT_PASS

        if args.compare:
            b_p, c_p = args.compare
            if not b_p.is_file() or not c_p.is_file():
                print(json.dumps({"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_VALIDATION_INCOMPLETE, "error": "Baseline or candidate DRC JSON not found"}, indent=2))
                return EXIT_VALIDATION_INCOMPLETE
            b_data = json.loads(b_p.read_text(encoding="utf-8"))
            c_data = json.loads(c_p.read_text(encoding="utf-8"))
            diff = compare_drc_reports(b_data, c_data)
            print(json.dumps(diff, indent=2))
            return EXIT_PASS if diff["no_new_violations"] is True else (EXIT_DESIGN_VIOLATION if diff["no_new_violations"] is False else EXIT_VALIDATION_INCOMPLETE)

        print(json.dumps({"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_VALIDATION_INCOMPLETE, "error": "Specify --self-test, --probe-cli, --analyze-drc, or --compare"}, indent=2))
        return EXIT_VALIDATION_INCOMPLETE
    except SystemExit:
        raise
    except ValueError as exc:
        print(json.dumps({"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_VALIDATION_INCOMPLETE, "error": str(exc)}, indent=2))
        return EXIT_VALIDATION_INCOMPLETE
    except Exception as exc:
        print(
            json.dumps(
                {
                    "status": "VALIDATION_INCOMPLETE",
                    "exit_code": EXIT_VALIDATION_INCOMPLETE,
                    "error": f"Uncaught internal error: {type(exc).__name__}: {exc}",
                },
                indent=2,
            )
        )
        return EXIT_VALIDATION_INCOMPLETE


if __name__ == "__main__":
    sys.exit(main())

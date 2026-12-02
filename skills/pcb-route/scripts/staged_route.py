#!/usr/bin/env python3
"""Atomic staged KiCad PCB autorouting orchestrator & zone refill-and-save gate (v5.0.0).

Orchestrates deterministic multi-stage PCB routing with strict anti-tamper,
anti-churn, and atomic rollback guarantees:

  1. Atomic Backup & Baseline: Snapshots `.kicad_pcb`, `.kicad_pro`, and `.kicad_dru`
     (with SHA-256 digests) and captures baseline KiCad DRC + unconnected net set.
  2. Stage 1 (Critical Nets / Diff Pairs): Invokes KiCadRoutingTools with rule
     escalation strictly disabled (`--escalation off` for low-level `route.py`, or
     `--board-rules --keep-placement --write-fill` for high-level `krt-route`).
     Verifies `.kicad_pro` & `.kicad_dru` SHA-256 invariance after execution; any
     mutation triggers immediate atomic rollback and `exit 5 (UNSOUND_TAMPER)`.
  3. Stage 2 (Bulk Routing): Runs `tracemaker route --relax --si-rules --split-cost 4`
     or `kce pcb dsn` -> `freerouting-cli` (single-thread, 5 passes, fanout/optimizer
     disabled) -> `kce pcb ses`, or `auto` (TraceMaker primary, Freerouting fallback).
  4. Anti-Churn 2-Strike Cutoff: Tracks the exact set of unconnected nets per pass.
     If the non-empty unconnected net set repeats unchanged across 2 consecutive passes,
     routing halts immediately and emits a structured `congestion_report`.
  5. Mandatory Zone Refill & SAVE: Executes `kicad10-python` (`pcbnew.ZONE_FILLER`)
     to refill all copper zones and save filled polygons directly into `.kicad_pcb`.
  6. Post-Route Audit & Atomic Rollback: Runs `kicad10-cli pcb drc`, `check_weird.py`,
     and `tracemaker return-paths --nets '*'`. Automatically rolls back `.kicad_pcb`
     if syntax breaks or DRC/unconnected metrics regress worse than baseline.

Unified Semantic Exit Codes:
    0 = PASS (0 DRC errors, 0 unconnected, 0 fatal copper hygiene artifacts, zones saved)
    1 = TOOL_MISSING (required routing / KiCad / Python binary not found)
    3 = DESIGN_VIOLATION (remaining unconnected nets, DRC errors, hygiene defects, or 2-strike stall)
    4 = VALIDATION_INCOMPLETE (corrupt/unparseable board, timeout, or refill/audit failure)
    5 = UNSOUND_TAMPER (`.kicad_pro` or `.kicad_dru` modified during routing)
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
import time
from collections import Counter
from pathlib import Path
from typing import Any


EXIT_PASS = 0
EXIT_TOOL_MISSING = 1
EXIT_DESIGN_VIOLATION = 3
EXIT_VALIDATION_INCOMPLETE = 4
EXIT_UNSOUND_TAMPER = 5


def sha256_file(path: Path) -> str | None:
    if not path.exists() or not path.is_file():
        return None
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def check_sexpr_balanced(path: Path) -> tuple[bool, str]:
    try:
        text = path.read_text(encoding="utf-8", errors="strict")
    except Exception as exc:
        return False, f"Cannot read PCB as UTF-8: {exc}"
    if "(kicad_pcb" not in text:
        return False, "Missing '(kicad_pcb' header token"
    depth = 0
    in_str = False
    esc = False
    for ch in text:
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
                if depth < 0:
                    return False, "Unbalanced closing parenthesis ')' in .kicad_pcb"
    if in_str:
        return False, "Unterminated string literal in .kicad_pcb"
    if depth != 0:
        return False, f"Unbalanced parentheses in .kicad_pcb (final depth={depth})"
    return True, "ok"


def run_subprocess(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    timeout: int = 300,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str, bool]:
    run_env = os.environ.copy()
    run_env["LC_ALL"] = "C"
    if env:
        run_env.update(env)
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=run_env,
        )
        return proc.returncode, proc.stdout, proc.stderr, False
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return 124, out, f"TIMEOUT after {timeout}s\n{err}", True
    except FileNotFoundError as exc:
        return 127, "", str(exc), False


def resolve_tool(env_var: str, candidates: list[str]) -> str | None:
    override = os.environ.get(env_var, "").strip()
    if override:
        p = Path(override)
        if p.exists():
            return str(p)
        found = shutil.which(override)
        if found:
            return found
        return None
    for cand in candidates:
        found = shutil.which(cand)
        if found:
            return found
    return None


def resolve_krt_script(rel_path: str) -> Path | None:
    env_repo = os.environ.get("KRT_REPO", "").strip()
    bases: list[Path] = []
    if env_repo:
        bases.append(Path(env_repo))
    bases.append(Path.home() / ".local" / "share" / "pcb-tools" / "repos" / "KiCadRoutingTools")
    for base in bases:
        cand = base / rel_path
        if cand.exists():
            return cand
    return None


def _extract_unconnected_net_name(item: dict[str, Any]) -> str:
    # KiCad 9/10 DRC unconnected_items descriptions include "[/NET_NAME]" or net name in items
    for sub in item.get("items", []):
        if isinstance(sub, dict):
            desc = str(sub.get("description", ""))
            m = re.search(r"\[([^\]]+)\]", desc)
            if m:
                return m.group(1).strip()
    desc_top = str(item.get("description", ""))
    m = re.search(r"\[([^\]]+)\]", desc_top)
    if m:
        return m.group(1).strip()
    return f"UNSPECIFIED_OPEN_{item.get('type', 'unknown')}"


def run_kicad_drc(
    kicad_cli: str,
    pcb_path: Path,
    out_json: Path,
    *,
    timeout: int = 180,
) -> dict[str, Any]:
    balanced, reason = check_sexpr_balanced(pcb_path)
    if not balanced:
        return {
            "ok": False,
            "rc": -1,
            "error": reason,
            "drc_errors": None,
            "drc_warnings": None,
            "unconnected_count": None,
            "unconnected_nets": [],
            "per_net_open_counts": {},
        }
    cmd = [
        kicad_cli,
        "pcb",
        "drc",
        "--format",
        "json",
        "--severity-all",
        "--refill-zones",
        "--output",
        str(out_json),
        str(pcb_path),
    ]
    rc, stdout, stderr, timed_out = run_subprocess(cmd, timeout=timeout)
    if timed_out or not out_json.exists():
        return {
            "ok": False,
            "rc": rc,
            "timed_out": timed_out,
            "error": stderr.strip() or stdout.strip() or "DRC did not produce output JSON",
            "drc_errors": None,
            "drc_warnings": None,
            "unconnected_count": None,
            "unconnected_nets": [],
            "per_net_open_counts": {},
        }
    try:
        data = json.loads(out_json.read_text(encoding="utf-8"))
    except Exception as exc:
        return {
            "ok": False,
            "rc": rc,
            "error": f"Failed to parse DRC JSON: {exc}",
            "drc_errors": None,
            "drc_warnings": None,
            "unconnected_count": None,
            "unconnected_nets": [],
            "per_net_open_counts": {},
        }
    violations = data.get("violations", [])
    unconnected = data.get("unconnected_items", [])
    err_cnt = sum(1 for v in violations if isinstance(v, dict) and v.get("severity") == "error")
    warn_cnt = sum(1 for v in violations if isinstance(v, dict) and v.get("severity") == "warning")
    per_net = Counter(_extract_unconnected_net_name(u) for u in unconnected if isinstance(u, dict))
    return {
        "ok": True,
        "rc": rc,
        "drc_errors": err_cnt,
        "drc_warnings": warn_cnt,
        "unconnected_count": len(unconnected),
        "unconnected_nets": sorted(per_net.keys()),
        "per_net_open_counts": dict(sorted(per_net.items())),
        "error_types": dict(
            Counter(v.get("type", "unknown") for v in violations if isinstance(v, dict) and v.get("severity") == "error")
        ),
    }


def parse_check_weird_output(rc: int, stdout: str, stderr: str) -> dict[str, Any]:
    text = f"{stdout}\n{stderr}"
    keys = (
        "stacked-copper",
        "dangling-end",
        "dangling-via",
        "soft-joint",
        "tiny-segment",
        "acute-angle",
        "overlapping-vias",
        "island",
    )
    counts: dict[str, int] = {}
    for line in text.splitlines():
        m = re.search(r"([a-z-]+)\s*[:=]\s*(\d+)", line.lower())
        if m and m.group(1) in keys:
            counts[m.group(1)] = int(m.group(2))
    fatal_keys = ("stacked-copper", "dangling-end", "dangling-via", "soft-joint")
    fatal_total = sum(counts.get(k, 0) for k in fatal_keys)
    parsed = bool(counts) or ("no weird" in text.lower()) or (rc == 0 and bool(text.strip()))
    return {
        "executed": True,
        "rc": rc,
        "parsed": parsed,
        "counts": counts,
        "fatal_count": fatal_total,
        "clean": (rc == 0 and fatal_total == 0 and parsed),
        "output_tail": [ln for ln in text.strip().splitlines()[-6:] if ln.strip()],
    }


def run_check_weird(pcb_path: Path, timeout: int = 120) -> dict[str, Any]:
    override = resolve_tool("PCB_CHECK_WEIRD_CMD", [])
    if override:
        cmd = [override, str(pcb_path)]
    else:
        script = resolve_krt_script("py_router/check_weird.py")
        if not script:
            return {"executed": False, "skipped_reason": "check_weird.py not found", "clean": True}
        py = resolve_tool("PCB_KRT_PYTHON", ["krt-python", "pcb-python", sys.executable]) or sys.executable
        cmd = [py, str(script), str(pcb_path)]
    rc, so, se, timed_out = run_subprocess(cmd, timeout=timeout)
    if timed_out:
        return {"executed": True, "rc": rc, "timed_out": True, "clean": False, "fatal_count": None}
    return parse_check_weird_output(rc, so, se)


def run_return_paths(tracemaker_bin: str | None, pcb_path: Path, timeout: int = 120) -> dict[str, Any]:
    if not tracemaker_bin:
        return {"executed": False, "skipped_reason": "tracemaker not found"}
    cmd = [tracemaker_bin, "return-paths", "--nets", "*", str(pcb_path)]
    rc, so, se, timed_out = run_subprocess(cmd, timeout=timeout)
    text = f"{so}\n{se}"
    detours = [float(x) for x in re.findall(r"detour[=:\s]+([\d.]+)\s*mm", text, re.I)]
    unbridged = len(re.findall(r"unbridged|split\s+without\s+stitch|missing\s+stitches\s+[1-9]", text, re.I))
    return {
        "executed": True,
        "rc": rc,
        "timed_out": timed_out,
        "max_detour_mm": round(max(detours), 3) if detours else 0.0,
        "nets_analyzed": len(detours),
        "unbridged_warnings": unbridged,
        "output_tail": [ln for ln in text.strip().splitlines()[-6:] if ln.strip()],
    }


def refill_and_save_zones(kicad_python: str | None, pcb_path: Path, timeout: int = 120) -> dict[str, Any]:
    text_before = pcb_path.read_text(encoding="utf-8", errors="replace")
    zone_count = len(re.findall(r"\(zone\b", text_before))
    if not kicad_python:
        return {
            "ok": False,
            "tool_missing": True,
            "zone_count": zone_count,
            "error": "kicad10-python / PCB_KICAD_PYTHON not found for mandatory zone refill-and-save",
        }
    py_snippet = (
        "import pcbnew, sys; "
        "b = pcbnew.LoadBoard(sys.argv[1]); "
        "pcbnew.ZONE_FILLER(b).Fill(b.Zones()); "
        "b.Save(sys.argv[1])"
    )
    rc, so, se, timed_out = run_subprocess([kicad_python, "-c", py_snippet, str(pcb_path)], timeout=timeout)
    if timed_out or rc != 0:
        return {
            "ok": False,
            "tool_missing": False,
            "rc": rc,
            "timed_out": timed_out,
            "zone_count": zone_count,
            "error": se.strip() or so.strip() or f"zone refill exited {rc}",
        }
    balanced, reason = check_sexpr_balanced(pcb_path)
    if not balanced:
        return {
            "ok": False,
            "tool_missing": False,
            "rc": rc,
            "zone_count": zone_count,
            "error": f"PCB corrupted after zone refill-and-save: {reason}",
        }
    text_after = pcb_path.read_text(encoding="utf-8", errors="replace")
    filled_count = len(re.findall(r"\(filled_polygon\b", text_after))
    if zone_count > 0 and filled_count == 0:
        return {
            "ok": False,
            "tool_missing": False,
            "rc": rc,
            "zone_count": zone_count,
            "filled_polygons": filled_count,
            "error": f"Board declares {zone_count} zone(s) but 0 filled_polygon entries were saved",
        }
    return {
        "ok": True,
        "rc": rc,
        "zone_count": zone_count,
        "filled_polygons": filled_count,
    }


def _check_pro_dru_invariance(
    pro_path: Path,
    dru_path: Path,
    orig_pro_sha: str | None,
    orig_dru_sha: str | None,
) -> tuple[bool, list[str]]:
    tampered: list[str] = []
    if orig_pro_sha is not None and sha256_file(pro_path) != orig_pro_sha:
        tampered.append(f".kicad_pro SHA-256 mutated ({orig_pro_sha[:12]} -> {str(sha256_file(pro_path))[:12]})")
    if orig_dru_sha is not None and sha256_file(dru_path) != orig_dru_sha:
        tampered.append(f".kicad_dru SHA-256 mutated ({orig_dru_sha[:12]} -> {str(sha256_file(dru_path))[:12]})")
    return (len(tampered) == 0), tampered


def _restore_backups(
    pcb_path: Path,
    pro_path: Path,
    dru_path: Path,
    bak_pcb: Path,
    bak_pro: Path | None,
    bak_dru: Path | None,
) -> None:
    if bak_pcb.exists():
        shutil.copy2(bak_pcb, pcb_path)
    if bak_pro is not None and bak_pro.exists():
        shutil.copy2(bak_pro, pro_path)
    if bak_dru is not None and bak_dru.exists():
        shutil.copy2(bak_dru, dru_path)


def _is_candidate_better(cand: dict[str, Any], best: dict[str, Any]) -> bool:
    if not cand.get("ok"):
        return False
    if not best.get("ok"):
        return True
    c_unc = cand["unconnected_count"]
    b_unc = best["unconnected_count"]
    c_err = cand["drc_errors"]
    b_err = best["drc_errors"]
    # Strictly fewer unconnected items without severe DRC regression
    if c_unc < b_unc and c_err <= b_err:
        return True
    # Equal unconnected items with strictly fewer DRC errors
    if c_unc == b_unc and c_err < b_err:
        return True
    return False


def _is_regression(final_drc: dict[str, Any], base_drc: dict[str, Any]) -> bool:
    if not final_drc.get("ok"):
        return True
    if not base_drc.get("ok"):
        return False
    f_unc = final_drc["unconnected_count"]
    b_unc = base_drc["unconnected_count"]
    f_err = final_drc["drc_errors"]
    b_err = base_drc["drc_errors"]
    if f_unc > b_unc:
        return True
    if f_err > b_err and f_unc >= b_unc:
        return True
    return False


def _run_stage1_critical(
    pcb_path: Path,
    work_dir: Path,
    critical_nets: list[str],
    diff_pairs: list[tuple[str, str]],
    timeout: int,
) -> dict[str, Any]:
    all_nets: list[str] = list(critical_nets)
    for p_net, n_net in diff_pairs:
        if p_net not in all_nets:
            all_nets.append(p_net)
        if n_net not in all_nets:
            all_nets.append(n_net)

    cand_pcb = work_dir / "stage1_critical.kicad_pcb"
    krt_override = resolve_tool("PCB_KRT_CMD", [])
    krt_low_script = resolve_krt_script("py_router/route.py")
    krt_high_bin = resolve_tool("PCB_KRT_ROUTE_BIN", ["krt-route"])

    cmd: list[str] | None = None
    mode = "none"

    if krt_override:
        _, h_out, h_err, _ = run_subprocess([krt_override, "--help"], timeout=15)
        help_txt = f"{h_out}\n{h_err}"
        if "--escalation" in help_txt:
            cmd = [krt_override, str(pcb_path), "--output", str(cand_pcb), "--escalation", "off"]
            if all_nets:
                cmd.extend(["--nets", *all_nets])
            mode = "override-escalation-off"
        else:
            cmd = [krt_override, str(pcb_path), str(cand_pcb), "--board-rules", "--keep-placement"]
            mode = "override-board-rules"
    elif krt_low_script is not None:
        krt_py = resolve_tool("PCB_KRT_PYTHON", ["krt-python", "pcb-python", sys.executable]) or sys.executable
        cmd = [krt_py, str(krt_low_script), str(pcb_path), "--output", str(cand_pcb), "--escalation", "off"]
        if all_nets:
            cmd.extend(["--nets", *all_nets])
        mode = "krt-low-level-escalation-off"
    elif krt_high_bin:
        _, h_out, h_err, _ = run_subprocess([krt_high_bin, "--help"], timeout=15)
        help_txt = f"{h_out}\n{h_err}"
        if "--escalation" in help_txt:
            cmd = [krt_high_bin, str(pcb_path), "--output", str(cand_pcb), "--escalation", "off"]
            if all_nets:
                cmd.extend(["--nets", *all_nets])
            mode = "krt-route-escalation-off"
        else:
            cmd = [krt_high_bin, str(pcb_path), str(cand_pcb), "--board-rules", "--keep-placement"]
            mode = "krt-route-board-rules"

    if cmd is None:
        return {"executed": False, "tool_missing": True, "error": "krt-route / KiCadRoutingTools not found"}

    # Safety invariant: NEVER pass --escalation fab
    for idx, tok in enumerate(cmd):
        if tok == "--escalation" and idx + 1 < len(cmd) and cmd[idx + 1] != "off":
            raise RuntimeError("Forbidden --escalation value; only '--escalation off' is permitted")

    t0 = time.monotonic()
    rc, so, se, timed_out = run_subprocess(cmd, cwd=pcb_path.parent, timeout=timeout)
    elapsed = round(time.monotonic() - t0, 2)
    return {
        "executed": True,
        "tool_missing": False,
        "mode": mode,
        "cmd": cmd,
        "rc": rc,
        "timed_out": timed_out,
        "elapsed_s": elapsed,
        "candidate_exists": cand_pcb.exists(),
        "candidate_path": str(cand_pcb),
        "stderr_tail": se.strip().splitlines()[-4:] if se.strip() else [],
    }


def _validate_dsn_classes(dsn_path: Path) -> tuple[bool, list[str]]:
    bad: list[str] = []
    for lineno, line in enumerate(dsn_path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        m = re.match(r"^\s*\(class\s+(.+)$", line)
        if m:
            rest = m.group(1).strip()
            if rest.startswith('"'):
                # Quoted class name with internal whitespace breaks some Freerouting builds
                q = re.match(r'^"([^"]*)"', rest)
                if q and re.search(r"\s", q.group(1)):
                    bad.append(f"line {lineno}: class name contains whitespace: {q.group(1)!r}")
    return (len(bad) == 0), bad


def _run_bulk_tracemaker(
    tracemaker_bin: str,
    pcb_path: Path,
    cand_pcb: Path,
    seed: int,
    timeout: int,
) -> dict[str, Any]:
    cmd = [
        tracemaker_bin,
        "route",
        str(pcb_path),
        "--output",
        str(cand_pcb),
        "--relax",
        "--si-rules",
        "--split-cost",
        "4",
        "--seed",
        str(seed),
        "--time",
        str(max(10, timeout - 10)),
    ]
    t0 = time.monotonic()
    rc, so, se, timed_out = run_subprocess(cmd, cwd=pcb_path.parent, timeout=timeout)
    return {
        "router": "tracemaker",
        "seed": seed,
        "cmd": cmd,
        "rc": rc,
        "timed_out": timed_out,
        "elapsed_s": round(time.monotonic() - t0, 2),
        "candidate_exists": cand_pcb.exists(),
        "stderr_tail": se.strip().splitlines()[-4:] if se.strip() else [],
    }


def _run_bulk_freerouting(
    kce_bin: str,
    freerouting_bin: str,
    pcb_path: Path,
    cand_pcb: Path,
    work_dir: Path,
    timeout: int,
) -> dict[str, Any]:
    dsn_path = work_dir / "board.dsn"
    ses_path = work_dir / "board.ses"
    t0 = time.monotonic()

    rc_dsn, so_dsn, se_dsn, to_dsn = run_subprocess(
        [kce_bin, "pcb", "dsn", "-o", str(dsn_path)],
        cwd=pcb_path.parent,
        timeout=min(90, timeout),
    )
    if to_dsn or rc_dsn != 0 or not dsn_path.exists():
        return {
            "router": "freerouting",
            "stage": "kce_dsn",
            "rc": rc_dsn,
            "timed_out": to_dsn,
            "elapsed_s": round(time.monotonic() - t0, 2),
            "candidate_exists": False,
            "error": se_dsn.strip() or so_dsn.strip() or "kce pcb dsn failed",
        }
    ok_cls, bad_cls = _validate_dsn_classes(dsn_path)
    if not ok_cls:
        return {
            "router": "freerouting",
            "stage": "dsn_preflight",
            "rc": 3,
            "elapsed_s": round(time.monotonic() - t0, 2),
            "candidate_exists": False,
            "error": f"Invalid DSN class tokens: {bad_cls}",
        }

    fr_cmd = [
        freerouting_bin,
        "-de",
        str(dsn_path),
        "-do",
        str(ses_path),
        "--router.max_threads=1",
        "--router.autorouter.max_passes=5",
        "--router.fanout.enabled=false",
        "--router.optimizer.enabled=false",
    ]
    rc_fr, so_fr, se_fr, to_fr = run_subprocess(fr_cmd, cwd=work_dir, timeout=timeout)
    if to_fr or not ses_path.exists():
        return {
            "router": "freerouting",
            "stage": "freerouting_cli",
            "cmd": fr_cmd,
            "rc": rc_fr,
            "timed_out": to_fr,
            "elapsed_s": round(time.monotonic() - t0, 2),
            "candidate_exists": False,
            "error": se_fr.strip() or so_fr.strip() or "freerouting-cli did not emit SES",
        }

    # Import SES into an isolated copy of the board directory to avoid mutating live board prematurely
    iso_dir = work_dir / "ses_import"
    if iso_dir.exists():
        shutil.rmtree(iso_dir)
    iso_dir.mkdir(parents=True, exist_ok=True)
    iso_pcb = iso_dir / pcb_path.name
    shutil.copy2(pcb_path, iso_pcb)
    for ext in (".kicad_pro", ".kicad_dru"):
        sib = pcb_path.with_suffix(ext)
        if sib.exists():
            shutil.copy2(sib, iso_dir / sib.name)

    rc_ses, so_ses, se_ses, to_ses = run_subprocess(
        [kce_bin, "pcb", "ses", str(ses_path)],
        cwd=iso_dir,
        timeout=min(90, timeout),
    )
    if not to_ses and rc_ses == 0 and iso_pcb.exists():
        shutil.copy2(iso_pcb, cand_pcb)

    return {
        "router": "freerouting",
        "stage": "complete",
        "cmd": fr_cmd,
        "rc": rc_ses if rc_ses != 0 else rc_fr,
        "timed_out": to_ses,
        "elapsed_s": round(time.monotonic() - t0, 2),
        "candidate_exists": cand_pcb.exists(),
        "stderr_tail": (se_ses or se_fr).strip().splitlines()[-4:],
    }


def run_staged_route(
    pcb_path: Path,
    *,
    critical_nets: list[str],
    diff_pairs: list[tuple[str, str]],
    router: str = "auto",
    max_passes: int = 2,
    timeout: int = 300,
) -> tuple[int, dict[str, Any]]:
    t_start = time.monotonic()
    pcb_path = pcb_path.resolve()
    if not pcb_path.exists():
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "error": f"PCB file not found: {pcb_path}",
        }

    kicad_cli = resolve_tool("PCB_KICAD_CLI", ["kicad10-cli", "kicad-cli"])
    kicad_py = resolve_tool("PCB_KICAD_PYTHON", ["kicad10-python", "kicad-python"])
    tracemaker_bin = resolve_tool("PCB_TRACEMAKER_CMD", ["tracemaker"])
    kce_bin = resolve_tool("PCB_KCE_CMD", ["kce"])
    freerouting_bin = resolve_tool("PCB_FREEROUTING_CMD", ["freerouting-cli"])

    if not kicad_cli:
        return EXIT_TOOL_MISSING, {
            "status": "TOOL_MISSING",
            "exit_code": EXIT_TOOL_MISSING,
            "error": "Required kicad10-cli / kicad-cli executable not found in PATH",
        }
    if router == "tracemaker" and not tracemaker_bin:
        return EXIT_TOOL_MISSING, {
            "status": "TOOL_MISSING",
            "exit_code": EXIT_TOOL_MISSING,
            "error": "Requested router 'tracemaker' not found in PATH",
        }
    if router == "freerouting" and not (kce_bin and freerouting_bin):
        return EXIT_TOOL_MISSING, {
            "status": "TOOL_MISSING",
            "exit_code": EXIT_TOOL_MISSING,
            "error": "Requested router 'freerouting' requires both 'kce' and 'freerouting-cli'",
        }
    if router == "auto" and not tracemaker_bin and not (kce_bin and freerouting_bin):
        return EXIT_TOOL_MISSING, {
            "status": "TOOL_MISSING",
            "exit_code": EXIT_TOOL_MISSING,
            "error": "No bulk router found (need tracemaker or kce + freerouting-cli)",
        }

    pro_path = pcb_path.with_suffix(".kicad_pro")
    dru_path = pcb_path.with_suffix(".kicad_dru")
    orig_pcb_sha = sha256_file(pcb_path)
    orig_pro_sha = sha256_file(pro_path)
    orig_dru_sha = sha256_file(dru_path)

    report: dict[str, Any] = {
        "status": "VALIDATION_INCOMPLETE",
        "exit_code": EXIT_VALIDATION_INCOMPLETE,
        "pcb": str(pcb_path),
        "router_policy": router,
        "max_passes": max_passes,
        "timeout_s": timeout,
        "backup": {
            "pcb_sha256_before": orig_pcb_sha,
            "pro_sha256_before": orig_pro_sha,
            "dru_sha256_before": orig_dru_sha,
        },
        "rolled_back": False,
        "tamper_detected": False,
        "two_strike_triggered": False,
        "congestion_report": None,
        "stages": {},
    }

    with tempfile.TemporaryDirectory(prefix="staged_route_") as td_str:
        work_dir = Path(td_str)
        bak_pcb = work_dir / "backup.kicad_pcb"
        bak_pro = work_dir / "backup.kicad_pro" if pro_path.exists() else None
        bak_dru = work_dir / "backup.kicad_dru" if dru_path.exists() else None
        shutil.copy2(pcb_path, bak_pcb)
        if bak_pro:
            shutil.copy2(pro_path, bak_pro)
        if bak_dru:
            shutil.copy2(dru_path, bak_dru)

        # Baseline DRC
        base_drc = run_kicad_drc(kicad_cli, pcb_path, work_dir / "drc_baseline.json", timeout=min(180, timeout))
        report["baseline_drc"] = base_drc
        if not base_drc["ok"]:
            report["error"] = f"Baseline PCB failed KiCad DRC/parse: {base_drc.get('error')}"
            return EXIT_VALIDATION_INCOMPLETE, report

        best_drc = dict(base_drc)
        best_pcb_snap = work_dir / "best.kicad_pcb"
        shutil.copy2(pcb_path, best_pcb_snap)

        # Stage 1: Critical nets & diff pairs via KRT (--escalation off)
        if critical_nets or diff_pairs:
            s1 = _run_stage1_critical(pcb_path, work_dir, critical_nets, diff_pairs, timeout=timeout)
            report["stages"]["stage1_critical"] = s1
            if s1.get("tool_missing"):
                report["status"] = "TOOL_MISSING"
                report["exit_code"] = EXIT_TOOL_MISSING
                report["error"] = s1["error"]
                return EXIT_TOOL_MISSING, report

            # Immediate .kicad_pro / .kicad_dru anti-tamper check
            ok_inv, tamper_reasons = _check_pro_dru_invariance(pro_path, dru_path, orig_pro_sha, orig_dru_sha)
            if not ok_inv:
                _restore_backups(pcb_path, pro_path, dru_path, bak_pcb, bak_pro, bak_dru)
                report["rolled_back"] = True
                report["tamper_detected"] = True
                report["tamper_reasons"] = tamper_reasons
                report["status"] = "UNSOUND_TAMPER"
                report["exit_code"] = EXIT_UNSOUND_TAMPER
                report["elapsed_s"] = round(time.monotonic() - t_start, 2)
                return EXIT_UNSOUND_TAMPER, report

            if s1.get("candidate_exists"):
                cand_p = Path(s1["candidate_path"])
                s1_drc = run_kicad_drc(kicad_cli, cand_p, work_dir / "drc_stage1.json", timeout=min(180, timeout))
                s1["drc"] = s1_drc
                if s1_drc["ok"] and not _is_regression(s1_drc, best_drc):
                    shutil.copy2(cand_p, best_pcb_snap)
                    shutil.copy2(cand_p, pcb_path)
                    best_drc = s1_drc
                    s1["accepted"] = True
                else:
                    s1["accepted"] = False

        # Stage 2: Bulk routing with Anti-Churn 2-Strike Cutoff
        pass_history: list[dict[str, Any]] = []
        prev_unc_set: frozenset[str] | None = None
        consecutive_same_unc = 0
        last_drc_for_congestion = best_drc
        any_pass_corrupt = False

        for pass_idx in range(1, max(1, max_passes) + 1):
            if best_drc["ok"] and best_drc["unconnected_count"] == 0 and best_drc["drc_errors"] == 0:
                break

            cand_pcb = work_dir / f"pass_{pass_idx}.kicad_pcb"
            use_router = router
            if router == "auto":
                if tracemaker_bin and (pass_idx == 1 or not (kce_bin and freerouting_bin)):
                    use_router = "tracemaker"
                elif kce_bin and freerouting_bin and pass_idx >= 2:
                    use_router = "freerouting"
                else:
                    use_router = "tracemaker"

            if use_router == "tracemaker":
                assert tracemaker_bin is not None
                p_info = _run_bulk_tracemaker(tracemaker_bin, best_pcb_snap, cand_pcb, seed=pass_idx, timeout=timeout)
            else:
                assert kce_bin is not None and freerouting_bin is not None
                p_dir = work_dir / f"fr_pass_{pass_idx}"
                p_dir.mkdir(parents=True, exist_ok=True)
                p_info = _run_bulk_freerouting(kce_bin, freerouting_bin, best_pcb_snap, cand_pcb, p_dir, timeout=timeout)

            # Anti-tamper check after every bulk pass
            ok_inv, tamper_reasons = _check_pro_dru_invariance(pro_path, dru_path, orig_pro_sha, orig_dru_sha)
            if not ok_inv:
                _restore_backups(pcb_path, pro_path, dru_path, bak_pcb, bak_pro, bak_dru)
                report["rolled_back"] = True
                report["tamper_detected"] = True
                report["tamper_reasons"] = tamper_reasons
                report["stages"]["stage2_bulk_passes"] = pass_history + [p_info]
                report["status"] = "UNSOUND_TAMPER"
                report["exit_code"] = EXIT_UNSOUND_TAMPER
                report["elapsed_s"] = round(time.monotonic() - t_start, 2)
                return EXIT_UNSOUND_TAMPER, report

            if p_info.get("candidate_exists"):
                p_drc = run_kicad_drc(kicad_cli, cand_pcb, work_dir / f"drc_pass_{pass_idx}.json", timeout=min(180, timeout))
                p_info["drc"] = p_drc
                if not p_drc["ok"]:
                    any_pass_corrupt = True
                    p_info["accepted"] = False
                else:
                    last_drc_for_congestion = p_drc
                    if _is_candidate_better(p_drc, best_drc):
                        shutil.copy2(cand_pcb, best_pcb_snap)
                        shutil.copy2(cand_pcb, pcb_path)
                        best_drc = p_drc
                        p_info["accepted"] = True
                    else:
                        p_info["accepted"] = False

                    cur_set = frozenset(p_drc["unconnected_nets"])
                    if cur_set:
                        if prev_unc_set is not None and cur_set == prev_unc_set:
                            consecutive_same_unc += 1
                        else:
                            consecutive_same_unc = 1
                        prev_unc_set = cur_set
                    else:
                        consecutive_same_unc = 0
                        prev_unc_set = cur_set
            else:
                p_info["accepted"] = False

            pass_history.append(p_info)

            # Anti-churn 2-strike cutoff: identical non-empty unconnected net set across 2 consecutive passes
            if consecutive_same_unc >= 2 and prev_unc_set:
                report["two_strike_triggered"] = True
                report["congestion_report"] = {
                    "reason": "Identical non-empty unconnected net set persisted across 2 consecutive routing passes",
                    "stalled_after_pass": pass_idx,
                    "stalled_unconnected_nets": sorted(prev_unc_set),
                    "unconnected_item_count": last_drc_for_congestion.get("unconnected_count"),
                    "per_net_open_counts": last_drc_for_congestion.get("per_net_open_counts", {}),
                    "recommended_actions": [
                        "Stop re-seeding the autorouter; inspect local fanout and pin-escape capacity around stalled nets.",
                        "Nudge or rotate adjacent passives, verify via/clearance netclass sizing, or add escape channels before retrying.",
                    ],
                }
                break

        report["stages"]["stage2_bulk_passes"] = pass_history

        # Stage 3: Mandatory Zone Refill & SAVE (pcbnew.ZONE_FILLER)
        refill_res = refill_and_save_zones(kicad_py, pcb_path, timeout=min(180, timeout))
        report["stages"]["stage3_zone_refill_save"] = refill_res
        if refill_res.get("tool_missing"):
            _restore_backups(pcb_path, pro_path, dru_path, bak_pcb, bak_pro, bak_dru)
            report["rolled_back"] = True
            report["status"] = "TOOL_MISSING"
            report["exit_code"] = EXIT_TOOL_MISSING
            report["error"] = refill_res["error"]
            report["elapsed_s"] = round(time.monotonic() - t_start, 2)
            return EXIT_TOOL_MISSING, report
        if not refill_res.get("ok"):
            _restore_backups(pcb_path, pro_path, dru_path, bak_pcb, bak_pro, bak_dru)
            report["rolled_back"] = True
            report["status"] = "VALIDATION_INCOMPLETE"
            report["exit_code"] = EXIT_VALIDATION_INCOMPLETE
            report["error"] = f"Zone refill-and-save failed (rolled back): {refill_res.get('error')}"
            report["elapsed_s"] = round(time.monotonic() - t_start, 2)
            return EXIT_VALIDATION_INCOMPLETE, report

        # Stage 4: Final Post-Route Audit (DRC + check_weird + return-paths + regression rollback)
        ok_inv, tamper_reasons = _check_pro_dru_invariance(pro_path, dru_path, orig_pro_sha, orig_dru_sha)
        if not ok_inv:
            _restore_backups(pcb_path, pro_path, dru_path, bak_pcb, bak_pro, bak_dru)
            report["rolled_back"] = True
            report["tamper_detected"] = True
            report["tamper_reasons"] = tamper_reasons
            report["status"] = "UNSOUND_TAMPER"
            report["exit_code"] = EXIT_UNSOUND_TAMPER
            report["elapsed_s"] = round(time.monotonic() - t_start, 2)
            return EXIT_UNSOUND_TAMPER, report

        final_drc = run_kicad_drc(kicad_cli, pcb_path, work_dir / "drc_final.json", timeout=min(180, timeout))
        cw_res = run_check_weird(pcb_path, timeout=min(120, timeout))
        rp_res = run_return_paths(tracemaker_bin, pcb_path, timeout=min(120, timeout))
        report["stages"]["stage4_audit"] = {
            "drc": final_drc,
            "check_weird": cw_res,
            "return_paths": rp_res,
        }

        if not final_drc["ok"]:
            _restore_backups(pcb_path, pro_path, dru_path, bak_pcb, bak_pro, bak_dru)
            report["rolled_back"] = True
            report["status"] = "VALIDATION_INCOMPLETE"
            report["exit_code"] = EXIT_VALIDATION_INCOMPLETE
            report["error"] = f"Post-route KiCad reload/DRC failed (rolled back): {final_drc.get('error')}"
            report["elapsed_s"] = round(time.monotonic() - t_start, 2)
            return EXIT_VALIDATION_INCOMPLETE, report

        if _is_regression(final_drc, base_drc):
            _restore_backups(pcb_path, pro_path, dru_path, bak_pcb, bak_pro, bak_dru)
            report["rolled_back"] = True
            report["rollback_reason"] = (
                f"Post-route metrics regressed vs baseline "
                f"(errors {base_drc['drc_errors']}->{final_drc['drc_errors']}, "
                f"unconnected {base_drc['unconnected_count']}->{final_drc['unconnected_count']})"
            )
            report["status"] = "DESIGN_VIOLATION"
            report["exit_code"] = EXIT_DESIGN_VIOLATION
            report["elapsed_s"] = round(time.monotonic() - t_start, 2)
            return EXIT_DESIGN_VIOLATION, report

        # Decide final exit code
        if any_pass_corrupt and not any(p.get("accepted") for p in pass_history) and best_drc["unconnected_count"] > 0:
            _restore_backups(pcb_path, pro_path, dru_path, bak_pcb, bak_pro, bak_dru)
            report["rolled_back"] = True
            report["status"] = "VALIDATION_INCOMPLETE"
            report["exit_code"] = EXIT_VALIDATION_INCOMPLETE
            report["error"] = "Router produced syntactically corrupt PCB candidate(s); rolled back to baseline"
            report["elapsed_s"] = round(time.monotonic() - t_start, 2)
            return EXIT_VALIDATION_INCOMPLETE, report

        has_design_violation = (
            final_drc["drc_errors"] > 0
            or final_drc["unconnected_count"] > 0
            or report["two_strike_triggered"]
            or (cw_res.get("executed") and not cw_res.get("clean", False))
        )

        report["backup"]["pcb_sha256_after"] = sha256_file(pcb_path)
        report["backup"]["pro_sha256_after"] = sha256_file(pro_path)
        report["elapsed_s"] = round(time.monotonic() - t_start, 2)

        if has_design_violation:
            report["status"] = "DESIGN_VIOLATION"
            report["exit_code"] = EXIT_DESIGN_VIOLATION
            return EXIT_DESIGN_VIOLATION, report

        report["status"] = "PASS"
        report["exit_code"] = EXIT_PASS
        return EXIT_PASS, report


# ---------------------------------------------------------------------------
# Self-test harness (synthetic mini KiCad project + isolated mock CLIs)
# ---------------------------------------------------------------------------

def _write_exec(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _mini_pcb(routed: bool = False, filled: bool = False) -> str:
    seg = '  (segment (start 10 10) (end 20 10) (width 0.25) (layer "F.Cu") (net 1))\n' if routed else ""
    fp_poly = '    (filled_polygon (layer "In1.Cu") (pts (xy 0 0) (xy 30 0) (xy 30 20) (xy 0 20)))\n' if filled else ""
    return (
        '(kicad_pcb (version 20241229) (generator "pcbnew")\n'
        '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" signal) (31 "B.Cu" signal))\n'
        '  (net 0 "")\n'
        '  (net 1 "SIG_A")\n'
        '  (net 2 "GND")\n'
        f"{seg}"
        '  (zone (net 2) (net_name "GND") (layer "In1.Cu")\n'
        '    (polygon (pts (xy 0 0) (xy 30 0) (xy 30 20) (xy 0 20)))\n'
        f"{fp_poly}"
        "  )\n"
        ")\n"
    )


def run_self_test() -> tuple[int, dict[str, Any]]:
    tests: list[dict[str, Any]] = []
    orig_env = dict(os.environ)

    try:
        with tempfile.TemporaryDirectory(prefix="staged_route_selftest_") as td_str:
            td = Path(td_str)
            bin_dir = td / "bin"
            bin_dir.mkdir()

            # Mock kicad-cli: reads special marker comments in PCB to report DRC errors/unconnected
            mock_kicad = bin_dir / "mock_kicad_cli"
            _write_exec(
                mock_kicad,
                f"""#!{sys.executable}
import json, re, sys
from pathlib import Path
args = sys.argv[1:]
out = Path(args[args.index("--output") + 1])
pcb = Path(args[-1]).read_text(encoding="utf-8")
if "(kicad_pcb" not in pcb or pcb.count("(") != pcb.count(")"):
    sys.stderr.write("Parse error\\n")
    sys.exit(2)
m_err = re.search(r"MOCK_DRC_ERRORS=(\\d+)", pcb)
drc_errs = int(m_err.group(1)) if m_err else 0
m_unc = re.search(r"MOCK_UNCONNECTED=([A-Za-z0-9_,/-]*)", pcb)
unc_nets = [x for x in m_unc.group(1).split(",") if x] if m_unc else ([] if "(segment " in pcb else ["SIG_A"])
data = {{
    "violations": [{{"severity": "error", "type": "clearance"}} for _ in range(drc_errs)],
    "unconnected_items": [{{"type": "unconnected_items", "items": [{{"description": f"Pad 1 [{{n}}] of U1"}}]}} for n in unc_nets],
}}
out.write_text(json.dumps(data), encoding="utf-8")
sys.exit(0)
""",
            )

            # Mock kicad-python: injects filled_polygon into zone on Save
            mock_kpy = bin_dir / "mock_kicad_py"
            _write_exec(
                mock_kpy,
                f"""#!{sys.executable}
import sys
from pathlib import Path
pcb_path = Path(sys.argv[-1])
txt = pcb_path.read_text(encoding="utf-8")
if "(zone " in txt and "(filled_polygon" not in txt:
    txt = txt.replace(
        "(polygon (pts (xy 0 0) (xy 30 0) (xy 30 20) (xy 0 20)))",
        "(polygon (pts (xy 0 0) (xy 30 0) (xy 30 20) (xy 0 20)))\\n    (filled_polygon (layer \\"In1.Cu\\") (pts (xy 0 0) (xy 30 0) (xy 30 20) (xy 0 20)))"
    )
    pcb_path.write_text(txt, encoding="utf-8")
sys.exit(0)
""",
            )

            # Mock check_weird: clean
            mock_cw = bin_dir / "mock_check_weird"
            _write_exec(
                mock_cw,
                f"""#!{sys.executable}
print("stacked-copper: 0\\ndangling-end: 0\\ndangling-via: 0\\nsoft-joint: 0")
""",
            )

            # Mock KRT (clean): verifies --escalation off is passed
            mock_krt_ok = bin_dir / "mock_krt_ok"
            _write_exec(
                mock_krt_ok,
                f"""#!{sys.executable}
import shutil, sys
args = sys.argv[1:]
if "--help" in args:
    print("usage: route.py [--output OUT] [--escalation {{off,board,fab}}] [--nets ...]")
    sys.exit(0)
assert "--escalation" in args and args[args.index("--escalation") + 1] == "off", f"Bad escalation args: {{args}}"
in_pcb = args[0]
out_pcb = args[args.index("--output") + 1]
shutil.copy2(in_pcb, out_pcb)
sys.exit(0)
""",
            )

            # Mock KRT (tamper): mutates sibling .kicad_pro!
            mock_krt_tamper = bin_dir / "mock_krt_tamper"
            _write_exec(
                mock_krt_tamper,
                f"""#!{sys.executable}
import shutil, sys
from pathlib import Path
args = sys.argv[1:]
if "--help" in args:
    print("usage: route.py [--output OUT] [--escalation {{off,board,fab}}] [--nets ...]")
    sys.exit(0)
in_pcb = Path(args[0])
out_pcb = Path(args[args.index("--output") + 1])
shutil.copy2(in_pcb, out_pcb)
pro = in_pcb.with_suffix(".kicad_pro")
pro.write_text(pro.read_text() + "\\n// TAMPERED_BY_ROUTER\\n", encoding="utf-8")
sys.exit(0)
""",
            )

            # Mock tracemaker (clean): routes SIG_A and handles return-paths
            mock_tm_ok = bin_dir / "mock_tm_ok"
            _write_exec(
                mock_tm_ok,
                f"""#!{sys.executable}
import sys
from pathlib import Path
args = sys.argv[1:]
if args and args[0] == "return-paths":
    print("SIG_A F.Cu over In1.Cu 10.0 mm voids 0 detour 0.00 mm missing stitches 0")
    sys.exit(0)
in_pcb = Path(args[1])
out_pcb = Path(args[args.index("--output") + 1])
txt = in_pcb.read_text(encoding="utf-8")
if "(segment " not in txt:
    txt = txt.replace('  (zone ', '  (segment (start 10 10) (end 20 10) (width 0.25) (layer "F.Cu") (net 1))\\n  (zone ')
out_pcb.write_text(txt, encoding="utf-8")
sys.exit(0)
""",
            )

            # Mock tracemaker (2-strike stall): always emits identical 2 open nets
            mock_tm_stall = bin_dir / "mock_tm_stall"
            _write_exec(
                mock_tm_stall,
                f"""#!{sys.executable}
import re, sys
from pathlib import Path
args = sys.argv[1:]
if args and args[0] == "return-paths":
    print("NET_A detour 1.00 mm")
    sys.exit(0)
in_pcb = Path(args[1])
out_pcb = Path(args[args.index("--output") + 1])
txt = in_pcb.read_text(encoding="utf-8")
if "MOCK_UNCONNECTED=" in txt:
    txt = re.sub(r"MOCK_UNCONNECTED=[A-Za-z0-9_,/-]*", "MOCK_UNCONNECTED=NET_A,NET_B", txt)
else:
    txt = txt.replace('(kicad_pcb ', '(kicad_pcb ; MOCK_UNCONNECTED=NET_A,NET_B\\n ')
out_pcb.write_text(txt, encoding="utf-8")
sys.exit(0)
""",
            )

            # Mock tracemaker (corrupt): writes unbalanced S-expression
            mock_tm_corrupt = bin_dir / "mock_tm_corrupt"
            _write_exec(
                mock_tm_corrupt,
                f"""#!{sys.executable}
import sys
from pathlib import Path
args = sys.argv[1:]
if args and args[0] == "return-paths":
    sys.exit(0)
out_pcb = Path(args[args.index("--output") + 1])
out_pcb.write_text("(kicad_pcb (broken_unclosed_paren", encoding="utf-8")
sys.exit(0)
""",
            )

            os.environ["PCB_KICAD_CLI"] = str(mock_kicad)
            os.environ["PCB_KICAD_PYTHON"] = str(mock_kpy)
            os.environ["PCB_CHECK_WEIRD_CMD"] = str(mock_cw)

            # Test 1: Happy path (PASS + zone filled & saved + .kicad_pro invariant)
            t1_dir = td / "t1_pass"
            t1_dir.mkdir()
            pcb1 = t1_dir / "board.kicad_pcb"
            pro1 = t1_dir / "board.kicad_pro"
            pcb1.write_text(_mini_pcb(routed=False, filled=False), encoding="utf-8")
            pro1.write_text('{"board":{"design_settings":{"rules":{}}}}', encoding="utf-8")
            pro1_sha = sha256_file(pro1)
            os.environ["PCB_KRT_CMD"] = str(mock_krt_ok)
            os.environ["PCB_TRACEMAKER_CMD"] = str(mock_tm_ok)
            rc1, rep1 = run_staged_route(
                pcb1, critical_nets=["SIG_A"], diff_pairs=[], router="tracemaker", max_passes=2, timeout=60
            )
            t1_ok = (
                rc1 == EXIT_PASS
                and rep1["status"] == "PASS"
                and "(filled_polygon" in pcb1.read_text(encoding="utf-8")
                and sha256_file(pro1) == pro1_sha
                and rep1["stages"]["stage1_critical"]["mode"] == "override-escalation-off"
            )
            tests.append({"name": "happy_path_zone_refill_and_save", "passed": t1_ok, "rc": rc1})

            # Test 2: .kicad_pro tamper detection -> exit 5 + full rollback
            t2_dir = td / "t2_tamper"
            t2_dir.mkdir()
            pcb2 = t2_dir / "board.kicad_pcb"
            pro2 = t2_dir / "board.kicad_pro"
            pcb2.write_text(_mini_pcb(routed=False, filled=False), encoding="utf-8")
            pro2.write_text('{"board":{"design_settings":{"rules":{"min_clearance":0.15}}}}', encoding="utf-8")
            pcb2_sha = sha256_file(pcb2)
            pro2_sha = sha256_file(pro2)
            os.environ["PCB_KRT_CMD"] = str(mock_krt_tamper)
            rc2, rep2 = run_staged_route(
                pcb2, critical_nets=["SIG_A"], diff_pairs=[], router="tracemaker", max_passes=2, timeout=60
            )
            t2_ok = (
                rc2 == EXIT_UNSOUND_TAMPER
                and rep2["status"] == "UNSOUND_TAMPER"
                and rep2["rolled_back"] is True
                and rep2["tamper_detected"] is True
                and sha256_file(pcb2) == pcb2_sha
                and sha256_file(pro2) == pro2_sha
            )
            tests.append({"name": "kicad_pro_tamper_exit5_and_rollback", "passed": t2_ok, "rc": rc2})

            # Test 3: Anti-churn 2-strike cutoff (halts at pass 2 even when max_passes=5)
            t3_dir = td / "t3_twostrike"
            t3_dir.mkdir()
            pcb3 = t3_dir / "board.kicad_pcb"
            pro3 = t3_dir / "board.kicad_pro"
            pcb3.write_text(_mini_pcb(routed=False, filled=False).replace("(kicad_pcb ", "(kicad_pcb ; MOCK_UNCONNECTED=NET_A,NET_B,NET_C\n "), encoding="utf-8")
            pro3.write_text('{"board":{}}', encoding="utf-8")
            os.environ["PCB_TRACEMAKER_CMD"] = str(mock_tm_stall)
            rc3, rep3 = run_staged_route(
                pcb3, critical_nets=[], diff_pairs=[], router="tracemaker", max_passes=5, timeout=60
            )
            passes_run = len(rep3["stages"].get("stage2_bulk_passes", []))
            t3_ok = (
                rc3 == EXIT_DESIGN_VIOLATION
                and rep3["two_strike_triggered"] is True
                and passes_run == 2
                and rep3["congestion_report"] is not None
                and rep3["congestion_report"]["stalled_unconnected_nets"] == ["NET_A", "NET_B"]
            )
            tests.append({"name": "anti_churn_two_strike_cutoff", "passed": t3_ok, "rc": rc3, "passes_run": passes_run})

            # Test 4: Corrupt router output -> atomic rollback to original PCB byte-for-byte
            t4_dir = td / "t4_corrupt_rollback"
            t4_dir.mkdir()
            pcb4 = t4_dir / "board.kicad_pcb"
            pro4 = t4_dir / "board.kicad_pro"
            pcb4.write_text(_mini_pcb(routed=False, filled=False), encoding="utf-8")
            pro4.write_text('{"board":{}}', encoding="utf-8")
            pcb4_sha = sha256_file(pcb4)
            os.environ["PCB_TRACEMAKER_CMD"] = str(mock_tm_corrupt)
            rc4, rep4 = run_staged_route(
                pcb4, critical_nets=[], diff_pairs=[], router="tracemaker", max_passes=1, timeout=60
            )
            t4_ok = (
                rc4 == EXIT_VALIDATION_INCOMPLETE
                and rep4["rolled_back"] is True
                and sha256_file(pcb4) == pcb4_sha
            )
            tests.append({"name": "corrupt_output_atomic_rollback", "passed": t4_ok, "rc": rc4})
    finally:
        os.environ.clear()
        os.environ.update(orig_env)

    all_passed = all(t["passed"] for t in tests)
    return (EXIT_PASS if all_passed else EXIT_DESIGN_VIOLATION), {
        "status": "PASS" if all_passed else "FAIL",
        "self_test": True,
        "tests_passed": sum(1 for t in tests if t["passed"]),
        "tests_total": len(tests),
        "tests": tests,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Atomic staged KiCad PCB autorouting orchestrator & zone refill-and-save gate (v5.0.0)."
    )
    p.add_argument("--pcb", type=Path, help="Path to target .kicad_pcb file")
    p.add_argument("--critical-nets", default="", help="Comma-separated critical net names for Stage 1")
    p.add_argument("--diff-pairs", default="", help="Comma-separated pos:neg differential pairs (e.g. USB_P:USB_N)")
    p.add_argument(
        "--router",
        choices=["tracemaker", "freerouting", "auto"],
        default="auto",
        help="Bulk autorouter backend (default: auto)",
    )
    p.add_argument("--max-passes", type=int, default=2, help="Maximum bulk routing passes (default: 2)")
    p.add_argument("--timeout", type=int, default=300, help="Per-stage timeout in seconds (default: 300)")
    p.add_argument("--output-json", type=Path, help="Optional file path to also save JSON report")
    p.add_argument("--self-test", action="store_true", help="Run built-in self-tests and exit")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.self_test:
        rc, report = run_self_test()
    else:
        if not args.pcb:
            report = {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_VALIDATION_INCOMPLETE,
                "error": "--pcb is required unless --self-test is set",
            }
            rc = EXIT_VALIDATION_INCOMPLETE
        else:
            crit = [x.strip() for x in args.critical_nets.split(",") if x.strip()]
            pairs: list[tuple[str, str]] = []
            for item in [x.strip() for x in args.diff_pairs.split(",") if x.strip()]:
                if ":" not in item:
                    report = {
                        "status": "VALIDATION_INCOMPLETE",
                        "exit_code": EXIT_VALIDATION_INCOMPLETE,
                        "error": f"Invalid --diff-pairs entry {item!r}; expected 'pos:neg'",
                    }
                    print(json.dumps(report, indent=2))
                    return EXIT_VALIDATION_INCOMPLETE
                p_net, n_net = [s.strip() for s in item.split(":", 1)]
                pairs.append((p_net, n_net))
            rc, report = run_staged_route(
                args.pcb,
                critical_nets=crit,
                diff_pairs=pairs,
                router=args.router,
                max_passes=args.max_passes,
                timeout=args.timeout,
            )

    out_txt = json.dumps(report, indent=2)
    if args.output_json:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(out_txt + "\n", encoding="utf-8")
    print(out_txt)
    return rc


if __name__ == "__main__":
    sys.exit(main())

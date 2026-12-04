#!/usr/bin/env python3
"""Unified `pcb.report.v7` envelope builder and emitter (`core/pcbkit/report.py`).

Pure-stdlib MIT module providing:
- Canonical `pcb.report.v7` schema envelope construction:
  `schema`, `verb`, `status`, `exit_code`, `blocking_scope`, `continue`,
  `hashes` (`ir`, `pcb`, `sch`, `pro`, `dru`, `lock`, `tool`, `spec`),
  `findings[]` (`code`, `severity`, `scope`, `refs`, `nets`, `witness`, `repair`),
  `next_actions[]`, `relaxations[]`, `attempt`, `summary`.
- `emit_report(report, out_path=None, brief=False)` which:
  1. Always writes complete JSON atomically to `out_path` if provided.
  2. Prints full JSON (or concise summary when `brief=True`) to stdout.
  3. Prints `CONTINUE: ...` guidance to stderr when non-zero & `blocking_scope in ("part", "block")`.
  4. Appends `PCBX_RESULT verb=... status=... exit=... scope=... report=...` when running
     under `pcbx` (`PCBX_ACTIVE=1`) so `| tail` pipe masking never hides exit state.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "pcb.report.v7"

EXIT_PASS = 0
EXIT_TOOL_MISSING = 1
EXIT_DESIGN_VIOLATION = 3
EXIT_VALIDATION_INCOMPLETE = 4
EXIT_SCRIPT_ERROR = EXIT_VALIDATION_INCOMPLETE
EXIT_UNSOUND_TAMPER = 5
EXIT_EXTERNAL_CONFIRMATION = 6

STATUS_SCRIPT_ERROR = "SCRIPT_ERROR"
STATUS_NATIVE_CRASH_SIGNAL = "NATIVE_CRASH_SIGNAL"

EXIT_PRECEDENCE: dict[int, int] = {
    EXIT_UNSOUND_TAMPER: 5,
    EXIT_TOOL_MISSING: 4,
    EXIT_VALIDATION_INCOMPLETE: 3,
    EXIT_DESIGN_VIOLATION: 2,
    EXIT_EXTERNAL_CONFIRMATION: 1,
    EXIT_PASS: 0,
}

EXIT_STATUS_NAMES: dict[int, str] = {
    EXIT_PASS: "PASS",
    EXIT_TOOL_MISSING: "TOOL_MISSING",
    EXIT_DESIGN_VIOLATION: "DESIGN_VIOLATION",
    EXIT_VALIDATION_INCOMPLETE: "VALIDATION_INCOMPLETE",
    EXIT_UNSOUND_TAMPER: "UNSOUND_TAMPER",
    EXIT_EXTERNAL_CONFIRMATION: "EXTERNAL_CONFIRMATION",
}

EXTRA_VALID_STATUSES: frozenset[str] = frozenset(
    {
        STATUS_SCRIPT_ERROR,
        STATUS_NATIVE_CRASH_SIGNAL,
    }
)

VALID_SCOPES = ("none", "part", "block", "board", "release")
_SCOPE_RANK = {s: idx for idx, s in enumerate(VALID_SCOPES)}
HASH_KEYS = ("ir", "pcb", "sch", "pro", "dru", "lock", "tool", "spec")


def load_defaults() -> dict[str, Any]:
    """Load the single-source-of-truth `defaults.v7.json` bundled with pcbkit."""
    path = Path(__file__).resolve().parent / "defaults.v7.json"
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def signal_from_exit_code(rc: int) -> int | None:
    """Return POSIX signal number for abnormal termination (`rc < 0` or `rc > 128`), else None."""
    code = int(rc)
    if code < 0:
        return abs(code)
    if code > 128:
        return code - 128
    return None


def status_for_exit_code(rc: int) -> str:
    """Classify an exit code cleanly, mapping `rc > 128` (or negative signals) to `NATIVE_CRASH_SIGNAL`."""
    code = normalize_exit_code(int(rc))
    if code > 128:
        return STATUS_NATIVE_CRASH_SIGNAL
    return EXIT_STATUS_NAMES.get(code, "VALIDATION_INCOMPLETE")


def combine_exit_codes(codes: list[int]) -> int:
    """Aggregate exit codes under strict precedence 5 > 1 > 4 > 3 > 6 > 0 (preserving `rc > 128` crash signals)."""
    best = EXIT_PASS
    best_rank = EXIT_PRECEDENCE[EXIT_PASS]
    for raw_code in codes:
        code = normalize_exit_code(int(raw_code)) if int(raw_code) < 0 else int(raw_code)
        rank = EXIT_PRECEDENCE.get(code, EXIT_PRECEDENCE[EXIT_VALIDATION_INCOMPLETE])
        if rank > best_rank:
            best = code if (code in EXIT_PRECEDENCE or code > 128) else EXIT_VALIDATION_INCOMPLETE
            best_rank = rank
    return best


def sha256_file(path: str | Path | None) -> str | None:
    """Return hex SHA-256 of a file, or None if missing/unreadable."""
    if not path:
        return None
    p = Path(path)
    if not p.is_file():
        return None
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_files_combined(paths: list[Path]) -> str | None:
    """Compute deterministic combined SHA-256 over multiple sorted files (e.g., multi-sheet .kicad_sch).

    Uses relative paths from the common ancestor when multiple files exist so same-named
    files in different subdirectories cannot collide while remaining invariant to workspace
    relocation / bind-mount path changes.
    """
    existing = sorted({p.resolve() for p in paths if p.is_file()})
    if not existing:
        return None
    if len(existing) == 1:
        return sha256_file(existing[0])
    try:
        common_root = Path(os.path.commonpath([str(p) for p in existing]))
    except ValueError:
        common_root = None
    entries: list[tuple[str, str]] = []
    for p in existing:
        if common_root is not None:
            try:
                rel_key = p.relative_to(common_root).as_posix()
            except ValueError:
                rel_key = p.name
        else:
            rel_key = p.name
        entries.append((rel_key, sha256_file(p) or ""))
    entries.sort()
    h = hashlib.sha256()
    for rel_key, fh_hash in entries:
        h.update(f"{rel_key}:{fh_hash}\n".encode("utf-8"))
    return h.hexdigest()


def is_ignored_kicad_filename(name: str) -> bool:
    """Return True for dot-files, macOS resource forks, and KiCad autosave files."""
    return name.startswith(".") or name.lower().startswith("_autosave-")


def _discover_first(project_dir: Path, pattern: str) -> Path | None:
    matches = sorted(
        p for p in project_dir.glob(pattern) if p.is_file() and not is_ignored_kicad_filename(p.name)
    )
    return matches[0] if matches else None


def discover_pcb(
    project_dir: str | Path,
    *,
    explicit_pcb: str | Path | None = None,
    strict: bool = False,
) -> Path | None:
    """Discover the authoritative `.kicad_pcb` in `project_dir`.

    Resolution order:
      1. Explicit `explicit_pcb` if provided.
      2. Unique non-ignored `*.kicad_pcb` (excluding `.` and `_autosave-*` prefixes).
      3. `<pro.stem>.kicad_pcb` when a unique non-ignored `*.kicad_pro` exists.
      4. If multiple non-ignored PCBs remain ambiguous: raise ValueError when `strict=True`, else None.
    """
    if explicit_pcb is not None:
        return Path(explicit_pcb).resolve()
    pdir = Path(project_dir).resolve()
    if not pdir.is_dir():
        return None
    pcbs = sorted(
        p for p in pdir.glob("*.kicad_pcb") if p.is_file() and not is_ignored_kicad_filename(p.name)
    )
    if not pcbs:
        return None
    if len(pcbs) == 1:
        return pcbs[0]
    pros = sorted(
        p for p in pdir.glob("*.kicad_pro") if p.is_file() and not is_ignored_kicad_filename(p.name)
    )
    if len(pros) == 1:
        cand = pdir / f"{pros[0].stem}.kicad_pcb"
        if cand in pcbs:
            return cand
    if strict:
        names = ", ".join(p.name for p in pcbs)
        raise ValueError(f"Ambiguous .kicad_pcb files in {pdir}: [{names}]. Pass explicit --pcb.")
    return None


def collect_hashes(
    project_dir: str | Path | None = None,
    *,
    ir: str | Path | None = None,
    pcb: str | Path | None = None,
    sch: str | Path | list[Path] | None = None,
    pro: str | Path | None = None,
    dru: str | Path | None = None,
    lock: str | Path | None = None,
    tool: str | Path | None = None,
    spec: str | Path | None = None,
) -> dict[str, str | None]:
    """Collect canonical `hashes` dict (`ir`, `pcb`, `sch`, `pro`, `dru`, `lock`, `tool`, `spec`)."""
    pdir = Path(project_dir).resolve() if project_dir else None

    def _resolve_hash(explicit: str | Path | None, auto_path: Path | None) -> str | None:
        if isinstance(explicit, str) and len(explicit) == 64 and all(c in "0123456789abcdef" for c in explicit):
            return explicit
        target = Path(explicit) if explicit else auto_path
        return sha256_file(target)

    if pdir and pdir.is_dir():
        auto_ir = pdir / "verify" / "design.ir.json"
        auto_pcb = discover_pcb(pdir, strict=False)
        auto_sch_list = sorted(
            p for p in pdir.glob("*.kicad_sch") if p.is_file() and not is_ignored_kicad_filename(p.name)
        )
        auto_pro = _discover_first(pdir, "*.kicad_pro")
        auto_dru = _discover_first(pdir, "*.kicad_dru")
        auto_lock = pdir / "parts.lock.json"
        if not auto_lock.is_file():
            alt_lock = pdir / "verify" / "parts.lock.json"
            auto_lock = alt_lock if alt_lock.is_file() else auto_lock
    else:
        auto_ir = auto_pcb = auto_pro = auto_dru = auto_lock = None
        auto_sch_list = []

    if isinstance(sch, list):
        sch_hash = sha256_files_combined([Path(x) for x in sch])
    elif sch is not None:
        sch_hash = _resolve_hash(sch, None)
    else:
        sch_hash = sha256_files_combined(auto_sch_list)

    return {
        "ir": _resolve_hash(ir, auto_ir),
        "pcb": _resolve_hash(pcb, auto_pcb),
        "sch": sch_hash,
        "pro": _resolve_hash(pro, auto_pro),
        "dru": _resolve_hash(dru, auto_dru),
        "lock": _resolve_hash(lock, auto_lock),
        "tool": _resolve_hash(tool, None),
        "spec": _resolve_hash(spec, None),
    }


def make_finding(
    code: str,
    *,
    severity: str = "error",
    scope: str = "board",
    refs: list[str] | None = None,
    nets: list[str] | None = None,
    witness: dict[str, Any] | str | None = None,
    repair: str | None = None,
    message: str | None = None,
) -> dict[str, Any]:
    """Create a canonical `pcb.report.v7` finding item."""
    sev = severity.lower() if severity else "error"
    if sev not in ("info", "warning", "error", "critical"):
        sev = "error"
    sc = scope.lower() if scope else "board"
    if sc not in VALID_SCOPES:
        sc = "board"
    item: dict[str, Any] = {
        "code": str(code),
        "severity": sev,
        "scope": sc,
        "refs": [str(r) for r in (refs or [])],
        "nets": [str(n) for n in (nets or [])],
        "witness": witness if witness is not None else {},
        "repair": str(repair) if repair else "",
    }
    if message:
        item["message"] = str(message)
    return item


def _normalize_finding(raw: dict[str, Any]) -> dict[str, Any]:
    return make_finding(
        code=str(raw.get("code", "UNKNOWN")),
        severity=str(raw.get("severity", "error")),
        scope=str(raw.get("scope", "board")),
        refs=list(raw.get("refs") or ([] if not raw.get("ref") else [raw["ref"]])),
        nets=list(raw.get("nets") or ([] if not raw.get("net") else [raw["net"]])),
        witness=raw.get("witness", {}),
        repair=raw.get("repair") or raw.get("repair_hint") or "",
        message=raw.get("message") or raw.get("detail"),
    )


def infer_blocking_scope(exit_code: int, findings: list[dict[str, Any]]) -> str:
    """Infer highest blocking scope from exit code and error/critical findings."""
    if exit_code == EXIT_PASS:
        return "none"
    if exit_code == EXIT_UNSOUND_TAMPER:
        return "release"
    if exit_code == EXIT_TOOL_MISSING:
        return "board"
    best = "none"
    for f in findings:
        if f.get("severity", "error") in ("error", "critical"):
            sc = str(f.get("scope", "board"))
            if _SCOPE_RANK.get(sc, 0) > _SCOPE_RANK.get(best, 0):
                best = sc
    if best == "none":
        if exit_code > 128 or exit_code in (EXIT_DESIGN_VIOLATION, EXIT_VALIDATION_INCOMPLETE):
            return "board"
        return "release"
    return best


def compute_failure_fingerprint(verb: str, exit_code: int, findings: list[dict[str, Any]]) -> str | None:
    """Compute deterministic failure fingerprint for anti-streak ledger tracking."""
    if exit_code == EXIT_PASS:
        return None
    sig_items = sorted(
        (
            str(f.get("code", "")),
            str(f.get("scope", "")),
            tuple(sorted(str(r) for r in (f.get("refs") or []))),
            tuple(sorted(str(n) for n in (f.get("nets") or []))),
        )
        for f in findings
        if f.get("severity", "error") in ("error", "critical")
    )
    payload = json.dumps({"verb": verb, "exit_code": exit_code, "sig": sig_items}, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def build_report(
    verb: str,
    exit_code: int,
    *,
    status: str | None = None,
    blocking_scope: str | None = None,
    hashes: dict[str, str | None] | None = None,
    findings: list[dict[str, Any]] | None = None,
    next_actions: list[str] | None = None,
    relaxations: list[dict[str, Any]] | None = None,
    attempt: int = 1,
    summary: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a complete `pcb.report.v7` report dictionary."""
    raw_ec = int(exit_code)
    eff_ec = normalize_exit_code(raw_ec) if raw_ec < 0 else raw_ec
    crash_sig = signal_from_exit_code(eff_ec)
    norm_findings = [_normalize_finding(f) for f in (findings or [])]
    norm_status = status or status_for_exit_code(eff_ec)

    if blocking_scope is not None:
        scope = blocking_scope if blocking_scope in VALID_SCOPES else "board"
    else:
        scope = infer_blocking_scope(eff_ec, norm_findings)

    # Recoverable design violations (3) and incomplete validations / script errors (4) at part/block/board
    # scope allow iterative remediation; tool-missing (1), tamper (5), external-confirmation (6),
    # native crashes (>128), and release-scope blockers stop automated continuation.
    can_continue = (
        eff_ec == EXIT_PASS
        or (
            eff_ec in (EXIT_DESIGN_VIOLATION, EXIT_VALIDATION_INCOMPLETE)
            and scope in ("part", "block", "board")
        )
    )

    norm_hashes: dict[str, str | None] = {k: None for k in HASH_KEYS}
    if hashes:
        for k in HASH_KEYS:
            if k in hashes:
                norm_hashes[k] = hashes[k]

    error_count = sum(1 for f in norm_findings if f["severity"] in ("error", "critical"))
    warn_count = sum(1 for f in norm_findings if f["severity"] == "warning")
    info_count = sum(1 for f in norm_findings if f["severity"] == "info")

    norm_summary: dict[str, Any] = {
        "finding_count": len(norm_findings),
        "error_count": error_count,
        "warning_count": warn_count,
        "info_count": info_count,
        "failure_fingerprint": compute_failure_fingerprint(verb, eff_ec, norm_findings),
    }
    if crash_sig is not None:
        norm_summary["signal"] = crash_sig
    if summary:
        norm_summary.update(summary)

    report: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "verb": str(verb),
        "status": norm_status,
        "exit_code": eff_ec,
        "blocking_scope": scope,
        "continue": bool(can_continue),
        "hashes": norm_hashes,
        "findings": norm_findings,
        "next_actions": [str(a) for a in (next_actions or [])],
        "relaxations": list(relaxations or []),
        "attempt": max(1, int(attempt)),
        "summary": norm_summary,
    }
    if extra:
        for k, v in extra.items():
            if k not in report:
                report[k] = v
    return report


def normalize_exit_code(rc: int) -> int:
    """Normalize subprocess/CLI return codes to v7 semantics.

    - Negative subprocess signal return codes (-sig) -> POSIX 128+sig.
    - CLI/argparse usage exit code 2 -> EXIT_VALIDATION_INCOMPLETE (4).
    """
    code = int(rc)
    if code < 0:
        return 128 + abs(code)
    if code == 2:
        return EXIT_VALIDATION_INCOMPLETE
    return code


def format_sentinel(report: dict[str, Any], out_path: str | Path | None = None) -> str:
    """Format the single-line sentinel immune to `| tail` truncation."""
    raw_verb = str(report.get("verb", "unknown")).strip()
    verb = re.sub(r"\s+", "-", raw_verb) or "unknown"
    exit_code = normalize_exit_code(int(report.get("exit_code", EXIT_VALIDATION_INCOMPLETE)))
    raw_status = str(report.get("status", ""))
    valid_statuses = set(EXIT_STATUS_NAMES.values()) | EXTRA_VALID_STATUSES
    status = (
        raw_status
        if raw_status in valid_statuses
        else status_for_exit_code(exit_code)
    )
    scope = str(report.get("blocking_scope", "board"))
    if scope not in VALID_SCOPES:
        scope = "none" if exit_code == 0 else "board"
    rep_str = str(out_path) if out_path else "-"
    return f"PCBX_RESULT verb={verb} status={status} exit={exit_code} scope={scope} report={rep_str}"


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _format_brief(report: dict[str, Any], out_path: str | Path | None = None) -> str:
    lines = [
        f"[{report['status']}] verb={report['verb']} exit={report['exit_code']} "
        f"scope={report['blocking_scope']} continue={report['continue']} attempt={report['attempt']}",
    ]
    findings = report.get("findings", [])
    if findings:
        lines.append(
            f"Findings: {len(findings)} total "
            f"(errors={report['summary'].get('error_count', 0)}, warnings={report['summary'].get('warning_count', 0)})"
        )
        for f in findings[:10]:
            refs = ",".join(f.get("refs") or [])
            nets = ",".join(f.get("nets") or [])
            loc = " ".join(x for x in (f"refs=[{refs}]" if refs else "", f"nets=[{nets}]" if nets else "") if x)
            msg = f.get("message") or f.get("repair") or ""
            lines.append(f"  - [{f['severity']}/{f['scope']}] {f['code']} {loc} {msg}".rstrip())
        if len(findings) > 10:
            lines.append(f"  ... ({len(findings) - 10} more findings in full JSON)")
    if report.get("next_actions"):
        lines.append("Next actions:")
        for act in report["next_actions"][:5]:
            lines.append(f"  * {act}")
    if out_path:
        lines.append(f"Full report: {out_path}")
    return "\n".join(lines)


def emit_report(
    report: dict[str, Any],
    out_path: str | Path | None = None,
    brief: bool = False,
    *,
    force_sentinel: bool | None = None,
    stdout: Any = None,
    stderr: Any = None,
) -> int:
    """Persist full JSON (if `out_path`), print JSON/brief to stdout, guidance to stderr, and sentinel under `pcbx`."""
    out_stream = stdout if stdout is not None else sys.stdout
    err_stream = stderr if stderr is not None else sys.stderr

    if out_path is not None:
        _write_json_atomic(Path(out_path), report)

    if brief:
        out_stream.write(_format_brief(report, out_path=out_path) + "\n")
    else:
        out_stream.write(json.dumps(report, indent=2, ensure_ascii=False) + "\n")

    exit_code = int(report.get("exit_code", EXIT_VALIDATION_INCOMPLETE))
    scope = str(report.get("blocking_scope", "board"))
    if exit_code != EXIT_PASS and bool(report.get("continue")):
        affected_refs = sorted(
            {r for f in report.get("findings", []) if f.get("severity") in ("error", "critical") for r in f.get("refs", [])}
        )
        affected_nets = sorted(
            {n for f in report.get("findings", []) if f.get("severity") in ("error", "critical") for n in f.get("nets", [])}
        )
        targets = []
        if affected_refs:
            targets.append(f"refs={','.join(affected_refs[:8])}")
        if affected_nets:
            targets.append(f"nets={','.join(affected_nets[:8])}")
        target_desc = f" ({'; '.join(targets)})" if targets else ""
        hint = (report.get("next_actions") or ["fix isolated finding and re-run"])[0]
        if scope in ("part", "block"):
            err_stream.write(
                f"CONTINUE: Localized {scope}-scope failure in `{report.get('verb')}`{target_desc}; "
                f"unaffected blocks may proceed. Suggested action: {hint}\n"
            )
        else:
            err_stream.write(f"CONTINUE: {hint}\n")

    under_pcbx = force_sentinel if force_sentinel is not None else (os.environ.get("PCBX_ACTIVE") == "1")
    if under_pcbx:
        # When emitting JSON to stdout (brief=False), write the sentinel to stderr so stdout stays valid JSON.
        sentinel_stream = out_stream if brief else err_stream
        sentinel_stream.write(format_sentinel(report, out_path=out_path) + "\n")

    out_stream.flush()
    err_stream.flush()
    return exit_code


# ---------------------------------------------------------------------------
# Self-Test
# ---------------------------------------------------------------------------


def self_test() -> dict[str, Any]:
    import io

    with tempfile.TemporaryDirectory(prefix="pcbkit_report_test_") as td:
        tmp = Path(td)
        out_json = tmp / "verify" / "dc_ir.report.json"

        finding = make_finding(
            "SINGLE_VIA_SERIES_BOTTLENECK",
            severity="error",
            scope="block",
            refs=["Q1"],
            nets=["VBUS_SW"],
            witness={"via_count": 1, "current_a": 3.2},
            repair="Add >= 3 parallel vias on VBUS_SW next to Q1 drain.",
        )
        rep = build_report(
            verb="check dc-ir",
            exit_code=EXIT_DESIGN_VIOLATION,
            hashes=collect_hashes(tool=Path(__file__)),
            findings=[finding],
            next_actions=["Add parallel vias to VBUS_SW and re-run `pcbx check dc-ir`."],
            attempt=2,
        )
        assert rep["schema"] == SCHEMA_VERSION
        assert rep["blocking_scope"] == "block"
        assert rep["continue"] is True
        assert set(rep["hashes"].keys()) == set(HASH_KEYS)
        assert rep["hashes"]["tool"] is not None

        buf_out = io.StringIO()
        buf_err = io.StringIO()
        rc = emit_report(rep, out_path=out_json, brief=True, force_sentinel=True, stdout=buf_out, stderr=buf_err)
        assert rc == EXIT_DESIGN_VIOLATION
        assert out_json.is_file()
        loaded = json.loads(out_json.read_text(encoding="utf-8"))
        assert loaded["verb"] == "check dc-ir"
        assert "CONTINUE:" in buf_err.getvalue()
        assert "PCBX_RESULT verb=check-dc-ir status=DESIGN_VIOLATION exit=3 scope=block" in buf_out.getvalue()

        # Verify JSON mode keeps stdout valid JSON and writes sentinel to stderr
        buf_jout = io.StringIO()
        buf_jerr = io.StringIO()
        emit_report(rep, brief=False, force_sentinel=True, stdout=buf_jout, stderr=buf_jerr)
        parsed_j = json.loads(buf_jout.getvalue())
        assert parsed_j["schema"] == SCHEMA_VERSION
        assert "PCBX_RESULT verb=check-dc-ir status=DESIGN_VIOLATION exit=3 scope=block" in buf_jerr.getvalue()

        # Verify _autosave-* is ignored by discover_pcb
        (tmp / "_autosave-board.kicad_pcb").write_text("(kicad_pcb)\n", encoding="utf-8")
        (tmp / "board.kicad_pcb").write_text("(kicad_pcb)\n", encoding="utf-8")
        assert discover_pcb(tmp) == (tmp / "board.kicad_pcb").resolve()

        # Verify normalize_exit_code maps argparse exit 2 -> 4 and negative signals -> 128+sig
        assert normalize_exit_code(2) == EXIT_VALIDATION_INCOMPLETE
        assert normalize_exit_code(-9) == 137
        assert normalize_exit_code(EXIT_DESIGN_VIOLATION) == EXIT_DESIGN_VIOLATION
        assert normalize_exit_code(EXIT_PASS) == EXIT_PASS

        # Verify v7.2.0 native crash signal (>128) & SCRIPT_ERROR (exit=4 recoverable)
        rep_sig = build_report(verb="py", exit_code=139)
        assert rep_sig["status"] == STATUS_NATIVE_CRASH_SIGNAL
        assert rep_sig["summary"]["signal"] == 11
        assert "status=NATIVE_CRASH_SIGNAL exit=139" in format_sentinel(rep_sig)
        assert signal_from_exit_code(137) == 9
        assert status_for_exit_code(137) == STATUS_NATIVE_CRASH_SIGNAL
        rep_sc = build_report(verb="py", exit_code=EXIT_SCRIPT_ERROR, status=STATUS_SCRIPT_ERROR)
        assert rep_sc["status"] == STATUS_SCRIPT_ERROR
        assert rep_sc["exit_code"] == 4
        assert rep_sc["continue"] is True
        assert "status=SCRIPT_ERROR exit=4" in format_sentinel(rep_sc)

        # Verify defaults.v7.json loads cleanly
        defaults = load_defaults()
        assert defaults["schema"] == "pcb.defaults.v7"
        assert "SINGLE_VIA_SERIES_BOTTLENECK" in defaults["explain_codes"]

    return {
        "module": "core.pcbkit.report",
        "self_test": "PASS",
        "checks": [
            "build_report_schema_v7",
            "atomic_out_path_write",
            "brief_output_and_continue_stderr",
            "pcbx_sentinel_line",
            "normalize_exit_code_v7",
            "defaults_v7_loaded",
        ],
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="pcb.report.v7 builder & emitter")
    ap.add_argument("--self-test", action="store_true", help="Run built-in unit self-test")
    args = ap.parse_args()
    if args.self_test:
        print(json.dumps(self_test(), indent=2))
        sys.exit(0)
    ap.print_help()


if __name__ == "__main__":
    main()

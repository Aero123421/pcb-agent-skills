#!/usr/bin/env python3
"""Append-only hash-chained provenance ledger & safe archiver (`core/pcbkit/ledger.py`).

Pure-stdlib MIT module providing:
- Append-only hash-chained `.pcbx/ledger.jsonl` recording:
  `seq`, `prev`, `ts`, `verb`, `script_sha256`, `args`, `pre`, `post`, `exit`,
  `failure_fingerprint`, `intent_hash`, `thresholds`, `entry_hash`.
- Content-addressed script backup into `.pcbx/scripts/<sha256>.py` so even ephemeral
  scripts from `/tmp` preserve full provenance.
- `archive_paths(project_dir, paths, reason="superseded")`: safely moves obsolete files
  into `tools/archive/<UTC_TS>/` (zero `rm` usage!) and appends an archive event.
- `check_streak_and_threshold_fit(project_dir, verb, fingerprint, intent_hash)`:
  detects `STREAK` (3 identical failures in a row) and `THRESHOLD_FIT_ACROSS_ATTEMPTS`.
- `verify_provenance_chain(project_dir, current_pcb_sha256)`: validates hash-chain
  integrity and flags `PROVENANCE_GAP` when the current PCB hash is unaccounted for.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import math
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover (non-POSIX fallback)
    fcntl = None  # type: ignore[assignment]

GENESIS_HASH = "GENESIS"
LEDGER_REL = Path(".pcbx") / "ledger.jsonl"
SCRIPTS_REL = Path(".pcbx") / "scripts"
ARCHIVE_REL = Path("tools") / "archive"

_PROTECTED_LOCK_NAMES: frozenset[str] = frozenset({".pcb-route.lock", ".pcbx-tx.lock", ".ledger.lock"})
_PROTECTED_DELIVERABLE_NAMES: frozenset[str] = frozenset({"status.md", "final_report.md"})
_PROTECTED_CAD_CONTRACT_NAMES: frozenset[str] = frozenset({"parts.lock.json", "design.intent.json"})
_PROTECTED_CAD_SUFFIXES: tuple[str, ...] = (".kicad_pcb", ".kicad_sch", ".kicad_pro", ".kicad_dru")
_VOLATILE_WITNESS_KEYS: frozenset[str] = frozenset({"ts", "timestamp", "duration_ms", "elapsed_s", "started_at"})


class ArchiveProtectedPathError(Exception):
    """Raised when `archive_paths` refuses to archive a protected lockfile, deliverable, or CAD/contract file."""

    code = "ARCHIVE_PROTECTED_PATH"
    exit_code = 4

    def __init__(self, message: str, *, path: str = "", category: str = "") -> None:
        super().__init__(message)
        self.path = path
        self.category = category

# Thresholds where a HIGHER value is looser (more permissive)
_UPPER_BOUND_KEYS = (
    "max_drop_mv",
    "max_via_current_a",
    "max_void_mm",
    "launch_pad_exclusion_mm",
    "max_detour_ratio",
    "max_skew_mm",
    "max_board_temp_c",
    "max_junction_temp_c",
    "max_source_temp_c",
    "h_top",
    "h_bot",
    "anchor_axial_tol_mm",
    "anchor_lateral_tol_mm",
    "max_ripple_pct",
    "z_target_ohm",
    "max_sw_span_mm",
    "max_xtal_len_mm",
    "max_gap_mm",
)

# Thresholds where a LOWER value is looser (more permissive)
_LOWER_BOUND_KEYS = (
    "min_clearance_mm",
    "min_height_mm",
    "min_stroke_mm",
    "min_coupled_fraction",
    "min_area_ratio",
    "min_aspect_ratio",
    "min_web_mm",
    "min_annular_ring_mm",
    "min_derating_ratio",
)


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc_stamp() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _canonical_hash(entry_without_hash: dict[str, Any]) -> str:
    payload = json.dumps(entry_without_hash, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def ledger_path(project_dir: str | Path) -> Path:
    return Path(project_dir).resolve() / LEDGER_REL


def backup_script(project_dir: str | Path, script_path: str | Path) -> tuple[str, Path]:
    """Save a content-addressed copy of `script_path` into `.pcbx/scripts/<sha256>.py`."""
    src = Path(script_path).resolve()
    if not src.is_file():
        raise FileNotFoundError(f"Script not found for provenance backup: {src}")
    digest = sha256_file(src)
    scripts_dir = Path(project_dir).resolve() / SCRIPTS_REL
    scripts_dir.mkdir(parents=True, exist_ok=True)
    dest = scripts_dir / f"{digest}.py"
    if not dest.is_file():
        fd, tmp_name = tempfile.mkstemp(prefix=".script_", suffix=".tmp", dir=str(scripts_dir))
        try:
            with os.fdopen(fd, "wb") as out_fh, src.open("rb") as in_fh:
                shutil.copyfileobj(in_fh, out_fh)
            os.replace(tmp_name, dest)
        finally:
            if os.path.exists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
    return digest, dest


def read_ledger(project_dir: str | Path) -> list[dict[str, Any]]:
    """Read all parsed JSONL entries from `.pcbx/ledger.jsonl`."""
    lp = ledger_path(project_dir)
    if not lp.is_file():
        return []
    entries: list[dict[str, Any]] = []
    with lp.open("r", encoding="utf-8") as fh:
        for idx, line in enumerate(fh, start=1):
            s = line.strip()
            if not s:
                continue
            try:
                entries.append(json.loads(s))
            except json.JSONDecodeError as exc:
                raise ValueError(f"Corrupt ledger JSON on line {idx} of {lp}: {exc}") from exc
    return entries


def append_entry(
    project_dir: str | Path,
    verb: str,
    *,
    script_path: str | Path | None = None,
    script_sha256: str | None = None,
    args: list[str] | None = None,
    pre: dict[str, Any] | None = None,
    post: dict[str, Any] | None = None,
    exit_code: int = 0,
    failure_fingerprint: str | None = None,
    intent_hash: str | None = None,
    thresholds: dict[str, float] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Append a hash-chained entry to `<project_dir>/.pcbx/ledger.jsonl`."""
    pdir = Path(project_dir).resolve()
    lp = ledger_path(pdir)
    lp.parent.mkdir(parents=True, exist_ok=True)

    backed_up_path: str | None = None
    if script_path is not None:
        digest, dest = backup_script(pdir, script_path)
        script_sha256 = digest
        backed_up_path = str(dest.relative_to(pdir))

    lock_path = lp.parent / ".ledger.lock"
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        if fcntl is not None:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            existing = read_ledger(pdir) if lp.is_file() else []
            if existing:
                last = existing[-1]
                seq = int(last.get("seq", len(existing))) + 1
                prev = str(last.get("entry_hash", GENESIS_HASH))
            else:
                seq = 1
                prev = GENESIS_HASH

            entry: dict[str, Any] = {
                "seq": seq,
                "prev": prev,
                "ts": _utc_now_iso(),
                "verb": str(verb),
                "script_sha256": script_sha256,
                "args": [str(a) for a in (args or [])],
                "pre": pre or {},
                "post": post or {},
                "exit": int(exit_code),
                "failure_fingerprint": failure_fingerprint,
            }
            if intent_hash is not None:
                entry["intent_hash"] = str(intent_hash)
            if thresholds is not None:
                entry["thresholds"] = dict(thresholds)
            if backed_up_path is not None:
                entry["script_backup"] = backed_up_path
            if extra:
                for k, v in extra.items():
                    if k not in entry and k != "entry_hash":
                        entry[k] = v

            entry["entry_hash"] = _canonical_hash(entry)

            with lp.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, sort_keys=True, ensure_ascii=False) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            return entry
        finally:
            if fcntl is not None:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _check_protected_archive_file(cand: Path, raw_label: str, *, force_cad: bool) -> None:
    """Enforce v7.2.0 protected archive denylist (live lockfiles NEVER archivable; CAD/deliverables need --force-cad)."""
    low = cand.name.lower()
    if low.endswith(".lock") or low in _PROTECTED_LOCK_NAMES:
        raise ArchiveProtectedPathError(
            f"Refusing to archive live lockfile '{raw_label}' (ARCHIVE_PROTECTED_PATH; lockfiles can never be archived).",
            path=str(raw_label),
            category="live_lockfile",
        )
    if force_cad:
        return
    if low in _PROTECTED_DELIVERABLE_NAMES:
        raise ArchiveProtectedPathError(
            f"Refusing to archive session deliverable '{raw_label}' without --force-cad (ARCHIVE_PROTECTED_PATH).",
            path=str(raw_label),
            category="session_deliverable",
        )
    if low in _PROTECTED_CAD_CONTRACT_NAMES or low.endswith(_PROTECTED_CAD_SUFFIXES):
        raise ArchiveProtectedPathError(
            f"Refusing to archive primary CAD/contract file '{raw_label}' without --force-cad (ARCHIVE_PROTECTED_PATH).",
            path=str(raw_label),
            category="primary_cad_or_contract",
        )


def archive_paths(
    project_dir: str | Path,
    paths: list[str | Path],
    reason: str = "superseded",
    *,
    force_cad: bool = False,
) -> dict[str, Any]:
    """Move obsolete files/dirs into `<project_dir>/tools/archive/<UTC_TS>/` and log to ledger.

    Never deletes files (`rm`-free safe archiving).
    Strictly confines archived paths inside `project_dir` and refuses `.pcbx/` and `tools/archive/` (ValueError -> exit 5).
    Rejects live lockfiles (`*.lock`, `.pcb-route.lock`, `.pcbx-tx.lock`) ALWAYS and rejects session deliverables
    (`STATUS.md`, `final_report.md`) and primary CAD/contract files (`*.kicad_pcb`, `*.kicad_sch`, `*.kicad_pro`,
    `*.kicad_dru`, `parts.lock.json`, `design.intent.json`) with `ArchiveProtectedPathError` (exit 4) unless `force_cad=True`.
    """
    pdir = Path(project_dir).resolve()
    pcbx_root = (pdir / ".pcbx").resolve()
    archive_root = (pdir / ARCHIVE_REL).resolve()

    def _validate_target(raw: str | Path) -> tuple[Path, Path | None]:
        p = Path(raw)
        src = p if p.is_absolute() else (pdir / p)
        # Check lexical link path (without following final symlink) AND resolved path
        link_parent = src.parent.resolve()
        link_loc = link_parent / src.name
        if not link_loc.is_relative_to(pdir):
            raise ValueError(f"Refusing to archive path outside project directory: {raw}")
        resolved = src.resolve()
        if not resolved.is_relative_to(pdir):
            raise ValueError(f"Refusing to archive path resolving outside project directory: {raw} -> {resolved}")
        if resolved == pdir or link_loc == pdir:
            raise ValueError(f"Refusing to archive project root directory: {raw}")
        for protected_name, protected_root in ((".pcbx", pcbx_root), ("tools/archive", archive_root)):
            for cand in (link_loc, resolved):
                if (
                    cand == protected_root
                    or cand.is_relative_to(protected_root)
                    or protected_root.is_relative_to(cand)
                ):
                    raise ValueError(f"Refusing to archive protected path '{protected_name}': {raw}")
        # Check protected archive denylist (even before checking existence, so missing protected names are still rejected)
        _check_protected_archive_file(link_loc, str(raw), force_cad=force_cad)
        if resolved != link_loc:
            _check_protected_archive_file(resolved, str(raw), force_cad=force_cad)
        if not src.exists() and not src.is_symlink():
            return src, None
        if resolved.is_dir():
            for child in sorted(resolved.rglob("*")):
                if child.is_file() or child.is_symlink():
                    try:
                        child_lbl = str(child.relative_to(pdir))
                    except ValueError:
                        child_lbl = child.name
                    _check_protected_archive_file(child, child_lbl, force_cad=force_cad)
        return src, resolved

    # Validate ALL requested paths before moving anything (atomic rejection on boundary/protected violation)
    validated: list[tuple[str | Path, Path, Path | None]] = []
    for raw in paths:
        src, resolved = _validate_target(raw)
        validated.append((raw, src, resolved))

    stamp = _utc_stamp()
    archive_dir = pdir / ARCHIVE_REL / stamp
    suffix_idx = 1
    while archive_dir.exists():
        archive_dir = pdir / ARCHIVE_REL / f"{stamp}-{suffix_idx}"
        suffix_idx += 1

    moved: list[dict[str, str]] = []
    missing: list[str] = []

    for raw, src, resolved in validated:
        if resolved is None:
            missing.append(str(raw))
            continue
        archive_dir.mkdir(parents=True, exist_ok=True)
        rel = (src.parent.resolve() / src.name).relative_to(pdir)
        dest = archive_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            n = 1
            while True:
                cand = dest.with_name(f"{dest.stem}.{n}{dest.suffix}")
                if not cand.exists():
                    dest = cand
                    break
                n += 1
        shutil.move(str(src), str(dest))
        moved.append({"from": str(src), "to": str(dest)})

    entry = append_entry(
        pdir,
        verb="archive",
        args=[str(x) for x in paths],
        pre={"count": len(paths)},
        post={"archive_dir": str(archive_dir) if moved else None, "moved_count": len(moved)},
        exit_code=0 if not missing else 4,
        extra={"reason": str(reason), "moved": moved, "missing": missing},
    )
    return {
        "status": "OK" if not missing else "PARTIAL_MISSING",
        "archive_dir": str(archive_dir) if moved else None,
        "reason": reason,
        "moved": moved,
        "missing": missing,
        "ledger_seq": entry["seq"],
    }


def _strip_volatile_witness(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {
            str(k): _strip_volatile_witness(v)
            for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]))
            if str(k) not in _VOLATILE_WITNESS_KEYS
        }
    if isinstance(obj, list):
        return [_strip_volatile_witness(x) for x in obj]
    return obj


def compute_content_fingerprint(
    verb: str,
    exit_code: int,
    *,
    findings: list[dict[str, Any]] | None = None,
    stdout_text: str | None = None,
) -> str | None:
    """Compute a content-hashed failure fingerprint from `(verb, exit_code, sorted finding codes + key witness hash)`.

    Allows genuine engineering progress (e.g. fixing some findings or changing witness counts/targets)
    to produce a new fingerprint and reset `STREAK`, while identical repeated failures keep the same fingerprint.
    Falls back to `f"{verb}:rc{exit_code}"` only when no structured JSON findings/errors can be parsed.
    """
    ec = int(exit_code)
    if ec == 0:
        return None

    parsed_obj: dict[str, Any] | None = None
    items: list[dict[str, Any]] = []
    if findings is not None:
        items = [f for f in findings if isinstance(f, dict)]
    elif stdout_text:
        s = stdout_text.strip()
        start = s.find("{")
        end = s.rfind("}")
        if start != -1 and end > start:
            try:
                cand = json.loads(s[start : end + 1])
                if isinstance(cand, dict):
                    parsed_obj = cand
            except json.JSONDecodeError:
                parsed_obj = None
        if parsed_obj is not None:
            for key in ("findings", "violations", "errors"):
                raw_list = parsed_obj.get(key)
                if isinstance(raw_list, list) and raw_list:
                    items = [f for f in raw_list if isinstance(f, dict)]
                    if items:
                        break

    if items:
        err_items = [
            f for f in items if str(f.get("severity", "error")).lower() in ("error", "critical")
        ]
        selected = err_items if err_items else items
        sig_rows: list[tuple[str, tuple[str, ...], tuple[str, ...], str]] = []
        for f in selected:
            code = str(f.get("code") or f.get("type") or "UNKNOWN")
            raw_refs = f.get("refs") or ([] if not f.get("ref") else [f["ref"]])
            raw_nets = f.get("nets") or ([] if not f.get("net") else [f["net"]])
            refs = tuple(sorted(str(r) for r in raw_refs)) if isinstance(raw_refs, list) else (str(raw_refs),)
            nets = tuple(sorted(str(n) for n in raw_nets)) if isinstance(raw_nets, list) else (str(raw_nets),)
            witness = f.get("witness")
            if witness is None and f.get("description"):
                witness = str(f.get("description"))
            if witness is not None and witness != {}:
                w_clean = _strip_volatile_witness(witness)
                w_blob = json.dumps(w_clean, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                w_hash = hashlib.sha256(w_blob.encode("utf-8")).hexdigest()[:12]
            else:
                w_hash = ""
            sig_rows.append((code, refs, nets, w_hash))
        sig_rows.sort()
        payload = json.dumps(
            {"verb": str(verb), "exit_code": ec, "findings": sig_rows},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
        return f"{verb}:rc{ec}:{digest}"

    if parsed_obj is not None:
        err_code = str(parsed_obj.get("code") or parsed_obj.get("status") or "")
        err_msg = str(parsed_obj.get("error") or parsed_obj.get("reason") or "")
        if err_code or err_msg:
            payload = json.dumps(
                {"verb": str(verb), "exit_code": ec, "code": err_code, "error": err_msg},
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            )
            digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
            return f"{verb}:rc{ec}:{digest}"

    return f"{verb}:rc{ec}"


def check_pcb_hash_discontinuity(
    project_dir: str | Path,
    current_pcb_sha256: str | None,
) -> dict[str, Any] | None:
    """Return a `PCB_HASH_DISCONTINUITY` warning finding if latest ledger `post.pcb` differs from `current_pcb_sha256`."""
    if not current_pcb_sha256:
        return None
    try:
        entries = read_ledger(project_dir)
    except Exception:
        return None
    if not entries:
        return None

    latest_post_pcb: str | None = None
    latest_seq: Any = None
    latest_verb: Any = None
    for entry in reversed(entries):
        post_d = entry.get("post")
        if isinstance(post_d, dict) and post_d.get("pcb"):
            latest_post_pcb = str(post_d["pcb"])
            latest_seq = entry.get("seq")
            latest_verb = entry.get("verb")
            break

    if latest_post_pcb is None:
        return None
    curr = str(current_pcb_sha256).strip()
    if latest_post_pcb.strip().lower() == curr.lower():
        return None

    return {
        "code": "PCB_HASH_DISCONTINUITY",
        "severity": "warning",
        "scope": "board",
        "refs": [],
        "nets": [],
        "witness": {
            "current_pcb_sha256": curr,
            "latest_recorded_post_pcb_sha256": latest_post_pcb,
            "latest_ledger_seq": latest_seq,
            "latest_ledger_verb": latest_verb,
        },
        "message": (
            f"Current .kicad_pcb SHA-256 ({curr[:12]}) differs from latest ledger post.pcb "
            f"({latest_post_pcb[:12]} at seq={latest_seq}, verb={latest_verb}); unledgered raw edit detected."
        ),
        "repair": "Run all PCB mutations via `pcbx edit`, `pcbx py`, `pcbx route`, or `pcbx board sync` to preserve unbroken ledger provenance.",
    }


def _is_finite_float(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def extract_spec_thresholds(spec_path: str | Path | None) -> tuple[str | None, dict[str, float]]:
    """Extract canonical numeric thresholds and SHA-256 from a JSON verification spec file."""
    if not spec_path:
        return None, {}
    p = Path(spec_path)
    if not p.is_file():
        return None, {}
    spec_hash = sha256_file(p)
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return spec_hash, {}
    if not isinstance(raw, dict):
        return spec_hash, {}

    thresholds: dict[str, float] = {}
    all_known = set(_UPPER_BOUND_KEYS) | set(_LOWER_BOUND_KEYS)

    def _walk(obj: Any, prefix: str = "") -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                sk = str(k)
                lk = sk.lower()
                path = f"{prefix}.{sk}" if prefix else sk
                if _is_finite_float(v):
                    in_assertions = "assertions[" in prefix.lower()
                    if (
                        lk in all_known
                        or lk.startswith("min_")
                        or lk.startswith("max_")
                        or lk in ("h_top", "h_bot", "z_target_ohm", "yield_min_pct", "joint_yield_min_pct")
                        or (in_assertions and lk in ("min", "max"))
                    ):
                        thresholds[path] = float(v)
                elif isinstance(v, (dict, list)):
                    _walk(v, path)
        elif isinstance(obj, list):
            for idx, item in enumerate(obj):
                if isinstance(item, (dict, list)):
                    _walk(item, f"{prefix}[{idx}]")

    _walk(raw)
    return spec_hash, thresholds


def _is_threshold_loosened(prev_t: dict[str, Any], curr_t: dict[str, Any]) -> list[dict[str, Any]]:
    """Detect any numeric threshold loosened between consecutive attempts."""
    loosened: list[dict[str, Any]] = []
    for key, curr_val in curr_t.items():
        if key not in prev_t:
            continue
        prev_val = prev_t[key]
        if not _is_finite_float(curr_val) or not _is_finite_float(prev_val):
            continue
        if float(curr_val) == float(prev_val):
            continue
        lk = key.rsplit(".", 1)[-1].lower()
        if any(tok in lk for tok in _LOWER_BOUND_KEYS) or lk.startswith("min_") or lk in ("min", "yield_min_pct", "joint_yield_min_pct"):
            if float(curr_val) < float(prev_val):
                loosened.append({"key": key, "previous": prev_val, "current": curr_val, "direction": "lowered_min"})
        elif any(tok in lk for tok in _UPPER_BOUND_KEYS) or lk.startswith("max_") or lk == "max":
            if float(curr_val) > float(prev_val):
                loosened.append({"key": key, "previous": prev_val, "current": curr_val, "direction": "raised_max"})
    return loosened


def check_streak_and_threshold_fit(
    project_dir: str | Path,
    verb: str,
    fingerprint: str | None,
    intent_hash: str | None = None,
    *,
    current_pcb_sha256: str | None = None,
    current_thresholds: dict[str, float] | None = None,
    streak_limit: int = 3,
) -> dict[str, Any]:
    """Detect `STREAK` (3 identical failures in a row) and `THRESHOLD_FIT_ACROSS_ATTEMPTS`."""
    entries = read_ledger(project_dir)
    verb_entries = [e for e in entries if e.get("verb") == verb]
    findings: list[dict[str, Any]] = []

    # 1. STREAK detection: count consecutive trailing entries with identical non-null failure_fingerprint
    streak_count = 0
    if fingerprint:
        streak_count = 1  # Include current failing attempt
        for e in reversed(verb_entries):
            if int(e.get("exit", 0)) != 0 and e.get("failure_fingerprint") == fingerprint:
                streak_count += 1
            else:
                break
        if streak_count >= streak_limit:
            findings.append(
                {
                    "code": "STREAK",
                    "severity": "error",
                    "scope": "board",
                    "refs": [],
                    "nets": [],
                    "witness": {
                        "verb": verb,
                        "failure_fingerprint": fingerprint,
                        "consecutive_failures": streak_count,
                        "streak_limit": streak_limit,
                    },
                    "repair": (
                        f"Identical failure repeated {streak_count}x for `{verb}`. "
                        "Stop retrying the same action; inspect findings with `pcbx explain <CODE>` and change strategy."
                    ),
                }
            )

    # 2. THRESHOLD_FIT_ACROSS_ATTEMPTS detection:
    # Fire ONLY when at least one tracked numeric threshold actually weakened/relaxed between
    # attempts on the same board SHA-256 (never merely because intent_hash changed on an rc=4
    # syntax/schema fix while keeping numeric limits equal or tighter).
    threshold_fit_witness: dict[str, Any] | None = None
    if isinstance(current_thresholds, dict) and current_thresholds:
        for prior in reversed(verb_entries):
            prev_pcb = (prior.get("post") or {}).get("pcb") or (prior.get("pre") or {}).get("pcb")
            if current_pcb_sha256 and prev_pcb and prev_pcb != current_pcb_sha256:
                # Board changed since this prior attempt; stop scanning older board revisions
                break
            if int(prior.get("exit", 0)) == 0:
                continue
            pcb_unchanged = bool(
                (current_pcb_sha256 and prev_pcb and current_pcb_sha256 == prev_pcb)
                or (not current_pcb_sha256 and not prev_pcb)
            )
            if not pcb_unchanged:
                continue
            prev_t = prior.get("thresholds")
            if isinstance(prev_t, dict) and prev_t:
                loosened = _is_threshold_loosened(prev_t, current_thresholds)
                if loosened:
                    threshold_fit_witness = {
                        "verb": verb,
                        "previous_seq": prior.get("seq"),
                        "pcb_sha256": current_pcb_sha256,
                        "loosened_thresholds": loosened,
                    }
                break

    if threshold_fit_witness is not None:
        findings.append(
            {
                "code": "THRESHOLD_FIT_ACROSS_ATTEMPTS",
                "severity": "error",
                "scope": "board",
                "refs": [],
                "nets": [],
                "witness": threshold_fit_witness,
                "repair": (
                    "Restore original engineering thresholds/spec and modify the actual PCB/schematic "
                    "instead of loosening thresholds across attempts."
                ),
            }
        )

    return {
        "verb": verb,
        "attempt": len(verb_entries) + 1,
        "streak_count": streak_count,
        "streak_triggered": streak_count >= streak_limit,
        "threshold_fit_detected": threshold_fit_witness is not None,
        "findings": findings,
    }


def record_attempt(
    project_dir: str | Path,
    verb: str,
    *,
    script_path: str | Path | None = None,
    script_sha256: str | None = None,
    args: list[str] | None = None,
    pre: dict[str, Any] | None = None,
    post: dict[str, Any] | None = None,
    exit_code: int = 0,
    failure_fingerprint: str | None = None,
    intent_hash: str | None = None,
    thresholds: dict[str, float] | None = None,
    extra: dict[str, Any] | None = None,
    streak_limit: int = 3,
) -> dict[str, Any]:
    """Check streak/threshold-fit against prior attempts and append the new attempt to the ledger."""
    curr_pcb = None
    if isinstance(post, dict) and post.get("pcb"):
        curr_pcb = str(post["pcb"])
    elif isinstance(pre, dict) and pre.get("pcb"):
        curr_pcb = str(pre["pcb"])

    check_res = check_streak_and_threshold_fit(
        project_dir,
        verb,
        failure_fingerprint if int(exit_code) != 0 else None,
        intent_hash=intent_hash,
        current_pcb_sha256=curr_pcb,
        current_thresholds=thresholds,
        streak_limit=streak_limit,
    )
    entry = append_entry(
        project_dir,
        verb,
        script_path=script_path,
        script_sha256=script_sha256,
        args=args,
        pre=pre,
        post=post,
        exit_code=exit_code,
        failure_fingerprint=failure_fingerprint,
        intent_hash=intent_hash,
        thresholds=thresholds,
        extra=extra,
    )
    return {
        "entry": entry,
        "check": check_res,
        "findings": check_res.get("findings") or [],
        "streak_triggered": bool(check_res.get("streak_triggered")),
        "threshold_fit_detected": bool(check_res.get("threshold_fit_detected")),
    }


def verify_provenance_chain(
    project_dir: str | Path,
    current_pcb_sha256: str | None = None,
) -> dict[str, Any]:
    """Validate `.pcbx/ledger.jsonl` hash-chain integrity and check `PROVENANCE_GAP`."""
    pdir = Path(project_dir).resolve()
    lp = ledger_path(pdir)
    findings: list[dict[str, Any]] = []

    if not lp.is_file():
        if current_pcb_sha256:
            findings.append(
                {
                    "code": "PROVENANCE_GAP",
                    "severity": "error",
                    "scope": "release",
                    "refs": [],
                    "nets": [],
                    "witness": {"reason": "missing_ledger", "current_pcb_sha256": current_pcb_sha256},
                    "repair": "Run PCB edits/verifications via `pcbx` to establish `.pcbx/ledger.jsonl` provenance.",
                }
            )
        return {
            "status": "PROVENANCE_GAP" if findings else "EMPTY",
            "entry_count": 0,
            "chain_valid": not bool(findings),
            "continuity_valid": not bool(findings),
            "pcb_accounted": not bool(current_pcb_sha256),
            "ledger_head": None,
            "findings": findings,
        }

    try:
        entries = read_ledger(pdir)
    except ValueError as exc:
        findings.append(
            {
                "code": "PROVENANCE_GAP",
                "severity": "error",
                "scope": "release",
                "refs": [],
                "nets": [],
                "witness": {"reason": "corrupt_jsonl", "error": str(exc)},
                "repair": "Ledger file is corrupt; inspect git history and restore intact `.pcbx/ledger.jsonl`.",
            }
        )
        return {
            "status": "PROVENANCE_GAP",
            "entry_count": 0,
            "chain_valid": False,
            "continuity_valid": False,
            "pcb_accounted": False,
            "ledger_head": None,
            "findings": findings,
        }

    expected_prev = GENESIS_HASH
    chain_valid = True
    continuity_valid = True
    prev_post_pcb: str | None = None
    latest_pcb_hash: str | None = None

    for idx, entry in enumerate(entries, start=1):
        seq = entry.get("seq")
        prev = entry.get("prev")
        stored_hash = entry.get("entry_hash")
        body = {k: v for k, v in entry.items() if k != "entry_hash"}
        recomputed = _canonical_hash(body)

        if seq != idx or prev != expected_prev or stored_hash != recomputed:
            chain_valid = False
            findings.append(
                {
                    "code": "PROVENANCE_GAP",
                    "severity": "error",
                    "scope": "release",
                    "refs": [],
                    "nets": [],
                    "witness": {
                        "reason": "hash_chain_broken",
                        "index": idx,
                        "expected_seq": idx,
                        "actual_seq": seq,
                        "expected_prev": expected_prev,
                        "actual_prev": prev,
                        "hash_match": stored_hash == recomputed,
                    },
                    "repair": "Ledger hash chain was tampered or truncated; rebuild provenance cleanly.",
                }
            )
            break

        expected_prev = str(stored_hash)

        pre_d = entry.get("pre")
        post_d = entry.get("post")
        pre_pcb = str(pre_d["pcb"]) if isinstance(pre_d, dict) and pre_d.get("pcb") else None
        post_pcb = str(post_d["pcb"]) if isinstance(post_d, dict) and post_d.get("pcb") else None

        # Prevent provenance laundering: every subsequent PCB-bearing entry must start from the previous post.pcb!
        if prev_post_pcb is not None and pre_pcb is not None and pre_pcb != prev_post_pcb:
            continuity_valid = False
            findings.append(
                {
                    "code": "PROVENANCE_GAP",
                    "severity": "error",
                    "scope": "release",
                    "refs": [],
                    "nets": [],
                    "witness": {
                        "reason": "pcb_continuity_gap",
                        "index": idx,
                        "seq": seq,
                        "verb": entry.get("verb"),
                        "expected_pre_pcb_sha256": prev_post_pcb,
                        "actual_pre_pcb_sha256": pre_pcb,
                    },
                    "repair": (
                        "An out-of-band PCB edit occurred between recorded ledger entries; "
                        "all PCB mutations must run through `pcbx edit` or `pcbx py`."
                    ),
                }
            )

        if post_pcb is not None:
            prev_post_pcb = post_pcb
            latest_pcb_hash = post_pcb
        elif pre_pcb is not None and prev_post_pcb is None:
            prev_post_pcb = pre_pcb

    pcb_accounted = True
    if current_pcb_sha256:
        if latest_pcb_hash is None or current_pcb_sha256 != latest_pcb_hash:
            pcb_accounted = False
            findings.append(
                {
                    "code": "PROVENANCE_GAP",
                    "severity": "error",
                    "scope": "release",
                    "refs": [],
                    "nets": [],
                    "witness": {
                        "reason": "unrecorded_pcb_hash",
                        "current_pcb_sha256": current_pcb_sha256,
                        "latest_recorded_pcb_sha256": latest_pcb_hash,
                    },
                    "repair": "Current `.kicad_pcb` hash does not match latest recorded `post.pcb` in `.pcbx/ledger.jsonl`; run mutations/checks via `pcbx`.",
                }
            )

    ledger_head = (
        {"seq": entries[-1].get("seq"), "entry_hash": entries[-1].get("entry_hash")}
        if entries
        else None
    )

    return {
        "status": "OK" if (chain_valid and continuity_valid and pcb_accounted) else "PROVENANCE_GAP",
        "entry_count": len(entries),
        "chain_valid": chain_valid,
        "continuity_valid": continuity_valid,
        "pcb_accounted": pcb_accounted,
        "latest_recorded_pcb_sha256": latest_pcb_hash,
        "ledger_head": ledger_head,
        "findings": findings,
    }


# ---------------------------------------------------------------------------
# Self-Test
# ---------------------------------------------------------------------------


def self_test() -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="pcbkit_ledger_test_") as td:
        proj = Path(td)
        tmp_script = proj / "scratch_edit.py"
        tmp_script.write_text("print('synthetic edit')\n", encoding="utf-8")

        pcb_a = "a" * 64
        pcb_b = "b" * 64

        # 1. Append with content-addressed script backup
        e1 = append_entry(
            proj,
            "check dc-ir",
            script_path=tmp_script,
            args=["--pcb", "board.kicad_pcb"],
            pre={"pcb": pcb_a},
            post={"pcb": pcb_a},
            exit_code=3,
            failure_fingerprint="fp_drop_01",
            intent_hash="spec_v1",
            thresholds={"max_drop_mv": 50.0},
        )
        assert e1["seq"] == 1 and e1["prev"] == GENESIS_HASH
        assert (proj / SCRIPTS_REL / f"{e1['script_sha256']}.py").is_file()

        # 2. Second identical failure -> streak count = 2, check threshold fit when loosened
        chk_tf = check_streak_and_threshold_fit(
            proj,
            "check dc-ir",
            "fp_drop_01",
            intent_hash="spec_v2",
            current_pcb_sha256=pcb_a,
            current_thresholds={"max_drop_mv": 95.0},
        )
        assert chk_tf["threshold_fit_detected"] is True
        assert any(f["code"] == "THRESHOLD_FIT_ACROSS_ATTEMPTS" for f in chk_tf["findings"])

        # 2b. Changing intent_hash (e.g. rc=4 syntax/schema fix) while keeping numeric thresholds equal or tighter MUST NOT fire!
        chk_same = check_streak_and_threshold_fit(
            proj,
            "check dc-ir",
            None,
            intent_hash="spec_v2_syntax_fix",
            current_pcb_sha256=pcb_a,
            current_thresholds={"max_drop_mv": 50.0},
        )
        assert chk_same["threshold_fit_detected"] is False
        chk_tighter = check_streak_and_threshold_fit(
            proj,
            "check dc-ir",
            None,
            intent_hash="spec_v3_tighter",
            current_pcb_sha256=pcb_a,
            current_thresholds={"max_drop_mv": 40.0},
        )
        assert chk_tighter["threshold_fit_detected"] is False

        # Append second failure to reach 3x streak on next check
        append_entry(
            proj,
            "check dc-ir",
            pre={"pcb": pcb_a},
            post={"pcb": pcb_a},
            exit_code=3,
            failure_fingerprint="fp_drop_01",
            intent_hash="spec_v1",
            thresholds={"max_drop_mv": 50.0},
        )
        chk_streak = check_streak_and_threshold_fit(
            proj,
            "check dc-ir",
            "fp_drop_01",
            intent_hash="spec_v1",
            current_pcb_sha256=pcb_a,
        )
        assert chk_streak["streak_triggered"] is True
        assert chk_streak["streak_count"] == 3
        assert any(f["code"] == "STREAK" for f in chk_streak["findings"])

        # 3. Safe archive (zero rm) + boundary confinement (reject outside, .pcbx, tools/archive)
        old_file = proj / "old_draft.txt"
        old_file.write_text("superseded", encoding="utf-8")
        arc = archive_paths(proj, [old_file], reason="superseded_by_v2")
        assert arc["status"] == "OK"
        assert not old_file.exists()
        assert Path(arc["moved"][0]["to"]).is_file()

        outside_file = proj.parent / "outside_guard.txt"
        outside_file.write_text("do not move", encoding="utf-8")
        try:
            for bad_target in (outside_file, "../outside_guard.txt", ".pcbx", ".pcbx/ledger.jsonl", "tools/archive", "tools"):
                try:
                    archive_paths(proj, [bad_target])
                    raise AssertionError(f"Expected ValueError for forbidden archive target: {bad_target}")
                except ValueError:
                    pass
            assert outside_file.is_file()
        finally:
            if outside_file.exists():
                outside_file.unlink()

        # 3b. Protected archive denylist (ARCHIVE_PROTECTED_PATH): live *.lock ALWAYS blocked, CAD/deliverables need force_cad=True
        for prot_name in (".pcb-route.lock", ".pcbx-tx.lock", "STATUS.md", "final_report.md", "board.kicad_pcb", "parts.lock.json", "design.intent.json"):
            pf = proj / prot_name
            pf.write_text("protected\n", encoding="utf-8")
            try:
                archive_paths(proj, [pf])
                raise AssertionError(f"Expected ArchiveProtectedPathError for protected file: {prot_name}")
            except ArchiveProtectedPathError as exc:
                assert exc.code == "ARCHIVE_PROTECTED_PATH" and exc.exit_code == 4
            assert pf.is_file()
        # Live lockfiles must STILL be blocked even with force_cad=True
        try:
            archive_paths(proj, [proj / ".pcb-route.lock"], force_cad=True)
            raise AssertionError("Expected ArchiveProtectedPathError for .pcb-route.lock even with force_cad=True")
        except ArchiveProtectedPathError:
            pass
        # Primary CAD/contract file succeeds when force_cad=True
        arc_fc = archive_paths(proj, [proj / "parts.lock.json"], reason="explicit_override", force_cad=True)
        assert arc_fc["status"] == "OK" and not (proj / "parts.lock.json").exists()

        # 3c. Content-hashed STREAK fingerprint resets when findings change (genuine progress!)
        fp_v1 = compute_content_fingerprint("check-drc", 3, findings=[{"code": "DESIGN_VIOLATION", "severity": "error", "witness": {"unconnected_count": 10}}])
        fp_v2 = compute_content_fingerprint("check-drc", 3, findings=[{"code": "DESIGN_VIOLATION", "severity": "error", "witness": {"unconnected_count": 5}}])
        assert fp_v1 is not None and fp_v2 is not None and fp_v1 != fp_v2
        assert fp_v1 == compute_content_fingerprint("check-drc", 3, findings=[{"code": "DESIGN_VIOLATION", "severity": "error", "witness": {"unconnected_count": 10}}])

        # 3d. PCB hash discontinuity helper
        assert check_pcb_hash_discontinuity(proj, pcb_a) is None
        disc = check_pcb_hash_discontinuity(proj, pcb_b)
        assert disc is not None and disc["code"] == "PCB_HASH_DISCONTINUITY" and disc["severity"] == "warning"

        # 4. Provenance chain verification: valid for pcb_a, PROVENANCE_GAP for unrecorded pcb_b, ledger_head present
        v_ok = verify_provenance_chain(proj, current_pcb_sha256=pcb_a)
        assert v_ok["status"] == "OK" and v_ok["chain_valid"] and v_ok["continuity_valid"] and v_ok["pcb_accounted"]
        assert v_ok["ledger_head"] is not None and v_ok["ledger_head"]["seq"] == 4

        v_gap = verify_provenance_chain(proj, current_pcb_sha256=pcb_b)
        assert v_gap["status"] == "PROVENANCE_GAP"
        assert any(f["code"] == "PROVENANCE_GAP" for f in v_gap["findings"])

        # 4b. Provenance laundering test: out-of-band edit to pcb_b followed by noop py (pre=pcb_b, post=pcb_b)
        # MUST be caught as pcb_continuity_gap!
        append_entry(proj, "py:noop.py", pre={"pcb": pcb_b}, post={"pcb": pcb_b}, exit_code=0)
        v_launder = verify_provenance_chain(proj, current_pcb_sha256=pcb_b)
        assert v_launder["status"] == "PROVENANCE_GAP"
        assert v_launder["continuity_valid"] is False
        assert any(f["witness"].get("reason") == "pcb_continuity_gap" for f in v_launder["findings"])

        # 5. Tampering detection on ledger line
        lp = ledger_path(proj)
        lines = lp.read_text(encoding="utf-8").splitlines()
        tampered = json.loads(lines[0])
        tampered["exit"] = 0
        lines[0] = json.dumps(tampered)
        lp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        v_tamper = verify_provenance_chain(proj, current_pcb_sha256=pcb_a)
        assert v_tamper["chain_valid"] is False
        assert any(f["code"] == "PROVENANCE_GAP" for f in v_tamper["findings"])

    return {
        "module": "core.pcbkit.ledger",
        "self_test": "PASS",
        "checks": [
            "append_hash_chain_and_script_backup",
            "threshold_fit_across_attempts",
            "streak_3x_detection",
            "safe_archive_no_rm_and_path_confinement",
            "provenance_gap_laundering_and_tamper_detection",
        ],
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Append-only hash-chained provenance ledger")
    ap.add_argument("--self-test", action="store_true", help="Run built-in unit self-test")
    ap.add_argument("--verify", type=str, help="Verify provenance chain in project directory")
    ap.add_argument("--pcb", type=str, help="Optional current PCB file to check against ledger")
    args = ap.parse_args()
    if args.self_test:
        print(json.dumps(self_test(), indent=2))
        sys.exit(0)
    if args.verify:
        pcb_sha = sha256_file(args.pcb) if args.pcb else None
        res = verify_provenance_chain(args.verify, current_pcb_sha256=pcb_sha)
        print(json.dumps(res, indent=2))
        sys.exit(0 if res["status"] == "OK" else 5)
    ap.print_help()


if __name__ == "__main__":
    main()

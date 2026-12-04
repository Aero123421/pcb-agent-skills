#!/usr/bin/env python3
"""12-Stage Parallel Cached Verification Runner, `pcbx next` & `STATUS.md` (`core/pcbkit/verify_runner.py`).

Pure-stdlib MIT module providing:
- 12-stage parallel DAG verification (`run_verify`) with content-addressed caching under
  `verify/.cache/verify_cache.json` keyed by `(tool_sha256, ir_section_sha256,
  intent_section_sha256, artifact_sha256)`:
    1.  `ir_sync`           — rebuild/verify `verify/design.ir.json` (ignoring archive/backups)
    2.  `intent_check`      — validate `design.intent.json` if present
    3.  `erc_sch`           — KiCad schematic ERC (`--severity-all`)
    4.  `parts_lock`        — `parts_lock.py` check if `parts.lock.json` exists
    5.  `drc_pcb`           — KiCad PCB DRC (`--severity-all`)
    6.  `parity`            — schematic-to-PCB parity & DRU sentinel check (`sentinel_drc.py`)
    7.  `placement_mcad`    — `unsat_check.py --mode verify` + `mcad_fit_gate.py`
    8.  `dc_ir_pdn`         — `dc_ir_gate.py` + `pdn_sim_gate.py`
    9.  `return_emc`        — `return_path_gate.py` + `emc_si_gate.py`
    10. `thermal_spice`     — `thermal_green2d.py` / `thermal_3d_fem.py` + `spice_mc_gate.py`
    11. `fab_silk`          — `fab_geometry_gate.py` + `silk_placer.py --dry-run` + `jlc_order_gate.py`
    12. `aggregate_signoff` — universal `pcb_sha256`/`sch_sha256` freshness audit (`STALE_STAGE_REPORT`),
                              ledger summary, ranked `next_actions`, `STATUS.md` generation
- Universal archive/backup exclusion (`**/archive/**`, `**/backups/**`, `**/.pcb-route-mirror/**`, `**/.pcbx-tx/**`).
- `compute_next_actions(project_dir)` with `PCB_RUN_BUDGET_S` phase budget tracking.
- `write_status_md(project_dir)` concise Markdown status dashboard.
- Terra anti-abort `CONTINUE: <next concrete command>` directive on recoverable exits (3 or 4).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover (non-POSIX fallback)
    fcntl = None  # type: ignore[assignment]

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from pcbkit import design_ir, intent as intent_mod, ledger, report as report_mod, transaction
else:
    from . import design_ir, intent as intent_mod, ledger, report as report_mod, transaction

STAGE_ORDER: tuple[str, ...] = (
    "ir_sync",
    "intent_check",
    "erc_sch",
    "parts_lock",
    "drc_pcb",
    "parity",
    "placement_mcad",
    "dc_ir_pdn",
    "return_emc",
    "thermal_spice",
    "fab_silk",
    "aggregate_signoff",
)

WAVE_1_STAGES: tuple[str, ...] = ("intent_check", "erc_sch", "parts_lock", "drc_pcb", "parity")
WAVE_2_STAGES: tuple[str, ...] = ("placement_mcad", "dc_ir_pdn", "return_emc", "thermal_spice", "fab_silk")

EXCLUDED_DIR_NAMES: frozenset[str] = frozenset(
    {
        "archive",
        "archives",
        "backup",
        "backups",
        ".pcb-route-mirror",
        ".pcbx-tx",
        ".pcbx",
        ".cache",
        ".git",
        "__pycache__",
        "node_modules",
    }
)

_NON_STAGE_VERIFY_FILES: frozenset[str] = frozenset(
    {
        "design.ir.json",
        "design.intent.json",
        "verify_report.json",
        "verify_cache.json",
        "release_attestation.json",
        "parts.lock.json",
    }
)

_SCRATCH_PREVIEW_SUFFIXES: tuple[str, ...] = (
    "_preview.json",
    "_draft.json",
    "_initial.json",
    "_baseline.json",
)


def get_verify_runner_sha256() -> str:
    """Return the real SHA-256 hex digest of this `verify_runner.py` file (never None)."""
    digest = report_mod.sha256_file(Path(__file__).resolve())
    if digest:
        return digest
    return hashlib.sha256(Path(__file__).resolve().read_bytes()).hexdigest()


def _parse_install_manifest(manifest_path: Path) -> list[tuple[str, str]]:
    """Parse `.install_manifest.sha256` (supports sha256sum text format or JSON dict)."""
    raw = manifest_path.read_text(encoding="utf-8", errors="replace").strip()
    if not raw:
        return []
    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            return []
        if isinstance(obj, dict):
            mapping = obj.get("files") if isinstance(obj.get("files"), dict) else obj
            if isinstance(mapping, dict):
                out: list[tuple[str, str]] = []
                for k, v in mapping.items():
                    if isinstance(k, str) and isinstance(v, str) and re.fullmatch(r"[0-9a-fA-F]{64}", v.strip()):
                        out.append((k.strip(), v.strip().lower()))
                return out
        return []
    entries: list[tuple[str, str]] = []
    for line in raw.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        m = re.match(r"^([0-9a-fA-F]{64})\s+[*]?(.+)$", s)
        if m:
            entries.append((m.group(2).strip(), m.group(1).lower()))
    return entries


def audit_toolchain_integrity(manifest_path: Path | None = None) -> list[dict[str, Any]]:
    """Verify installed core files against an optional `.install_manifest.sha256` beside `core/pcbkit`.

    Returns `TOOLCHAIN_MODIFIED` (`scope=release`) finding(s) if any listed file disagrees or is missing.
    """
    pcbkit_dir = Path(__file__).resolve().parent
    core_dir = pcbkit_dir.parent
    repo_root = core_dir.parent

    target_manifest: Path | None = None
    if manifest_path is not None:
        if manifest_path.is_file():
            target_manifest = manifest_path.resolve()
    else:
        for cand in (
            pcbkit_dir / ".install_manifest.sha256",
            core_dir / ".install_manifest.sha256",
            repo_root / ".install_manifest.sha256",
        ):
            if cand.is_file():
                target_manifest = cand.resolve()
                break

    if target_manifest is None:
        return []

    entries = _parse_install_manifest(target_manifest)
    if not entries:
        return []

    base_dir = target_manifest.parent
    mismatches: list[dict[str, Any]] = []
    for rel_str, expected_sha in entries:
        rel_norm = rel_str.lstrip("./").replace("\\", "/")
        resolved_file: Path | None = None
        for root_cand in (base_dir, core_dir, repo_root):
            try:
                cand_path = (root_cand / rel_norm).resolve()
                if not cand_path.is_relative_to(root_cand.resolve()):
                    continue
            except ValueError:
                continue
            if cand_path.is_file():
                resolved_file = cand_path
                break
        if resolved_file is None:
            mismatches.append({"file": rel_str, "expected_sha256": expected_sha, "actual_sha256": None, "reason": "missing"})
            continue
        actual_sha = report_mod.sha256_file(resolved_file)
        if not actual_sha or actual_sha.lower() != expected_sha.lower():
            mismatches.append(
                {
                    "file": rel_str,
                    "expected_sha256": expected_sha,
                    "actual_sha256": actual_sha,
                    "reason": "sha256_mismatch",
                }
            )

    if not mismatches:
        return []

    return [
        report_mod.make_finding(
            "TOOLCHAIN_MODIFIED",
            severity="error",
            scope="release",
            witness={
                "manifest": str(target_manifest),
                "mismatch_count": len(mismatches),
                "mismatches": mismatches[:20],
            },
            message=f"Toolchain integrity check failed: {len(mismatches)} core file(s) disagree with `{target_manifest.name}`.",
            repair="Restore an unmodified toolchain installation via `scripts/install.sh` and re-run verification.",
        )
    ]


def _audit_visual_signoff(
    project_dir: Path,
    current_pcb_sha: str | None,
    *,
    tier: str,
    require_visual_signoff: bool = False,
) -> tuple[list[dict[str, Any]], int, dict[str, Any]]:
    """Verify `verify/VISUAL_SIGNOFF.md` when visual pack exists or `--require-visual-signoff` is passed."""
    pdir = project_dir.resolve()
    manifest = pdir / "verify" / "visual_pack" / "visual_pack_manifest.json"
    should_check = manifest.is_file() or bool(require_visual_signoff)
    if not should_check:
        return [], report_mod.EXIT_PASS, {"checked": False, "visual_pack_present": False}

    verify_dir = pdir / "verify"
    signoff_file: Path | None = None
    if verify_dir.is_dir():
        for child in sorted(verify_dir.iterdir()):
            if child.is_file() and child.name.lower() == "visual_signoff.md":
                signoff_file = child.resolve()
                break

    reason: str | None = None
    prefix_expected = (current_pcb_sha[:8].lower() if (current_pcb_sha and len(current_pcb_sha) >= 8) else None)
    if signoff_file is None:
        reason = "missing_visual_signoff_md"
    else:
        try:
            content = signoff_file.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            content = ""
        if not content:
            reason = "empty_visual_signoff_md"
        elif prefix_expected and prefix_expected not in content.lower():
            reason = "pcb_sha256_prefix_not_referenced"

    if reason is None:
        return (
            [],
            report_mod.EXIT_PASS,
            {
                "checked": True,
                "verified": True,
                "visual_pack_present": manifest.is_file(),
                "signoff_file": str(signoff_file),
            },
        )

    is_error = bool(tier == "release" or require_visual_signoff)
    sev = "error" if is_error else "warning"
    scope = "release" if is_error else "board"
    rc = report_mod.EXIT_VALIDATION_INCOMPLETE if is_error else report_mod.EXIT_PASS
    msg_detail = {
        "missing_visual_signoff_md": "verify/VISUAL_SIGNOFF.md is missing.",
        "empty_visual_signoff_md": "verify/VISUAL_SIGNOFF.md is empty.",
        "pcb_sha256_prefix_not_referenced": f"verify/VISUAL_SIGNOFF.md does not reference current pcb_sha256 prefix `{prefix_expected}`.",
    }[reason]
    finding = report_mod.make_finding(
        "VISUAL_SIGNOFF_MISSING",
        severity=sev,
        scope=scope,
        witness={
            "reason": reason,
            "visual_pack_present": manifest.is_file(),
            "require_visual_signoff": bool(require_visual_signoff),
            "expected_pcb_sha256_prefix": prefix_expected,
            "signoff_file": str(signoff_file) if signoff_file else None,
        },
        message=f"Visual inspection signoff incomplete: {msg_detail}",
        repair="Review all PNGs in `verify/visual_pack/` and record signoff in `verify/VISUAL_SIGNOFF.md` referencing the current `pcb_sha256` prefix (>= 8 hex chars).",
    )
    return (
        [finding],
        rc,
        {
            "checked": True,
            "verified": False,
            "reason": reason,
            "visual_pack_present": manifest.is_file(),
            "signoff_file": str(signoff_file) if signoff_file else None,
        },
    )


# ---------------------------------------------------------------------------
# Path Filtering, Hashing & Runtime Discovery
# ---------------------------------------------------------------------------


def is_excluded_path(path: Path, root: Path | None = None) -> bool:
    """Return True if `path` resides inside any archive/backup/mirror/temp directory."""
    if root is not None:
        try:
            rel_parts = path.resolve().relative_to(root.resolve()).parts
        except ValueError:
            try:
                rel_parts = path.relative_to(root).parts
            except ValueError:
                rel_parts = (path.name,)
    else:
        rel_parts = path.parts
    for part in rel_parts[:-1]:
        low = part.lower()
        if low in EXCLUDED_DIR_NAMES or low.endswith("-backups") or low.endswith(".backups"):
            return True
    name = path.name
    if report_mod.is_ignored_kicad_filename(name) or name.endswith(".bak"):
        return True
    return False


def discover_project_pcb(project_dir: Path, explicit_pcb: str | Path | None = None) -> Path | None:
    if explicit_pcb is not None:
        p = Path(explicit_pcb).resolve()
        return p if p.is_file() else None
    pdir = project_dir.resolve()
    direct = report_mod.discover_pcb(pdir, strict=False)
    if direct is not None and not is_excluded_path(direct, pdir):
        return direct
    found: list[Path] = []
    for p in sorted(pdir.rglob("*.kicad_pcb")):
        if p.is_file() and not is_excluded_path(p, pdir):
            # Restrict auto-discovery depth to max 2 levels below project root
            try:
                if len(p.relative_to(pdir).parts) <= 2:
                    found.append(p.resolve())
            except ValueError:
                pass
    if len(found) == 1:
        return found[0]
    return None


def discover_project_schematics(project_dir: Path, pcb_path: Path | None = None) -> list[Path]:
    """Discover all `.kicad_sch` files reachable from the root schematic.

    Never silently drops sub-sheets reachable from the root schematic so `sch_sha256`
    and ERC inputs remain 100% consistent.
    """
    pdir = project_dir.resolve()
    pro = sorted(
        p for p in pdir.glob("*.kicad_pro") if p.is_file() and not is_excluded_path(p, pdir)
    )
    pro_path = pro[0] if pro else None
    raw_sch = design_ir._discover_schematic_tree(pdir, pro_path, pcb_path)
    return [p for p in raw_sch if p.is_file()]


def _xdg_data_home() -> Path:
    val = os.environ.get("XDG_DATA_HOME", "").strip()
    return Path(val).expanduser() if val else (Path.home() / ".local" / "share")


def _discover_skills_dirs() -> list[Path]:
    core_dir = Path(__file__).resolve().parents[1]
    cfg_path = _xdg_data_home() / "pcb-agent-skills" / "config.json"
    cfg_skills: Path | None = None
    if cfg_path.is_file():
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("skills_dir"):
                cfg_skills = Path(str(data["skills_dir"])).expanduser()
        except Exception:
            pass
    cands = [
        Path(os.environ["PCBX_SKILLS_DIR"]).expanduser() if os.environ.get("PCBX_SKILLS_DIR") else None,
        core_dir.parent / "skills",
        cfg_skills,
        Path.home() / ".agents" / "skills",
    ]
    out: list[Path] = []
    for c in cands:
        if c and c.is_dir():
            r = c.resolve()
            if r not in out:
                out.append(r)
    return out


def find_skill_script(filename: str) -> Path | None:
    for sroot in _discover_skills_dirs():
        for skill_dir in sorted(sroot.glob("pcb-*")):
            cand = skill_dir / "scripts" / filename
            if cand.is_file():
                return cand.resolve()
    return None


def resolve_kicad_cli() -> str | None:
    env_cli = os.environ.get("PCB_KICAD_CLI", "").strip()
    if env_cli and os.access(env_cli, os.X_OK):
        return env_cli
    for name in ("kicad10-cli", "kicad-cli"):
        hit = shutil.which(name)
        if hit:
            return hit
    local_bin = Path.home() / ".local" / "bin" / "kicad10-cli"
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
        return str(local_bin)
    return None


def resolve_core_python() -> str:
    env_py = os.environ.get("PCB_TOOLS_PYTHON", "").strip()
    if env_py and os.access(env_py, os.X_OK):
        return env_py
    for name in ("pcb-python", "python3"):
        hit = shutil.which(name)
        if hit:
            return hit
    return sys.executable


def resolve_mcad_python() -> str | None:
    venvs_root = _xdg_data_home() / "pcb-tools" / "venvs"
    for c in (
        os.environ.get("MCAD_PYTHON"),
        shutil.which("mcad-python"),
        str(venvs_root / "mcad-py" / "bin" / "python"),
        str(venvs_root / "mcad" / "bin" / "python"),
    ):
        if c and Path(c).is_file() and os.access(c, os.X_OK):
            return c
    return None


def _child_env() -> dict[str, str]:
    core_dir = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    py_entries = [str(core_dir), str(core_dir.parent)]
    if env.get("PYTHONPATH"):
        py_entries.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(py_entries)
    env["LC_ALL"] = "C"
    return env


def _sha256_canonical(obj: Any) -> str:
    blob = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _hash_paths(paths: list[Path | None], *, root: Path | None = None) -> str:
    h = hashlib.sha256()
    seen: list[Path] = []
    for p in paths:
        if p is None:
            continue
        rp = p.resolve()
        if rp.is_file():
            seen.append(rp)
        elif rp.is_dir():
            for child in sorted(rp.rglob("*")):
                if child.is_file() and not is_excluded_path(child, rp):
                    seen.append(child.resolve())
    unique_files = sorted(set(seen))
    base_root: Path | None = root.resolve() if root is not None else None
    if base_root is None and len(unique_files) > 1:
        try:
            base_root = Path(os.path.commonpath([str(fp) for fp in unique_files]))
        except ValueError:
            base_root = None
    entries: list[tuple[str, str]] = []
    for fp in unique_files:
        if base_root is not None:
            try:
                rel_key = fp.relative_to(base_root).as_posix()
            except ValueError:
                rel_key = fp.as_posix()
        else:
            rel_key = fp.name
        entries.append((rel_key, report_mod.sha256_file(fp) or ""))
    entries.sort()
    for rel_key, digest in entries:
        h.update(f"{rel_key}:{digest}\n".encode("utf-8"))
    return h.hexdigest()


def _core_tree_paths() -> list[Path]:
    pcbkit_dir = Path(__file__).resolve().parent
    files = sorted(
        p for p in pcbkit_dir.glob("*")
        if p.is_file() and p.suffix in (".py", ".json")
    )
    return files


def _compute_stage_cache_key(
    stage_name: str,
    tier: str,
    tool_paths: list[Path | None],
    ir_section: Any,
    intent_section: Any,
    artifact_paths: list[Path | None],
    *,
    project_dir: Path | None = None,
) -> dict[str, str]:
    all_tool_paths: list[Path | None] = [*_core_tree_paths(), *tool_paths]
    tool_sha = _hash_paths(all_tool_paths)
    ir_sec_sha = _sha256_canonical(ir_section)
    intent_sec_sha = _sha256_canonical(intent_section)
    art_sha = _hash_paths(artifact_paths, root=project_dir)
    combined = _sha256_canonical(
        {
            "stage": stage_name,
            "tier": tier,
            "tool_sha256": tool_sha,
            "ir_section_sha256": ir_sec_sha,
            "intent_section_sha256": intent_sec_sha,
            "artifact_sha256": art_sha,
            "kicad_cli": resolve_kicad_cli() or "",
            "core_python": resolve_core_python(),
        }
    )
    return {
        "key": combined,
        "tool_sha256": tool_sha,
        "ir_section_sha256": ir_sec_sha,
        "intent_section_sha256": intent_sec_sha,
        "artifact_sha256": art_sha,
    }


def _find_first_existing(project_dir: Path, candidates: list[str | Path | None]) -> Path | None:
    pdir = project_dir.resolve()
    for c in candidates:
        if not c:
            continue
        p = Path(c)
        cand = p if p.is_absolute() else (pdir / p)
        if cand.is_file() and not is_excluded_path(cand, pdir):
            return cand.resolve()
    return None


_CAM_EXTS: frozenset[str] = frozenset(
    {
        ".gbr", ".gtl", ".gbl", ".gts", ".gbs", ".gto", ".gbo", ".gtp", ".gbp", ".gm1", ".gm2",
        ".g1", ".g2", ".g3", ".g4", ".g5", ".g6", ".g7", ".g8", ".drl", ".xln", ".zip",
    }
)


def _find_fab_gerber_target(project_dir: Path, explicit: str | Path | None = None) -> Path | None:
    pdir = project_dir.resolve()
    if explicit:
        p = Path(explicit)
        cand = p if p.is_absolute() else (pdir / p)
        if cand.exists():
            return cand.resolve()
        return None
    for sub in ("fab", "fab-review", "gerbers", "gerber", "cam", "manufacturing", "production"):
        d = pdir / sub
        if d.is_dir() and not is_excluded_path(d, pdir):
            # Prefer nested `gerbers/` subdirectory if it holds loose Gerber/drill files
            g_sub = d / "gerbers"
            if g_sub.is_dir() and not is_excluded_path(g_sub, pdir):
                has_sub = any(
                    f.is_file() and not is_excluded_path(f, pdir) and f.suffix.lower() in _CAM_EXTS
                    for f in g_sub.iterdir()
                )
                if has_sub:
                    return g_sub.resolve()
            has_gbr = any(
                f.is_file() and not is_excluded_path(f, pdir) and f.suffix.lower() in _CAM_EXTS
                for f in d.rglob("*")
            )
            if has_gbr:
                return d.resolve()
    return None


def _discover_all_sim_specs(project_dir: Path, explicit: str | Path | None = None, intent_doc: dict[str, Any] | None = None) -> list[Path]:
    """Discover ALL matching SPICE `.sim.json` / `spice_spec.json` files across root, verify/, specs/, and sim/."""
    pdir = project_dir.resolve()
    if explicit:
        p = Path(explicit)
        cand = p if p.is_absolute() else (pdir / p)
        return [cand.resolve()] if cand.is_file() else []
    found: list[Path] = []
    seen: set[Path] = set()

    def _add(p: Path) -> None:
        rp = p.resolve()
        if rp.is_file() and not is_excluded_path(rp, pdir) and rp not in seen:
            seen.add(rp)
            found.append(rp)

    for rel in ("spice_spec.json", "verify/spice_spec.json", "specs/spice_spec.json", "sim/spice_spec.json"):
        _add(pdir / rel)
    for search_dir in (pdir, pdir / "verify", pdir / "specs", pdir / "sim"):
        if not search_dir.is_dir() or is_excluded_path(search_dir, pdir):
            continue
        for cand in sorted(search_dir.glob("*.sim.json")):
            _add(cand)
        for cand in sorted(search_dir.glob("*-spice.json")):
            _add(cand)
    if isinstance(intent_doc, dict):
        analog = intent_doc.get("analog")
        if isinstance(analog, dict):
            for entry in analog.get("spice_specs") or []:
                if isinstance(entry, str) and entry.strip() and entry.strip().lower() != "none":
                    ep = Path(entry.strip())
                    _add(ep if ep.is_absolute() else (pdir / ep))
    return sorted(found)


def _discover_all_pdn_specs(project_dir: Path, explicit: str | Path | None = None, intent_doc: dict[str, Any] | None = None) -> list[Path]:
    """Discover ALL matching PDN spec files across root, verify/, specs/, and sim/."""
    pdir = project_dir.resolve()
    if explicit:
        p = Path(explicit)
        cand = p if p.is_absolute() else (pdir / p)
        return [cand.resolve()] if cand.is_file() else []
    found: list[Path] = []
    seen: set[Path] = set()

    def _add(p: Path) -> None:
        rp = p.resolve()
        if rp.is_file() and not is_excluded_path(rp, pdir) and rp not in seen:
            seen.add(rp)
            found.append(rp)

    for rel in (
        "pdn_spec.json",
        "verify/pdn_spec.json",
        "specs/pdn_spec.json",
        "specs/pdn.json",
        "sim/pdn_spec.json",
        "sim/pdn.json",
    ):
        _add(pdir / rel)
    for search_dir in (pdir, pdir / "verify", pdir / "specs", pdir / "sim"):
        if not search_dir.is_dir() or is_excluded_path(search_dir, pdir):
            continue
        for pat in ("pdn_*.json", "pdn-*.json", "*_pdn.json", "*-pdn.json", "*.pdn.json"):
            for cand in sorted(search_dir.glob(pat)):
                _add(cand)
    if isinstance(intent_doc, dict):
        power = intent_doc.get("power")
        if isinstance(power, dict):
            pdn_sec = power.get("pdn")
            if isinstance(pdn_sec, dict):
                for entry in pdn_sec.get("pdn_specs") or pdn_sec.get("specs") or []:
                    if isinstance(entry, str) and entry.strip() and entry.strip().lower() != "none":
                        ep = Path(entry.strip())
                        _add(ep if ep.is_absolute() else (pdir / ep))
    return sorted(found)


# Critical KiCad .kicad_pro DRC/ERC rules that MUST NEVER be downgraded to `ignore` or `warning`
_CRITICAL_DRC_RULES: frozenset[str] = frozenset(
    {
        "shorting_items",
        "tracks_crossing",
        "clearance",
        "unconnected_items",
        "copper_edge_clearance",
        "hole_clearance",
        "solder_mask_bridge",
        "annular_width",
        "creepage",
        "invalid_outline",
        "zones_intersect",
    }
)
# Rules whose KiCad stock default is `warning` (must never be silenced to `ignore`)
_CRITICAL_DRC_NO_IGNORE_RULES: frozenset[str] = frozenset(
    {
        "footprint_symbol_mismatch",
    }
)
_CRITICAL_ERC_RULES: frozenset[str] = frozenset(
    {
        "pin_not_connected",
        "power_pin_not_driven",
        "duplicate_reference",
        "unannotated",
        "pin_to_pin",
    }
)
_CRITICAL_ERC_NO_IGNORE_RULES: frozenset[str] = frozenset(
    {
        "pin_not_driven",
        "multiple_net_names",
    }
)
# KiCad stock default 12x12 ERC pin conflict matrix (0=OK, 1=Warning, 2=Error).
# Rows/cols follow KiCad ELECTRICAL_PINTYPE order (erc_settings.cpp).
_KICAD_ERC_PIN_TYPE_NAMES: tuple[str, ...] = (
    "input",
    "output",
    "bidirectional",
    "tri_state",
    "passive",
    "free",
    "unspecified",
    "power_in",
    "power_out",
    "open_collector",
    "open_emitter",
    "no_connect",
)
_KICAD_DEFAULT_ERC_PIN_MAP: tuple[tuple[int, ...], ...] = (
    (0, 0, 0, 0, 0, 0, 1, 0, 0, 0, 0, 2),  # 0: input
    (0, 2, 0, 1, 0, 0, 1, 0, 2, 2, 2, 2),  # 1: output
    (0, 0, 0, 0, 0, 0, 1, 0, 1, 0, 1, 2),  # 2: bidirectional
    (0, 1, 0, 0, 0, 0, 1, 1, 2, 1, 1, 2),  # 3: tri_state
    (0, 0, 0, 0, 0, 0, 1, 0, 0, 0, 0, 2),  # 4: passive
    (0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 2),  # 5: free
    (1, 1, 1, 1, 1, 0, 1, 1, 1, 1, 1, 2),  # 6: unspecified
    (0, 0, 0, 1, 0, 0, 1, 0, 0, 0, 0, 2),  # 7: power_in
    (0, 2, 1, 2, 0, 0, 1, 0, 2, 2, 2, 2),  # 8: power_out
    (0, 2, 0, 1, 0, 0, 1, 0, 2, 0, 0, 2),  # 9: open_collector
    (0, 2, 1, 1, 0, 0, 1, 0, 2, 0, 0, 2),  # 10: open_emitter
    (2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2),  # 11: no_connect
)


def _write_sanitized_kicad_pro(src_pro: Path, dst_pro: Path) -> None:
    """Write a sanitized `.kicad_pro` copy with rule_severities, pin_map, and DRC/ERC exclusions stripped.

    Preserves physical design rules (netclasses, clearance/width/drill limits, plot settings)
    while guaranteeing KiCad runs DRC & ERC with true default severities, default pin-conflict matrix,
    and zero exclusions.
    """
    try:
        data = json.loads(src_pro.read_text(encoding="utf-8"))
    except Exception:
        shutil.copy2(src_pro, dst_pro)
        return
    if not isinstance(data, dict):
        shutil.copy2(src_pro, dst_pro)
        return

    board = data.get("board")
    if isinstance(board, dict):
        ds = board.get("design_settings")
        if isinstance(ds, dict):
            ds.pop("rule_severities", None)
            ds.pop("drc_exclusions", None)
    data.pop("drc_exclusions", None)

    erc = data.get("erc")
    if isinstance(erc, dict):
        erc.pop("rule_severities", None)
        erc.pop("erc_exclusions", None)
        erc.pop("pin_map", None)
    data.pop("erc_exclusions", None)

    dst_pro.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def audit_kicad_pro_tamper(project_dir: Path, *, mode: str = "both") -> list[dict[str, Any]]:
    """Inspect `.kicad_pro` for downgraded critical DRC/ERC rule_severities or unwaived exclusions."""
    pdir = project_dir.resolve()
    findings: list[dict[str, Any]] = []
    for pro in sorted(pdir.glob("*.kicad_pro")):
        if not pro.is_file() or is_excluded_path(pro, pdir):
            continue
        try:
            data = json.loads(pro.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue

        board = data.get("board") if isinstance(data.get("board"), dict) else {}
        ds = board.get("design_settings") if isinstance(board.get("design_settings"), dict) else {}

        if mode in ("both", "drc"):
            drc_sevs = ds.get("rule_severities") if isinstance(ds.get("rule_severities"), dict) else {}
            downgraded_drc = {
                k: v for k, v in drc_sevs.items()
                if (str(k) in _CRITICAL_DRC_RULES and str(v).lower() in ("ignore", "warning"))
                or (str(k) in _CRITICAL_DRC_NO_IGNORE_RULES and str(v).lower() == "ignore")
            }
            if downgraded_drc:
                findings.append(
                    report_mod.make_finding(
                        "UNSOUND_TAMPER",
                        severity="error",
                        scope="release",
                        witness={"file": pro.name, "downgraded_drc_rules": downgraded_drc},
                        message=f"Project file `{pro.name}` downgrades critical DRC rule(s): {', '.join(f'{k}={v}' for k, v in sorted(downgraded_drc.items()))}.",
                        repair=f"Restore default error severity for critical DRC rules in `{pro.name}` and fix the real layout violation.",
                    )
                )
            drc_excl = ds.get("drc_exclusions") or data.get("drc_exclusions") or []
            if isinstance(drc_excl, list) and len(drc_excl) > 0:
                findings.append(
                    report_mod.make_finding(
                        "UNSOUND_TAMPER",
                        severity="error",
                        scope="release",
                        witness={"file": pro.name, "drc_exclusions_count": len(drc_excl), "drc_exclusions": drc_excl[:10]},
                        message=f"Project file `{pro.name}` contains {len(drc_excl)} unwaived DRC exclusion(s).",
                        repair=f"Remove drc_exclusions from `{pro.name}` and fix the underlying DRC violations.",
                    )
                )

        if mode in ("both", "erc"):
            erc = data.get("erc") if isinstance(data.get("erc"), dict) else {}
            erc_sevs = erc.get("rule_severities") if isinstance(erc.get("rule_severities"), dict) else {}
            downgraded_erc = {
                k: v for k, v in erc_sevs.items()
                if (str(k) in _CRITICAL_ERC_RULES and str(v).lower() in ("ignore", "warning"))
                or (str(k) in _CRITICAL_ERC_NO_IGNORE_RULES and str(v).lower() == "ignore")
            }
            if downgraded_erc:
                findings.append(
                    report_mod.make_finding(
                        "UNSOUND_TAMPER",
                        severity="error",
                        scope="release",
                        witness={"file": pro.name, "downgraded_erc_rules": downgraded_erc},
                        message=f"Project file `{pro.name}` downgrades critical ERC rule(s): {', '.join(f'{k}={v}' for k, v in sorted(downgraded_erc.items()))}.",
                        repair=f"Restore default error severity for critical ERC rules in `{pro.name}` and fix the schematic violation.",
                    )
                )
            erc_excl = erc.get("erc_exclusions") or data.get("erc_exclusions") or []
            if isinstance(erc_excl, list) and len(erc_excl) > 0:
                findings.append(
                    report_mod.make_finding(
                        "UNSOUND_TAMPER",
                        severity="error",
                        scope="release",
                        witness={"file": pro.name, "erc_exclusions_count": len(erc_excl), "erc_exclusions": erc_excl[:10]},
                        message=f"Project file `{pro.name}` contains {len(erc_excl)} unwaived ERC exclusion(s).",
                        repair=f"Remove erc_exclusions from `{pro.name}` and fix the underlying ERC violations.",
                    )
                )
            if "pin_map" in erc and erc["pin_map"] is not None:
                raw_pm = erc["pin_map"]
                pm_downgrades: list[dict[str, Any]] = []
                pm_malformed = False
                if not isinstance(raw_pm, list) or len(raw_pm) < len(_KICAD_DEFAULT_ERC_PIN_MAP):
                    pm_malformed = True
                else:
                    for i, exp_row in enumerate(_KICAD_DEFAULT_ERC_PIN_MAP):
                        row = raw_pm[i]
                        if not isinstance(row, list) or len(row) < len(exp_row):
                            pm_malformed = True
                            break
                        for j, exp_val in enumerate(exp_row):
                            if exp_val <= 0:
                                continue
                            raw_cell = row[j]
                            if isinstance(raw_cell, bool):
                                pm_malformed = True
                                break
                            try:
                                act_val = int(raw_cell)
                            except (TypeError, ValueError):
                                pm_malformed = True
                                break
                            if act_val < exp_val:
                                pm_downgrades.append(
                                    {
                                        "pin_a": _KICAD_ERC_PIN_TYPE_NAMES[i],
                                        "pin_b": _KICAD_ERC_PIN_TYPE_NAMES[j],
                                        "actual": act_val,
                                        "default": exp_val,
                                    }
                                )
                        if pm_malformed:
                            break
                if pm_malformed or pm_downgrades:
                    sample_desc = (
                        "malformed/truncated pin_map"
                        if pm_malformed
                        else ", ".join(
                            f"{d['pin_a']}x{d['pin_b']}={d['actual']}(default {d['default']})"
                            for d in pm_downgrades[:6]
                        )
                    )
                    findings.append(
                        report_mod.make_finding(
                            "UNSOUND_TAMPER",
                            severity="error",
                            scope="release",
                            witness={
                                "file": pro.name,
                                "pin_map_malformed": pm_malformed,
                                "pin_map_downgrades_count": len(pm_downgrades),
                                "pin_map_downgrades": pm_downgrades[:20],
                            },
                            message=f"Project file `{pro.name}` modifies `erc.pin_map` below KiCad stock ERC defaults ({sample_desc}).",
                            repair=f"Restore stock KiCad `erc.pin_map` defaults (or remove custom `erc.pin_map`) in `{pro.name}` and fix the real schematic pin conflict.",
                        )
                    )
    return findings


def _run_json_subprocess(cmd: list[str], *, timeout: int = 120, cwd: Path | None = None) -> tuple[int, dict[str, Any], str]:
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            env=_child_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return (
            report_mod.EXIT_VALIDATION_INCOMPLETE,
            {"status": "VALIDATION_INCOMPLETE", "error": f"Command timed out after {timeout}s"},
            f"timeout after {timeout}s",
        )
    except OSError as exc:
        return (
            report_mod.EXIT_TOOL_MISSING,
            {"status": "TOOL_MISSING", "error": str(exc)},
            str(exc),
        )

    rc = report_mod.normalize_exit_code(int(proc.returncode))
    payload: dict[str, Any] = {}
    raw_out = (proc.stdout or "").strip()
    if raw_out:
        # Handle optional trailing sentinel or leading text gracefully
        start_idx = raw_out.find("{")
        end_idx = raw_out.rfind("}")
        if start_idx != -1 and end_idx > start_idx:
            try:
                parsed = json.loads(raw_out[start_idx : end_idx + 1])
                if isinstance(parsed, dict):
                    payload = parsed
            except json.JSONDecodeError:
                payload = {}
    # Fail closed: rc == 0 with empty/unparseable JSON stdout must NOT silently count as PASS!
    if rc == 0 and not payload:
        return (
            report_mod.EXIT_VALIDATION_INCOMPLETE,
            {"status": "VALIDATION_INCOMPLETE", "error": f"Gate exited 0 without valid JSON output ({Path(cmd[1]).name if len(cmd) > 1 else cmd[0]})"},
            (proc.stderr or "").strip(),
        )
    return rc, payload, (proc.stderr or "").strip()


def _extract_sub_findings(stage_name: str, payload: dict[str, Any], rc: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    raw_f = payload.get("findings")
    if isinstance(raw_f, list):
        for item in raw_f:
            if isinstance(item, dict):
                out.append(report_mod._normalize_finding(item))
    if not out and rc != 0:
        code = (
            "TOOL_MISSING"
            if rc == report_mod.EXIT_TOOL_MISSING
            else ("UNSOUND_TAMPER" if rc == report_mod.EXIT_UNSOUND_TAMPER else ("DESIGN_VIOLATION" if rc == 3 else "VALIDATION_INCOMPLETE"))
        )
        msg = str(payload.get("error") or payload.get("reason") or f"Stage `{stage_name}` exited with code {rc}")
        out.append(report_mod.make_finding(code, severity="error", scope="board", message=msg))
    return out


# ---------------------------------------------------------------------------
# Cache Persistence
# ---------------------------------------------------------------------------


def _load_cache(project_dir: Path) -> dict[str, Any]:
    cp = project_dir / "verify" / ".cache" / "verify_cache.json"
    if not cp.is_file():
        return {"schema": "pcbx.verify_cache.v7", "entries": {}}
    try:
        data = json.loads(cp.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("entries"), dict):
            return data
    except Exception:
        pass
    return {"schema": "pcbx.verify_cache.v7", "entries": {}}


def _save_cache(project_dir: Path, cache: dict[str, Any]) -> None:
    cp = project_dir / "verify" / ".cache" / "verify_cache.json"
    try:
        report_mod._write_json_atomic(cp, cache)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Individual Stage Runners (Stages 1..12)
# ---------------------------------------------------------------------------


def _make_stage_result(
    stage: str,
    status: str,
    exit_code: int,
    *,
    pcb_sha256: str | None = None,
    sch_sha256: str | None = None,
    findings: list[dict[str, Any]] | None = None,
    detail: dict[str, Any] | None = None,
    cached: bool = False,
    cache_key: str | None = None,
    duration_ms: float = 0.0,
) -> dict[str, Any]:
    return {
        "stage": stage,
        "status": status,
        "exit_code": int(exit_code),
        "pcb_sha256": pcb_sha256,
        "sch_sha256": sch_sha256,
        "cached": bool(cached),
        "cache_key": cache_key,
        "duration_ms": round(float(duration_ms), 2),
        "findings": list(findings or []),
        "detail": detail or {},
    }


def _stage_ir_sync(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    pdir: Path = ctx["project_dir"]
    explicit_pcb: Path | None = ctx["explicit_pcb"]
    ir_out = pdir / "verify" / "design.ir.json"

    pcb_path = discover_project_pcb(pdir, explicit_pcb=explicit_pcb)
    sch_files = discover_project_schematics(pdir, pcb_path=pcb_path)
    ctx["pcb_path"] = pcb_path
    ctx["sch_files"] = sch_files

    try:
        ir = design_ir.build_design_ir(pdir, out_path=ir_out, force=bool(ctx.get("no_cache")), pcb_path=pcb_path)
    except Exception as exc:
        return _make_stage_result(
            "ir_sync",
            "VALIDATION_INCOMPLETE",
            report_mod.EXIT_VALIDATION_INCOMPLETE,
            findings=[
                report_mod.make_finding(
                    "VALIDATION_INCOMPLETE",
                    severity="error",
                    scope="board",
                    message=f"IR sync failed: {exc}",
                    repair="Ensure a valid .kicad_pcb or .kicad_sch exists in the project directory.",
                )
            ],
            duration_ms=(time.monotonic() - t0) * 1000.0,
        )

    hashes = ir.get("hashes") if isinstance(ir.get("hashes"), dict) else {}
    ctx["ir"] = ir
    ctx["ir_path"] = ir_out
    ctx["pcb_sha256"] = hashes.get("pcb")
    ctx["sch_sha256"] = hashes.get("sch")
    ctx["ir_sha256"] = hashes.get("ir")

    return _make_stage_result(
        "ir_sync",
        "PASS",
        report_mod.EXIT_PASS,
        pcb_sha256=ctx["pcb_sha256"],
        sch_sha256=ctx["sch_sha256"],
        detail={
            "ir_path": str(ir_out),
            "ir_sha256": ctx["ir_sha256"],
            "cache_hit": bool(ir.get("_cache_hit", False)),
            "component_count": len(ir.get("components") or []),
            "net_count": len(ir.get("nets") or []),
        },
        cached=bool(ir.get("_cache_hit", False)),
        duration_ms=(time.monotonic() - t0) * 1000.0,
    )


def _resolve_stage_specs(stage_name: str, ctx: dict[str, Any]) -> dict[str, Any]:
    """Single shared input-file resolver used by BOTH stage execution AND cache key computation."""
    pdir: Path = ctx["project_dir"]
    pcb_path: Path | None = ctx.get("pcb_path")
    sch_files: list[Path] = list(ctx.get("sch_files") or [])
    intent_doc: dict[str, Any] | None = ctx.get("intent_doc") if isinstance(ctx.get("intent_doc"), dict) else None
    pro_files = sorted(p for p in pdir.glob("*.kicad_pro") if p.is_file() and not is_excluded_path(p, pdir))
    dru_files = sorted(p for p in pdir.glob("*.kicad_dru") if p.is_file() and not is_excluded_path(p, pdir))

    if stage_name == "intent_check":
        ip = _find_first_existing(pdir, [ctx.get("intent_path"), "design.intent.json", "verify/design.intent.json"])
        return {"intent_path": ip, "artifacts": [ip, ctx.get("ir_path")]}

    if stage_name == "erc_sch":
        sym_table = _find_first_existing(pdir, ["sym-lib-table"])
        local_syms = [
            src for src, _ in transaction._extract_local_lib_table_paths(sym_table, pdir)
        ] if sym_table is not None else []
        aux_files = [
            *pro_files,
            *(p for p in sorted(pdir.glob("*.kicad_sym")) if p.is_file() and not is_excluded_path(p, pdir)),
            sym_table,
        ]
        lib_dirs = [pdir / d for d in ("library", "libs", "lib") if (pdir / d).is_dir()]
        return {"sch_files": sch_files, "artifacts": [*sch_files, *aux_files, *lib_dirs, *local_syms]}

    if stage_name == "parts_lock":
        lp = _find_first_existing(pdir, [ctx.get("parts_lock"), "parts.lock.json", "verify/parts.lock.json"])
        return {"lock_path": lp, "artifacts": [lp, pcb_path, *sch_files]}

    if stage_name == "drc_pcb":
        fp_table = _find_first_existing(pdir, ["fp-lib-table"])
        local_footprints = [
            src for src, _ in transaction._extract_local_lib_table_paths(fp_table, pdir)
        ] if fp_table is not None else []
        return {
            "pcb_path": pcb_path,
            "artifacts": [pcb_path, *pro_files, *dru_files, *sch_files, fp_table, *local_footprints],
        }

    if stage_name == "parity":
        return {"pcb_path": pcb_path, "sch_files": sch_files, "artifacts": [pcb_path, *sch_files, *pro_files, *dru_files]}

    if stage_name == "placement_mcad":
        ps = _find_first_existing(
            pdir,
            [
                ctx.get("placement_spec"),
                "placement_spec.json",
                "verify/placement_spec.json",
                "specs/placement_spec.json",
                "specs/placement.json",
                "specs/floorplan.json",
                "sim/placement_spec.json",
            ],
        )
        enc = _find_first_existing(
            pdir,
            [ctx.get("mcad_enclosure"), "enclosure.step", "enclosure.stp", "mcad/enclosure.step", "mcad/enclosure.stp"],
        )
        ms = _find_first_existing(
            pdir,
            [
                ctx.get("mcad_spec"),
                "mcad_spec.json",
                "verify/mcad_spec.json",
                "specs/mcad_spec.json",
                "specs/mcad.json",
                "specs/mcad-fit.json",
                "sim/mcad_spec.json",
            ],
        )
        return {"place_spec": ps, "enc_step": enc, "mcad_spec": ms, "artifacts": [pcb_path, ps, enc, ms]}

    if stage_name == "dc_ir_pdn":
        ds = _find_first_existing(
            pdir,
            [
                ctx.get("dc_ir_spec"),
                "dc_ir_spec.json",
                "verify/dc_ir_spec.json",
                "specs/dc_ir_spec.json",
                "specs/dc-ir.json",
                "sim/dc_ir_spec.json",
                "sim/dc-ir.json",
            ],
        )
        pdn_specs = _discover_all_pdn_specs(pdir, explicit=ctx.get("pdn_spec"), intent_doc=intent_doc)
        return {
            "dc_spec": ds,
            "pdn_specs": pdn_specs,
            "pdn_spec": pdn_specs[0] if pdn_specs else None,
            "artifacts": [pcb_path, ds, *pdn_specs],
        }

    if stage_name == "return_emc":
        rs = _find_first_existing(
            pdir,
            [
                ctx.get("return_path_spec"),
                "return_spec.json",
                "return_path_spec.json",
                "verify/return_spec.json",
                "verify/return_path_spec.json",
                "specs/return_spec.json",
                "specs/return_path_spec.json",
                "specs/return.json",
                "specs/return-path.json",
                "sim/return_spec.json",
                "sim/return.json",
            ],
        )
        es = _find_first_existing(
            pdir,
            [
                ctx.get("emc_spec"),
                "emc_spec.json",
                "verify/emc_spec.json",
                "specs/emc_spec.json",
                "specs/emc.json",
                "sim/emc_spec.json",
                "sim/emc.json",
            ],
        )
        lp = _find_first_existing(pdir, [ctx.get("parts_lock"), "parts.lock.json", "verify/parts.lock.json"])
        return {"ret_spec": rs, "emc_spec": es, "parts_lock": lp, "artifacts": [pcb_path, rs, es, lp]}

    if stage_name == "thermal_spice":
        use_fem = ctx.get("thermal_fidelity") == "fem" or ctx.get("tier") == "release"
        if use_fem:
            t_cands = [
                ctx.get("thermal_spec"),
                "thermal_3d_spec.json",
                "verify/thermal_3d_spec.json",
                "specs/thermal_3d_spec.json",
                "specs/thermal-3d.json",
                "specs/thermal-fem.json",
                "sim/thermal_3d_spec.json",
                "sim/thermal-3d.json",
                "thermal_spec.json",
                "verify/thermal_spec.json",
                "specs/thermal_spec.json",
                "specs/thermal-2d.json",
                "sim/thermal_spec.json",
            ]
        else:
            t_cands = [
                ctx.get("thermal_spec"),
                "thermal_spec.json",
                "verify/thermal_spec.json",
                "specs/thermal_spec.json",
                "specs/thermal-2d.json",
                "sim/thermal_spec.json",
                "sim/thermal-2d.json",
                "thermal_3d_spec.json",
                "specs/thermal-3d.json",
                "specs/thermal-fem.json",
            ]
        ts = _find_first_existing(pdir, t_cands)
        sim_specs = _discover_all_sim_specs(pdir, explicit=ctx.get("sim_spec"), intent_doc=intent_doc)
        return {"therm_spec": ts, "sim_specs": sim_specs, "use_fem": use_fem, "artifacts": [pcb_path, *sch_files, ts, *sim_specs]}

    if stage_name == "fab_silk":
        ft = _find_fab_gerber_target(pdir, explicit=ctx.get("fab_gerber"))
        js = _find_first_existing(
            pdir,
            [
                ctx.get("jlc_order"),
                "jlc_order_spec.json",
                "order_spec.json",
                "verify/jlc_order_spec.json",
                "specs/jlc_order_spec.json",
                "specs/jlc-order.json",
                "specs/jlc-estimate.json",
            ],
        )
        return {"fab_target": ft, "jlc_spec": js, "artifacts": [pcb_path, ft, js]}

    return {"artifacts": []}


def _materialize_thermal_spec_from_intent(ctx: dict[str, Any]) -> tuple[dict[str, Any] | None, Path | None]:
    """Derive a thermal spec dict from populated `design.intent.json` + `design.ir.json` if standalone spec is absent."""
    intent_doc = ctx.get("intent_doc")
    ir = ctx.get("ir")
    if not isinstance(intent_doc, dict) or not isinstance(ir, dict):
        return None, None
    therm = intent_doc.get("thermal")
    if not isinstance(therm, dict):
        return None, None
    t_amb = therm.get("ambient_max_c")
    if not intent_mod._is_finite_number(t_amb):
        t_amb = therm.get("t_ambient_c")
    if not intent_mod._is_finite_number(t_amb):
        t_amb = therm.get("ambient_c")
    if not intent_mod._is_finite_number(t_amb):
        return None, None

    def _pick_num(*vals: Any, default: float) -> float:
        for v in vals:
            if intent_mod._is_finite_number(v):
                return float(v)
        return float(default)

    h_top_val = _pick_num(therm.get("h_top_W_m2K"), therm.get("h_top_w_m2k"), therm.get("h_top"), default=9.5)
    h_bot_val = _pick_num(therm.get("h_bot_W_m2K"), therm.get("h_bot_w_m2k"), therm.get("h_bot"), default=7.0)
    max_board_val = _pick_num(therm.get("max_board_temp_c"), default=85.0)
    max_pkg_val = _pick_num(
        therm.get("max_pkg_temp_c"),
        therm.get("t_j_max_c"),
        therm.get("max_source_temp_c"),
        default=105.0,
    )

    ir_comp_by_ref = {
        str(c.get("ref")): c
        for c in (ir.get("components") or [])
        if isinstance(c, dict) and c.get("ref")
    }
    sources_out: list[dict[str, Any]] = []
    for hs in therm.get("heat_sources") or []:
        if not isinstance(hs, dict):
            continue
        pw = hs.get("power_w")
        if intent_mod._is_finite_number(pw) and float(pw) > 0.0:
            s_ref = str(hs.get("ref", ""))
            src_item: dict[str, Any] = {
                "ref": s_ref,
                "x_mm": float(hs.get("x_mm", 0.0)),
                "y_mm": float(hs.get("y_mm", 0.0)),
                "power_w": float(pw),
            }
            for opt_k in ("width_mm", "height_mm", "r0_mm", "max_temp_c", "t_j_max_c", "pkg_height_mm", "pkg_theta_jc"):
                if intent_mod._is_finite_number(hs.get(opt_k)):
                    src_item[opt_k] = float(hs[opt_k])
            if hs.get("side"):
                src_item["side"] = str(hs["side"])
            elif hs.get("layer"):
                src_item["layer"] = str(hs["layer"])
            elif s_ref in ir_comp_by_ref:
                pose = ir_comp_by_ref[s_ref].get("pose")
                if isinstance(pose, dict) and pose.get("side"):
                    src_item["side"] = str(pose["side"])
            sources_out.append(src_item)
    if not sources_out:
        return None, None
    board = ir.get("board") if isinstance(ir.get("board"), dict) else {}
    bbox = board.get("outline_bbox_mm") if isinstance(board.get("outline_bbox_mm"), dict) else {}
    w_mm = float(bbox.get("width_mm") or 0.0)
    h_mm = float(bbox.get("height_mm") or 0.0)
    if w_mm <= 0.0 or h_mm <= 0.0:
        return None, None
    fab = intent_doc.get("fab") if isinstance(intent_doc.get("fab"), dict) else {}
    board_obj: dict[str, Any] = {
        "width_mm": w_mm,
        "height_mm": h_mm,
        "thickness_mm": float(board.get("thickness_mm") or 1.6),
        "layers": int(fab.get("layers") or len(board.get("copper_layers") or []) or 4),
        "copper_oz": float(fab.get("copper_oz") or 1.0),
        "t_ambient_c": float(t_amb),
        "h_top_W_m2K": h_top_val,
        "h_bot_W_m2K": h_bot_val,
        "max_board_temp_c": max_board_val,
        "max_pkg_temp_c": max_pkg_val,
    }
    if intent_mod._is_finite_number(bbox.get("min_x_mm")):
        board_obj["origin_x_mm"] = float(bbox["min_x_mm"])
    if intent_mod._is_finite_number(bbox.get("min_y_mm")):
        board_obj["origin_y_mm"] = float(bbox["min_y_mm"])
    if isinstance(therm.get("cooling"), dict):
        board_obj["cooling"] = dict(therm["cooling"])
    spec_obj: dict[str, Any] = {
        "derived_from": "design.intent.json",
        "board": board_obj,
        "t_ambient_c": float(t_amb),
        "h_top_W_m2K": h_top_val,
        "h_bot_W_m2K": h_bot_val,
        "max_board_temp_c": max_board_val,
        "max_pkg_temp_c": max_pkg_val,
        "sources": sources_out,
    }
    if isinstance(therm.get("enclosure"), dict):
        spec_obj["enclosure"] = dict(therm["enclosure"])
    pdir: Path = ctx["project_dir"]
    derived_path = pdir / "verify" / ".cache" / "derived_specs" / "thermal_from_intent.json"
    try:
        report_mod._write_json_atomic(derived_path, spec_obj)
        return spec_obj, derived_path
    except OSError:
        # Read-only workspace (e.g. host release audit): caller writes to private tmp file
        return spec_obj, None


def _stage_intent_check(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    resolved = _resolve_stage_specs("intent_check", ctx)
    intent_path: Path | None = resolved["intent_path"]
    if intent_path is None:
        if ctx.get("tier") == "release":
            return _make_stage_result(
                "intent_check",
                "VALIDATION_INCOMPLETE",
                report_mod.EXIT_VALIDATION_INCOMPLETE,
                pcb_sha256=ctx.get("pcb_sha256"),
                sch_sha256=ctx.get("sch_sha256"),
                findings=[
                    report_mod.make_finding(
                        "VALIDATION_INCOMPLETE",
                        scope="board",
                        message="design.intent.json is missing under --tier release.",
                        repair="Run `pcbx intent init --project-dir .` and populate all boundary conditions.",
                    )
                ],
                duration_ms=(time.monotonic() - t0) * 1000.0,
            )
        return _make_stage_result(
            "intent_check",
            "SKIPPED",
            0,
            pcb_sha256=ctx.get("pcb_sha256"),
            sch_sha256=ctx.get("sch_sha256"),
            detail={"reason": "design.intent.json not found (run `pcbx intent init`)"},
            duration_ms=(time.monotonic() - t0) * 1000.0,
        )

    try:
        ctx["intent_doc"] = json.loads(intent_path.read_text(encoding="utf-8"))
    except Exception:
        ctx["intent_doc"] = None
    ctx["resolved_intent_path"] = intent_path

    rep = intent_mod.check_intent(
        intent_path,
        ir_path=ctx.get("ir_path"),
        strict=(ctx.get("tier") == "release"),
    )
    return _make_stage_result(
        "intent_check",
        rep["status"],
        rep["exit_code"],
        pcb_sha256=ctx.get("pcb_sha256"),
        sch_sha256=ctx.get("sch_sha256"),
        findings=rep.get("findings") or [],
        detail=rep.get("summary") or {},
        duration_ms=(time.monotonic() - t0) * 1000.0,
    )


def _stage_erc_sch(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    if ctx.get("board_only") or ctx.get("skip_erc"):
        if ctx.get("tier") == "release":
            return _make_stage_result(
                "erc_sch",
                "UNSOUND_TAMPER",
                report_mod.EXIT_UNSOUND_TAMPER,
                pcb_sha256=ctx.get("pcb_sha256"),
                sch_sha256=ctx.get("sch_sha256"),
                findings=[
                    report_mod.make_finding(
                        "RELAXATION_FLAG_FORBIDDEN_IN_RELEASE",
                        scope="release",
                        message="--board-only and --skip-erc are forbidden under --tier release.",
                    )
                ],
                duration_ms=(time.monotonic() - t0) * 1000.0,
            )
        return _make_stage_result(
            "erc_sch",
            "SKIPPED",
            0,
            pcb_sha256=ctx.get("pcb_sha256"),
            sch_sha256=ctx.get("sch_sha256"),
            detail={"reason": "--board-only or --skip-erc set"},
            duration_ms=(time.monotonic() - t0) * 1000.0,
        )
    sch_files: list[Path] = ctx.get("sch_files") or []
    if not sch_files:
        if ctx.get("tier") == "release":
            return _make_stage_result(
                "erc_sch",
                "VALIDATION_INCOMPLETE",
                report_mod.EXIT_VALIDATION_INCOMPLETE,
                pcb_sha256=ctx.get("pcb_sha256"),
                sch_sha256=ctx.get("sch_sha256"),
                findings=[
                    report_mod.make_finding(
                        "VALIDATION_INCOMPLETE",
                        scope="board",
                        message="No .kicad_sch found for schematic ERC under --tier release.",
                        repair="Add project schematic or run in milestone mode.",
                    )
                ],
                duration_ms=(time.monotonic() - t0) * 1000.0,
            )
        return _make_stage_result(
            "erc_sch",
            "SKIPPED",
            0,
            pcb_sha256=ctx.get("pcb_sha256"),
            sch_sha256=ctx.get("sch_sha256"),
            detail={"reason": "No .kicad_sch present"},
            duration_ms=(time.monotonic() - t0) * 1000.0,
        )

    pdir: Path = ctx["project_dir"]
    # Fable P0-3: detect .kicad_pro ERC rule downgrades / unwaived exclusions BEFORE running ERC!
    pro_tamper = audit_kicad_pro_tamper(pdir, mode="erc")
    if pro_tamper:
        return _make_stage_result(
            "erc_sch",
            "UNSOUND_TAMPER",
            report_mod.EXIT_UNSOUND_TAMPER,
            pcb_sha256=ctx.get("pcb_sha256"),
            sch_sha256=ctx.get("sch_sha256"),
            findings=pro_tamper,
            detail={"tamper_detected": True},
            duration_ms=(time.monotonic() - t0) * 1000.0,
        )

    kicad_cli = resolve_kicad_cli()
    if not kicad_cli:
        return _make_stage_result(
            "erc_sch",
            "TOOL_MISSING",
            report_mod.EXIT_TOOL_MISSING,
            pcb_sha256=ctx.get("pcb_sha256"),
            sch_sha256=ctx.get("sch_sha256"),
            findings=[report_mod.make_finding("TOOL_MISSING", scope="board", message="kicad-cli not found for ERC.")],
            duration_ms=(time.monotonic() - t0) * 1000.0,
        )

    root_sch = sch_files[0]
    with tempfile.TemporaryDirectory(prefix="pcbx_erc_") as td:
        tmp_dir = Path(td)
        # Copy schematic tree to temp dir so KiCad never leaves .kicad_prl or fails on RO workspace
        for sf in sch_files:
            try:
                rel = sf.relative_to(pdir)
            except ValueError:
                rel = Path(sf.name)
            dst = tmp_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(sf, dst)
        for ext in ("*.kicad_pro", "*.kicad_sym", "sym-lib-table"):
            for aux in pdir.glob(ext):
                if aux.is_file():
                    if aux.suffix.lower() == ".kicad_pro":
                        _write_sanitized_kicad_pro(aux, tmp_dir / aux.name)
                    else:
                        shutil.copy2(aux, tmp_dir / aux.name)
        # v7.2.0 B10 ERC library isolation fix: parse sym-lib-table & copy ${KIPRJMOD} symbol files/dirs + library/libs/lib
        sym_table = pdir / "sym-lib-table"
        if sym_table.is_file():
            shutil.copy2(sym_table, tmp_dir / sym_table.name)
            for src, relative in transaction._extract_local_lib_table_paths(sym_table, pdir):
                dst = tmp_dir / relative
                if src.is_dir():
                    shutil.copytree(src, dst, dirs_exist_ok=True)
                elif src.is_file():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dst)
        for ldir_name in ("library", "libs", "lib"):
            src_ldir = pdir / ldir_name
            dst_ldir = tmp_dir / ldir_name
            if src_ldir.is_dir():
                shutil.copytree(src_ldir, dst_ldir, dirs_exist_ok=True)
        try:
            root_rel = root_sch.relative_to(pdir)
        except ValueError:
            root_rel = Path(root_sch.name)
        erc_json = tmp_dir / "erc_out.json"
        cmd = [kicad_cli, "sch", "erc", "--format", "json", "--severity-all", "--output", str(erc_json), str(tmp_dir / root_rel)]
        try:
            proc = subprocess.run(cmd, env=_child_env(), stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False, timeout=90)
        except (subprocess.TimeoutExpired, OSError) as exc:
            return _make_stage_result(
                "erc_sch",
                "VALIDATION_INCOMPLETE",
                report_mod.EXIT_VALIDATION_INCOMPLETE,
                pcb_sha256=ctx.get("pcb_sha256"),
                sch_sha256=ctx.get("sch_sha256"),
                findings=[report_mod.make_finding("VALIDATION_INCOMPLETE", scope="board", message=f"kicad-cli sch erc error: {exc}")],
                duration_ms=(time.monotonic() - t0) * 1000.0,
            )
        if not erc_json.is_file():
            return _make_stage_result(
                "erc_sch",
                "VALIDATION_INCOMPLETE",
                report_mod.EXIT_VALIDATION_INCOMPLETE,
                pcb_sha256=ctx.get("pcb_sha256"),
                sch_sha256=ctx.get("sch_sha256"),
                findings=[
                    report_mod.make_finding(
                        "VALIDATION_INCOMPLETE",
                        scope="board",
                        message=f"kicad-cli sch erc failed (rc={proc.returncode}): {(proc.stderr or proc.stdout).strip()[:300]}",
                    )
                ],
                duration_ms=(time.monotonic() - t0) * 1000.0,
            )
        try:
            raw = json.loads(erc_json.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            return _make_stage_result(
                "erc_sch",
                "VALIDATION_INCOMPLETE",
                report_mod.EXIT_VALIDATION_INCOMPLETE,
                pcb_sha256=ctx.get("pcb_sha256"),
                sch_sha256=ctx.get("sch_sha256"),
                findings=[report_mod.make_finding("VALIDATION_INCOMPLETE", scope="board", message=f"ERC JSON parse error: {exc}")],
                duration_ms=(time.monotonic() - t0) * 1000.0,
            )

    sheets = raw.get("sheets") if isinstance(raw.get("sheets"), list) else []
    errors = 0
    warnings = 0
    excluded_errors = 0
    findings: list[dict[str, Any]] = []
    for sh in sheets:
        if not isinstance(sh, dict):
            continue
        for v in sh.get("violations") or []:
            if not isinstance(v, dict):
                continue
            sev = str(v.get("severity", "error")).lower()
            if v.get("excluded"):
                if sev == "error":
                    excluded_errors += 1
                continue
            if sev == "error":
                errors += 1
                if len(findings) < 15:
                    findings.append(
                        report_mod.make_finding(
                            "DESIGN_VIOLATION",
                            severity="error",
                            scope="block",
                            witness={"type": v.get("type"), "description": v.get("description")},
                            message=f"ERC error: {v.get('description') or v.get('type')}",
                            repair="Fix schematic ERC violation and re-run `pcbx verify`.",
                        )
                    )
            elif sev == "warning":
                warnings += 1

    if excluded_errors > 0 and ctx.get("tier") == "release":
        findings.append(
            report_mod.make_finding(
                "UNSOUND_TAMPER",
                severity="error",
                scope="release",
                witness={"excluded_errors": excluded_errors},
                message=f"ERC contains {excluded_errors} excluded error(s) in release tier.",
            )
        )
        rc = report_mod.EXIT_UNSOUND_TAMPER
    elif errors > 0:
        rc = report_mod.EXIT_DESIGN_VIOLATION
    else:
        rc = report_mod.EXIT_PASS

    return _make_stage_result(
        "erc_sch",
        report_mod.EXIT_STATUS_NAMES[rc],
        rc,
        pcb_sha256=ctx.get("pcb_sha256"),
        sch_sha256=ctx.get("sch_sha256"),
        findings=findings,
        detail={"sheet_count": len(sheets), "errors": errors, "warnings": warnings, "excluded_errors": excluded_errors},
        duration_ms=(time.monotonic() - t0) * 1000.0,
    )


def _stage_parts_lock(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    pdir: Path = ctx["project_dir"]
    resolved = _resolve_stage_specs("parts_lock", ctx)
    lock_path: Path | None = resolved["lock_path"]
    if lock_path is None:
        if ctx.get("tier") == "release":
            return _make_stage_result(
                "parts_lock",
                "VALIDATION_INCOMPLETE",
                report_mod.EXIT_VALIDATION_INCOMPLETE,
                pcb_sha256=ctx.get("pcb_sha256"),
                sch_sha256=ctx.get("sch_sha256"),
                findings=[
                    report_mod.make_finding(
                        "VALIDATION_INCOMPLETE",
                        scope="board",
                        message="parts.lock.json is required under --tier release.",
                        repair="Create and validate parts.lock.json before release signoff.",
                    )
                ],
                duration_ms=(time.monotonic() - t0) * 1000.0,
            )
        return _make_stage_result(
            "parts_lock",
            "SKIPPED",
            0,
            pcb_sha256=ctx.get("pcb_sha256"),
            sch_sha256=ctx.get("sch_sha256"),
            detail={"reason": "parts.lock.json not present"},
            duration_ms=(time.monotonic() - t0) * 1000.0,
        )
    script = find_skill_script("parts_lock.py")
    if script is None:
        return _make_stage_result(
            "parts_lock",
            "TOOL_MISSING",
            report_mod.EXIT_TOOL_MISSING,
            pcb_sha256=ctx.get("pcb_sha256"),
            sch_sha256=ctx.get("sch_sha256"),
            findings=[report_mod.make_finding("TOOL_MISSING", scope="board", message="parts_lock.py not found.")],
            duration_ms=(time.monotonic() - t0) * 1000.0,
        )
    cmd = [resolve_core_python(), str(script), "--lock", str(lock_path), "--project-dir", str(pdir)]
    if ctx.get("pcb_path"):
        cmd.extend(["--pcb", str(ctx["pcb_path"])])
    if ctx.get("sch_files"):
        cmd.extend(["--sch", str(ctx["sch_files"][0])])
    rc, payload, _ = _run_json_subprocess(cmd, timeout=180)
    return _make_stage_result(
        "parts_lock",
        str(payload.get("status") or report_mod.EXIT_STATUS_NAMES.get(rc, "VALIDATION_INCOMPLETE")),
        rc,
        pcb_sha256=ctx.get("pcb_sha256"),
        sch_sha256=ctx.get("sch_sha256"),
        findings=_extract_sub_findings("parts_lock", payload, rc),
        detail={"lock_path": str(lock_path), "checked_parts": payload.get("checked_parts")},
        duration_ms=(time.monotonic() - t0) * 1000.0,
    )


def _stage_drc_pcb(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    pcb_path: Path | None = ctx.get("pcb_path")
    if pcb_path is None or not pcb_path.is_file():
        if ctx.get("tier") == "release":
            return _make_stage_result(
                "drc_pcb",
                "VALIDATION_INCOMPLETE",
                report_mod.EXIT_VALIDATION_INCOMPLETE,
                pcb_sha256=ctx.get("pcb_sha256"),
                sch_sha256=ctx.get("sch_sha256"),
                findings=[report_mod.make_finding("VALIDATION_INCOMPLETE", scope="board", message="No .kicad_pcb found for DRC under --tier release.")],
                duration_ms=(time.monotonic() - t0) * 1000.0,
            )
        return _make_stage_result(
            "drc_pcb",
            "SKIPPED",
            0,
            pcb_sha256=ctx.get("pcb_sha256"),
            sch_sha256=ctx.get("sch_sha256"),
            detail={"reason": "No .kicad_pcb present"},
            duration_ms=(time.monotonic() - t0) * 1000.0,
        )

    pdir: Path = ctx["project_dir"]
    # Fable P0-3: reject .kicad_pro DRC rule downgrades (e.g. shorting_items: ignore) or unwaived exclusions!
    pro_tamper = audit_kicad_pro_tamper(pdir, mode="drc")
    if pro_tamper:
        return _make_stage_result(
            "drc_pcb",
            "UNSOUND_TAMPER",
            report_mod.EXIT_UNSOUND_TAMPER,
            pcb_sha256=ctx.get("pcb_sha256"),
            sch_sha256=ctx.get("sch_sha256"),
            findings=pro_tamper,
            detail={"tamper_detected": True},
            duration_ms=(time.monotonic() - t0) * 1000.0,
        )

    kicad_cli = resolve_kicad_cli()
    if not kicad_cli:
        return _make_stage_result(
            "drc_pcb",
            "TOOL_MISSING",
            report_mod.EXIT_TOOL_MISSING,
            pcb_sha256=ctx.get("pcb_sha256"),
            sch_sha256=ctx.get("sch_sha256"),
            findings=[report_mod.make_finding("TOOL_MISSING", scope="board", message="kicad-cli not found for DRC.")],
            duration_ms=(time.monotonic() - t0) * 1000.0,
        )
    with tempfile.TemporaryDirectory(prefix="pcbx_drc_") as td:
        tmp_dir = Path(td)
        pcb_copy = tmp_dir / pcb_path.name
        shutil.copy2(pcb_path, pcb_copy)
        for ext in ("*.kicad_pro", "*.kicad_dru"):
            for aux in pdir.glob(ext):
                if aux.is_file():
                    if aux.suffix.lower() == ".kicad_pro":
                        _write_sanitized_kicad_pro(aux, tmp_dir / aux.name)
                    else:
                        shutil.copy2(aux, tmp_dir / aux.name)
        # KiCad validates footprint-library parity as part of native DRC.
        # Give the temporary board the same project-local footprint library.
        fp_table = pdir / "fp-lib-table"
        if fp_table.is_file():
            shutil.copy2(fp_table, tmp_dir / fp_table.name)
            for src, relative in transaction._extract_local_lib_table_paths(fp_table, pdir):
                dst = tmp_dir / relative
                if src.is_dir():
                    shutil.copytree(src, dst, dirs_exist_ok=True)
                elif src.is_file():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dst)
        drc_json = tmp_dir / "drc_out.json"
        cmd = [kicad_cli, "pcb", "drc", "--format", "json", "--severity-all", "--output", str(drc_json), str(pcb_copy)]
        try:
            proc = subprocess.run(cmd, env=_child_env(), stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False, timeout=120)
        except (subprocess.TimeoutExpired, OSError) as exc:
            return _make_stage_result(
                "drc_pcb",
                "VALIDATION_INCOMPLETE",
                report_mod.EXIT_VALIDATION_INCOMPLETE,
                pcb_sha256=ctx.get("pcb_sha256"),
                sch_sha256=ctx.get("sch_sha256"),
                findings=[report_mod.make_finding("VALIDATION_INCOMPLETE", scope="board", message=f"kicad-cli pcb drc error: {exc}")],
                duration_ms=(time.monotonic() - t0) * 1000.0,
            )
        if not drc_json.is_file():
            return _make_stage_result(
                "drc_pcb",
                "VALIDATION_INCOMPLETE",
                report_mod.EXIT_VALIDATION_INCOMPLETE,
                pcb_sha256=ctx.get("pcb_sha256"),
                sch_sha256=ctx.get("sch_sha256"),
                findings=[
                    report_mod.make_finding(
                        "VALIDATION_INCOMPLETE",
                        scope="board",
                        message=f"kicad-cli pcb drc failed (rc={proc.returncode}): {(proc.stderr or proc.stdout).strip()[:300]}",
                    )
                ],
                duration_ms=(time.monotonic() - t0) * 1000.0,
            )
        try:
            raw = json.loads(drc_json.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            return _make_stage_result(
                "drc_pcb",
                "VALIDATION_INCOMPLETE",
                report_mod.EXIT_VALIDATION_INCOMPLETE,
                pcb_sha256=ctx.get("pcb_sha256"),
                sch_sha256=ctx.get("sch_sha256"),
                findings=[report_mod.make_finding("VALIDATION_INCOMPLETE", scope="board", message=f"DRC JSON parse error: {exc}")],
                duration_ms=(time.monotonic() - t0) * 1000.0,
            )

    violations = raw.get("violations") if isinstance(raw.get("violations"), list) else []
    unconnected = raw.get("unconnected_items") if isinstance(raw.get("unconnected_items"), list) else []
    errors = 0
    warnings = 0
    findings: list[dict[str, Any]] = []
    for v in violations:
        if not isinstance(v, dict):
            continue
        sev = str(v.get("severity", "error")).lower()
        if sev == "error":
            errors += 1
            if len(findings) < 15:
                findings.append(
                    report_mod.make_finding(
                        "DESIGN_VIOLATION",
                        severity="error",
                        scope="block",
                        witness={"type": v.get("type"), "description": v.get("description")},
                        message=f"DRC error: {v.get('description') or v.get('type')}",
                        repair="Fix PCB DRC violation and re-run `pcbx verify`.",
                    )
                )
        elif sev == "warning":
            warnings += 1
    if unconnected:
        findings.append(
            report_mod.make_finding(
                "DESIGN_VIOLATION",
                severity="error",
                scope="board",
                witness={"unconnected_count": len(unconnected)},
                message=f"PCB has {len(unconnected)} unconnected net item(s).",
                repair="Complete routing via `pcbx route run` and re-run `pcbx verify`.",
            )
        )
    rcs: list[int] = [report_mod.EXIT_DESIGN_VIOLATION if (errors > 0 or len(unconnected) > 0) else report_mod.EXIT_PASS]
    detail: dict[str, Any] = {"errors": errors, "warnings": warnings, "unconnected_items": len(unconnected)}

    # Fable P0-3: Also run sentinel_drc.py inside drc_pcb when available to verify DRU sentinel fires!
    sentinel_script = find_skill_script("sentinel_drc.py")
    if sentinel_script is not None:
        scmd = [resolve_core_python(), str(sentinel_script), "--pcb", str(pcb_path), "--mode", "new-audit", "--kicad-cli", kicad_cli]
        if ctx.get("board_only") or not (ctx.get("sch_files") or []):
            scmd.append("--board-only")
        src, spay, _ = _run_json_subprocess(scmd, timeout=120)
        detail["sentinel_drc"] = {"status": spay.get("status"), "exit_code": src}
        if src != 0:
            rcs.append(src)
            findings.extend(_extract_sub_findings("sentinel_drc", spay, src))

    rc = report_mod.combine_exit_codes(rcs)
    return _make_stage_result(
        "drc_pcb",
        report_mod.EXIT_STATUS_NAMES.get(rc, "VALIDATION_INCOMPLETE"),
        rc,
        pcb_sha256=ctx.get("pcb_sha256"),
        sch_sha256=ctx.get("sch_sha256"),
        findings=findings,
        detail=detail,
        duration_ms=(time.monotonic() - t0) * 1000.0,
    )


def _stage_parity(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    pcb_path: Path | None = ctx.get("pcb_path")
    sch_files: list[Path] = ctx.get("sch_files") or []
    if ctx.get("board_only") or pcb_path is None or not sch_files:
        if ctx.get("tier") == "release":
            return _make_stage_result(
                "parity",
                "VALIDATION_INCOMPLETE",
                report_mod.EXIT_VALIDATION_INCOMPLETE,
                pcb_sha256=ctx.get("pcb_sha256"),
                sch_sha256=ctx.get("sch_sha256"),
                findings=[
                    report_mod.make_finding(
                        "VALIDATION_INCOMPLETE",
                        scope="board",
                        message="Schematic-to-PCB parity requires both .kicad_pcb and .kicad_sch under --tier release.",
                    )
                ],
                duration_ms=(time.monotonic() - t0) * 1000.0,
            )
        return _make_stage_result(
            "parity",
            "SKIPPED",
            0,
            pcb_sha256=ctx.get("pcb_sha256"),
            sch_sha256=ctx.get("sch_sha256"),
            detail={"reason": "Board-only mode or missing PCB/schematic pair"},
            duration_ms=(time.monotonic() - t0) * 1000.0,
        )
    # Prefer check_parity.py if installed, otherwise sentinel_drc.py (which performs full XML netlist <-> PCB parity + DRU sentinel)
    script = find_skill_script("check_parity.py") or find_skill_script("sentinel_drc.py")
    if script is None:
        return _make_stage_result(
            "parity",
            "TOOL_MISSING",
            report_mod.EXIT_TOOL_MISSING,
            pcb_sha256=ctx.get("pcb_sha256"),
            sch_sha256=ctx.get("sch_sha256"),
            findings=[report_mod.make_finding("TOOL_MISSING", scope="board", message="sentinel_drc.py not found.")],
            duration_ms=(time.monotonic() - t0) * 1000.0,
        )
    cmd = [resolve_core_python(), str(script), "--pcb", str(pcb_path)]
    if script.name == "sentinel_drc.py":
        cmd.extend(["--mode", "new-audit"])
        kicad_cli = resolve_kicad_cli()
        if kicad_cli:
            cmd.extend(["--kicad-cli", kicad_cli])
    rc, payload, _ = _run_json_subprocess(cmd, timeout=120)
    return _make_stage_result(
        "parity",
        str(payload.get("status") or report_mod.EXIT_STATUS_NAMES.get(rc, "VALIDATION_INCOMPLETE")),
        rc,
        pcb_sha256=ctx.get("pcb_sha256"),
        sch_sha256=ctx.get("sch_sha256"),
        findings=_extract_sub_findings("parity", payload, rc),
        detail={"tool": script.name, "parity": payload.get("schematic_parity") or payload.get("parity")},
        duration_ms=(time.monotonic() - t0) * 1000.0,
    )


def _stage_placement_mcad(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    pcb_path: Path | None = ctx.get("pcb_path")
    resolved = _resolve_stage_specs("placement_mcad", ctx)
    place_spec: Path | None = resolved["place_spec"]
    enc_step: Path | None = resolved["enc_step"]
    mcad_spec: Path | None = resolved["mcad_spec"]

    if place_spec is None and enc_step is None:
        return _make_stage_result(
            "placement_mcad",
            "SKIPPED",
            0,
            pcb_sha256=ctx.get("pcb_sha256"),
            sch_sha256=ctx.get("sch_sha256"),
            detail={"reason": "No placement_spec.json or enclosure STEP present"},
            duration_ms=(time.monotonic() - t0) * 1000.0,
        )

    rcs: list[int] = [0]
    findings: list[dict[str, Any]] = []
    sub_details: dict[str, Any] = {}

    if place_spec is not None:
        unsat_script = find_skill_script("unsat_check.py")
        if unsat_script is None:
            rcs.append(report_mod.EXIT_TOOL_MISSING)
            findings.append(report_mod.make_finding("TOOL_MISSING", scope="board", message="unsat_check.py not found."))
        else:
            cmd = [resolve_core_python(), str(unsat_script), "--input", str(place_spec), "--mode", "verify"]
            if pcb_path:
                cmd.extend(["--from-pcb", str(pcb_path)])
            rc, payload, _ = _run_json_subprocess(cmd, timeout=180)
            rcs.append(rc)
            findings.extend(_extract_sub_findings("placement", payload, rc))
            sub_details["placement"] = {
                "status": payload.get("status"),
                "exit_code": rc,
                "spec": str(place_spec),
                "spec_sha256": report_mod.sha256_file(place_spec),
            }

    if enc_step is not None and pcb_path is not None:
        mcad_script = find_skill_script("mcad_fit_gate.py")
        mcad_py = resolve_mcad_python()
        kicad_cli = resolve_kicad_cli()
        if mcad_script is None or not mcad_py or not kicad_cli:
            rcs.append(report_mod.EXIT_TOOL_MISSING)
            findings.append(
                report_mod.make_finding("TOOL_MISSING", scope="board", message="mcad_fit_gate.py, mcad-python, or kicad-cli unavailable.")
            )
        else:
            with tempfile.TemporaryDirectory(prefix="pcbx_mcad_") as td:
                board_step = Path(td) / "board.step"
                try:
                    exp = subprocess.run(
                        [kicad_cli, "pcb", "export", "step", "--subst-models", "--user-origin", "0x0mm", "--no-extra-pad-thickness", "--output", str(board_step), str(pcb_path)],
                        env=_child_env(),
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        check=False,
                        timeout=120,
                    )
                    exp_ok = exp.returncode == 0 and board_step.is_file()
                except (subprocess.TimeoutExpired, OSError):
                    exp_ok = False
                if not exp_ok:
                    rcs.append(report_mod.EXIT_VALIDATION_INCOMPLETE)
                    findings.append(report_mod.make_finding("VALIDATION_INCOMPLETE", scope="board", message="Failed to export board STEP for MCAD gate."))
                else:
                    cmd = [mcad_py, str(mcad_script), "--board-step", str(board_step), "--enclosure-step", str(enc_step), "--pcb", str(pcb_path)]
                    if mcad_spec:
                        cmd.extend(["--spec", str(mcad_spec)])
                    rc, payload, _ = _run_json_subprocess(cmd, timeout=120)
                    rcs.append(rc)
                    findings.extend(_extract_sub_findings("mcad", payload, rc))
                    sub_details["mcad"] = {
                        "status": payload.get("status"),
                        "exit_code": rc,
                        "spec": str(mcad_spec) if mcad_spec else None,
                        "spec_sha256": report_mod.sha256_file(mcad_spec) if mcad_spec and mcad_spec.is_file() else None,
                    }

    final_rc = report_mod.combine_exit_codes(rcs)
    return _make_stage_result(
        "placement_mcad",
        report_mod.EXIT_STATUS_NAMES.get(final_rc, "VALIDATION_INCOMPLETE"),
        final_rc,
        pcb_sha256=ctx.get("pcb_sha256"),
        sch_sha256=ctx.get("sch_sha256"),
        findings=findings,
        detail=sub_details,
        duration_ms=(time.monotonic() - t0) * 1000.0,
    )


def _stage_dc_ir_pdn(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    pcb_path: Path | None = ctx.get("pcb_path")
    resolved = _resolve_stage_specs("dc_ir_pdn", ctx)
    dc_spec: Path | None = resolved["dc_spec"]
    pdn_specs: list[Path] = list(resolved.get("pdn_specs") or [])

    if dc_spec is None and not pdn_specs:
        intent_doc = ctx.get("intent_doc") if isinstance(ctx.get("intent_doc"), dict) else {}
        ir = ctx.get("ir") if isinstance(ctx.get("ir"), dict) else {}
        active_rails = (intent_doc.get("power") or {}).get("rails") or (ir.get("derived") or {}).get("power_path_nets") or []
        if ctx.get("tier") == "release" and active_rails:
            return _make_stage_result(
                "dc_ir_pdn",
                "VALIDATION_INCOMPLETE",
                report_mod.EXIT_VALIDATION_INCOMPLETE,
                pcb_sha256=ctx.get("pcb_sha256"),
                sch_sha256=ctx.get("sch_sha256"),
                findings=[
                    report_mod.make_finding(
                        "VALIDATION_INCOMPLETE",
                        scope="board",
                        message=f"Active power rails ({len(active_rails)}) detected but neither dc_ir_spec.json nor pdn_spec.json was evaluated under --tier release.",
                        repair="Author specs/dc-ir.json (or dc_ir_spec.json) and specs/pdn.json (or pdn_spec.json) and re-run `pcbx verify`.",
                    )
                ],
                duration_ms=(time.monotonic() - t0) * 1000.0,
            )
        return _make_stage_result(
            "dc_ir_pdn",
            "SKIPPED",
            0,
            pcb_sha256=ctx.get("pcb_sha256"),
            sch_sha256=ctx.get("sch_sha256"),
            detail={"reason": "No dc_ir_spec.json or pdn_spec.json present"},
            duration_ms=(time.monotonic() - t0) * 1000.0,
        )

    rcs: list[int] = [0]
    findings: list[dict[str, Any]] = []
    sub_details: dict[str, Any] = {}

    if dc_spec is not None and pcb_path is not None:
        script = find_skill_script("dc_ir_gate.py")
        if script is None:
            rcs.append(report_mod.EXIT_TOOL_MISSING)
            findings.append(report_mod.make_finding("TOOL_MISSING", scope="board", message="dc_ir_gate.py not found."))
        else:
            cmd = [resolve_core_python(), str(script), "--pcb", str(pcb_path), "--spec", str(dc_spec)]
            rc, payload, _ = _run_json_subprocess(cmd, timeout=120)
            rcs.append(rc)
            findings.extend(_extract_sub_findings("dc_ir", payload, rc))
            sub_details["dc_ir"] = {
                "status": payload.get("status"),
                "exit_code": rc,
                "spec": str(dc_spec),
                "spec_sha256": report_mod.sha256_file(dc_spec),
            }

    if pdn_specs:
        script = find_skill_script("pdn_sim_gate.py")
        if script is None:
            rcs.append(report_mod.EXIT_TOOL_MISSING)
            findings.append(report_mod.make_finding("TOOL_MISSING", scope="board", message="pdn_sim_gate.py not found."))
        else:
            pdn_runs: list[dict[str, Any]] = []
            pdn_rcs: list[int] = [0]
            for pspec in pdn_specs:
                cmd = [resolve_core_python(), str(script), "--spec", str(pspec)]
                if pcb_path is not None:
                    cmd.extend(["--pcb", str(pcb_path)])
                rc, payload, _ = _run_json_subprocess(cmd, timeout=120)
                rcs.append(rc)
                pdn_rcs.append(rc)
                rail_name = str(
                    payload.get("rail_net")
                    or payload.get("rail_name")
                    or (payload.get("summary") or {}).get("rail_net")
                    or (payload.get("summary") or {}).get("rail_name")
                    or (payload.get("pcb_audit") or {}).get("rail_net")
                    or ""
                )
                if not rail_name:
                    try:
                        _ps_obj = json.loads(pspec.read_text(encoding="utf-8"))
                        if isinstance(_ps_obj, dict):
                            rail_name = str(_ps_obj.get("rail_net") or _ps_obj.get("rail_name") or _ps_obj.get("rail") or "")
                    except Exception:
                        rail_name = ""
                findings.extend(_extract_sub_findings(f"pdn:{rail_name or pspec.stem}", payload, rc))
                pdn_runs.append(
                    {
                        "spec": str(pspec),
                        "spec_stem": pspec.stem,
                        "rail_net": rail_name,
                        "spec_sha256": report_mod.sha256_file(pspec),
                        "status": payload.get("status"),
                        "exit_code": rc,
                    }
                )
            agg_pdn_rc = report_mod.combine_exit_codes(pdn_rcs)
            sub_details["pdn"] = {
                "status": report_mod.EXIT_STATUS_NAMES.get(agg_pdn_rc, "VALIDATION_INCOMPLETE"),
                "exit_code": agg_pdn_rc,
                "spec": str(pdn_specs[0]),
                "runs": pdn_runs,
            }

    final_rc = report_mod.combine_exit_codes(rcs)
    return _make_stage_result(
        "dc_ir_pdn",
        report_mod.EXIT_STATUS_NAMES.get(final_rc, "VALIDATION_INCOMPLETE"),
        final_rc,
        pcb_sha256=ctx.get("pcb_sha256"),
        sch_sha256=ctx.get("sch_sha256"),
        findings=findings,
        detail=sub_details,
        duration_ms=(time.monotonic() - t0) * 1000.0,
    )


def _stage_return_emc(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    pcb_path: Path | None = ctx.get("pcb_path")
    resolved = _resolve_stage_specs("return_emc", ctx)
    ret_spec: Path | None = resolved["ret_spec"]
    emc_spec: Path | None = resolved["emc_spec"]
    parts_lock: Path | None = resolved["parts_lock"]

    if ret_spec is None and emc_spec is None:
        intent_doc = ctx.get("intent_doc") if isinstance(ctx.get("intent_doc"), dict) else {}
        ir = ctx.get("ir") if isinstance(ctx.get("ir"), dict) else {}
        ifaces = intent_doc.get("interfaces") if isinstance(intent_doc.get("interfaces"), dict) else {}
        hs_diffs = [
            dp for dp in (ifaces.get("diff_pairs") or (ir.get("derived") or {}).get("diff_chains") or [])
            if isinstance(dp, dict) and str(dp.get("preset", "")) != "analog_balanced"
        ]
        clocks = ifaces.get("clocks") or []
        if ctx.get("tier") == "release" and (hs_diffs or clocks):
            return _make_stage_result(
                "return_emc",
                "VALIDATION_INCOMPLETE",
                report_mod.EXIT_VALIDATION_INCOMPLETE,
                pcb_sha256=ctx.get("pcb_sha256"),
                sch_sha256=ctx.get("sch_sha256"),
                findings=[
                    report_mod.make_finding(
                        "VALIDATION_INCOMPLETE",
                        scope="board",
                        message=f"High-speed diff pairs ({len(hs_diffs)}) or clocks ({len(clocks)}) detected but no emc/return spec was evaluated under --tier release.",
                        repair="Author specs/emc.json and specs/return.json and re-run `pcbx verify`.",
                    )
                ],
                duration_ms=(time.monotonic() - t0) * 1000.0,
            )
        return _make_stage_result(
            "return_emc",
            "SKIPPED",
            0,
            pcb_sha256=ctx.get("pcb_sha256"),
            sch_sha256=ctx.get("sch_sha256"),
            detail={"reason": "No return_spec.json or emc_spec.json present"},
            duration_ms=(time.monotonic() - t0) * 1000.0,
        )

    rcs: list[int] = [0]
    findings: list[dict[str, Any]] = []
    sub_details: dict[str, Any] = {}

    if ret_spec is not None and pcb_path is not None:
        script = find_skill_script("return_path_gate.py")
        if script is None:
            rcs.append(report_mod.EXIT_TOOL_MISSING)
            findings.append(report_mod.make_finding("TOOL_MISSING", scope="board", message="return_path_gate.py not found."))
        else:
            cmd = [resolve_core_python(), str(script), "--pcb", str(pcb_path), "--spec", str(ret_spec)]
            rc, payload, _ = _run_json_subprocess(cmd, timeout=120)
            rcs.append(rc)
            findings.extend(_extract_sub_findings("return_path", payload, rc))
            sub_details["return_path"] = {
                "status": payload.get("status"),
                "exit_code": rc,
                "spec": str(ret_spec),
                "spec_sha256": report_mod.sha256_file(ret_spec),
            }

    if emc_spec is not None and pcb_path is not None:
        script = find_skill_script("emc_si_gate.py")
        if script is None:
            rcs.append(report_mod.EXIT_TOOL_MISSING)
            findings.append(report_mod.make_finding("TOOL_MISSING", scope="board", message="emc_si_gate.py not found."))
        else:
            cmd = [resolve_core_python(), str(script), "--pcb", str(pcb_path), "--spec", str(emc_spec)]
            if parts_lock is not None:
                cmd.extend(["--parts-lock", str(parts_lock)])
            rc, payload, _ = _run_json_subprocess(cmd, timeout=120)
            rcs.append(rc)
            findings.extend(_extract_sub_findings("emc_si", payload, rc))
            sub_details["emc_si"] = {
                "status": payload.get("status"),
                "exit_code": rc,
                "spec": str(emc_spec),
                "spec_sha256": report_mod.sha256_file(emc_spec),
            }

    final_rc = report_mod.combine_exit_codes(rcs)
    return _make_stage_result(
        "return_emc",
        report_mod.EXIT_STATUS_NAMES.get(final_rc, "VALIDATION_INCOMPLETE"),
        final_rc,
        pcb_sha256=ctx.get("pcb_sha256"),
        sch_sha256=ctx.get("sch_sha256"),
        findings=findings,
        detail=sub_details,
        duration_ms=(time.monotonic() - t0) * 1000.0,
    )


def _stage_thermal_spice(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    pcb_path: Path | None = ctx.get("pcb_path")
    sch_files: list[Path] = list(ctx.get("sch_files") or [])
    resolved = _resolve_stage_specs("thermal_spice", ctx)
    therm_spec: Path | None = resolved["therm_spec"]
    sim_specs: list[Path] = list(resolved["sim_specs"])
    use_fem: bool = bool(resolved["use_fem"])

    derived_thermal_obj: dict[str, Any] | None = None
    if therm_spec is None:
        derived_thermal_obj, derived_path = _materialize_thermal_spec_from_intent(ctx)
        if derived_path is not None:
            therm_spec = derived_path

    intent_doc = ctx.get("intent_doc") if isinstance(ctx.get("intent_doc"), dict) else {}
    ir = ctx.get("ir") if isinstance(ctx.get("ir"), dict) else {}
    heat_sources = (intent_doc.get("thermal") or {}).get("heat_sources") or [
        c for c in (ir.get("components") or [])
        if isinstance(c, dict) and not c.get("dnp") and c.get("category") in intent_mod._HEAT_SOURCE_CATEGORIES
    ]
    missing_release_thermal = (
        therm_spec is None
        and derived_thermal_obj is None
        and ctx.get("tier") == "release"
        and bool(heat_sources)
    )

    if therm_spec is None and derived_thermal_obj is None and not sim_specs:
        if missing_release_thermal:
            return _make_stage_result(
                "thermal_spice",
                "VALIDATION_INCOMPLETE",
                report_mod.EXIT_VALIDATION_INCOMPLETE,
                pcb_sha256=ctx.get("pcb_sha256"),
                sch_sha256=ctx.get("sch_sha256"),
                findings=[
                    report_mod.make_finding(
                        "VALIDATION_INCOMPLETE",
                        scope="board",
                        message=f"Active heat sources ({len(heat_sources)}) detected but no thermal spec was evaluated under --tier release.",
                        repair="Author specs/thermal-3d.json (or populate power_w & ambient_max_c in design.intent.json) and re-run `pcbx verify`.",
                    )
                ],
                detail={
                    "thermal": {
                        "tool": "thermal_3d_fem.py" if use_fem else "thermal_green2d.py",
                        "fidelity": "fem" if use_fem else "fast",
                        "status": "VALIDATION_INCOMPLETE",
                        "exit_code": report_mod.EXIT_VALIDATION_INCOMPLETE,
                        "spec": None,
                        "reason": "missing_thermal_spec_with_active_heat_sources",
                    }
                },
                duration_ms=(time.monotonic() - t0) * 1000.0,
            )
        return _make_stage_result(
            "thermal_spice",
            "SKIPPED",
            0,
            pcb_sha256=ctx.get("pcb_sha256"),
            sch_sha256=ctx.get("sch_sha256"),
            detail={"reason": "No thermal_spec.json or *.sim.json present"},
            duration_ms=(time.monotonic() - t0) * 1000.0,
        )

    rcs: list[int] = [0]
    findings: list[dict[str, Any]] = []
    sub_details: dict[str, Any] = {}

    if therm_spec is not None or derived_thermal_obj is not None:
        script_name = "thermal_3d_fem.py" if use_fem else "thermal_green2d.py"
        script = find_skill_script(script_name)
        if script is None:
            rcs.append(report_mod.EXIT_TOOL_MISSING)
            findings.append(report_mod.make_finding("TOOL_MISSING", scope="board", message=f"{script_name} not found."))
        else:
            with tempfile.TemporaryDirectory(prefix="pcbx_therm_") as td_therm:
                eff_therm = therm_spec
                if eff_therm is None and derived_thermal_obj is not None:
                    eff_therm = Path(td_therm) / "thermal_from_intent.json"
                    eff_therm.write_text(json.dumps(derived_thermal_obj, indent=2), encoding="utf-8")
                flag = "--spec" if use_fem else "--input"
                cmd = [resolve_core_python(), str(script), flag, str(eff_therm)]
                if pcb_path is not None:
                    cmd.extend(["--pcb", str(pcb_path)])
                if ctx.get("tier") == "release":
                    cmd.append("--strict-cooling")
                rc, payload, _ = _run_json_subprocess(cmd, timeout=180)
                # Audit effective solver thermal boundary conditions against design.intent.json!
                therm_intent = intent_doc.get("thermal") if isinstance(intent_doc.get("thermal"), dict) else None
                eff_board = payload.get("board") if isinstance(payload.get("board"), dict) else (
                    payload.get("board_model") if isinstance(payload.get("board_model"), dict) else None
                )
                if therm_intent and eff_board:
                    intent_drifts: list[str] = []
                    i_amb = therm_intent.get("ambient_max_c")
                    eff_amb = eff_board.get("t_ambient_c")
                    if intent_mod._is_finite_number(i_amb) and intent_mod._is_finite_number(eff_amb):
                        tol = 0.05 if derived_thermal_obj is not None else 1.0
                        if float(eff_amb) < float(i_amb) - tol:
                            intent_drifts.append(f"t_ambient_c={eff_amb} < intent ambient_max_c={i_amb}")
                    i_mb = therm_intent.get("max_board_temp_c")
                    eff_mb = eff_board.get("max_board_temp_c")
                    if intent_mod._is_finite_number(i_mb) and intent_mod._is_finite_number(eff_mb):
                        tol = 0.05 if derived_thermal_obj is not None else 1.0
                        if float(eff_mb) > float(i_mb) + tol:
                            intent_drifts.append(f"max_board_temp_c={eff_mb} > intent max_board_temp_c={i_mb}")
                    i_mp = therm_intent.get("max_pkg_temp_c", therm_intent.get("t_j_max_c"))
                    eff_mp = eff_board.get("max_pkg_temp_c")
                    if intent_mod._is_finite_number(i_mp) and intent_mod._is_finite_number(eff_mp):
                        tol = 0.05 if derived_thermal_obj is not None else 1.0
                        if float(eff_mp) > float(i_mp) + tol:
                            intent_drifts.append(f"max_pkg_temp_c={eff_mp} > intent max_pkg_temp_c={i_mp}")
                    has_forced_air_evidence = False
                    if derived_thermal_obj is None and eff_therm is not None and eff_therm.is_file():
                        try:
                            _raw_sp = json.loads(eff_therm.read_text(encoding="utf-8"))
                            spec_doc = _raw_sp if isinstance(_raw_sp, dict) else {}
                        except Exception:
                            spec_doc = {}
                        sp_board = spec_doc.get("board") if isinstance(spec_doc.get("board"), dict) else {}
                        sp_cool = sp_board.get("cooling") if isinstance(sp_board.get("cooling"), dict) else (
                            spec_doc.get("cooling") if isinstance(spec_doc.get("cooling"), dict) else {}
                        )
                        cool_mode = str(sp_cool.get("mode", "")).strip().lower()
                        cool_just = str(sp_cool.get("justification", "")).strip()
                        has_forced_air_evidence = bool(
                            (cool_mode in ("forced_air", "heatsink", "conduction_chassis") and cool_just)
                            or (
                                (sp_board.get("forced_airflow") or sp_cool.get("forced_airflow") or spec_doc.get("forced_airflow"))
                                and (cool_just or sp_board.get("airflow_m_s") or sp_cool.get("airflow_m_s"))
                            )
                        )
                    for h_key, i_keys in (
                        ("h_top_W_m2K", ("h_top_W_m2K", "h_top")),
                        ("h_bot_W_m2K", ("h_bot_W_m2K", "h_bot")),
                    ):
                        i_h = next((therm_intent[k] for k in i_keys if intent_mod._is_finite_number(therm_intent.get(k))), None)
                        eff_h = eff_board.get(h_key)
                        if i_h is not None and intent_mod._is_finite_number(eff_h):
                            if derived_thermal_obj is not None:
                                if abs(float(eff_h) - float(i_h)) > 0.05:
                                    intent_drifts.append(f"{h_key}={eff_h} != intent {i_h}")
                            elif (float(eff_h) > float(i_h) + 1e-6) and not has_forced_air_evidence:
                                intent_drifts.append(
                                    f"{h_key}={eff_h} > intent {i_h} (looser convection without forced-air evidence)"
                                )
                    if intent_drifts:
                        rc = report_mod.combine_exit_codes([rc, report_mod.EXIT_DESIGN_VIOLATION])
                        findings.append(
                            report_mod.make_finding(
                                "THERMAL_INTENT_MISMATCH",
                                severity="error",
                                scope="board",
                                witness={"drifts": intent_drifts, "effective_board": eff_board},
                                message=f"Effective thermal solver inputs diverged from design.intent.json: {'; '.join(intent_drifts)}.",
                                repair="Align thermal spec boundary conditions with design.intent.json.",
                            )
                        )
                rcs.append(rc)
                findings.extend(_extract_sub_findings("thermal", payload, rc))
                sub_details["thermal"] = {
                    "tool": script_name,
                    "fidelity": "fem" if use_fem else "fast",
                    "status": report_mod.EXIT_STATUS_NAMES.get(rc, payload.get("status")),
                    "exit_code": rc,
                    "spec": str(eff_therm),
                    "spec_sha256": report_mod.sha256_file(eff_therm) if eff_therm and eff_therm.is_file() else None,
                }
    elif missing_release_thermal:
        # Thermal and SPICE release-tier requirements are strictly independent: a passing SPICE run
        # NEVER covers a missing thermal evaluation when active heat sources exist!
        rcs.append(report_mod.EXIT_VALIDATION_INCOMPLETE)
        findings.append(
            report_mod.make_finding(
                "VALIDATION_INCOMPLETE",
                scope="board",
                message=f"Active heat sources ({len(heat_sources)}) detected but no thermal spec was evaluated under --tier release.",
                repair="Author specs/thermal-3d.json (or populate power_w & ambient_max_c in design.intent.json) and re-run `pcbx verify`.",
            )
        )
        sub_details["thermal"] = {
            "tool": "thermal_3d_fem.py" if use_fem else "thermal_green2d.py",
            "fidelity": "fem" if use_fem else "fast",
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": report_mod.EXIT_VALIDATION_INCOMPLETE,
            "spec": None,
            "reason": "missing_thermal_spec_with_active_heat_sources",
        }

    if sim_specs:
        script = find_skill_script("spice_mc_gate.py")
        if script is None:
            rcs.append(report_mod.EXIT_TOOL_MISSING)
            findings.append(report_mod.make_finding("TOOL_MISSING", scope="board", message="spice_mc_gate.py not found."))
        else:
            spice_runs: list[dict[str, Any]] = []
            spice_rcs: list[int] = [0]
            for sspec in sim_specs:
                cmd = [resolve_core_python(), str(script), "--input", str(sspec)]
                if pcb_path is not None:
                    cmd.extend(["--pcb", str(pcb_path)])
                if sch_files:
                    cmd.extend(["--sch", str(sch_files[0])])
                if ctx.get("tier") == "release":
                    cmd.append("--strict")
                rc, payload, _ = _run_json_subprocess(cmd, timeout=120)
                rcs.append(rc)
                spice_rcs.append(rc)
                findings.extend(_extract_sub_findings(f"spice:{sspec.name}", payload, rc))
                spice_runs.append(
                    {
                        "spec": str(sspec),
                        "spec_stem": sspec.stem,
                        "spec_sha256": report_mod.sha256_file(sspec),
                        "status": payload.get("status"),
                        "exit_code": rc,
                    }
                )
            agg_spice_rc = report_mod.combine_exit_codes(spice_rcs)
            sub_details["spice"] = {
                "status": report_mod.EXIT_STATUS_NAMES.get(agg_spice_rc, "VALIDATION_INCOMPLETE"),
                "exit_code": agg_spice_rc,
                "runs": spice_runs,
            }

    final_rc = report_mod.combine_exit_codes(rcs)
    return _make_stage_result(
        "thermal_spice",
        report_mod.EXIT_STATUS_NAMES.get(final_rc, "VALIDATION_INCOMPLETE"),
        final_rc,
        pcb_sha256=ctx.get("pcb_sha256"),
        sch_sha256=ctx.get("sch_sha256"),
        findings=findings,
        detail=sub_details,
        duration_ms=(time.monotonic() - t0) * 1000.0,
    )


def _stage_fab_silk(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    pcb_path: Path | None = ctx.get("pcb_path")
    resolved = _resolve_stage_specs("fab_silk", ctx)
    fab_target: Path | None = resolved["fab_target"]
    jlc_spec: Path | None = resolved["jlc_spec"]

    if pcb_path is None and fab_target is None and jlc_spec is None:
        if ctx.get("tier") == "release":
            return _make_stage_result(
                "fab_silk",
                "VALIDATION_INCOMPLETE",
                report_mod.EXIT_VALIDATION_INCOMPLETE,
                pcb_sha256=ctx.get("pcb_sha256"),
                sch_sha256=ctx.get("sch_sha256"),
                findings=[report_mod.make_finding("VALIDATION_INCOMPLETE", scope="board", message="No PCB/Gerber/order inputs for fab_silk under --tier release.")],
                duration_ms=(time.monotonic() - t0) * 1000.0,
            )
        return _make_stage_result(
            "fab_silk",
            "SKIPPED",
            0,
            pcb_sha256=ctx.get("pcb_sha256"),
            sch_sha256=ctx.get("sch_sha256"),
            detail={"reason": "No PCB, Gerber outputs, or JLC order spec present"},
            duration_ms=(time.monotonic() - t0) * 1000.0,
        )

    rcs: list[int] = [0]
    findings: list[dict[str, Any]] = []
    sub_details: dict[str, Any] = {}

    if pcb_path is not None:
        silk_script = find_skill_script("silk_placer.py")
        if silk_script is None:
            rcs.append(report_mod.EXIT_TOOL_MISSING)
            findings.append(report_mod.make_finding("TOOL_MISSING", scope="board", message="silk_placer.py not found."))
        else:
            cmd = [resolve_core_python(), str(silk_script), "--pcb", str(pcb_path), "--dry-run"]
            rc, payload, _ = _run_json_subprocess(cmd, timeout=180)
            rcs.append(rc)
            findings.extend(_extract_sub_findings("silk", payload, rc))
            sub_details["silk"] = {"status": payload.get("status"), "exit_code": rc}

    if fab_target is not None:
        fab_script = find_skill_script("fab_geometry_gate.py")
        if fab_script is None:
            rcs.append(report_mod.EXIT_TOOL_MISSING)
            findings.append(report_mod.make_finding("TOOL_MISSING", scope="board", message="fab_geometry_gate.py not found."))
        else:
            cmd = [resolve_core_python(), str(fab_script), "--gerber", str(fab_target)]
            if pcb_path:
                cmd.extend(["--pcb", str(pcb_path)])
            rc, payload, _ = _run_json_subprocess(cmd, timeout=120)
            rcs.append(rc)
            findings.extend(_extract_sub_findings("fab_geometry", payload, rc))
            sub_details["fab_geometry"] = {"status": payload.get("status"), "exit_code": rc}
    elif ctx.get("tier") == "release":
        rcs.append(report_mod.EXIT_VALIDATION_INCOMPLETE)
        findings.append(
            report_mod.make_finding(
                "VALIDATION_INCOMPLETE",
                scope="board",
                message="No exported Gerber/drill directory found for fab_geometry_gate under --tier release.",
                repair="Export Gerbers and drills into `fab/` and re-run `pcbx verify --tier release`.",
            )
        )

    if jlc_spec is not None:
        jlc_script = find_skill_script("jlc_order_gate.py")
        if jlc_script is None:
            rcs.append(report_mod.EXIT_TOOL_MISSING)
            findings.append(report_mod.make_finding("TOOL_MISSING", scope="board", message="jlc_order_gate.py not found."))
        else:
            cmd = [resolve_core_python(), str(jlc_script), "--input", str(jlc_spec)]
            if ctx.get("tier") == "release":
                cmd.extend(["--tier", "release"])
            rc, payload, _ = _run_json_subprocess(cmd, timeout=180)
            rcs.append(rc)
            findings.extend(_extract_sub_findings("jlc_order", payload, rc))
            sub_details["jlc_order"] = {"status": payload.get("status"), "exit_code": rc}

    final_rc = report_mod.combine_exit_codes(rcs)
    return _make_stage_result(
        "fab_silk",
        report_mod.EXIT_STATUS_NAMES.get(final_rc, "VALIDATION_INCOMPLETE"),
        final_rc,
        pcb_sha256=ctx.get("pcb_sha256"),
        sch_sha256=ctx.get("sch_sha256"),
        findings=findings,
        detail=sub_details,
        duration_ms=(time.monotonic() - t0) * 1000.0,
    )


def _audit_stale_stage_reports(
    project_dir: Path,
    stages: dict[str, dict[str, Any]],
    current_pcb_sha: str | None,
    current_sch_sha: str | None,
    *,
    ignore_out_path: Path | None = None,
    strict_missing_hash: bool = False,
) -> list[dict[str, Any]]:
    """Audit all active stage results AND sibling verify/evidence JSONs for stale pcb/sch hashes.

    Strictly ignores archive/, backups/, .cache/, .pcb-route-mirror/, .pcbx-tx/, .pcbx/.
    When `strict_missing_hash=True` (release tier), PASS reports lacking a `pcb_sha256` hash are also flagged stale.
    """
    stale: list[dict[str, Any]] = []

    # 1. Check in-run stage dicts
    for sname, sdata in stages.items():
        if sdata.get("status") == "SKIPPED":
            continue
        rec_pcb = sdata.get("pcb_sha256")
        if current_pcb_sha and isinstance(rec_pcb, str) and rec_pcb.strip() and rec_pcb.strip().lower() != current_pcb_sha.lower():
            stale.append(
                {
                    "source": f"stage:{sname}",
                    "field": "pcb_sha256",
                    "recorded": rec_pcb.strip(),
                    "current": current_pcb_sha,
                }
            )
        rec_sch = sdata.get("sch_sha256")
        if current_sch_sha and isinstance(rec_sch, str) and rec_sch.strip() and rec_sch.strip().lower() != current_sch_sha.lower():
            stale.append(
                {
                    "source": f"stage:{sname}",
                    "field": "sch_sha256",
                    "recorded": rec_sch.strip(),
                    "current": current_sch_sha,
                }
            )

    # 2. Scan sibling reports in verify/ and evidence/ (ignoring excluded archive/backup dirs!)
    pdir = project_dir.resolve()
    ignore_resolved = ignore_out_path.resolve() if ignore_out_path else None
    for sub in ("verify", "evidence"):
        sdir = pdir / sub
        if not sdir.is_dir():
            continue
        for jp in sorted(sdir.rglob("*.json")):
            if not jp.is_file() or is_excluded_path(jp, pdir):
                continue
            rp = jp.resolve()
            if rp.name in _NON_STAGE_VERIFY_FILES:
                continue
            if rp.name.lower().endswith(_SCRATCH_PREVIEW_SUFFIXES):
                continue
            if sub == "verify":
                try:
                    rel_parts = rp.relative_to(sdir.resolve()).parts
                    if "scratch" in (p.lower() for p in rel_parts[:-1]):
                        continue
                except ValueError:
                    pass
            if ignore_resolved is not None and rp == ignore_resolved:
                continue
            try:
                obj = json.loads(rp.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue

            rec_pcb = (
                obj.get("pcb_sha256")
                or (obj.get("hashes") or {}).get("pcb")
                or (obj.get("input_hashes") or {}).get("pcb_sha256")
                or (obj.get("board_meta") or {}).get("source_sha256")
            )
            rec_sch = (
                obj.get("sch_sha256")
                or (obj.get("hashes") or {}).get("sch")
                or (obj.get("input_hashes") or {}).get("sch_sha256")
            )
            try:
                rel_lbl = str(rp.relative_to(pdir))
            except ValueError:
                rel_lbl = str(rp)

            has_pcb_hash = isinstance(rec_pcb, str) and bool(rec_pcb.strip())
            has_sch_hash = isinstance(rec_sch, str) and bool(rec_sch.strip())

            if current_pcb_sha and has_pcb_hash and rec_pcb.strip().lower() != current_pcb_sha.lower():
                stale.append(
                    {
                        "source": rel_lbl,
                        "field": "pcb_sha256",
                        "recorded": rec_pcb.strip(),
                        "current": current_pcb_sha,
                    }
                )
            elif strict_missing_hash and current_pcb_sha and not has_pcb_hash and not has_sch_hash:
                st_str = str(obj.get("status", "")).upper()
                if st_str == "PASS" or obj.get("exit_code") == 0:
                    stale.append(
                        {
                            "source": rel_lbl,
                            "field": "pcb_sha256",
                            "recorded": None,
                            "current": current_pcb_sha,
                            "reason": "hashless_pass_report_in_release_tier",
                        }
                    )
            if current_sch_sha and has_sch_hash and rec_sch.strip().lower() != current_sch_sha.lower():
                stale.append(
                    {
                        "source": rel_lbl,
                        "field": "sch_sha256",
                        "recorded": rec_sch.strip(),
                        "current": current_sch_sha,
                    }
                )
    return stale


def _stage_inputs_for_cache(stage_name: str, ctx: dict[str, Any]) -> tuple[list[Path | None], Any, Any, list[Path | None]]:
    ir: dict[str, Any] = ctx.get("ir") or {}
    intent_doc: dict[str, Any] = ctx.get("intent_doc") or {}
    base_hashes = {"pcb": ctx.get("pcb_sha256"), "sch": ctx.get("sch_sha256"), "ir": ctx.get("ir_sha256")}
    resolved = _resolve_stage_specs(stage_name, ctx)
    artifacts: list[Path | None] = list(resolved.get("artifacts") or [])

    if stage_name == "intent_check":
        return ([Path(intent_mod.__file__)], base_hashes, intent_doc, artifacts)
    if stage_name == "erc_sch":
        return ([], {"sch": ctx.get("sch_sha256"), "board_only": ctx.get("board_only"), "skip_erc": ctx.get("skip_erc")}, {}, artifacts)
    if stage_name == "parts_lock":
        return ([find_skill_script("parts_lock.py")], {"hashes": base_hashes, "comp_count": len(ir.get("components") or [])}, {}, artifacts)
    if stage_name == "drc_pcb":
        return ([find_skill_script("sentinel_drc.py")], {"pcb": ctx.get("pcb_sha256"), "board_only": ctx.get("board_only")}, {}, artifacts)
    if stage_name == "parity":
        return ([find_skill_script("check_parity.py"), find_skill_script("sentinel_drc.py")], {"pcb": ctx.get("pcb_sha256"), "sch": ctx.get("sch_sha256"), "board_only": ctx.get("board_only")}, {}, artifacts)
    if stage_name == "placement_mcad":
        return ([find_skill_script("unsat_check.py"), find_skill_script("mcad_fit_gate.py")], {"pcb": ctx.get("pcb_sha256"), "board": ir.get("board")}, intent_doc.get("mechanical"), artifacts)
    if stage_name == "dc_ir_pdn":
        return ([find_skill_script("dc_ir_gate.py"), find_skill_script("pdn_sim_gate.py")], {"pcb": ctx.get("pcb_sha256"), "power_path_nets": (ir.get("derived") or {}).get("power_path_nets")}, intent_doc.get("power"), artifacts)
    if stage_name == "return_emc":
        return ([find_skill_script("return_path_gate.py"), find_skill_script("emc_si_gate.py")], {"pcb": ctx.get("pcb_sha256"), "diff_chains": (ir.get("derived") or {}).get("diff_chains")}, intent_doc.get("interfaces"), artifacts)
    if stage_name == "thermal_spice":
        return ([find_skill_script("thermal_green2d.py"), find_skill_script("thermal_3d_fem.py"), find_skill_script("spice_mc_gate.py")], {"pcb": ctx.get("pcb_sha256"), "sch": ctx.get("sch_sha256"), "fidelity": ctx.get("thermal_fidelity")}, {"thermal": intent_doc.get("thermal"), "analog": intent_doc.get("analog")}, artifacts)
    if stage_name == "fab_silk":
        return ([find_skill_script("silk_placer.py"), find_skill_script("fab_geometry_gate.py"), find_skill_script("jlc_order_gate.py")], {"pcb": ctx.get("pcb_sha256")}, intent_doc.get("fab"), artifacts)
    return ([], base_hashes, {}, [])


_STAGE_DISPATCH = {
    "intent_check": _stage_intent_check,
    "erc_sch": _stage_erc_sch,
    "parts_lock": _stage_parts_lock,
    "drc_pcb": _stage_drc_pcb,
    "parity": _stage_parity,
    "placement_mcad": _stage_placement_mcad,
    "dc_ir_pdn": _stage_dc_ir_pdn,
    "return_emc": _stage_return_emc,
    "thermal_spice": _stage_thermal_spice,
    "fab_silk": _stage_fab_silk,
}


def _run_cached_stage(stage_name: str, ctx: dict[str, Any], cache_entries: dict[str, Any], use_cache: bool) -> tuple[str, dict[str, Any], str]:
    try:
        tools, ir_sec, intent_sec, artifacts = _stage_inputs_for_cache(stage_name, ctx)
        ck = _compute_stage_cache_key(
            stage_name,
            str(ctx.get("tier", "milestone")),
            tools,
            ir_sec,
            intent_sec,
            artifacts,
            project_dir=ctx.get("project_dir"),
        )
        key_str = ck["key"]

        # Fable P0-7: Only reuse cached entries that actually passed (exit_code == 0)!
        if use_cache and stage_name in cache_entries:
            entry = cache_entries[stage_name]
            if (
                isinstance(entry, dict)
                and int(entry.get("exit_code", -1)) == 0
                and entry.get("cache_key") == key_str
                and entry.get("pcb_sha256") == ctx.get("pcb_sha256")
                and entry.get("sch_sha256") == ctx.get("sch_sha256")
            ):
                hit = dict(entry)
                hit["cached"] = True
                hit["duration_ms"] = 0.0
                return stage_name, hit, key_str

        fn = _STAGE_DISPATCH[stage_name]
        res = fn(ctx)
        res["cache_key"] = key_str
        res["cached"] = False
        return stage_name, res, key_str
    except Exception as exc:
        err_res = _make_stage_result(
            stage_name,
            "VALIDATION_INCOMPLETE",
            report_mod.EXIT_VALIDATION_INCOMPLETE,
            pcb_sha256=ctx.get("pcb_sha256"),
            sch_sha256=ctx.get("sch_sha256"),
            findings=[
                report_mod.make_finding(
                    "VALIDATION_INCOMPLETE",
                    severity="error",
                    scope="board",
                    message=f"Stage `{stage_name}` raised an unexpected error: {exc}",
                )
            ],
        )
        return stage_name, err_res, ""


# ---------------------------------------------------------------------------
# Phase Budget, `pcbx next`, and `STATUS.md`
# ---------------------------------------------------------------------------


def _parse_iso_utc(ts: str) -> float | None:
    try:
        dt = datetime.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _compute_budget_status(project_dir: Path, ledger_entries: list[dict[str, Any]]) -> dict[str, Any]:
    raw_budget = os.environ.get("PCB_RUN_BUDGET_S", "").strip()
    budget_s: float | None = None
    if raw_budget:
        try:
            v = float(raw_budget)
            if v > 0:
                budget_s = v
        except ValueError:
            budget_s = None

    now = time.time()
    start_epoch: float | None = None
    raw_start = os.environ.get("PCB_RUN_START_EPOCH", "").strip()
    if raw_start:
        try:
            start_epoch = float(raw_start)
        except ValueError:
            start_epoch = None
    new_session = os.environ.get("PCB_NEW_SESSION", "").strip().lower() in ("1", "true", "yes")
    epoch_file = project_dir / ".pcbx" / "run_start_epoch"
    if new_session:
        if start_epoch is None:
            start_epoch = now
        try:
            epoch_file.parent.mkdir(parents=True, exist_ok=True)
            epoch_file.write_text(f"{start_epoch:.3f}\n", encoding="utf-8")
        except OSError:
            pass
    if start_epoch is None:
        if epoch_file.is_file():
            try:
                start_epoch = float(epoch_file.read_text(encoding="utf-8").strip())
            except Exception:
                start_epoch = None
    if start_epoch is None and ledger_entries:
        first_ts = ledger_entries[0].get("ts")
        if isinstance(first_ts, str):
            start_epoch = _parse_iso_utc(first_ts)

    elapsed_s = round(max(0.0, now - start_epoch), 1) if start_epoch is not None else 0.0
    if budget_s is not None:
        remaining_s = round(max(0.0, budget_s - elapsed_s), 1)
        pct_used = round(min(100.0, (elapsed_s / budget_s) * 100.0), 1)
    else:
        remaining_s = None
        pct_used = None
    return {
        "budget_s": budget_s,
        "elapsed_s": elapsed_s,
        "remaining_s": remaining_s,
        "budget_pct_used": pct_used,
    }


def _summarize_ledger(project_dir: Path) -> dict[str, Any]:
    try:
        entries = ledger.read_ledger(project_dir)
    except Exception:
        entries = []
    if not entries:
        return {"entry_count": 0, "consecutive_failures": 0, "last_verb": None, "last_exit": None, "recent_retries": 0}
    streak = 0
    last_fp = entries[-1].get("failure_fingerprint")
    if int(entries[-1].get("exit", 0)) != 0 and last_fp:
        for e in reversed(entries):
            if int(e.get("exit", 0)) != 0 and e.get("failure_fingerprint") == last_fp:
                streak += 1
            else:
                break
    recent_retries = sum(1 for e in entries[-10:] if int(e.get("exit", 0)) != 0)
    return {
        "entry_count": len(entries),
        "consecutive_failures": streak,
        "last_verb": entries[-1].get("verb"),
        "last_exit": entries[-1].get("exit"),
        "recent_retries": recent_retries,
    }


def _check_verify_report_freshness(pdir: Path, rep: dict[str, Any] | None) -> tuple[bool, dict[str, Any]]:
    """Compare stored `verify_report.json` hashes against live `.kicad_pcb` / `.kicad_sch` files."""
    if not isinstance(rep, dict):
        return False, {}
    pcb_path = discover_project_pcb(pdir)
    live_pcb_sha = report_mod.sha256_file(pcb_path) if pcb_path else None
    try:
        sch_files = discover_project_schematics(pdir, pcb_path=pcb_path)
    except Exception:
        sch_files = []
    live_sch_sha = report_mod.sha256_files_combined(sch_files) if sch_files else None

    hashes = rep.get("hashes") if isinstance(rep.get("hashes"), dict) else {}
    rep_pcb_sha = rep.get("pcb_sha256") or hashes.get("pcb")
    rep_sch_sha = rep.get("sch_sha256") or hashes.get("sch")

    reasons: list[str] = []
    if live_pcb_sha and rep_pcb_sha and str(rep_pcb_sha).lower() != live_pcb_sha.lower():
        reasons.append("pcb_sha256_changed")
    elif live_pcb_sha and not rep_pcb_sha:
        reasons.append("pcb_sha256_missing")
    if live_sch_sha and rep_sch_sha and str(rep_sch_sha).lower() != live_sch_sha.lower():
        reasons.append("sch_sha256_changed")
    return bool(reasons), {
        "reasons": reasons,
        "live_pcb_sha256": live_pcb_sha,
        "report_pcb_sha256": rep_pcb_sha,
        "live_sch_sha256": live_sch_sha,
        "report_sch_sha256": rep_sch_sha,
    }


def _blocker_sort_key(blk: dict[str, Any]) -> tuple[int, int, str]:
    """Order stage/release/board-level blockers BEFORE per-item part/silk findings in STATUS.md."""
    code = str(blk.get("code", ""))
    scope = str(blk.get("scope", "board"))
    high_codes = {
        "UNSOUND_TAMPER": 0,
        "RELAXATION_FLAG_FORBIDDEN_IN_RELEASE": 0,
        "STALE_STAGE_REPORT": 1,
        "TOOL_MISSING": 2,
        "VALIDATION_INCOMPLETE": 3,
    }
    scope_rank = {"release": 0, "board": 1, "block": 2, "part": 3, "none": 4}.get(scope, 2)
    is_silk = 1 if code.startswith("SILK_") else 0
    return (high_codes.get(code, 4 + is_silk), scope_rank, code)


def compute_next_actions(
    project_dir: str | Path,
    verify_report: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Inspect `verify/`, ledger & `STATUS.md` and return top 3 concrete next CLI commands + budget."""
    pdir = Path(project_dir).resolve()
    rep = verify_report
    vrep_path = pdir / "verify" / "verify_report.json"
    if rep is None and vrep_path.is_file():
        try:
            loaded = json.loads(vrep_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                rep = loaded
        except Exception:
            rep = None

    report_stale, stale_info = _check_verify_report_freshness(pdir, rep)

    try:
        l_entries = ledger.read_ledger(pdir)
    except Exception:
        l_entries = []
    budget = _compute_budget_status(pdir, l_entries)
    ledger_sum = _summarize_ledger(pdir)

    pcb_path = discover_project_pcb(pdir)
    pcb_q = shlex.quote(str(pcb_path)) if pcb_path else "<board.kicad_pcb>"
    pdir_q = shlex.quote(str(pdir))
    ir_path = pdir / "verify" / "design.ir.json"
    intent_path = _find_first_existing(pdir, ["design.intent.json", "verify/design.intent.json"])
    lock_path = _find_first_existing(pdir, ["parts.lock.json", "verify/parts.lock.json"])
    emc_spec = _find_first_existing(pdir, ["emc_spec.json", "verify/emc_spec.json", "specs/emc_spec.json", "specs/emc.json", "sim/emc_spec.json"])
    ret_spec = _find_first_existing(pdir, ["return_spec.json", "return_path_spec.json", "verify/return_spec.json", "specs/return.json", "specs/return-path.json"])
    therm_spec = _find_first_existing(pdir, ["thermal_spec.json", "verify/thermal_spec.json", "specs/thermal-2d.json", "specs/thermal_spec.json", "sim/thermal_spec.json", "specs/thermal-3d.json"])
    dc_spec = _find_first_existing(pdir, ["dc_ir_spec.json", "verify/dc_ir_spec.json", "specs/dc-ir.json", "specs/dc_ir_spec.json"])
    fab_target = _find_fab_gerber_target(pdir)

    actions: list[dict[str, Any]] = []
    blockers: list[dict[str, Any]] = []
    seen_cmds: set[str] = set()

    def _add(priority: int, reason: str, cmd: str) -> None:
        if cmd not in seen_cmds:
            seen_cmds.add(cmd)
            actions.append({"priority": priority, "reason": reason, "cmd": cmd})

    if not ir_path.is_file():
        _add(1, "Design IR missing; build verify/design.ir.json first.", f"pcbx ir build --project-dir {pdir_q}")

    if report_stale:
        blockers.append(
            {
                "code": "STALE_STAGE_REPORT",
                "scope": "board",
                "message": f"verify/verify_report.json is stale against current PCB/SCH ({', '.join(stale_info.get('reasons') or [])}).",
            }
        )
        _add(
            0,
            "verify/verify_report.json is stale against live PCB/SCH files; re-run verification.",
            f"pcbx verify --project-dir {pdir_q}",
        )

    stages = rep.get("stages") if isinstance(rep, dict) and isinstance(rep.get("stages"), dict) else {}
    if isinstance(rep, dict):
        for f in rep.get("findings") or []:
            if isinstance(f, dict) and f.get("severity") in ("error", "critical"):
                blockers.append(
                    {
                        "code": f.get("code"),
                        "scope": f.get("scope"),
                        "message": f.get("message") or f.get("repair") or "",
                    }
                )
    blockers.sort(key=_blocker_sort_key)

    # Check stage-specific blockers in dependency order
    if stages:
        agg = stages.get("aggregate_signoff") or {}
        if any(f.get("code") == "STALE_STAGE_REPORT" for f in (agg.get("findings") or [])):
            stale_list = (agg.get("detail") or {}).get("stale_reports") or []
            sibling_files = sorted(
                {
                    str(item["source"])
                    for item in stale_list
                    if isinstance(item, dict)
                    and isinstance(item.get("source"), str)
                    and not str(item["source"]).startswith("stage:")
                }
            )
            if sibling_files:
                quoted_files = " ".join(shlex.quote(f) for f in sibling_files[:8])
                _add(
                    1,
                    f"Archive {len(sibling_files)} stale sibling report(s) referencing older PCB/SCH hashes.",
                    f"pcbx archive {quoted_files} --project-dir {pdir_q}",
                )
            else:
                _add(
                    1,
                    "Stale stage report(s) detected against current PCB/SCH hash.",
                    f"pcbx verify --project-dir {pdir_q} --no-cache",
                )

        lock_cmd = (
            f"pcbx lock check --lock {shlex.quote(str(lock_path))} --project-dir {pdir_q}"
            if lock_path
            else f"pcbx verify --project-dir {pdir_q} --no-cache"
        )
        if emc_spec:
            emc_cmd = f"pcbx check emc --pcb {pcb_q} --spec {shlex.quote(str(emc_spec))}"
        elif ret_spec:
            emc_cmd = f"pcbx check return --pcb {pcb_q} --spec {shlex.quote(str(ret_spec))}"
        else:
            emc_cmd = f"pcbx verify --project-dir {pdir_q} --no-cache"

        dc_cmd = (
            f"pcbx check dc-ir --pcb {pcb_q} --spec {shlex.quote(str(dc_spec))}"
            if dc_spec
            else f"pcbx check dc-ir --pcb {pcb_q} --plan"
        )
        therm_cmd = (
            f"pcbx check thermal --fidelity fast --input {shlex.quote(str(therm_spec))} --pcb {pcb_q}"
            if therm_spec
            else f"pcbx verify --project-dir {pdir_q} --no-cache"
        )

        # Pick targeted fab_silk command (avoid mutating `pcbx silk place` if only fab_geometry/jlc failed!)
        fs_st = stages.get("fab_silk") if isinstance(stages.get("fab_silk"), dict) else {}
        fs_det = fs_st.get("detail") if isinstance(fs_st.get("detail"), dict) else {}
        silk_failed = isinstance(fs_det.get("silk"), dict) and int(fs_det["silk"].get("exit_code", 0)) != 0
        fabg_failed = isinstance(fs_det.get("fab_geometry"), dict) and int(fs_det["fab_geometry"].get("exit_code", 0)) != 0
        if silk_failed:
            fab_silk_cmd = f"pcbx silk place --pcb {pcb_q}"
            fab_silk_desc = "Resolve silkscreen overlaps/legibility errors."
        elif fabg_failed and fab_target:
            fab_silk_cmd = f"pcbx check fab --gerber {shlex.quote(str(fab_target))} --pcb {pcb_q}"
            fab_silk_desc = "Resolve Gerber fabrication geometry errors."
        else:
            fab_silk_cmd = f"pcbx verify --project-dir {pdir_q} --no-cache"
            fab_silk_desc = "Resolve fabrication or order-gate errors."

        for sname, cmd, desc in (
            ("erc_sch", f"pcbx verify --project-dir {pdir_q} --no-cache", "Resolve schematic ERC errors and re-verify."),
            ("parts_lock", lock_cmd, "Fix parts.lock.json mismatches or missing datasheet facts."),
            ("drc_pcb", f"pcbx check drc --pcb {pcb_q}", "Resolve KiCad PCB DRC / unconnected net errors."),
            ("parity", f"pcbx check drc --pcb {pcb_q}", "Fix schematic-to-PCB netlist parity drift."),
            ("placement_mcad", f"pcbx place solve --from-pcb {pcb_q} --mode verify", "Resolve placement / MCAD clearance violations."),
            ("dc_ir_pdn", dc_cmd, "Fix DC-IR drop, single-via bottleneck, or PDN impedance violation."),
            ("return_emc", emc_cmd, "Resolve return-path void or EMC/SI geometry violation."),
            ("thermal_spice", therm_cmd, "Fix thermal or SPICE simulation violations."),
            ("fab_silk", fab_silk_cmd, fab_silk_desc),
        ):
            st = stages.get(sname)
            if isinstance(st, dict) and int(st.get("exit_code", 0)) != 0:
                _add(2, f"Stage `{sname}` failed (exit={st.get('exit_code')}): {desc}", cmd)

        ic = stages.get("intent_check")
        if isinstance(ic, dict) and int(ic.get("exit_code", 0)) != 0:
            _add(2, "Resolve design.intent.json schema, relaxation, or IR mismatch issues.", f"pcbx intent check --project-dir {pdir_q} --strict")
        elif isinstance(ic, dict) and int((ic.get("detail") or {}).get("todo_count", 0)) > 0:
            _add(4, "Complete remaining _todo boundary conditions in design.intent.json.", f"pcbx intent check --project-dir {pdir_q} --strict")

    if intent_path is None:
        _add(3, "Initialize unified 7-section design.intent.json from Design IR.", f"pcbx intent init --project-dir {pdir_q}")

    if rep is None:
        _add(2, "No verification report yet; run full 12-stage parallel verification.", f"pcbx verify --project-dir {pdir_q}")
    elif not report_stale and int(rep.get("exit_code", 4)) == 0:
        # Never tell the agent to run `pcbx audit` (host-only signoff!).
        _add(5, "All local verification stages passed; refresh STATUS.md and hand off for external host release signoff.", f"pcbx status --project-dir {pdir_q} --write")

    actions.sort(key=lambda a: a["priority"])
    top_actions = actions[:3]

    return {
        "schema": "pcbx.next.v7",
        "project_dir": str(pdir),
        "report_stale": report_stale,
        "stale_detail": stale_info if report_stale else {},
        "top_actions": top_actions,
        "commands": [a["cmd"] for a in top_actions],
        "blocker_count": len(blockers),
        "blockers": blockers[:10],
        "budget": budget,
        "ledger": ledger_sum,
        "verify_report_exists": vrep_path.is_file(),
        "status_md_exists": (pdir / "STATUS.md").is_file(),
    }


def write_status_md(
    project_dir: str | Path,
    *,
    verify_report: dict[str, Any] | None = None,
    write: bool = True,
    out_path: str | Path | None = None,
) -> dict[str, Any]:
    """Generate (and optionally write) concise `STATUS.md` dashboard for humans and agents."""
    pdir = Path(project_dir).resolve()
    rep = verify_report
    vrep_path = pdir / "verify" / "verify_report.json"
    if rep is None and vrep_path.is_file():
        try:
            loaded = json.loads(vrep_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                rep = loaded
        except Exception:
            rep = None

    nxt = compute_next_actions(pdir, verify_report=rep)
    report_stale = bool(nxt.get("report_stale"))
    if isinstance(rep, dict):
        if report_stale:
            overall_status = "STALE"
            overall_rc = report_mod.EXIT_VALIDATION_INCOMPLETE
        else:
            overall_status = str(rep.get("status", "UNVERIFIED"))
            overall_rc = int(rep.get("exit_code", 4))
    else:
        overall_status = "UNVERIFIED"
        overall_rc = 4
    hashes = rep.get("hashes", {}) if isinstance(rep, dict) else {}
    pcb_short = str(hashes.get("pcb") or "-")[:12]
    sch_short = str(hashes.get("sch") or "-")[:12]
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    lines: list[str] = [
        f"# PCB Verification Status — `{pdir.name}`",
        "",
        f"- **Updated (UTC):** `{ts}`",
        f"- **Overall Status:** `{overall_status}` (exit `{overall_rc}`)",
        f"- **Hashes:** `pcb={pcb_short}` | `sch={sch_short}`",
    ]
    if report_stale:
        lines.append("- **Warning:** Stored `verify/verify_report.json` is STALE relative to current `.kicad_pcb`/`.kicad_sch`; re-run `pcbx verify`.")
    b = nxt["budget"]
    if b.get("budget_s") is not None:
        lines.append(
            f"- **Run Budget:** elapsed `{b['elapsed_s']}s` / `{b['budget_s']}s` "
            f"(remaining `{b['remaining_s']}s`, `{b['budget_pct_used']}%` used)"
        )
    ls = nxt["ledger"]
    lines.append(
        f"- **Ledger:** `{ls['entry_count']}` entries | streak=`{ls['consecutive_failures']}` | recent_retries=`{ls['recent_retries']}`"
    )
    lines.extend(["", "## 12-Stage Verification Table", "", "| Stage | Status | Exit | Cached | Time (ms) | Notes |", "|---|---|---:|---|---:|---|"])

    stages = rep.get("stages", {}) if isinstance(rep, dict) and isinstance(rep.get("stages"), dict) else {}
    for sname in STAGE_ORDER:
        st = stages.get(sname)
        if isinstance(st, dict):
            note = str((st.get("detail") or {}).get("reason", ""))
            if not note:
                errs = sum(1 for f in (st.get("findings") or []) if f.get("severity") in ("error", "critical"))
                note = f"{errs} error(s)" if errs else "ok"
            lines.append(
                f"| `{sname}` | `{st.get('status', 'UNKNOWN')}` | `{st.get('exit_code', '-')}` | "
                f"`{'yes' if st.get('cached') else 'no'}` | `{st.get('duration_ms', 0)}` | {note} |"
            )
        else:
            lines.append(f"| `{sname}` | `NOT_RUN` | `-` | `-` | `-` | pending |")

    lines.extend(["", "## Active Blockers", ""])
    if nxt["blockers"]:
        for blk in nxt["blockers"][:10]:
            lines.append(f"- **[{blk['code']}]** (`{blk['scope']}`): {blk['message']}")
    else:
        lines.append("- None.")

    lines.extend(["", "## Next Actions", ""])
    for idx, act in enumerate(nxt["top_actions"], start=1):
        lines.append(f"{idx}. `{act['cmd']}` — {act['reason']}")

    markdown = "\n".join(lines) + "\n"
    target = Path(out_path).resolve() if out_path else (pdir / "STATUS.md")
    if write:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".STATUS_", suffix=".md", dir=str(target.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(markdown)
            os.replace(tmp_name, target)
        finally:
            if os.path.exists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass

    return {
        "schema": "pcbx.status.v7",
        "project_dir": str(pdir),
        "status_md_path": str(target),
        "written": bool(write),
        "overall_status": overall_status,
        "exit_code": overall_rc,
        "report_stale": report_stale,
        "blocker_count": nxt["blocker_count"],
        "next_commands": nxt["commands"],
        "budget": b,
        "ledger": ls,
        "markdown": markdown,
    }


def format_continue_directive(rep: dict[str, Any], next_commands: list[str] | None = None) -> str | None:
    """Return a single Terra anti-abort `CONTINUE:` line ONLY when `continue` is True on recoverable exits 3 or 4."""
    rc = int(rep.get("exit_code", 0))
    if rc not in (report_mod.EXIT_DESIGN_VIOLATION, report_mod.EXIT_VALIDATION_INCOMPLETE):
        return None
    if rep.get("continue") is False:
        return None
    cmds = [c for c in (next_commands or rep.get("next_actions") or []) if isinstance(c, str) and c.strip()]
    pdir = rep.get("project_dir")
    fallback = f"pcbx next --project-dir {shlex.quote(str(pdir))}" if pdir else "pcbx next --project-dir ."
    next_cmd = cmds[0] if cmds else fallback
    return f"CONTINUE: {next_cmd}"


# ---------------------------------------------------------------------------
# Main 12-Stage Parallel DAG Orchestrator
# ---------------------------------------------------------------------------


def run_verify(
    project_dir: str | Path,
    *,
    pcb: str | Path | None = None,
    tier: str = "milestone",
    intent_path: str | Path | None = None,
    parts_lock: str | Path | None = None,
    placement_spec: str | Path | None = None,
    mcad_enclosure: str | Path | None = None,
    mcad_spec: str | Path | None = None,
    dc_ir_spec: str | Path | None = None,
    pdn_spec: str | Path | None = None,
    return_path_spec: str | Path | None = None,
    emc_spec: str | Path | None = None,
    thermal_spec: str | Path | None = None,
    thermal_fidelity: str = "fast",
    sim_spec: str | Path | None = None,
    fab_gerber: str | Path | None = None,
    jlc_order: str | Path | None = None,
    board_only: bool = False,
    skip_erc: bool = False,
    no_cache: bool = False,
    max_workers: int = 5,
    out_path: str | Path | None = None,
    write_status: bool = True,
    require_visual_signoff: bool = False,
) -> dict[str, Any]:
    """Execute the 12-stage parallel cached verification DAG."""
    t_start = time.monotonic()
    pdir = Path(project_dir).resolve()
    if not pdir.is_dir():
        return report_mod.build_report(
            verb="verify",
            exit_code=report_mod.EXIT_VALIDATION_INCOMPLETE,
            findings=[report_mod.make_finding("VALIDATION_INCOMPLETE", scope="board", message=f"Project dir not found: {pdir}")],
            next_actions=["Verify --project-dir points to a valid KiCad project directory."],
        )

    # Fable P0-8: Forbid relaxation flags under --tier release immediately with exit 5!
    if tier == "release" and (board_only or skip_erc):
        forbidden = [f for f, active in (("--board-only", board_only), ("--skip-erc", skip_erc)) if active]
        rel_rep = report_mod.build_report(
            verb="verify",
            exit_code=report_mod.EXIT_UNSOUND_TAMPER,
            blocking_scope="release",
            findings=[
                report_mod.make_finding(
                    "RELAXATION_FLAG_FORBIDDEN_IN_RELEASE",
                    severity="error",
                    scope="release",
                    witness={"tier": tier, "forbidden_flags": forbidden},
                    message=f"Relaxation flag(s) {', '.join(forbidden)} are forbidden under --tier release.",
                    repair="Remove --board-only and --skip-erc when running `--tier release`.",
                )
            ],
            next_actions=[f"pcbx verify --project-dir {shlex.quote(str(pdir))} --tier release"],
            extra={"project_dir": str(pdir)},
        )
        if out_path:
            try:
                report_mod._write_json_atomic(Path(out_path).resolve(), rel_rep)
            except OSError:
                pass
        return rel_rep

    # Fable P0-7: Acquire project lock on verify/.cache/.lock for concurrent hook safety
    lock_fh = None
    try:
        cache_dir = pdir / "verify" / ".cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        lock_fh = (cache_dir / ".lock").open("a+", encoding="utf-8")
        if fcntl is not None:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
    except OSError:
        lock_fh = None

    try:
        ctx: dict[str, Any] = {
            "project_dir": pdir,
            "explicit_pcb": Path(pcb).resolve() if pcb else None,
            "tier": tier,
            "intent_path": intent_path,
            "parts_lock": parts_lock,
            "placement_spec": placement_spec,
            "mcad_enclosure": mcad_enclosure,
            "mcad_spec": mcad_spec,
            "dc_ir_spec": dc_ir_spec,
            "pdn_spec": pdn_spec,
            "return_path_spec": return_path_spec,
            "emc_spec": emc_spec,
            "thermal_spec": thermal_spec,
            "thermal_fidelity": thermal_fidelity,
            "sim_spec": sim_spec,
            "fab_gerber": fab_gerber,
            "jlc_order": jlc_order,
            "board_only": board_only,
            "skip_erc": skip_erc,
            "no_cache": no_cache,
        }

        cache = _load_cache(pdir)
        cache_entries: dict[str, Any] = dict(cache.get("entries") or {})
        use_cache = not no_cache
        stages: dict[str, dict[str, Any]] = {}

        # Wave 0: Stage 1 (ir_sync)
        stages["ir_sync"] = _stage_ir_sync(ctx)

        # Pre-load intent doc before Wave 1/2 cache key computation if file exists
        ip = _find_first_existing(pdir, [intent_path, "design.intent.json", "verify/design.intent.json"])
        if ip is not None:
            try:
                ctx["intent_doc"] = json.loads(ip.read_text(encoding="utf-8"))
            except Exception:
                ctx["intent_doc"] = None

        workers = max(1, min(int(max_workers), 8))

        # Wave 1: Parallel independent stages (intent_check, erc_sch, parts_lock, drc_pcb, parity)
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(workers, len(WAVE_1_STAGES))) as pool:
            futs = [pool.submit(_run_cached_stage, s, ctx, cache_entries, use_cache) for s in WAVE_1_STAGES]
            for fut in concurrent.futures.as_completed(futs):
                sname, sres, _ = fut.result()
                stages[sname] = sres
                # Fable P0-7: Cache ONLY exit == 0 results (never cache TOOL_MISSING/failures!)
                if int(sres.get("exit_code", -1)) == 0:
                    cache_entries[sname] = sres
                else:
                    cache_entries.pop(sname, None)

        # Wave 2: Parallel domain physics/manufacturing stages (placement_mcad, dc_ir_pdn, return_emc, thermal_spice, fab_silk)
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(workers, len(WAVE_2_STAGES))) as pool:
            futs = [pool.submit(_run_cached_stage, s, ctx, cache_entries, use_cache) for s in WAVE_2_STAGES]
            for fut in concurrent.futures.as_completed(futs):
                sname, sres, _ = fut.result()
                stages[sname] = sres
                if int(sres.get("exit_code", -1)) == 0:
                    cache_entries[sname] = sres
                else:
                    cache_entries.pop(sname, None)

        # Persist updated stage cache (only exit==0 entries!)
        cache["entries"] = cache_entries
        _save_cache(pdir, cache)

        # Wave 3: Stage 12 (aggregate_signoff)
        t_agg = time.monotonic()
        all_findings: list[dict[str, Any]] = []
        stage_rcs: list[int] = [0]
        for sname in STAGE_ORDER[:-1]:
            st = stages[sname]
            stage_rcs.append(int(st.get("exit_code", 0)))
            for f in st.get("findings") or []:
                all_findings.append(f)

        # Fable P0-8: Re-hash live .kicad_pcb and .kicad_sch AFTER all waves complete!
        live_pcb_sha = report_mod.sha256_file(ctx.get("pcb_path")) if ctx.get("pcb_path") else ctx.get("pcb_sha256")
        live_sch_sha = (
            report_mod.sha256_files_combined(ctx.get("sch_files") or [])
            if ctx.get("sch_files")
            else ctx.get("sch_sha256")
        )

        target_out = Path(out_path).resolve() if out_path else (pdir / "verify" / "verify_report.json")
        stale_hits = _audit_stale_stage_reports(
            pdir,
            stages,
            live_pcb_sha,
            live_sch_sha,
            ignore_out_path=target_out,
            strict_missing_hash=(tier == "release"),
        )
        agg_findings: list[dict[str, Any]] = []
        agg_rc = report_mod.EXIT_PASS

        # v7.2.0: Toolchain integrity audit against optional read-only .install_manifest.sha256
        tc_findings = audit_toolchain_integrity()
        if tc_findings:
            agg_rc = report_mod.combine_exit_codes([agg_rc, report_mod.EXIT_UNSOUND_TAMPER])
            agg_findings.extend(tc_findings)

        # v7.2.0: Visual signoff check (when visual_pack_manifest.json exists OR --require-visual-signoff)
        vis_findings, vis_rc, vis_detail = _audit_visual_signoff(
            pdir,
            live_pcb_sha,
            tier=tier,
            require_visual_signoff=bool(require_visual_signoff),
        )
        if vis_findings:
            agg_findings.extend(vis_findings)
            if vis_rc != report_mod.EXIT_PASS:
                agg_rc = report_mod.combine_exit_codes([agg_rc, vis_rc])

        # v7.2.0: Surface unledgered raw PCB edits transparently as warning
        disc_finding = ledger.check_pcb_hash_discontinuity(pdir, live_pcb_sha)
        if disc_finding is not None:
            agg_findings.append(report_mod._normalize_finding(disc_finding))

        # Enforce mandatory stages in release tier
        if tier == "release":
            mandatory_release = ("ir_sync", "intent_check", "erc_sch", "parts_lock", "drc_pcb", "parity", "fab_silk")
            skipped_mandatory = [s for s in mandatory_release if stages.get(s, {}).get("status") == "SKIPPED"]
            if skipped_mandatory:
                agg_rc = report_mod.combine_exit_codes([agg_rc, report_mod.EXIT_VALIDATION_INCOMPLETE])
                agg_findings.append(
                    report_mod.make_finding(
                        "VALIDATION_INCOMPLETE",
                        severity="error",
                        scope="board",
                        witness={"skipped_mandatory_stages": skipped_mandatory},
                        message=f"Mandatory release stage(s) were skipped: {', '.join(skipped_mandatory)}.",
                        repair="Provide all required project artifacts and re-run `pcbx verify --tier release`.",
                    )
                )

        if stale_hits:
            agg_rc = report_mod.combine_exit_codes([agg_rc, report_mod.EXIT_DESIGN_VIOLATION])
            sibling_stale = sorted(
                {
                    str(item["source"])
                    for item in stale_hits
                    if isinstance(item, dict)
                    and isinstance(item.get("source"), str)
                    and not str(item["source"]).startswith("stage:")
                }
            )
            if sibling_stale:
                q_files = " ".join(shlex.quote(f) for f in sibling_stale[:8])
                stale_repair = f"pcbx archive {q_files} --project-dir {shlex.quote(str(pdir))}"
            else:
                stale_repair = f"pcbx verify --project-dir {shlex.quote(str(pdir))} --no-cache"
            agg_findings.append(
                report_mod.make_finding(
                    "STALE_STAGE_REPORT",
                    severity="error",
                    scope="board",
                    witness={"stale_count": len(stale_hits), "stale_reports": stale_hits[:20]},
                    message=f"{len(stale_hits)} stage/sibling report(s) have outdated or missing pcb_sha256/sch_sha256.",
                    repair=stale_repair,
                )
            )
        if agg_findings:
            all_findings.extend(agg_findings)
            stage_rcs.append(agg_rc)

        ledger_sum = _summarize_ledger(pdir)
        runner_sha = get_verify_runner_sha256()
        stages["aggregate_signoff"] = _make_stage_result(
            "aggregate_signoff",
            report_mod.status_for_exit_code(agg_rc),
            agg_rc,
            pcb_sha256=live_pcb_sha,
            sch_sha256=live_sch_sha,
            findings=agg_findings,
            detail={
                "stale_report_count": len(stale_hits),
                "stale_reports": stale_hits,
                "visual_signoff": vis_detail,
                "toolchain_integrity_ok": not bool(tc_findings),
                "script_sha256": runner_sha,
                "ledger": ledger_sum,
            },
            duration_ms=(time.monotonic() - t_agg) * 1000.0,
        )

        final_rc = report_mod.combine_exit_codes(stage_rcs)
        ordered_stages = {k: stages[k] for k in STAGE_ORDER}

        hashes = report_mod.collect_hashes(
            pdir,
            ir=ctx.get("ir_path"),
            pcb=ctx.get("pcb_path"),
            sch=ctx.get("sch_files") or None,
            tool=Path(__file__),
        )

        cached_count = sum(1 for s in ordered_stages.values() if s.get("cached"))
        executed_stages = [k for k, v in ordered_stages.items() if v.get("status") != "SKIPPED"]

        prelim_rep = report_mod.build_report(
            verb="verify",
            exit_code=final_rc,
            hashes=hashes,
            findings=all_findings,
            summary={
                "tier": tier,
                "stage_count": len(STAGE_ORDER),
                "executed_stages": executed_stages,
                "cached_stage_count": cached_count,
                "stale_report_count": len(stale_hits),
                "script_sha256": runner_sha,
                "total_duration_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                "ledger": ledger_sum,
            },
            extra={
                "project_dir": str(pdir),
                "pcb": str(ctx["pcb_path"]) if ctx.get("pcb_path") else None,
                "pcb_sha256": live_pcb_sha,
                "sch_sha256": live_sch_sha,
                "stages": ordered_stages,
            },
        )

        next_info = compute_next_actions(pdir, verify_report=prelim_rep)
        prelim_rep["next_actions"] = next_info["commands"]
        prelim_rep["budget"] = next_info["budget"]

        # Persist verify/verify_report.json atomically
        try:
            report_mod._write_json_atomic(target_out, prelim_rep)
            if target_out != (pdir / "verify" / "verify_report.json").resolve():
                report_mod._write_json_atomic(pdir / "verify" / "verify_report.json", prelim_rep)
        except OSError:
            pass

        if write_status:
            try:
                st_info = write_status_md(pdir, verify_report=prelim_rep, write=True)
                prelim_rep["status_md"] = st_info["status_md_path"]
            except OSError:
                pass

        return prelim_rep
    finally:
        if lock_fh is not None:
            try:
                if fcntl is not None:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                lock_fh.close()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Self-Test & CLI
# ---------------------------------------------------------------------------


def self_test() -> dict[str, Any]:
    synthetic_pcb = """(kicad_pcb (version 20241229) (generator "synthetic")
  (general (thickness 1.6))
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
    (37 "F.SilkS" user)
  )
  (net 0 "")
  (net 1 "GND")
  (net 2 "VIN_5V")
  (gr_line (start 0 0) (end 40 0) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
  (gr_line (start 40 0) (end 40 30) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
  (gr_line (start 40 30) (end 0 30) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
  (gr_line (start 0 30) (end 0 0) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 20 15 0)
    (property "Reference" "R1" (at 0 -2 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))
    (property "Value" "10k" (at 0 2 0) (layer "F.Fab") (effects (font (size 1.0 1.0) (thickness 0.15))))
    (pad "1" smd rect (at -0.8 0 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask") (net 2 "VIN_5V"))
    (pad "2" smd rect (at 0.8 0 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "GND"))
  )
)"""
    with tempfile.TemporaryDirectory(prefix="pcbkit_verify_runner_test_") as td:
        proj = Path(td)
        (proj / "board.kicad_pcb").write_text(synthetic_pcb, encoding="utf-8")

        # 1. Archived stale report under verify/archive/ AND scratch/preview reports MUST be ignored (no false STALE_STAGE_REPORT!)
        arch_dir = proj / "verify" / "archive"
        arch_dir.mkdir(parents=True, exist_ok=True)
        (arch_dir / "old_drc.json").write_text(
            json.dumps({"status": "PASS", "pcb_sha256": "0" * 64}),
            encoding="utf-8",
        )
        scratch_dir = proj / "verify" / "scratch"
        scratch_dir.mkdir(parents=True, exist_ok=True)
        (scratch_dir / "temp_run.json").write_text(json.dumps({"status": "PASS", "pcb_sha256": "1" * 64}), encoding="utf-8")
        for exempt_name in ("drc_preview.json", "route_draft.json", "place_initial.json", "thermal_baseline.json"):
            (proj / "verify" / exempt_name).write_text(json.dumps({"status": "PASS", "pcb_sha256": "2" * 64}), encoding="utf-8")
        # Also archived stale PCB under archive/ MUST NOT trigger ambiguous PCB!
        (proj / "archive").mkdir(exist_ok=True)
        (proj / "archive" / "old_board.kicad_pcb").write_text("(kicad_pcb)\n", encoding="utf-8")

        rep1 = run_verify(proj, board_only=True, skip_erc=True)
        assert len(rep1["stages"]) == 12
        assert list(rep1["stages"].keys()) == list(STAGE_ORDER)
        assert rep1["stages"]["aggregate_signoff"]["exit_code"] == 0
        assert rep1["summary"]["script_sha256"] == get_verify_runner_sha256() and len(rep1["summary"]["script_sha256"]) == 64
        assert (proj / "verify" / ".cache" / "verify_cache.json").is_file()
        assert (proj / "STATUS.md").is_file()

        # 1b. Visual signoff check (manifest triggers warning in milestone, error with require_visual_signoff, passes with hash ref)
        vp_dir = proj / "verify" / "visual_pack"
        vp_dir.mkdir(parents=True, exist_ok=True)
        (vp_dir / "visual_pack_manifest.json").write_text('{"images": []}\n', encoding="utf-8")
        vf_ms, vrc_ms, _ = _audit_visual_signoff(proj, rep1["pcb_sha256"], tier="milestone", require_visual_signoff=False)
        assert vrc_ms == 0 and any(f["code"] == "VISUAL_SIGNOFF_MISSING" and f["severity"] == "warning" for f in vf_ms)
        vf_req, vrc_req, _ = _audit_visual_signoff(proj, rep1["pcb_sha256"], tier="milestone", require_visual_signoff=True)
        assert vrc_req == report_mod.EXIT_VALIDATION_INCOMPLETE and any(f["code"] == "VISUAL_SIGNOFF_MISSING" and f["severity"] == "error" for f in vf_req)
        (proj / "verify" / "VISUAL_SIGNOFF.md").write_text(f"# Signoff\nReviewed pcb {rep1['pcb_sha256'][:10]}\n", encoding="utf-8")
        vf_ok, vrc_ok, _ = _audit_visual_signoff(proj, rep1["pcb_sha256"], tier="release", require_visual_signoff=True)
        assert vrc_ok == 0 and not vf_ok
        # Clean up visual_pack before subsequent tests
        shutil.rmtree(vp_dir)
        (proj / "verify" / "VISUAL_SIGNOFF.md").unlink()

        # 1c. Toolchain integrity audit detects modified manifest hash -> TOOLCHAIN_MODIFIED
        bad_manifest = proj / ".install_manifest.sha256"
        bad_manifest.write_text(f"{'0' * 64}  verify_runner.py\n", encoding="utf-8")
        tc_hits = audit_toolchain_integrity(bad_manifest)
        assert any(f["code"] == "TOOLCHAIN_MODIFIED" for f in tc_hits)
        bad_manifest.unlink()

        # 2. Second run hits content-addressed cache (for all passing/skipped exit==0 stages)!
        rep2 = run_verify(proj, board_only=True, skip_erc=True)
        assert rep2["summary"]["cached_stage_count"] >= 8

        # 2b. --tier release with --board-only MUST fail immediately with exit 5 (RELAXATION_FLAG_FORBIDDEN_IN_RELEASE)!
        rep_rel = run_verify(proj, tier="release", board_only=True)
        assert rep_rel["exit_code"] == report_mod.EXIT_UNSOUND_TAMPER
        assert any(f["code"] == "RELAXATION_FLAG_FORBIDDEN_IN_RELEASE" for f in rep_rel["findings"])

        # 3. Live stale sibling report in verify/ MUST trigger STALE_STAGE_REPORT (exit 3) + `pcbx archive` CONTINUE directive!
        (proj / "verify" / "stale_drc.json").write_text(
            json.dumps({"status": "PASS", "pcb_sha256": "f" * 64}),
            encoding="utf-8",
        )
        rep3 = run_verify(proj, board_only=True, skip_erc=True)
        assert rep3["exit_code"] == report_mod.EXIT_DESIGN_VIOLATION
        assert any(f["code"] == "STALE_STAGE_REPORT" for f in rep3["findings"])
        cont = format_continue_directive(rep3)
        assert cont is not None and cont.startswith("CONTINUE: pcbx archive ")

        # 4. compute_next_actions with PCB_RUN_BUDGET_S
        prev_budget = os.environ.get("PCB_RUN_BUDGET_S")
        os.environ["PCB_RUN_BUDGET_S"] = "1800"
        try:
            nxt = compute_next_actions(proj, verify_report=rep3)
            assert len(nxt["commands"]) >= 1
            assert nxt["budget"]["budget_s"] == 1800.0
        finally:
            if prev_budget is None:
                os.environ.pop("PCB_RUN_BUDGET_S", None)
            else:
                os.environ["PCB_RUN_BUDGET_S"] = prev_budget

        # 4b. Sanitized .kicad_pro & warning/ignore/pin_map critical tamper checks (Fable B1 + Astra #3)
        tampered_pm = [list(r) for r in _KICAD_DEFAULT_ERC_PIN_MAP]
        tampered_pm[1][1] = 0  # permit output x output short
        pro_file = proj / "board.kicad_pro"
        pro_file.write_text(
            json.dumps(
                {
                    "board": {
                        "design_settings": {
                            "rule_severities": {"shorting_items": "warning", "tracks_crossing": "ignore"},
                            "drc_exclusions": ["fake_excl"],
                        }
                    },
                    "erc": {
                        "rule_severities": {"pin_not_connected": "warning"},
                        "erc_exclusions": ["fake_erc_excl"],
                        "pin_map": tampered_pm,
                    },
                }
            ),
            encoding="utf-8",
        )
        t_hits = audit_kicad_pro_tamper(proj, mode="both")
        assert len(t_hits) >= 5 and all(f["code"] == "UNSOUND_TAMPER" for f in t_hits)
        assert any("pin_map" in str(f.get("message", "")) for f in t_hits)
        san_pro = proj / "sanitized.kicad_pro"
        _write_sanitized_kicad_pro(pro_file, san_pro)
        san_doc = json.loads(san_pro.read_text(encoding="utf-8"))
        assert "rule_severities" not in san_doc.get("board", {}).get("design_settings", {})
        assert "drc_exclusions" not in san_doc.get("board", {}).get("design_settings", {})
        assert "rule_severities" not in san_doc.get("erc", {})
        assert "erc_exclusions" not in san_doc.get("erc", {})
        assert "pin_map" not in san_doc.get("erc", {})

    return {
        "module": "core.pcbkit.verify_runner",
        "self_test": "PASS",
        "checks": [
            "12_stage_parallel_dag",
            "archive_dir_excluded_from_pcb_and_stale_audit",
            "content_addressed_stage_cache_hit",
            "stale_stage_report_exit_3_and_continue_directive",
            "next_actions_budget_and_status_md",
            "sanitized_kicad_pro_and_warning_ignore_tamper_exit_5",
        ],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="12-stage parallel cached PCB verification runner")
    ap.add_argument("--self-test", action="store_true", help="Run built-in self-test")
    ap.add_argument("--project-dir", default=".", help="Project directory")
    ap.add_argument("--pcb", default=None, help="Explicit .kicad_pcb path")
    ap.add_argument("--tier", default="milestone", choices=["fast", "milestone", "release"])
    ap.add_argument("--intent", default=None, help="Explicit design.intent.json path")
    ap.add_argument("--board-only", action="store_true")
    ap.add_argument("--skip-erc", action="store_true")
    ap.add_argument("--no-cache", action="store_true")
    ap.add_argument("--workers", type=int, default=5)
    ap.add_argument("--thermal-fidelity", default="fast", choices=["fast", "fem"])
    ap.add_argument("--out", default=None, help="Output report JSON path")
    ap.add_argument("--brief", action="store_true", help="Print concise summary instead of full JSON")
    ap.add_argument("--no-status-md", action="store_true", help="Skip writing STATUS.md")
    ap.add_argument("--require-visual-signoff", action="store_true", help="Require verify/VISUAL_SIGNOFF.md referencing current pcb_sha256")
    ap.add_argument("--claude-hook", action="store_true", help="Exit 2 on failure for Claude Code Stop/PostToolUse hook")

    args = ap.parse_args(argv)
    if args.self_test:
        print(json.dumps(self_test(), indent=2))
        return 0

    try:
        rep = run_verify(
            args.project_dir,
            pcb=args.pcb,
            tier=args.tier,
            intent_path=args.intent,
            board_only=args.board_only,
            skip_erc=args.skip_erc,
            no_cache=args.no_cache,
            max_workers=args.workers,
            thermal_fidelity=args.thermal_fidelity,
            out_path=args.out,
            write_status=not args.no_status_md,
            require_visual_signoff=bool(args.require_visual_signoff),
        )
    except Exception as exc:
        rep = report_mod.build_report(
            verb="verify",
            exit_code=report_mod.EXIT_VALIDATION_INCOMPLETE,
            findings=[
                report_mod.make_finding(
                    "VALIDATION_INCOMPLETE",
                    severity="error",
                    scope="board",
                    message=f"Verification runner encountered an unexpected error: {exc}",
                )
            ],
        )

    # Emit pure JSON (or brief) on stdout; CONTINUE + PCBX_RESULT on stderr!
    if args.brief:
        print(report_mod._format_brief(rep, out_path=args.out))
    else:
        print(json.dumps(rep, indent=2, ensure_ascii=False))
    cont = format_continue_directive(rep)
    if cont:
        print(cont, file=sys.stderr, flush=True)
    if os.environ.get("PCBX_ACTIVE") == "1":
        print(report_mod.format_sentinel(rep, out_path=args.out), file=sys.stderr, flush=True)
    rc = int(rep["exit_code"])
    if args.claude_hook and rc != 0:
        print(
            f"PCB verification gate FAILED (semantic exit={rc}). Fix violations/tampering/incomplete checks before stopping.",
            file=sys.stderr,
            flush=True,
        )
        return 2
    return rc


if __name__ == "__main__":
    sys.exit(main())

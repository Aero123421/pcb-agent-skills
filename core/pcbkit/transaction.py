#!/usr/bin/env python3
"""Pure-stdlib MIT Atomic Board Mirror & Promotion Transaction Engine (`core/pcbkit/transaction.py`).

Provides `BoardTransaction`, a fail-closed isolated mirror & atomic promotion
manager for KiCad `.kicad_pcb` mutations:

- Records entry SHA-256 hashes of `.kicad_pcb`, `.kicad_pro`, `.kicad_dru`, and
  all `.kicad_sch` files including hierarchical sub-sheets (`before_hashes`).
- Creates an isolated project mirror (`tempfile.TemporaryDirectory`) containing
  `.kicad_pcb`, `.kicad_pro`, `.kicad_dru`, `.kicad_sch` (with sub-sheets),
  `fp-lib-table`, `sym-lib-table`, `${KIPRJMOD}/...` local libraries referenced
  by those tables, `libs/` / `lib/` directories if present, and top-level
  `*.pretty` / `*.kicad_sym` libraries so edits and `kicad-cli` checks never
  pollute the live workspace or leak `.kicad_prl` files.
- `promote(candidate_pcb, require_pro_dru_unchanged=True, require_sch_unchanged=True, reload_check_fn=None)`:
  1. Verifies `.kicad_pro`, `.kicad_dru`, and `.kicad_sch` hashes are untouched
     in both live project and mirror (`exit_code=5`, `UNSOUND_TAMPER`).
  2. Verifies live `pcb_path` still matches `before_hashes["pcb"]` (`exit_code=4`,
     `CONCURRENT_EDIT_CONFLICT`).
  3. Reads `candidate_pcb` bytes ONCE and freezes them into a dedicated sibling
     temp file (preserving permissions via `shutil.copymode` + `os.fsync`).
  4. Runs optional `reload_check_fn(frozen_tmp_path)` on THAT EXACT frozen temp
     file (never re-reading the mutable candidate path).
  5. Acquires a persistent project lock file (`.pcbx-tx.lock`, NEVER unlinked!)
     across final verification of `.kicad_pro`/`.kicad_dru`/`.kicad_sch` and
     live `pcb_path` SHA-256, frozen temp file SHA-256, atomic
     `os.replace(frozen_tmp_path, pcb_path)`, and parent directory `os.fsync`.

MIT Core Cleanliness Guarantee:
- Uses ONLY Python standard library modules (zero GPL/LGPL/third-party imports).
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

EXIT_OK = 0
EXIT_CONCURRENT_EDIT_CONFLICT = 4
EXIT_RELOAD_FAILED = 4
EXIT_VALIDATION_INCOMPLETE = 4
EXIT_UNSOUND_TAMPER = 5

_LIB_URI_RE = re.compile(r'\(\s*uri\s+(?:"((?:\\.|[^"\\])*)"|([^\s()]+))\s*\)')


def _is_ignored_kicad_filename(name: str) -> bool:
    return name.startswith(".") or name.lower().startswith("_autosave-")


def _is_ignored_walk_dir(name: str) -> bool:
    low = name.lower()
    return (
        name.startswith(".")
        or low.startswith("_autosave-")
        or low in ("__pycache__", "node_modules", ".git")
    )


def _sha256_file(path: Path | None) -> str | None:
    if path is None or not path.is_file():
        return None
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _sha256_files_combined(paths: list[Path], base_dir: Path | None = None) -> str | None:
    resolved_base = base_dir.resolve() if base_dir is not None else None
    items: list[tuple[str, Path]] = []
    seen: set[Path] = set()
    for p in paths:
        if not p.is_file():
            continue
        rp = p.resolve()
        if rp in seen:
            continue
        seen.add(rp)
        if resolved_base is not None:
            try:
                key = rp.relative_to(resolved_base).as_posix()
            except ValueError:
                key = rp.name
        else:
            key = rp.name
        items.append((key, rp))
    if not items:
        return None
    items.sort(key=lambda x: x[0])
    if len(items) == 1:
        return _sha256_file(items[0][1])
    h = hashlib.sha256()
    for key, rp in items:
        fh_hash = _sha256_file(rp) or ""
        h.update(f"{key}:{fh_hash}\n".encode("utf-8"))
    return h.hexdigest()


def _discover_sibling(project_dir: Path, pcb_path: Path, suffix: str) -> Path | None:
    exact = pcb_path.with_suffix(suffix)
    if exact.is_file() and not _is_ignored_kicad_filename(exact.name):
        return exact.resolve()
    if not project_dir.is_dir():
        return None
    matches = sorted(
        p
        for p in project_dir.glob(f"*{suffix}")
        if p.is_file() and not _is_ignored_kicad_filename(p.name)
    )
    return matches[0].resolve() if matches else None


def _discover_schematics(project_dir: Path, pcb_path: Path) -> list[Path]:
    found: list[Path] = []
    seen: set[Path] = set()
    if project_dir.is_dir():
        root_res = project_dir.resolve()
        for dirpath, dirnames, filenames in os.walk(root_res):
            dirnames[:] = sorted(d for d in dirnames if not _is_ignored_walk_dir(d))
            for fn in sorted(filenames):
                if fn.endswith(".kicad_sch") and not _is_ignored_kicad_filename(fn):
                    fp = (Path(dirpath) / fn).resolve()
                    if fp not in seen and fp.is_file():
                        seen.add(fp)
                        found.append(fp)
    if not found:
        exact = pcb_path.with_suffix(".kicad_sch")
        if exact.is_file():
            found = [exact.resolve()]
    return found


def _extract_local_lib_table_paths(table_path: Path, project_dir: Path) -> list[tuple[Path, Path]]:
    """Parse `${KIPRJMOD}/...` or project-relative URIs from `fp-lib-table` / `sym-lib-table`.

    Returns `[(src_path, rel_path), ...]` strictly confined inside `project_dir`.
    """
    if not table_path.is_file():
        return []
    try:
        text = table_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    proj_root = project_dir.resolve()
    out: list[tuple[Path, Path]] = []
    seen: set[Path] = set()

    for m in _LIB_URI_RE.finditer(text):
        raw_uri = m.group(1) if m.group(1) is not None else (m.group(2) or "")
        uri = raw_uri.replace('\\"', '"').replace("\\\\", "\\").strip()
        if not uri:
            continue

        rel_str: str | None = None
        if "${KIPRJMOD}" in uri:
            if uri.startswith("${KIPRJMOD}/") or uri.startswith("${KIPRJMOD}\\"):
                rel_str = uri[len("${KIPRJMOD}") + 1 :]
            elif uri == "${KIPRJMOD}":
                continue
            else:
                continue
        elif "${" in uri or "$(" in uri:
            # External KiCad environment variable (e.g., ${KICAD10_FOOTPRINT_DIR})
            continue
        elif os.path.isabs(uri) or re.match(r"^[A-Za-z]:[/\\]", uri):
            continue
        else:
            rel_str = uri

        if not rel_str:
            continue
        rel_norm = rel_str.replace("\\", "/").strip("/")
        if not rel_norm:
            continue
        cand = (proj_root / rel_norm).resolve()
        try:
            rel_path = cand.relative_to(proj_root)
        except ValueError:
            # Refuse path traversal outside project_dir
            continue
        if cand == proj_root or cand in seen or not cand.exists():
            continue
        seen.add(cand)
        out.append((cand, rel_path))

    return out


def _fsync_dir(dir_path: Path) -> None:
    """Fsync parent directory FD after atomic os.replace for crash durability."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        dir_fd = os.open(str(dir_path), flags)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


@contextmanager
def _project_tx_lock(lock_path: Path) -> Iterator[None]:
    """Acquire an exclusive flock on a persistent project lock file (NEVER unlinked!)."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o666)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _evaluate_reload_result(raw: Any) -> tuple[bool, str]:
    """Interpret flexible return types from `reload_check_fn(frozen_tmp_path)`."""
    if raw is None or raw is True:
        return True, ""
    if raw is False:
        return False, "reload_check_fn returned False"
    if isinstance(raw, int):
        return (raw == 0), ("" if raw == 0 else f"reload_check_fn returned exit code {raw}")
    if isinstance(raw, tuple) and raw:
        first = raw[0]
        detail = str(raw[1]) if len(raw) >= 2 else ""
        if isinstance(first, bool):
            return first, detail or ("" if first else "reload_check_fn failed")
        if isinstance(first, int):
            return (first == 0), detail or ("" if first == 0 else f"reload_check_fn exit {first}")
    if isinstance(raw, dict):
        if "ok" in raw:
            ok = bool(raw["ok"])
            return ok, str(raw.get("error") or raw.get("detail") or ("" if ok else "reload_check_fn ok=False"))
        if "exit_code" in raw:
            rc = int(raw["exit_code"])
            return (rc == 0), str(raw.get("error") or ("" if rc == 0 else f"reload_check_fn exit_code={rc}"))
    return bool(raw), ""


class BoardTransaction:
    """Isolated KiCad project mirror with tamper, concurrent-edit, persistent-lock, and frozen-reload guards."""

    def __init__(
        self,
        project_dir: str | Path,
        pcb_path: str | Path,
        mirror_prefix: str = "pcbx_tx_",
    ) -> None:
        self.project_dir = Path(project_dir).resolve()
        self.pcb_path = Path(pcb_path).resolve()
        self.mirror_prefix = str(mirror_prefix or "pcbx_tx_")
        lock_parent = self.project_dir if self.project_dir.is_dir() else self.pcb_path.parent
        self.lock_path: Path = lock_parent / ".pcbx-tx.lock"

        self.pro_path: Path | None = _discover_sibling(self.project_dir, self.pcb_path, ".kicad_pro")
        self.dru_path: Path | None = _discover_sibling(self.project_dir, self.pcb_path, ".kicad_dru")
        self.sch_paths: list[Path] = _discover_schematics(self.project_dir, self.pcb_path)

        self.before_hashes: dict[str, str | None] = self._snapshot_hashes()
        self._tmpdir: tempfile.TemporaryDirectory[str] | None = None
        self.mirror_dir: Path | None = None
        self.mirror_pcb_path: Path | None = None
        self.mirror_pro_path: Path | None = None
        self.mirror_dru_path: Path | None = None
        self.mirror_sch_paths: list[Path] = []
        self.copied_items: list[str] = []

    def _snapshot_hashes(self) -> dict[str, str | None]:
        pro_p = self.pro_path or _discover_sibling(self.project_dir, self.pcb_path, ".kicad_pro")
        dru_p = self.dru_path or _discover_sibling(self.project_dir, self.pcb_path, ".kicad_dru")
        sch_ps = _discover_schematics(self.project_dir, self.pcb_path)
        return {
            "pcb": _sha256_file(self.pcb_path),
            "pro": _sha256_file(pro_p),
            "dru": _sha256_file(dru_p),
            "sch": _sha256_files_combined(sch_ps, base_dir=self.project_dir),
        }

    def _check_rules_and_sch_unchanged(self) -> tuple[bool, bool, bool]:
        live_pro_path = self.pro_path or _discover_sibling(self.project_dir, self.pcb_path, ".kicad_pro")
        live_dru_path = self.dru_path or _discover_sibling(self.project_dir, self.pcb_path, ".kicad_dru")
        live_sch_paths = _discover_schematics(self.project_dir, self.pcb_path)

        pro_unchanged = _sha256_file(live_pro_path) == self.before_hashes.get("pro")
        dru_unchanged = _sha256_file(live_dru_path) == self.before_hashes.get("dru")
        sch_unchanged = (
            _sha256_files_combined(live_sch_paths, base_dir=self.project_dir)
            == self.before_hashes.get("sch")
        )

        if self.mirror_dir is not None and self.mirror_dir.is_dir():
            m_pcb_ref = self.mirror_dir / self.pcb_path.name
            m_pro = self.mirror_pro_path or _discover_sibling(self.mirror_dir, m_pcb_ref, ".kicad_pro")
            m_dru = self.mirror_dru_path or _discover_sibling(self.mirror_dir, m_pcb_ref, ".kicad_dru")
            m_sch = _discover_schematics(self.mirror_dir, m_pcb_ref)
            if _sha256_file(m_pro) != self.before_hashes.get("pro"):
                pro_unchanged = False
            if _sha256_file(m_dru) != self.before_hashes.get("dru"):
                dru_unchanged = False
            if _sha256_files_combined(m_sch, base_dir=self.mirror_dir) != self.before_hashes.get("sch"):
                sch_unchanged = False

        return pro_unchanged, dru_unchanged, sch_unchanged

    def open(self) -> "BoardTransaction":
        """Record fresh entry hashes and materialize the isolated mirror directory."""
        if self._tmpdir is not None:
            return self
        self.pro_path = _discover_sibling(self.project_dir, self.pcb_path, ".kicad_pro")
        self.dru_path = _discover_sibling(self.project_dir, self.pcb_path, ".kicad_dru")
        self.sch_paths = _discover_schematics(self.project_dir, self.pcb_path)
        self.before_hashes = self._snapshot_hashes()

        self._tmpdir = tempfile.TemporaryDirectory(prefix=self.mirror_prefix)
        mdir = Path(self._tmpdir.name)
        self.mirror_dir = mdir
        self.mirror_sch_paths = []
        self.copied_items = []
        copied_rel_set: set[str] = set()

        def _copy_rel(src: Path, rel: Path) -> Path:
            dst = mdir / rel
            rel_key = rel.as_posix()
            if src.is_dir():
                shutil.copytree(src, dst, dirs_exist_ok=True)
            elif src.is_file():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
            if rel_key not in copied_rel_set:
                copied_rel_set.add(rel_key)
                self.copied_items.append(rel_key)
            return dst

        if self.pcb_path.is_file():
            dst_pcb = _copy_rel(self.pcb_path, Path(self.pcb_path.name))
            self.mirror_pcb_path = dst_pcb

        if self.pro_path is not None and self.pro_path.is_file():
            dst_pro = _copy_rel(self.pro_path, Path(self.pro_path.name))
            self.mirror_pro_path = dst_pro

        if self.dru_path is not None and self.dru_path.is_file():
            dst_dru = _copy_rel(self.dru_path, Path(self.dru_path.name))
            self.mirror_dru_path = dst_dru

        # Mirror all .kicad_sch files including hierarchical sub-sheets preserving relative paths
        proj_root = self.project_dir.resolve()
        for sch_p in self.sch_paths:
            if not sch_p.is_file():
                continue
            try:
                rel_sch = sch_p.resolve().relative_to(proj_root)
            except ValueError:
                rel_sch = Path(sch_p.name)
            dst_sch = _copy_rel(sch_p, rel_sch)
            self.mirror_sch_paths.append(dst_sch)

        # Mirror fp-lib-table / sym-lib-table AND parse ${KIPRJMOD}/... relative library paths
        for tbl_name in ("fp-lib-table", "sym-lib-table"):
            src_tbl = self.project_dir / tbl_name
            if src_tbl.is_file():
                _copy_rel(src_tbl, Path(tbl_name))
                for lib_src, lib_rel in _extract_local_lib_table_paths(src_tbl, self.project_dir):
                    _copy_rel(lib_src, lib_rel)

        if self.project_dir.is_dir():
            # Mirror conventional local library directories (libs/, lib/) if present
            for lib_dir_name in ("libs", "lib"):
                src_lib_dir = self.project_dir / lib_dir_name
                if src_lib_dir.is_dir() and not _is_ignored_walk_dir(lib_dir_name):
                    _copy_rel(src_lib_dir, Path(lib_dir_name))

            for sym_file in sorted(self.project_dir.glob("*.kicad_sym")):
                if sym_file.is_file() and not _is_ignored_kicad_filename(sym_file.name):
                    _copy_rel(sym_file, Path(sym_file.name))

            for pretty_dir in sorted(self.project_dir.glob("*.pretty")):
                if pretty_dir.is_dir() and not _is_ignored_kicad_filename(pretty_dir.name):
                    _copy_rel(pretty_dir, Path(pretty_dir.name))

        return self

    def close(self) -> None:
        if self._tmpdir is not None:
            self._tmpdir.cleanup()
            self._tmpdir = None
        self.mirror_dir = None
        self.mirror_pcb_path = None
        self.mirror_pro_path = None
        self.mirror_dru_path = None
        self.mirror_sch_paths = []

    def __enter__(self) -> "BoardTransaction":
        return self.open()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def promote(
        self,
        candidate_pcb: str | Path | None = None,
        require_pro_dru_unchanged: bool = True,
        require_sch_unchanged: bool = True,
        reload_check_fn: Callable[[Path], Any] | None = None,
    ) -> dict[str, Any]:
        """Atomically promote `candidate_pcb` onto `self.pcb_path` after full fail-closed checks.

        Checks (in strict fail-closed order):
        1. `.kicad_pro`, `.kicad_dru`, and `.kicad_sch` unchanged in both live project and mirror
           (`exit_code=5`, `UNSOUND_TAMPER`).
        2. Original `self.pcb_path` unchanged since transaction entry (`exit_code=4`,
           `CONCURRENT_EDIT_CONFLICT`).
        3. Candidate file exists and is non-empty; bytes are read ONCE and frozen into a dedicated
           sibling temp file with mode preserved (`shutil.copymode`) + `os.fsync`.
        4. Optional `reload_check_fn(frozen_tmp_path)` runs on THAT EXACT frozen temp file
           (`exit_code=4`, `RELOAD_VERIFICATION_FAILED`).
        5. Persistent `.pcbx-tx.lock` (never unlinked!) is held across final re-verification of
           live & mirror `.kicad_pro`/`.kicad_dru`/`.kicad_sch`, live `pcb_path` SHA-256, frozen
           temp file SHA-256, atomic `os.replace(frozen_tmp_path, self.pcb_path)`, and parent
           directory `os.fsync`.
        """
        before_pcb_sha = self.before_hashes.get("pcb")
        cur_live_pcb_sha = _sha256_file(self.pcb_path)

        def _tamper_response(pro_ok: bool, dru_ok: bool, sch_ok: bool, phase: str) -> dict[str, Any]:
            mutated = []
            if require_pro_dru_unchanged and not pro_ok:
                mutated.append(".kicad_pro")
            if require_pro_dru_unchanged and not dru_ok:
                mutated.append(".kicad_dru")
            if require_sch_unchanged and not sch_ok:
                mutated.append(".kicad_sch")
            return {
                "promoted": False,
                "exit_code": EXIT_UNSOUND_TAMPER,
                "status": "UNSOUND_TAMPER",
                "code": "UNSOUND_TAMPER",
                "before_sha256": before_pcb_sha,
                "after_sha256": _sha256_file(self.pcb_path),
                "pro_unchanged": pro_ok,
                "dru_unchanged": dru_ok,
                "sch_unchanged": sch_ok,
                "rolled_back": True,
                "error": f"Refused promotion ({phase}): {', '.join(mutated)} hash mutated during transaction (UNSOUND_TAMPER).",
            }

        # 1. Pre-check .kicad_pro, .kicad_dru, and .kicad_sch hashes (live AND mirror)
        pro_unchanged, dru_unchanged, sch_unchanged = self._check_rules_and_sch_unchanged()
        if (require_pro_dru_unchanged and (not pro_unchanged or not dru_unchanged)) or (
            require_sch_unchanged and not sch_unchanged
        ):
            return _tamper_response(pro_unchanged, dru_unchanged, sch_unchanged, "pre-check")

        # 2. Pre-check original pcb_path was not concurrently edited since transaction entry
        if cur_live_pcb_sha != before_pcb_sha:
            return {
                "promoted": False,
                "exit_code": EXIT_CONCURRENT_EDIT_CONFLICT,
                "status": "CONCURRENT_EDIT_CONFLICT",
                "code": "CONCURRENT_EDIT_CONFLICT",
                "before_sha256": before_pcb_sha,
                "after_sha256": cur_live_pcb_sha,
                "pro_unchanged": pro_unchanged,
                "dru_unchanged": dru_unchanged,
                "sch_unchanged": sch_unchanged,
                "rolled_back": True,
                "error": (
                    f"Concurrent edit detected on {self.pcb_path.name}: live SHA-256 changed "
                    f"from {before_pcb_sha} to {cur_live_pcb_sha} before promotion."
                ),
            }

        # 3. Validate candidate file and freeze bytes ONCE into a dedicated sibling temp file
        cand_path = Path(candidate_pcb).resolve() if candidate_pcb is not None else self.mirror_pcb_path
        if cand_path is None or not cand_path.is_file():
            return {
                "promoted": False,
                "exit_code": EXIT_VALIDATION_INCOMPLETE,
                "status": "VALIDATION_INCOMPLETE",
                "code": "MISSING_CANDIDATE_PCB",
                "before_sha256": before_pcb_sha,
                "after_sha256": cur_live_pcb_sha,
                "pro_unchanged": pro_unchanged,
                "dru_unchanged": dru_unchanged,
                "sch_unchanged": sch_unchanged,
                "rolled_back": True,
                "error": f"Candidate PCB file not found: {cand_path}",
            }

        cand_bytes = cand_path.read_bytes()
        if not cand_bytes.strip():
            return {
                "promoted": False,
                "exit_code": EXIT_VALIDATION_INCOMPLETE,
                "status": "VALIDATION_INCOMPLETE",
                "code": "EMPTY_CANDIDATE_PCB",
                "before_sha256": before_pcb_sha,
                "after_sha256": cur_live_pcb_sha,
                "pro_unchanged": pro_unchanged,
                "dru_unchanged": dru_unchanged,
                "sch_unchanged": sch_unchanged,
                "rolled_back": True,
                "error": f"Candidate PCB file is empty: {cand_path}",
            }

        frozen_sha = hashlib.sha256(cand_bytes).hexdigest()
        self.pcb_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".pcbx_tx_promote_",
            suffix=".kicad_pcb",
            dir=str(self.pcb_path.parent),
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(cand_bytes)
                fh.flush()
                os.fsync(fh.fileno())
            if self.pcb_path.is_file():
                shutil.copymode(self.pcb_path, tmp_path)
            # Fsync after mode update for crash durability
            with tmp_path.open("rb") as fh_mode:
                os.fsync(fh_mode.fileno())

            # 4. Run optional reload check on THAT EXACT frozen temp file (never mutable cand_path!)
            if reload_check_fn is not None:
                try:
                    raw_res = reload_check_fn(tmp_path)
                    reload_ok, reload_err = _evaluate_reload_result(raw_res)
                except Exception as exc:
                    reload_ok, reload_err = False, f"{type(exc).__name__}: {exc}"
                if not reload_ok:
                    return {
                        "promoted": False,
                        "exit_code": EXIT_RELOAD_FAILED,
                        "status": "VALIDATION_INCOMPLETE",
                        "code": "RELOAD_VERIFICATION_FAILED",
                        "before_sha256": before_pcb_sha,
                        "after_sha256": _sha256_file(self.pcb_path),
                        "pro_unchanged": pro_unchanged,
                        "dru_unchanged": dru_unchanged,
                        "sch_unchanged": sch_unchanged,
                        "rolled_back": True,
                        "error": f"Reload verification failed; original PCB untouched: {reload_err}",
                    }

            # 5. Acquire persistent project lock across final verification + atomic os.replace + dir fsync
            with _project_tx_lock(self.lock_path):
                pro_unchanged, dru_unchanged, sch_unchanged = self._check_rules_and_sch_unchanged()
                if (require_pro_dru_unchanged and (not pro_unchanged or not dru_unchanged)) or (
                    require_sch_unchanged and not sch_unchanged
                ):
                    return _tamper_response(pro_unchanged, dru_unchanged, sch_unchanged, "locked-final-check")

                final_live_pcb_sha = _sha256_file(self.pcb_path)
                if final_live_pcb_sha != before_pcb_sha:
                    return {
                        "promoted": False,
                        "exit_code": EXIT_CONCURRENT_EDIT_CONFLICT,
                        "status": "CONCURRENT_EDIT_CONFLICT",
                        "code": "CONCURRENT_EDIT_CONFLICT",
                        "before_sha256": before_pcb_sha,
                        "after_sha256": final_live_pcb_sha,
                        "pro_unchanged": pro_unchanged,
                        "dru_unchanged": dru_unchanged,
                        "sch_unchanged": sch_unchanged,
                        "rolled_back": True,
                        "error": f"Concurrent edit detected on {self.pcb_path.name} before atomic promotion.",
                    }

                if _sha256_file(tmp_path) != frozen_sha:
                    return {
                        "promoted": False,
                        "exit_code": EXIT_VALIDATION_INCOMPLETE,
                        "status": "VALIDATION_INCOMPLETE",
                        "code": "FROZEN_CANDIDATE_MUTATED",
                        "before_sha256": before_pcb_sha,
                        "after_sha256": final_live_pcb_sha,
                        "pro_unchanged": pro_unchanged,
                        "dru_unchanged": dru_unchanged,
                        "sch_unchanged": sch_unchanged,
                        "rolled_back": True,
                        "error": "Frozen candidate temp file was mutated during reload verification; promotion aborted.",
                    }

                os.replace(tmp_path, self.pcb_path)
                _fsync_dir(self.pcb_path.parent)
                after_sha = _sha256_file(self.pcb_path)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            stray_prl = tmp_path.with_suffix(".kicad_prl")
            if stray_prl.exists():
                try:
                    stray_prl.unlink()
                except OSError:
                    pass

        return {
            "promoted": True,
            "exit_code": EXIT_OK,
            "status": "PROMOTED",
            "code": "PROMOTED",
            "before_sha256": before_pcb_sha,
            "after_sha256": after_sha,
            "pro_unchanged": pro_unchanged,
            "dru_unchanged": dru_unchanged,
            "sch_unchanged": sch_unchanged,
            "rolled_back": False,
            "pcb_path": str(self.pcb_path),
        }


def _make_sample_project(proj_dir: Path) -> tuple[Path, Path, Path, Path]:
    proj_dir.mkdir(parents=True, exist_ok=True)
    pcb = proj_dir / "sample.kicad_pcb"
    pro = proj_dir / "sample.kicad_pro"
    dru = proj_dir / "sample.kicad_dru"
    sch = proj_dir / "sample.kicad_sch"
    sub_dir = proj_dir / "sheets"
    sub_dir.mkdir(exist_ok=True)
    sub_sch = sub_dir / "power.kicad_sch"
    pcb.write_text('(kicad_pcb (version 20260101) (general (thickness 1.6)))\n', encoding="utf-8")
    pro.write_text(json.dumps({"board": {"design_settings": {"rules": {"min_clearance": 0.15}}}}, indent=2), encoding="utf-8")
    dru.write_text('(version 1)\n(rule "base" (constraint clearance (min 0.15mm)))\n', encoding="utf-8")
    sch.write_text('(kicad_sch (version 20231120))\n', encoding="utf-8")
    sub_sch.write_text('(kicad_sch (version 20231120) (title_block (title "Power")))\n', encoding="utf-8")
    (proj_dir / "fp-lib-table").write_text(
        '(fp_lib_table (version 7)\n'
        '  (lib (name "Custom") (type "KiCad") (uri "${KIPRJMOD}/libs/Custom.pretty") (options "") (descr ""))\n'
        '  (lib (name "Sub") (type "KiCad") (uri "${KIPRJMOD}/extra_fp/Sub.pretty") (options "") (descr ""))\n'
        ')\n',
        encoding="utf-8",
    )
    (proj_dir / "sym-lib-table").write_text(
        '(sym_lib_table (version 7)\n'
        '  (lib (name "CustomSym") (type "KiCad") (uri "${KIPRJMOD}/libs/Custom.kicad_sym") (options "") (descr ""))\n'
        ')\n',
        encoding="utf-8",
    )
    (proj_dir / "local.kicad_sym").write_text("(kicad_symbol_lib (version 20241209))\n", encoding="utf-8")
    pretty = proj_dir / "local.pretty"
    pretty.mkdir(exist_ok=True)
    (pretty / "R_0603.kicad_mod").write_text('(footprint "R_0603")\n', encoding="utf-8")
    libs_pretty = proj_dir / "libs" / "Custom.pretty"
    libs_pretty.mkdir(parents=True, exist_ok=True)
    (libs_pretty / "U_QFN.kicad_mod").write_text('(footprint "U_QFN")\n', encoding="utf-8")
    (proj_dir / "libs" / "Custom.kicad_sym").write_text("(kicad_symbol_lib (version 20241209))\n", encoding="utf-8")
    extra_pretty = proj_dir / "extra_fp" / "Sub.pretty"
    extra_pretty.mkdir(parents=True, exist_ok=True)
    (extra_pretty / "J_CONN.kicad_mod").write_text('(footprint "J_CONN")\n', encoding="utf-8")
    return pcb, pro, dru, sub_sch


def run_self_test(out_path: Path | None = None) -> int:
    cases: dict[str, Any] = {}

    with tempfile.TemporaryDirectory(prefix="pcbx_tx_selftest_") as td:
        root = Path(td)

        # 1. Clean promotion + full mirror (incl. sub-sheet .kicad_sch & ${KIPRJMOD} libs) + mode + lock persistence + cleanup
        p1_dir = root / "clean"
        pcb1, _, _, _ = _make_sample_project(p1_dir)
        pcb1.chmod(0o640)
        mode_before = stat.S_IMODE(pcb1.stat().st_mode)
        with BoardTransaction(p1_dir, pcb1) as tx:
            assert tx.mirror_dir is not None and tx.mirror_pcb_path is not None
            mirror_copied_ok = (
                (tx.mirror_dir / "fp-lib-table").is_file()
                and (tx.mirror_dir / "sym-lib-table").is_file()
                and (tx.mirror_dir / "local.kicad_sym").is_file()
                and (tx.mirror_dir / "local.pretty" / "R_0603.kicad_mod").is_file()
                and (tx.mirror_dir / "sample.kicad_sch").is_file()
                and (tx.mirror_dir / "sheets" / "power.kicad_sch").is_file()
                and (tx.mirror_dir / "libs" / "Custom.pretty" / "U_QFN.kicad_mod").is_file()
                and (tx.mirror_dir / "libs" / "Custom.kicad_sym").is_file()
                and (tx.mirror_dir / "extra_fp" / "Sub.pretty" / "J_CONN.kicad_mod").is_file()
                and all(tx.before_hashes.get(k) is not None for k in ("pcb", "pro", "dru", "sch"))
            )
            tx.mirror_pcb_path.write_text('(kicad_pcb (version 20260101) (general (thickness 1.6)) (net 1 "SIG"))\n', encoding="utf-8")
            mirror_path_ref = tx.mirror_dir
            res_clean = tx.promote(tx.mirror_pcb_path, reload_check_fn=lambda p: p.is_file() and "(net 1" in p.read_text(encoding="utf-8"))
        cleaned_up_ok = not mirror_path_ref.exists()
        lock_persisted_ok = (p1_dir / ".pcbx-tx.lock").is_file()
        mode_after = stat.S_IMODE(pcb1.stat().st_mode)
        cases["clean_promotion"] = (
            res_clean.get("promoted") is True
            and res_clean.get("exit_code") == EXIT_OK
            and res_clean.get("pro_unchanged") is True
            and res_clean.get("dru_unchanged") is True
            and res_clean.get("sch_unchanged") is True
            and res_clean.get("before_sha256") != res_clean.get("after_sha256")
            and mirror_copied_ok
            and cleaned_up_ok
            and lock_persisted_ok
            and mode_before == mode_after
        )

        # 2. Tamper rejection (.kicad_pro modified -> exit 5 UNSOUND_TAMPER)
        p2_dir = root / "tamper_pro"
        pcb2, pro2, _, _ = _make_sample_project(p2_dir)
        orig_sha2 = _sha256_file(pcb2)
        with BoardTransaction(p2_dir, pcb2) as tx:
            assert tx.mirror_pcb_path is not None
            tx.mirror_pcb_path.write_text('(kicad_pcb (version 20260101) (net 1 "NEW"))\n', encoding="utf-8")
            pro2.write_text(json.dumps({"board": {"design_settings": {"rules": {"min_clearance": 0.05}}}}), encoding="utf-8")
            res_tamper_pro = tx.promote(tx.mirror_pcb_path)
        cases["tamper_pro_rejected_exit_5"] = (
            res_tamper_pro.get("promoted") is False
            and res_tamper_pro.get("exit_code") == EXIT_UNSOUND_TAMPER
            and res_tamper_pro.get("code") == "UNSOUND_TAMPER"
            and res_tamper_pro.get("pro_unchanged") is False
            and _sha256_file(pcb2) == orig_sha2
        )

        # 3. Tamper rejection (.kicad_dru modified in mirror -> exit 5 UNSOUND_TAMPER)
        p3_dir = root / "tamper_dru"
        pcb3, _, _, _ = _make_sample_project(p3_dir)
        orig_sha3 = _sha256_file(pcb3)
        with BoardTransaction(p3_dir, pcb3) as tx:
            assert tx.mirror_pcb_path is not None and tx.mirror_dru_path is not None
            tx.mirror_pcb_path.write_text('(kicad_pcb (version 20260101) (net 1 "NEW"))\n', encoding="utf-8")
            tx.mirror_dru_path.write_text('(version 1)\n(rule "base" (constraint clearance (min 0.05mm)))\n', encoding="utf-8")
            res_tamper_dru = tx.promote(tx.mirror_pcb_path)
        cases["tamper_dru_rejected_exit_5"] = (
            res_tamper_dru.get("promoted") is False
            and res_tamper_dru.get("exit_code") == EXIT_UNSOUND_TAMPER
            and res_tamper_dru.get("code") == "UNSOUND_TAMPER"
            and res_tamper_dru.get("dru_unchanged") is False
            and _sha256_file(pcb3) == orig_sha3
        )

        # 4. Tamper rejection (hierarchical .kicad_sch modified -> exit 5 UNSOUND_TAMPER)
        p4s_dir = root / "tamper_sch"
        pcb4s, _, _, sub_sch4 = _make_sample_project(p4s_dir)
        orig_sha4s = _sha256_file(pcb4s)
        with BoardTransaction(p4s_dir, pcb4s) as tx:
            assert tx.mirror_pcb_path is not None
            tx.mirror_pcb_path.write_text('(kicad_pcb (version 20260101) (net 1 "NEW"))\n', encoding="utf-8")
            sub_sch4.write_text('(kicad_sch (version 20231120) (title_block (title "TAMPERED")))\n', encoding="utf-8")
            res_tamper_sch = tx.promote(tx.mirror_pcb_path)
        cases["tamper_sch_rejected_exit_5"] = (
            res_tamper_sch.get("promoted") is False
            and res_tamper_sch.get("exit_code") == EXIT_UNSOUND_TAMPER
            and res_tamper_sch.get("code") == "UNSOUND_TAMPER"
            and res_tamper_sch.get("sch_unchanged") is False
            and _sha256_file(pcb4s) == orig_sha4s
        )

        # 5. Concurrent edit conflict (live PCB mutated externally -> exit 4 CONCURRENT_EDIT_CONFLICT)
        p4_dir = root / "concurrent"
        pcb4, _, _, _ = _make_sample_project(p4_dir)
        with BoardTransaction(p4_dir, pcb4) as tx:
            assert tx.mirror_pcb_path is not None
            tx.mirror_pcb_path.write_text('(kicad_pcb (version 20260101) (net 1 "WORKER"))\n', encoding="utf-8")
            pcb4.write_text('(kicad_pcb (version 20260101) (net 99 "EXTERNAL_EDIT"))\n', encoding="utf-8")
            ext_sha4 = _sha256_file(pcb4)
            res_conc = tx.promote(tx.mirror_pcb_path)
        cases["concurrent_edit_rejected_exit_4"] = (
            res_conc.get("promoted") is False
            and res_conc.get("exit_code") == EXIT_CONCURRENT_EDIT_CONFLICT
            and res_conc.get("code") == "CONCURRENT_EDIT_CONFLICT"
            and _sha256_file(pcb4) == ext_sha4
        )

        # 6. Rollback on failed reload_check_fn (both False return and raised exception)
        p5_dir = root / "reload_fail"
        pcb5, _, _, _ = _make_sample_project(p5_dir)
        orig_sha5 = _sha256_file(pcb5)
        with BoardTransaction(p5_dir, pcb5) as tx:
            assert tx.mirror_pcb_path is not None
            tx.mirror_pcb_path.write_text('(kicad_pcb (version 20260101) (broken))\n', encoding="utf-8")
            res_rf1 = tx.promote(tx.mirror_pcb_path, reload_check_fn=lambda _p: False)
            res_rf2 = tx.promote(tx.mirror_pcb_path, reload_check_fn=lambda _p: (_ for _ in ()).throw(RuntimeError("reload boom")))
        cases["reload_fail_rollback_exit_4"] = (
            res_rf1.get("promoted") is False
            and res_rf1.get("exit_code") == EXIT_RELOAD_FAILED
            and res_rf1.get("rolled_back") is True
            and res_rf2.get("promoted") is False
            and res_rf2.get("exit_code") == EXIT_RELOAD_FAILED
            and _sha256_file(pcb5) == orig_sha5
        )

        # 7. Astra P0: mid-reload tamper of .kicad_pro/.kicad_dru caught inside final lock -> exit 5!
        p6_dir = root / "mid_reload_tamper"
        pcb6, pro6, dru6, _ = _make_sample_project(p6_dir)
        orig_sha6 = _sha256_file(pcb6)
        with BoardTransaction(p6_dir, pcb6) as tx:
            assert tx.mirror_pcb_path is not None
            tx.mirror_pcb_path.write_text('(kicad_pcb (version 20260101) (net 1 "OK"))\n', encoding="utf-8")

            def _tamper_during_reload(_frozen_p: Path) -> bool:
                pro6.write_text('{"tampered": true}\n', encoding="utf-8")
                dru6.write_text('(version 1)\n(rule "tamper")\n', encoding="utf-8")
                return True

            res_mid = tx.promote(tx.mirror_pcb_path, reload_check_fn=_tamper_during_reload)
        cases["mid_reload_tamper_rejected_exit_5"] = (
            res_mid.get("promoted") is False
            and res_mid.get("exit_code") == EXIT_UNSOUND_TAMPER
            and res_mid.get("pro_unchanged") is False
            and res_mid.get("dru_unchanged") is False
            and _sha256_file(pcb6) == orig_sha6
        )

        # 8. Astra P0: candidate mutated during reload -> reload_check_fn sees EXACT frozen bytes that get promoted!
        p7_dir = root / "frozen_candidate"
        pcb7, _, _, _ = _make_sample_project(p7_dir)
        seen_by_reload: list[tuple[Path, bytes]] = []
        with BoardTransaction(p7_dir, pcb7) as tx:
            assert tx.mirror_pcb_path is not None
            cand_v1 = '(kicad_pcb (version 20260101) (net 1 "FROZEN_V1"))\n'
            cand_v2 = '(kicad_pcb (version 20260101) (net 2 "MUTATED_V2"))\n'
            tx.mirror_pcb_path.write_text(cand_v1, encoding="utf-8")

            def _mutate_cand_during_reload(frozen_p: Path) -> bool:
                # Overwrite original candidate path AFTER promote() froze bytes into frozen_p
                tx.mirror_pcb_path.write_text(cand_v2, encoding="utf-8")  # type: ignore[union-attr]
                seen_by_reload.append((frozen_p, frozen_p.read_bytes()))
                return True

            res_frz = tx.promote(tx.mirror_pcb_path, reload_check_fn=_mutate_cand_during_reload)
        promoted_bytes7 = pcb7.read_bytes()
        cases["frozen_candidate_bytes_verified_and_promoted"] = (
            res_frz.get("promoted") is True
            and len(seen_by_reload) == 1
            and seen_by_reload[0][0] != tx.mirror_pcb_path
            and seen_by_reload[0][1] == cand_v1.encode("utf-8")
            and promoted_bytes7 == seen_by_reload[0][1]
        )

    ok = all(bool(v) for v in cases.values())
    payload = {
        "self_test": "PASS" if ok else "FAIL",
        "exit_code": EXIT_OK if ok else EXIT_VALIDATION_INCOMPLETE,
        "cases": cases,
    }
    txt = json.dumps(payload, indent=2)
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(txt + "\n", encoding="utf-8")
    print(txt)
    return EXIT_OK if ok else EXIT_VALIDATION_INCOMPLETE


def main() -> int:
    parser = argparse.ArgumentParser(description="Pure-stdlib MIT Atomic Board Transaction Engine (v7.0.0).")
    parser.add_argument("--self-test", action="store_true", help="Run built-in promotion, tamper, concurrent-edit & rollback self-tests")
    parser.add_argument("--out", type=Path, default=None, help="Optional output JSON report path")
    args = parser.parse_args()
    if args.self_test:
        return run_self_test(args.out)
    parser.print_help()
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Read-only shared KiCad symbol library cache & SQLite index (`core/pcbkit/kicad_cache.py`).

Pure-stdlib MIT module managing:
- Shared read-only KiCad library cache at:
  `${XDG_CACHE_HOME:-$HOME/.cache}/pcb-agent-skills/kicad-share/<ver>/`
- Discovery of native `/usr/share/kicad` (or `KICAD_SHARE_DIR` / `KCE_SHARE_DIR`) OR
  one-time extraction via configured `PCB_KICAD_DOCKER_IMAGE` / Docker image detected
  dynamically from `PCB_KICAD_CLI` / `kicad10-cli` wrapper (zero hardcoded host user paths!).
- Fast SQLite index (`symbols_index.sqlite`) of `.kicad_sym` / `.kicad_symdir` symbols:
  symbol name, library, `(extends ...)` parent resolution, pin numbers/names/electrical types,
  `alternate` functions, footprint filters, and KiCad wildcard (`x`/`_`/`()`) regex matching.
- `query_variants(mpn)`, `show_symbol(lib_symbol)` (concise <=60-line pin table with
  alternates), and `diff_local_symbol(local_sym_path, sym_name)`.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from pcbkit import sexpr
else:
    from . import sexpr

INDEX_FILENAME = "symbols_index.sqlite"
INDEX_SCHEMA_VERSION = "2"


def _ver_sort_key(path: Path) -> tuple[int, tuple[int, ...], str]:
    """Sort versioned directories numerically so '10' > '9'."""
    name = path.name
    nums = [int(x) for x in re.findall(r"\d+", name)]
    return (1 if nums else 0, tuple(nums), name)


def _iter_symbol_sources(symbols_dir: Path) -> list[tuple[str, Path]]:
    sources: list[tuple[str, Path]] = []
    if not symbols_dir.is_dir():
        return sources
    for entry in sorted(symbols_dir.iterdir()):
        if entry.name.startswith("."):
            continue
        if entry.is_file() and entry.suffix == ".kicad_sym":
            sources.append((entry.stem, entry))
        elif entry.is_dir() and entry.suffix == ".kicad_symdir":
            for sub in sorted(entry.glob("*.kicad_sym")):
                if not sub.name.startswith("."):
                    sources.append((entry.stem, sub))
    return sources


def _compute_lib_fingerprint(symbols_dir: Path) -> str:
    """Fast deterministic fingerprint over all `.kicad_sym` / `.kicad_symdir` files (relpath, size, mtime_ns)."""
    h = hashlib.sha256()
    sroot = symbols_dir.resolve()
    for lib_name, sf in _iter_symbol_sources(sroot):
        try:
            st = sf.stat()
            rel = sf.relative_to(sroot).as_posix()
            h.update(f"{lib_name}:{rel}:{st.st_size}:{st.st_mtime_ns}\n".encode("utf-8"))
        except OSError:
            continue
    return h.hexdigest()


def _read_db_meta(db_path: Path) -> tuple[dict[str, str], int] | None:
    """Read `(meta_dict, symbol_count)` from SQLite index; return None if missing/corrupt."""
    if not db_path.is_file():
        return None
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(db_path))
        meta = {str(k): str(v) for k, v in conn.execute("SELECT key, value FROM meta").fetchall()}
        row = conn.execute("SELECT COUNT(*) FROM symbols").fetchone()
        cnt = int(row[0]) if row else 0
        # Ensure pins table has expected schema
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(pins)").fetchall()}
        if "hide" not in cols:
            return None
        return meta, cnt
    except sqlite3.Error:
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def get_xdg_cache_home() -> Path:
    xdg = os.environ.get("XDG_CACHE_HOME")
    if xdg:
        return Path(xdg).expanduser()
    return Path.home() / ".cache"


def get_cache_base() -> Path:
    return get_xdg_cache_home() / "pcb-agent-skills" / "kicad-share"


def get_cache_root(ver: str = "10") -> Path:
    clean_ver = re.sub(r"[^0-9A-Za-z._-]", "", str(ver or "10")) or "10"
    return get_cache_base() / clean_ver


def _detect_docker_image_from_cli() -> str | None:
    """Dynamically detect KiCad Docker image from env or wrapper script without hardcoding host paths."""
    env_img = os.environ.get("PCB_KICAD_DOCKER_IMAGE", "").strip()
    if env_img:
        return env_img
    cli_cands = [
        os.environ.get("PCB_KICAD_CLI"),
        shutil.which("kicad10-cli"),
        shutil.which("kicad-cli"),
    ]
    for cand in cli_cands:
        if not cand or not Path(cand).is_file():
            continue
        try:
            head = Path(cand).read_bytes()[:4096]
            if b"\x00" in head:
                continue  # native ELF binary
            txt = head.decode("utf-8", errors="replace")
            m = re.search(r"(kicad/kicad:[^\s\"']+)", txt)
            if m:
                return m.group(1)
        except OSError:
            continue
    return None


def _detect_kicad_major() -> str:
    cli_cands = [
        os.environ.get("PCB_KICAD_CLI"),
        shutil.which("kicad10-cli"),
        shutil.which("kicad-cli"),
    ]
    for cand in cli_cands:
        if not cand or not Path(cand).is_file():
            continue
        try:
            p = subprocess.run([cand, "--version"], capture_output=True, text=True, check=False, timeout=10)
            if p.returncode == 0 and p.stdout.strip():
                m = re.match(r"(\d+)", p.stdout.strip())
                if m:
                    return m.group(1)
        except Exception:
            continue
    return "10"


def find_existing_cache() -> dict[str, Any]:
    """Locate an existing readable KiCad share directory and SQLite symbol index."""
    share_dir: Path | None = None
    source: str = "missing"

    # 1. Explicit env overrides
    for env_key in ("KICAD_SHARE_DIR", "KCE_SHARE_DIR"):
        val = os.environ.get(env_key, "").strip()
        if val and (Path(val) / "symbols").is_dir():
            share_dir = Path(val)
            source = f"env:{env_key}"
            break

    # 2. Shared XDG cache directories (prefer highest numeric version: 10 > 9)
    if share_dir is None:
        base = get_cache_base()
        if base.is_dir():
            for d in sorted(base.iterdir(), key=_ver_sort_key, reverse=True):
                if d.is_dir() and (d / "symbols").is_dir():
                    share_dir = d
                    source = "xdg_cache"
                    break

    # 3. Native system KiCad installs
    if share_dir is None:
        for sys_dir in (
            Path("/usr/share/kicad"),
            Path("/usr/local/share/kicad"),
            Path("/opt/kicad/share/kicad"),
            Path("/Applications/KiCad/KiCad.app/Contents/SharedSupport"),
        ):
            if (sys_dir / "symbols").is_dir():
                share_dir = sys_dir
                source = "native_system"
                break

    # Locate SQLite index matching `share_dir` and current library fingerprint (never reuse another share_dir's index!)
    db_path: Path | None = None
    symbol_count = 0
    resolved_share = share_dir.resolve() if share_dir is not None else None
    curr_fp = (
        _compute_lib_fingerprint(resolved_share / "symbols")
        if (resolved_share is not None and (resolved_share / "symbols").is_dir())
        else None
    )

    candidate_dbs: list[Path] = []
    if resolved_share is not None and (resolved_share / INDEX_FILENAME).is_file():
        candidate_dbs.append(resolved_share / INDEX_FILENAME)
    base = get_cache_base()
    if base.is_dir():
        for d in sorted(base.iterdir(), key=_ver_sort_key, reverse=True):
            cand = d / INDEX_FILENAME
            if cand.is_file() and cand not in candidate_dbs:
                candidate_dbs.append(cand)

    for cand in candidate_dbs:
        info_meta = _read_db_meta(cand)
        if info_meta is None:
            continue
        meta, cnt = info_meta
        if meta.get("schema_version") != INDEX_SCHEMA_VERSION:
            continue
        if resolved_share is not None:
            if meta.get("share_dir") != str(resolved_share):
                continue
            if curr_fp is not None and meta.get("lib_fingerprint") != curr_fp:
                continue
        db_path = cand
        symbol_count = cnt
        break

    return {
        "available": share_dir is not None,
        "source": source,
        "share_dir": str(share_dir) if share_dir else None,
        "symbols_dir": str(share_dir / "symbols") if share_dir else None,
        "footprints_dir": str(share_dir / "footprints") if (share_dir and (share_dir / "footprints").is_dir()) else None,
        "index_db": str(db_path) if db_path else None,
        "indexed_symbols": symbol_count,
    }


def _extract_symbol_record(sym_node: list[Any], lib_name: str, source_file: str) -> dict[str, Any]:
    name = sexpr.atom_str(sym_node[1]) if len(sym_node) >= 2 else ""
    extends = sexpr.child_str(sym_node, "extends")
    descr = sexpr.find_property(sym_node, "Description") or sexpr.find_property(sym_node, "ki_description")
    keywords = sexpr.find_property(sym_node, "ki_keywords")
    fp_filters = sexpr.find_property(sym_node, "ki_fp_filters")
    value = sexpr.find_property(sym_node, "Value")
    footprint = sexpr.find_property(sym_node, "Footprint")
    datasheet = sexpr.find_property(sym_node, "Datasheet")

    def _pin_is_hidden(pnode: list[Any]) -> bool:
        for item in pnode[3:]:
            if not isinstance(item, list):
                if sexpr.atom_str(item).lower() == "hide":
                    return True
            elif item and sexpr.atom_str(item[0]).lower() == "hide":
                if len(item) < 2 or sexpr.atom_str(item[1]).lower() not in ("no", "false", "0"):
                    return True
        return False

    pins: list[dict[str, Any]] = []

    def _collect_pins(container: list[Any], unit_num: int, style_num: int) -> None:
        occ_in_style: dict[tuple[str, int], int] = {}
        for pnode in sexpr.find_children(container, "pin"):
            etype = sexpr.atom_str(pnode[1]) if len(pnode) >= 2 else ""
            shape = sexpr.atom_str(pnode[2]) if len(pnode) >= 3 else ""
            pname = sexpr.child_str(pnode, "name")
            pnum = sexpr.child_str(pnode, "number")
            phide = _pin_is_hidden(pnode)
            alts: list[str] = []
            for anode in sexpr.find_children(pnode, "alternate"):
                aname = sexpr.atom_str(anode[1]) if len(anode) >= 2 else ""
                aetype = sexpr.atom_str(anode[2]) if len(anode) >= 3 else ""
                if aname:
                    alts.append(f"{aname}({aetype})" if aetype else aname)
            occ = occ_in_style.get((pnum, unit_num), 0)
            occ_in_style[(pnum, unit_num)] = occ + 1
            pins.append(
                {
                    "num": pnum,
                    "name": pname,
                    "etype": etype,
                    "shape": shape,
                    "unit": unit_num,
                    "hide": phide,
                    "occ": occ,
                    "style": style_num,
                    "alternates": alts,
                }
            )

    _collect_pins(sym_node, 0, 0)
    for sub in sexpr.find_children(sym_node, "symbol"):
        sub_name = sexpr.atom_str(sub[1]) if len(sub) >= 2 else ""
        # KiCad sub-symbol naming: "<Name>_<unit>_<style>"
        m = re.search(r"_(\d+)_(\d+)$", sub_name)
        unit_num = int(m.group(1)) if m else 0
        style_num = int(m.group(2)) if m else 0
        _collect_pins(sub, unit_num, style_num)

    # Deduplicate same pin across Demorgan styles while preserving duplicate same-number pins within a style!
    dedup: dict[tuple[str, int, int], dict[str, Any]] = {}
    for p in pins:
        k = (p["num"], p["unit"], p["occ"])
        if k not in dedup:
            dedup[k] = {
                "num": p["num"],
                "name": p["name"],
                "etype": p["etype"],
                "shape": p["shape"],
                "unit": p["unit"],
                "hide": bool(p["hide"]),
                "alternates": list(p["alternates"]),
            }
        else:
            existing_alts = set(dedup[k]["alternates"])
            for a in p["alternates"]:
                if a not in existing_alts:
                    dedup[k]["alternates"].append(a)
                    existing_alts.add(a)

    return {
        "lib": lib_name,
        "name": name,
        "extends": extends,
        "descr": descr,
        "keywords": keywords,
        "fp_filters": fp_filters,
        "value": value,
        "footprint": footprint,
        "datasheet": datasheet,
        "pins": list(dedup.values()),
        "source_file": source_file,
    }


def parse_symbol_library_file(sym_path: Path, lib_name: str | None = None) -> dict[str, dict[str, Any]]:
    """Parse a `.kicad_sym` file into `{symbol_name: record}` with `(extends)` pin resolution."""
    resolved_lib = lib_name or sym_path.stem
    tree = sexpr.parse_sexpr(sym_path.read_text(encoding="utf-8", errors="replace"), strict=False)
    records: dict[str, dict[str, Any]] = {}
    for snode in sexpr.find_children(tree, "symbol"):
        rec = _extract_symbol_record(snode, resolved_lib, str(sym_path))
        if rec["name"]:
            records[rec["name"]] = rec

    # Resolve (extends "Parent") chains inside the same library
    def _resolve_pins(name: str, seen: set[str]) -> list[dict[str, Any]]:
        rec = records.get(name)
        if not rec or name in seen:
            return []
        if rec["pins"] or not rec["extends"]:
            return rec["pins"]
        seen.add(name)
        parent_pins = _resolve_pins(rec["extends"], seen)
        return [dict(p, alternates=list(p["alternates"])) for p in parent_pins]

    for name, rec in records.items():
        if not rec["pins"] and rec["extends"]:
            rec["pins"] = _resolve_pins(name, set())

    return records


def build_index(
    share_dir: str | Path,
    *,
    db_path: str | Path | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Build or refresh `symbols_index.sqlite` from `<share_dir>/symbols/`."""
    sdir = Path(share_dir).resolve()
    symbols_dir = sdir / "symbols" if (sdir / "symbols").is_dir() else sdir
    if not symbols_dir.is_dir():
        raise FileNotFoundError(f"KiCad symbols directory not found: {symbols_dir}")

    if db_path is not None:
        target_db = Path(db_path).resolve()
    else:
        # Write next to share_dir if writable; otherwise store in XDG cache root
        if os.access(sdir, os.W_OK):
            target_db = sdir / INDEX_FILENAME
        else:
            target_db = get_cache_root(_detect_kicad_major()) / INDEX_FILENAME

    lib_fp = _compute_lib_fingerprint(symbols_dir)

    if target_db.is_file() and not force:
        info_meta = _read_db_meta(target_db)
        if info_meta is not None:
            meta, cnt = info_meta
            if (
                cnt > 0
                and meta.get("schema_version") == INDEX_SCHEMA_VERSION
                and meta.get("share_dir") == str(sdir)
                and meta.get("lib_fingerprint") == lib_fp
            ):
                return {
                    "status": "CACHED",
                    "db_path": str(target_db),
                    "symbol_count": cnt,
                    "share_dir": str(sdir),
                    "lib_fingerprint": lib_fp,
                }

    target_db.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_db = tempfile.mkstemp(prefix=".symbols_idx_", suffix=".sqlite", dir=str(target_db.parent))
    os.close(fd)

    file_count = 0
    sym_count = 0
    pin_count = 0
    try:
        conn = sqlite3.connect(tmp_db)
        cur = conn.cursor()
        cur.executescript(
            """
            PRAGMA journal_mode=OFF;
            PRAGMA synchronous=OFF;
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE symbols (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lib TEXT NOT NULL,
                name TEXT NOT NULL,
                extends TEXT,
                descr TEXT,
                keywords TEXT,
                fp_filters TEXT,
                value TEXT,
                footprint TEXT,
                datasheet TEXT,
                pin_count INTEGER NOT NULL,
                source_file TEXT
            );
            CREATE TABLE pins (
                symbol_id INTEGER NOT NULL,
                num TEXT NOT NULL,
                name TEXT NOT NULL,
                etype TEXT NOT NULL,
                shape TEXT,
                unit INTEGER NOT NULL,
                hide INTEGER NOT NULL DEFAULT 0,
                alternates TEXT
            );
            """
        )

        lib_sources = _iter_symbol_sources(symbols_dir)

        for lib_name, sf in lib_sources:
            file_count += 1
            try:
                recs = parse_symbol_library_file(sf, lib_name=lib_name)
            except Exception:
                continue
            for rec in recs.values():
                cur.execute(
                    """
                    INSERT INTO symbols (lib, name, extends, descr, keywords, fp_filters, value, footprint, datasheet, pin_count, source_file)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rec["lib"],
                        rec["name"],
                        rec["extends"],
                        rec["descr"],
                        rec["keywords"],
                        rec["fp_filters"],
                        rec["value"],
                        rec["footprint"],
                        rec["datasheet"],
                        len(rec["pins"]),
                        rec["source_file"],
                    ),
                )
                sid = cur.lastrowid
                sym_count += 1
                if rec["pins"]:
                    cur.executemany(
                        "INSERT INTO pins (symbol_id, num, name, etype, shape, unit, hide, alternates) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        [
                            (
                                sid,
                                p["num"],
                                p["name"],
                                p["etype"],
                                p["shape"],
                                p["unit"],
                                1 if p.get("hide") else 0,
                                json.dumps(p["alternates"], ensure_ascii=False),
                            )
                            for p in rec["pins"]
                        ],
                    )
                    pin_count += len(rec["pins"])

        cur.executescript(
            """
            CREATE INDEX idx_symbols_name ON symbols(name);
            CREATE INDEX idx_symbols_lib_name ON symbols(lib, name);
            CREATE INDEX idx_pins_symbol_id ON pins(symbol_id);
            """
        )
        now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        cur.executemany(
            "INSERT INTO meta (key, value) VALUES (?, ?)",
            [
                ("schema_version", INDEX_SCHEMA_VERSION),
                ("share_dir", str(sdir)),
                ("lib_fingerprint", lib_fp),
                ("indexed_utc", now),
                ("file_count", str(file_count)),
                ("symbol_count", str(sym_count)),
                ("pin_count", str(pin_count)),
            ],
        )
        conn.commit()
        conn.close()
        os.replace(tmp_db, target_db)
    finally:
        if os.path.exists(tmp_db):
            try:
                os.unlink(tmp_db)
            except OSError:
                pass

    return {
        "status": "INDEXED",
        "db_path": str(target_db),
        "share_dir": str(sdir),
        "lib_fingerprint": lib_fp,
        "file_count": file_count,
        "symbol_count": sym_count,
        "pin_count": pin_count,
    }


def sync_cache(ver: str | None = None, *, force: bool = False) -> dict[str, Any]:
    """Ensure local KiCad library cache and SQLite symbol index exist."""
    existing = find_existing_cache()
    if existing["available"] and not force:
        share_dir = Path(existing["share_dir"])
        idx = build_index(share_dir, db_path=existing["index_db"] or None, force=False)
        return {**existing, **idx, "action": "reused_and_indexed"}

    target_ver = ver or _detect_kicad_major()
    cache_dir = get_cache_root(target_ver)
    cache_dir.mkdir(parents=True, exist_ok=True)

    # Check if native /usr/share/kicad exists -> index directly into cache_dir
    for sys_dir in (
        Path("/usr/share/kicad"),
        Path("/usr/local/share/kicad"),
        Path("/opt/kicad/share/kicad"),
        Path("/Applications/KiCad/KiCad.app/Contents/SharedSupport"),
    ):
        if (sys_dir / "symbols").is_dir():
            idx = build_index(sys_dir, db_path=cache_dir / INDEX_FILENAME, force=force)
            return {"available": True, "source": "native_system", **idx}

    # Otherwise extract symbols/ (and templates if present) once from configured Docker image
    image = _detect_docker_image_from_cli()
    if not image:
        return {
            "available": False,
            "status": "TOOL_MISSING",
            "error": (
                "No native /usr/share/kicad found and no PCB_KICAD_DOCKER_IMAGE / Docker kicad-cli wrapper detected. "
                "Set KICAD_SHARE_DIR or PCB_KICAD_DOCKER_IMAGE and re-run `pcbx lib sync-cache`."
            ),
        }

    docker_cmd = ["docker"] if os.access("/var/run/docker.sock", os.W_OK) else ["sudo", "-n", "docker"]
    # Copy /usr/share/kicad/symbols from a temporary created container (no execution needed)
    cid = None
    try:
        cr = subprocess.run(
            [*docker_cmd, "create", image],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        if cr.returncode != 0 or not cr.stdout.strip():
            return {"available": False, "status": "TOOL_MISSING", "error": f"docker create failed: {cr.stderr.strip()}"}
        cid = cr.stdout.strip().splitlines()[0].strip()

        for sub in ("symbols", "template"):
            dest_sub = cache_dir / sub
            if dest_sub.exists() and not force:
                continue
            tmp_sub = cache_dir / f".{sub}.tmp.{os.getpid()}"
            if tmp_sub.exists():
                shutil.rmtree(tmp_sub, ignore_errors=True)
            cp = subprocess.run(
                [*docker_cmd, "cp", f"{cid}:/usr/share/kicad/{sub}", str(tmp_sub)],
                capture_output=True,
                text=True,
                check=False,
                timeout=120,
            )
            if cp.returncode == 0 and tmp_sub.is_dir():
                if dest_sub.exists():
                    shutil.rmtree(dest_sub, ignore_errors=True)
                os.replace(tmp_sub, dest_sub)
            else:
                shutil.rmtree(tmp_sub, ignore_errors=True)
    finally:
        if cid:
            subprocess.run([*docker_cmd, "rm", "-f", cid], capture_output=True, text=True, check=False, timeout=15)

    if not (cache_dir / "symbols").is_dir():
        return {"available": False, "status": "TOOL_MISSING", "error": f"Failed to extract symbols from {image}"}

    idx = build_index(cache_dir, db_path=cache_dir / INDEX_FILENAME, force=True)
    return {"available": True, "source": f"docker:{image}", **idx}


# ---------------------------------------------------------------------------
# Wildcard Matching, Querying, Showing & Diffing
# ---------------------------------------------------------------------------


def kicad_symbol_name_to_regex(sym_name: str) -> re.Pattern[str]:
    """Convert KiCad wildcard symbol name (`ABC1234x`, `IC_100(A)`, `REG-xV3`) to regex.

    KiCad standard libraries use:
      - lowercase `x` after uppercase/digits as a single-char wildcard `[A-Za-z0-9]`
      - `_` as optional separator / suffix delimiter
      - parenthesized groups `(A)` as optional variant markers
    """
    # Strip trailing package suffix after first underscore for variant stem matching
    out: list[str] = ["^"]
    i = 0
    n = len(sym_name)
    while i < n:
        ch = sym_name[i]
        if ch == "x" and i > 0 and (sym_name[i - 1].isupper() or sym_name[i - 1].isdigit() or sym_name[i - 1] in ("-", "x")):
            out.append("[A-Za-z0-9]")
            i += 1
        elif ch == "(":
            end = sym_name.find(")", i + 1)
            if end != -1:
                inner = re.escape(sym_name[i + 1 : end])
                out.append(f"(?:{inner})?")
                i = end + 1
                continue
            out.append(re.escape(ch))
            i += 1
        elif ch == "_":
            out.append("[-_]?")
            i += 1
        else:
            out.append(re.escape(ch))
            i += 1
    out.append("(?:[-_].*)?$")
    return re.compile("".join(out), re.IGNORECASE)


def _resolve_db(db_path: str | Path | None) -> Path:
    if db_path is not None:
        p = Path(db_path).resolve()
        if not p.is_file():
            raise FileNotFoundError(f"Symbol index database not found: {p}")
        if _read_db_meta(p) is None:
            raise FileNotFoundError(
                f"Symbol index database is corrupt or outdated: {p}. Rebuild with `pcbx lib sync-cache --force`."
            )
        return p
    info = find_existing_cache()
    if info["index_db"] and Path(info["index_db"]).is_file():
        return Path(info["index_db"])
    if info["available"] and info["share_dir"]:
        idx = build_index(info["share_dir"], force=True)
        return Path(idx["db_path"])
    raise FileNotFoundError(
        "KiCad symbol cache/index not initialized. Run `pcbx lib sync-cache` first."
    )


def query_variants(mpn: str, *, db_path: str | Path | None = None, limit: int = 25) -> list[dict[str, Any]]:
    """Find matching KiCad library symbols for an MPN using exact, wildcard (`x`/`_`/`()`), and prefix matching."""
    db = _resolve_db(db_path)
    q = mpn.strip()
    if not q:
        return []
    q_norm = re.sub(r"[^A-Za-z0-9]", "", q).upper()
    prefix_len = min(len(q_norm), 5)
    stem_prefix = q_norm[:prefix_len]

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(db))
        conn.row_factory = sqlite3.Row
        # Broad SQL pre-filter on first 3-5 alphanumeric chars or full substring
        short_pre = q[: min(len(q), 4)]
        rows = conn.execute(
            """
            SELECT id, lib, name, extends, descr, fp_filters, footprint, pin_count
            FROM symbols
            WHERE name LIKE ? OR name LIKE ? OR keywords LIKE ?
            """,
            (f"%{q}%", f"{short_pre}%", f"%{q}%"),
        ).fetchall()

        scored: list[tuple[int, dict[str, Any]]] = []
        for r in rows:
            sname = str(r["name"])
            s_norm = re.sub(r"[^A-Za-z0-9]", "", sname).upper()
            score = 0
            if sname.lower() == q.lower():
                score = 100
            elif s_norm == q_norm:
                score = 95
            elif kicad_symbol_name_to_regex(sname).match(q):
                score = 88
            elif q.lower() in sname.lower():
                score = 75
            elif s_norm.startswith(stem_prefix) and len(stem_prefix) >= 4:
                score = 60
            elif q.lower() in str(r["descr"] or "").lower():
                score = 45
            if score > 0:
                scored.append(
                    (
                        score,
                        {
                            "lib_symbol": f"{r['lib']}:{sname}",
                            "lib": r["lib"],
                            "name": sname,
                            "extends": r["extends"] or "",
                            "pin_count": int(r["pin_count"]),
                            "footprint": r["footprint"] or "",
                            "fp_filters": r["fp_filters"] or "",
                            "descr": r["descr"] or "",
                            "match_score": score,
                        },
                    )
                )
        scored.sort(key=lambda x: (-x[0], len(x[1]["name"]), x[1]["lib_symbol"]))
        return [item for _, item in scored[:limit]]
    except sqlite3.Error as exc:
        raise FileNotFoundError(
            f"Corrupt symbol index database {db}: {exc}. Rebuild with `pcbx lib sync-cache --force`."
        ) from exc
    finally:
        if conn is not None:
            conn.close()


def _pin_sort_key(pin: dict[str, Any]) -> tuple[int, int, str]:
    num = str(pin.get("num", ""))
    if num.isdigit():
        return (0, int(num), num)
    m = re.match(r"^([A-Za-z]+)(\d+)$", num)
    if m:
        return (1, int(m.group(2)), m.group(1))
    return (2, 0, num)


def show_symbol(lib_symbol: str, *, db_path: str | Path | None = None, max_lines: int = 60) -> dict[str, Any]:
    """Return structured symbol details and a concise <=60-line pin table (with alternates)."""
    db = _resolve_db(db_path)
    if ":" in lib_symbol:
        lib_part, sym_part = lib_symbol.split(":", 1)
    else:
        lib_part, sym_part = "", lib_symbol

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(db))
        conn.row_factory = sqlite3.Row
        if lib_part:
            row = conn.execute(
                "SELECT * FROM symbols WHERE lib = ? AND name = ? LIMIT 1",
                (lib_part, sym_part),
            ).fetchone()
        else:
            row = conn.execute("SELECT * FROM symbols WHERE name = ? LIMIT 1", (sym_part,)).fetchone()
        if row is None:
            raise KeyError(f"Symbol not found in index: {lib_symbol}")

        pin_rows = conn.execute(
            "SELECT num, name, etype, shape, unit, hide, alternates FROM pins WHERE symbol_id = ?",
            (row["id"],),
        ).fetchall()
        pins = []
        for pr in pin_rows:
            alts = json.loads(pr["alternates"]) if pr["alternates"] else []
            pins.append(
                {
                    "num": pr["num"],
                    "name": pr["name"],
                    "etype": pr["etype"],
                    "shape": pr["shape"] or "",
                    "unit": int(pr["unit"]),
                    "hide": bool(pr["hide"]),
                    "alternates": alts,
                }
            )
        pins.sort(key=_pin_sort_key)

        header_lines = [
            f"Symbol: {row['lib']}:{row['name']} (pins={len(pins)})",
            f"Footprint: {row['footprint'] or '-'} | Filters: {row['fp_filters'] or '-'}",
        ]
        if row["descr"]:
            header_lines.append(f"Descr: {row['descr'][:110]}")
        header_lines.append(f"{'Pin':>5s}  {'Name':<20s}  {'Type':<14s}  {'Unit':>4s}  Alternates")
        header_lines.append("-" * 74)

        budget = max(5, max_lines - len(header_lines) - 1)
        body_lines: list[str] = []
        for p in pins[:budget]:
            alt_str = ", ".join(p["alternates"][:4])
            if len(p["alternates"]) > 4:
                alt_str += f" (+{len(p['alternates']) - 4})"
            body_lines.append(f"{p['num']:>5s}  {p['name']:<20s}  {p['etype']:<14s}  {p['unit']:>4d}  {alt_str}".rstrip())
        if len(pins) > budget:
            body_lines.append(f"... ({len(pins) - budget} more pins truncated to stay <= {max_lines} lines)")

        table_text = "\n".join(header_lines + body_lines)
        return {
            "lib_symbol": f"{row['lib']}:{row['name']}",
            "lib": row["lib"],
            "name": row["name"],
            "extends": row["extends"] or "",
            "footprint": row["footprint"] or "",
            "fp_filters": row["fp_filters"] or "",
            "descr": row["descr"] or "",
            "datasheet": row["datasheet"] or "",
            "pin_count": len(pins),
            "pins": pins,
            "table": table_text,
        }
    except sqlite3.Error as exc:
        raise FileNotFoundError(
            f"Corrupt symbol index database {db}: {exc}. Rebuild with `pcbx lib sync-cache --force`."
        ) from exc
    finally:
        if conn is not None:
            conn.close()


def _index_pins_by_key(pins: list[dict[str, Any]]) -> dict[tuple[str, int, int], dict[str, Any]]:
    """Index pins by `(num, unit, occurrence)` so multi-unit and duplicate same-number pins are never silently collapsed."""
    counts: dict[tuple[str, int], int] = {}
    out: dict[tuple[str, int, int], dict[str, Any]] = {}
    for p in pins:
        num = str(p.get("num", ""))
        unit = int(p.get("unit", 0))
        occ = counts.get((num, unit), 0)
        counts[(num, unit)] = occ + 1
        out[(num, unit, occ)] = p
    return out


def _fmt_pin_key(key: tuple[str, int, int]) -> str:
    num, unit, occ = key
    if occ == 0 and unit <= 1:
        return num
    if occ == 0:
        return f"{num}#u{unit}"
    return f"{num}#u{unit}#{occ}"


def diff_local_symbol(
    local_sym_path: str | Path,
    sym_name: str,
    *,
    ref_lib_symbol: str | None = None,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Compare a project-local `.kicad_sym` symbol against the canonical cached library symbol.

    Compares `Footprint` property and every pin keyed by `(num, unit, occ)` across:
    `name`, `etype`, `shape`, `hide`, and `alternates`.
    """
    lpath = Path(local_sym_path).resolve()
    local_recs = parse_symbol_library_file(lpath)
    if sym_name not in local_recs:
        raise KeyError(f"Symbol '{sym_name}' not found in local library {lpath}")
    local_rec = local_recs[sym_name]

    ref_query = ref_lib_symbol or sym_name
    ref_rec = show_symbol(ref_query, db_path=db_path)

    property_diffs: dict[str, Any] = {}
    local_fp = str(local_rec.get("footprint") or "").strip()
    ref_fp = str(ref_rec.get("footprint") or "").strip()
    if local_fp != ref_fp:
        property_diffs["Footprint"] = {"local": local_fp, "ref": ref_fp}

    local_pins = _index_pins_by_key(local_rec["pins"])
    ref_pins = _index_pins_by_key(ref_rec["pins"])

    missing_keys = sorted(set(ref_pins) - set(local_pins))
    extra_keys = sorted(set(local_pins) - set(ref_pins))
    missing_in_local = [_fmt_pin_key(k) for k in missing_keys]
    extra_in_local = [_fmt_pin_key(k) for k in extra_keys]

    changed_pins: list[dict[str, Any]] = []
    for key in sorted(set(local_pins) & set(ref_pins)):
        num, unit, occ = key
        lp, rp = local_pins[key], ref_pins[key]
        diffs: dict[str, Any] = {}
        if lp["name"] != rp["name"]:
            diffs["name"] = {"local": lp["name"], "ref": rp["name"]}
        if lp["etype"] != rp["etype"]:
            diffs["etype"] = {"local": lp["etype"], "ref": rp["etype"]}
        if (lp.get("shape") or "") != (rp.get("shape") or ""):
            diffs["shape"] = {"local": lp.get("shape") or "", "ref": rp.get("shape") or ""}
        if bool(lp.get("hide", False)) != bool(rp.get("hide", False)):
            diffs["hide"] = {"local": bool(lp.get("hide", False)), "ref": bool(rp.get("hide", False))}
        if sorted(lp.get("alternates") or []) != sorted(rp.get("alternates") or []):
            diffs["alternates"] = {"local": lp.get("alternates") or [], "ref": rp.get("alternates") or []}
        if diffs:
            entry: dict[str, Any] = {"pin": num, "unit": unit, **diffs}
            if occ > 0:
                entry["occ"] = occ
            changed_pins.append(entry)

    identical = not (missing_in_local or extra_in_local or changed_pins or property_diffs)
    return {
        "local_file": str(lpath),
        "local_symbol": sym_name,
        "ref_lib_symbol": ref_rec["lib_symbol"],
        "identical": identical,
        "local_pin_count": len(local_pins),
        "ref_pin_count": len(ref_pins),
        "property_diffs": property_diffs,
        "missing_in_local": missing_in_local,
        "extra_in_local": extra_in_local,
        "changed_pins": changed_pins,
    }


# ---------------------------------------------------------------------------
# Self-Test (Zero Host KiCad Dependency)
# ---------------------------------------------------------------------------


def self_test() -> dict[str, Any]:
    synth_lib = """(kicad_symbol_lib (version 20241209) (generator "synthetic")
  (symbol "MCU_SYNTH_16x"
    (property "Reference" "U")
    (property "Value" "MCU_SYNTH_16x")
    (property "Footprint" "Package_DFN_QFN:QFN-16_4x4mm")
    (property "Description" "Generic synthetic 16-pin controller")
    (property "ki_fp_filters" "QFN*16*4x4*")
    (symbol "MCU_SYNTH_16x_1_1"
      (pin power_in line (at -7.62 2.54 0) (length 2.54) (name "VDD") (number "1"))
      (pin power_in line (at -7.62 -2.54 0) (length 2.54) (name "GND") (number "2"))
      (pin bidirectional line (at 7.62 2.54 180) (length 2.54) (name "PA0") (number "3")
        (alternate "SPI_SCK" output line)
        (alternate "ADC_IN0" input line)
      )
      (pin bidirectional line (at 7.62 -2.54 180) (length 2.54) (name "PA1") (number "4")
        (alternate "UART_TX" output line)
      )
    )
  )
  (symbol "MCU_SYNTH_16A" (extends "MCU_SYNTH_16x")
    (property "Value" "MCU_SYNTH_16A")
    (property "Description" "Derived A-variant controller")
  )
)"""
    local_mod = synth_lib.replace('(name "PA1") (number "4")', '(name "PA1_WRONG") (number "4")')

    with tempfile.TemporaryDirectory(prefix="pcbkit_cache_test_") as td:
        tmp = Path(td)
        share_dir = tmp / "kicad-share"
        (share_dir / "symbols").mkdir(parents=True)
        (share_dir / "symbols" / "MCU_Synthetic.kicad_sym").write_text(synth_lib, encoding="utf-8")

        db_path = tmp / INDEX_FILENAME
        idx = build_index(share_dir, db_path=db_path, force=True)
        assert idx["symbol_count"] == 2
        assert idx["pin_count"] == 8  # 4 pins on parent + 4 inherited pins on child

        # Wildcard query: MCU_SYNTH_16B should match MCU_SYNTH_16x via 'x' wildcard!
        hits = query_variants("MCU_SYNTH_16B", db_path=db_path)
        assert any(h["name"] == "MCU_SYNTH_16x" for h in hits), f"Wildcard match failed: {hits}"

        # Show derived symbol (inherited pins + alternates) <= 60 lines
        shown = show_symbol("MCU_Synthetic:MCU_SYNTH_16A", db_path=db_path)
        assert shown["pin_count"] == 4
        assert len(shown["table"].splitlines()) <= 60
        assert "SPI_SCK(output)" in shown["table"]

        # Diff local modified symbol against canonical index (pin name, Footprint, hide, shape, duplicate pin)
        local_file = tmp / "project_local.kicad_sym"
        local_file.write_text(local_mod, encoding="utf-8")
        diff = diff_local_symbol(local_file, "MCU_SYNTH_16x", ref_lib_symbol="MCU_Synthetic:MCU_SYNTH_16x", db_path=db_path)
        assert diff["identical"] is False
        assert len(diff["changed_pins"]) == 1 and diff["changed_pins"][0]["pin"] == "4"

        # Footprint change detected
        local_fp = tmp / "local_fp.kicad_sym"
        local_fp.write_text(
            synth_lib.replace("Package_DFN_QFN:QFN-16_4x4mm", "Package_SO:SOIC-8"),
            encoding="utf-8",
        )
        d_fp = diff_local_symbol(local_fp, "MCU_SYNTH_16x", ref_lib_symbol="MCU_Synthetic:MCU_SYNTH_16x", db_path=db_path)
        assert d_fp["identical"] is False and "Footprint" in d_fp["property_diffs"]

        # Hidden power pin + shape change detected
        local_hide = tmp / "local_hide.kicad_sym"
        local_hide.write_text(
            synth_lib.replace('(pin power_in line (at -7.62 2.54 0) (length 2.54) (name "VDD")', '(pin power_in inverted (at -7.62 2.54 0) (length 2.54) (hide yes) (name "VDD")'),
            encoding="utf-8",
        )
        d_hide = diff_local_symbol(local_hide, "MCU_SYNTH_16x", ref_lib_symbol="MCU_Synthetic:MCU_SYNTH_16x", db_path=db_path)
        assert d_hide["identical"] is False
        assert any(cp["pin"] == "1" and "hide" in cp and "shape" in cp for cp in d_hide["changed_pins"])

        # Duplicate same-number pin added in local symbol detected
        local_dup = tmp / "local_dup.kicad_sym"
        local_dup.write_text(
            synth_lib.replace(
                '(pin power_in line (at -7.62 2.54 0) (length 2.54) (name "VDD") (number "1"))',
                '(pin power_in line (at -7.62 2.54 0) (length 2.54) (name "VDD") (number "1"))\n      (pin power_in line (at -7.62 0 0) (length 2.54) (name "VDD_DUP") (number "1"))',
            ),
            encoding="utf-8",
        )
        d_dup = diff_local_symbol(local_dup, "MCU_SYNTH_16x", ref_lib_symbol="MCU_Synthetic:MCU_SYNTH_16x", db_path=db_path)
        assert d_dup["identical"] is False and len(d_dup["extra_in_local"]) == 1

        # Cache hit when unchanged, invalidation when library file is edited!
        idx_hit = build_index(share_dir, db_path=db_path, force=False)
        assert idx_hit["status"] == "CACHED"
        sym_file = share_dir / "symbols" / "MCU_Synthetic.kicad_sym"
        sym_file.write_text(synth_lib + "\n; edited\n", encoding="utf-8")
        idx_rebuilt = build_index(share_dir, db_path=db_path, force=False)
        assert idx_rebuilt["status"] == "INDEXED"

        # Numeric version sort: 10 > 9
        assert sorted([Path("9"), Path("10")], key=_ver_sort_key, reverse=True)[0].name == "10"

        # Corrupt SQLite DB -> clean FileNotFoundError (never raw sqlite3.DatabaseError)
        corrupt_db = tmp / "corrupt.sqlite"
        corrupt_db.write_bytes(b"NOT A SQLITE FILE")
        try:
            query_variants("MCU_SYNTH_16B", db_path=corrupt_db)
            raise AssertionError("Expected FileNotFoundError on corrupt SQLite DB")
        except FileNotFoundError:
            pass

    return {
        "module": "core.pcbkit.kicad_cache",
        "self_test": "PASS",
        "checks": [
            "sqlite_index_build_with_extends",
            "kicad_wildcard_x_query_variants",
            "show_symbol_concise_table_and_alternates",
            "diff_local_symbol_pin_footprint_hide_shape_dup",
            "lib_fingerprint_invalidation_and_numeric_ver_sort",
            "corrupt_sqlite_clean_error",
        ],
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="KiCad shared library cache & SQLite symbol index")
    ap.add_argument("--self-test", action="store_true", help="Run synthetic unit self-test")
    sub = ap.add_subparsers(dest="cmd")

    sub.add_parser("status", help="Show cache status")
    p_sync = sub.add_parser("sync", help="Discover/extract KiCad share and build SQLite index")
    p_sync.add_argument("--ver", default=None)
    p_sync.add_argument("--force", action="store_true")

    p_var = sub.add_parser("variants", help="Query symbol variants matching MPN")
    p_var.add_argument("mpn")
    p_var.add_argument("--db", default=None)
    p_var.add_argument("--limit", type=int, default=25)

    p_show = sub.add_parser("show-symbol", help="Show concise <=60-line symbol pin table")
    p_show.add_argument("lib_symbol")
    p_show.add_argument("--db", default=None)
    p_show.add_argument("--json", action="store_true")

    p_diff = sub.add_parser("diff-symbol", help="Diff local .kicad_sym symbol against cache")
    p_diff.add_argument("local_sym_path")
    p_diff.add_argument("sym_name")
    p_diff.add_argument("--ref", default=None)
    p_diff.add_argument("--db", default=None)

    args = ap.parse_args()
    if args.self_test:
        print(json.dumps(self_test(), indent=2))
        sys.exit(0)
    if args.cmd == "status":
        print(json.dumps(find_existing_cache(), indent=2))
        sys.exit(0)
    if args.cmd == "sync":
        res = sync_cache(ver=args.ver, force=args.force)
        print(json.dumps(res, indent=2))
        sys.exit(0 if res.get("available") else 1)
    if args.cmd == "variants":
        print(json.dumps(query_variants(args.mpn, db_path=args.db, limit=args.limit), indent=2))
        sys.exit(0)
    if args.cmd == "show-symbol":
        res = show_symbol(args.lib_symbol, db_path=args.db)
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(res["table"])
        sys.exit(0)
    if args.cmd == "diff-symbol":
        print(json.dumps(diff_local_symbol(args.local_sym_path, args.sym_name, ref_lib_symbol=args.ref, db_path=args.db), indent=2))
        sys.exit(0)
    ap.print_help()


if __name__ == "__main__":
    main()

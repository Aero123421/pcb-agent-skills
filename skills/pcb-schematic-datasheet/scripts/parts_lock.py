#!/usr/bin/env python3
"""Single-source-of-truth parts lock validator (`parts.lock.json`) for 0->1 PCB authoring (v7.0.0).

Validates component lock entries BEFORE schematic/PCB generation to prevent the most expensive
0->1 hardware failures:
  1. Symbol vs footprint pin-number & pin-count mismatch, plus package span / body width checks.
  2. MPN suffix / symbol variant mismatch (`MPN_SYMBOL_VARIANT_MISMATCH`) and undocumented local
     symbol mutations vs official library (`LOCAL_SYMBOL_DIVERGES_FROM_LIBRARY`).
  3. Peripheral alternate function (AF) verification against symbol `(alternate ...)` entries,
     pin name tokens, datasheet AF tables, and optional `--firmware-pinout <csv>`
     (`PIN_FUNCTION_NOT_AVAILABLE`, reporting which pins DO carry the function).
  4. Connector PCB thickness & THT/hybrid tail protrusion check (`CONNECTOR_PCB_THICKNESS_MISMATCH`,
     exit 3 or exit 6 `EXTERNAL_CONFIRMATION` when `custom_process_approval: true`).
  5. Netlist/schematic auto-computed output capacitance (`OUTPUT_CAP_OUT_OF_RANGE`,
     `DECLARED_CAP_MISMATCH` if self-reported `net_total_cap_uf` differs by >5%).
  6. Isolation barrier withstand rating verification (`ISOLATION_RATING_INSUFFICIENT` exit 3,
     `ISOLATION_RATING_UNVERIFIED` exit 4 with `blocking_scope: "part"`).
  7. LCSC/JLCPCB catalog lookup, Economic-incompatible 0201/01005 passives, capacitor derating
     and dielectric checks, and optional KiCad 10 `.kicad_symdir/` packing.

Semantic exit codes:
    0 = PASS (all lock entries valid, pin-matched, AF-verified, derated, and rated)
    1 = TOOL_MISSING_FAIL_CLOSED (requested `--pack-symbols` without `kicad-sym-pack`)
    3 = DESIGN_VIOLATION (pin/pad/variant/AF/thickness/cap/isolation/derating violation)
    4 = VALIDATION_INCOMPLETE (malformed lock JSON, missing files, unverified isolation/thickness)
    6 = EXTERNAL_CONFIRMATION (connector thickness override with `custom_process_approval: true`)
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any


EXAMPLE_SPEC = r"""{
  "_example_template": true,
  "assembly_tier": "economic",
  "board_thickness_mm": 1.6,
  "isolation_barriers": [
    {
      "name": "HV_PRIMARY_SEC",
      "required_withstand_vrms": 2500,
      "straddling_refs": ["U_ISO1"]
    }
  ],
  "parts": [
    {
      "ref": "C1",
      "mpn": "MLCC-100N-16V",
      "package": "0603",
      "category": "capacitor",
      "working_voltage_v": 3.3,
      "rated_voltage_v": 16,
      "dielectric": "X7R"
    },
    {
      "ref": "U1",
      "mpn": "GENERIC-MCU-48",
      "package": "LQFP-48",
      "symbol": "MCU_Generic:GENERIC_MCU_48",
      "symbol_file": "symbols/project.kicad_sym",
      "footprint_file": "footprints/LQFP-48.kicad_mod",
      "required_pin_functions": {"12": "I2C1_SCL"}
    },
    {
      "ref": "J1",
      "mpn": "GENERIC-CONN-THT",
      "category": "connector",
      "mount_style": "tht",
      "recommended_pcb_thickness_mm": [1.2, 2.0],
      "tht_tail_length_mm": 2.3
    },
    {
      "ref": "U_REG",
      "mpn": "GENERIC-LDO-3V3",
      "output_pin": "5",
      "output_net": "+3V3",
      "output_cap_uf_range": [1.0, 22.0]
    },
    {
      "ref": "U_ISO1",
      "mpn": "GENERIC-ISO-2K5",
      "isolation_withstand_vrms": 2500
    }
  ]
}"""


def _has_example_template_flag(obj: Any) -> bool:
    if isinstance(obj, dict):
        if obj.get("_example_template") is True:
            return True
        return any(_has_example_template_flag(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_has_example_template_flag(v) for v in obj)
    return False


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _report_json(report: dict[str, Any], exit_code: int) -> str:
    """Serialize a CLI report, preserving the gate's native result fields."""
    report = dict(report)
    report["tool_sha256"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    report["exit_code"] = exit_code
    report.setdefault("status", report.get("self_test", "ERROR" if exit_code else "PASS"))
    report.setdefault("sch_sha256", None)
    report.setdefault("pcb_sha256", None)
    report.setdefault("blocking_scope", "none" if exit_code == 0 else "part")
    findings = report.setdefault(
        "findings",
        report.get("violations", []) + report.get("incomplete", []) + report.get("external_confirmations", []),
    )
    if not findings and (exit_code or report.get("error")):
        findings = [
            {
                "code": report.get("reason", report.get("code", report["status"])),
                "detail": report.get("error") or report.get("detail") or report["status"],
            }
        ]
        report["findings"] = findings
    report.setdefault("summary", {"finding_count": len(findings)})
    return json.dumps(report, indent=2)


EXIT_PASS = 0
EXIT_TOOL_MISSING = 1
EXIT_DESIGN_VIOLATION = 3
EXIT_VALIDATION_INCOMPLETE = 4
EXIT_EXTERNAL_CONFIRMATION = 6

FORBIDDEN_ECONOMIC_PACKAGES = {"0201", "01005", "008004"}
LOSSY_DIELECTRICS = {"Y5V", "Z5U", "Y5U"}
PRECISION_CAP_ROLES = {"timing", "oscillator", "rf", "filter", "pll", "crystal"}

VALID_MOUNT_STYLES = {"tht", "hybrid", "smt", "press_fit"}
GND_NET_RE = re.compile(
    r"^(?:GND|AGND|DGND|PGND|SGND|GNDA|GNDD|GNDREF|GNDPWR|VSS|VSSA|VSSD|COM|0V|RTN|RETURN)(?:[_0-9A-Z]*)$",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Minimal iterative S-expression parser for KiCad .kicad_sym / .kicad_mod / .kicad_sch / .kicad_pcb
# ---------------------------------------------------------------------------

def parse_sexpr(text: str) -> list[Any]:
    tokens: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c in " \t\r\n":
            i += 1
        elif c in "()":
            tokens.append(c)
            i += 1
        elif c == '"':
            j = i + 1
            buf = []
            while j < n:
                ch = text[j]
                if ch == "\\" and j + 1 < n:
                    buf.append(text[j + 1])
                    j += 2
                elif ch == '"':
                    j += 1
                    break
                else:
                    buf.append(ch)
                    j += 1
            tokens.append('"' + "".join(buf) + '"')
            i = j
        else:
            j = i
            while j < n and text[j] not in " \t\r\n()":
                j += 1
            tokens.append(text[i:j])
            i = j

    root: list[Any] = []
    stack: list[list[Any]] = [root]
    for tok in tokens:
        if tok == "(":
            node: list[Any] = []
            stack[-1].append(node)
            stack.append(node)
        elif tok == ")":
            if len(stack) > 1:
                stack.pop()
        else:
            if tok.startswith('"') and tok.endswith('"') and len(tok) >= 2:
                stack[-1].append(tok[1:-1])
            else:
                stack[-1].append(tok)
    return root


def _collect_pins_and_alternates_from_symbol_node(sym_node: list[Any]) -> tuple[dict[str, str], dict[str, set[str]]]:
    """Return ({pin_number: pin_name}, {pin_number: set[alternate_name]}) across all units in a symbol node."""
    pins: dict[str, str] = {}
    alternates: dict[str, set[str]] = {}
    stack = list(sym_node[2:])
    while stack:
        item = stack.pop()
        if not isinstance(item, list) or not item:
            continue
        head = item[0]
        if head == "pin":
            pnum = ""
            pname = ""
            pin_alts: set[str] = set()
            for child in item[1:]:
                if isinstance(child, list) and len(child) >= 2:
                    if child[0] == "number":
                        pnum = str(child[1]).strip()
                    elif child[0] == "name":
                        pname = str(child[1]).strip()
                    elif child[0] == "alternate":
                        alt_name = str(child[1]).strip()
                        if alt_name:
                            pin_alts.add(alt_name)
            if pnum:
                pins[pnum] = pname
                if pin_alts:
                    alternates.setdefault(pnum, set()).update(pin_alts)
        elif head == "symbol":
            stack.extend(item[2:])
    return pins, alternates


def _collect_pins_from_symbol_node(sym_node: list[Any]) -> dict[str, str]:
    pins, _ = _collect_pins_and_alternates_from_symbol_node(sym_node)
    return pins


def _parse_symbol_library_file(sym_file: Path) -> tuple[dict[str, list[Any]] | None, dict[str, str], str | None]:
    if not sym_file.is_file():
        return None, {}, f"Symbol library file not found: {sym_file}"
    try:
        tree = parse_sexpr(sym_file.read_text(encoding="utf-8", errors="replace"))
    except Exception as exc:
        return None, {}, f"Failed to parse symbol file {sym_file}: {exc}"

    sym_nodes: dict[str, list[Any]] = {}
    extends_map: dict[str, str] = {}
    for top in tree:
        if not isinstance(top, list) or not top or top[0] != "kicad_symbol_lib":
            continue
        for child in top[1:]:
            if isinstance(child, list) and len(child) >= 2 and child[0] == "symbol":
                sname = str(child[1])
                sym_nodes[sname] = child
                for sub in child[2:]:
                    if isinstance(sub, list) and len(sub) >= 2 and sub[0] == "extends":
                        extends_map[sname] = str(sub[1])
    return sym_nodes, extends_map, None


def _resolve_symbol_in_nodes(
    sym_nodes: dict[str, list[Any]],
    extends_map: dict[str, str],
    symbol_name: str,
    sym_file: Path,
) -> tuple[str | None, dict[str, str] | None, dict[str, set[str]], str | None]:
    target = symbol_name
    if target not in sym_nodes and ":" in target:
        short = target.split(":", 1)[1]
        if short in sym_nodes:
            target = short
    if target not in sym_nodes:
        for k in sym_nodes:
            if k.endswith(":" + target):
                target = k
                break
    if target not in sym_nodes:
        return None, None, {}, f"Symbol '{symbol_name}' not found in {sym_file}"

    visited: set[str] = set()
    cur: str | None = target
    chain: list[str] = []
    while cur is not None:
        if cur in visited:
            return None, None, {}, f"Cyclic (extends ...) chain detected for symbol '{symbol_name}'"
        visited.add(cur)
        if cur not in sym_nodes:
            return None, None, {}, f"Parent symbol '{cur}' referenced by (extends ...) not found in {sym_file}"
        chain.append(cur)
        cur = extends_map.get(cur)

    pins: dict[str, str] = {}
    alts: dict[str, set[str]] = {}
    for sname in reversed(chain):
        p, a = _collect_pins_and_alternates_from_symbol_node(sym_nodes[sname])
        pins.update(p)
        for pnum, aset in a.items():
            alts.setdefault(pnum, set()).update(aset)
    return target, pins, alts, None


def extract_symbol_pin_map_and_alternates(
    sym_file: Path, symbol_name: str
) -> tuple[dict[str, str] | None, dict[str, set[str]], list[str], str | None]:
    """Return (pin_map, pin_alternates, all_symbol_names_in_lib, error)."""
    sym_nodes, extends_map, err = _parse_symbol_library_file(sym_file)
    if err or sym_nodes is None:
        return None, {}, [], err
    _, pins, alts, rerr = _resolve_symbol_in_nodes(sym_nodes, extends_map, symbol_name, sym_file)
    if rerr is not None or pins is None:
        return None, {}, list(sym_nodes.keys()), rerr
    return pins, alts, list(sym_nodes.keys()), None


def extract_symbol_pin_map(sym_file: Path, symbol_name: str) -> tuple[dict[str, str] | None, str | None]:
    """Extract {pin_number: pin_name} for `symbol_name` in `.kicad_sym`, resolving `(extends ...)`."""
    pins, _, _, err = extract_symbol_pin_map_and_alternates(sym_file, symbol_name)
    return pins, err


def extract_symbol_pins(sym_file: Path, symbol_name: str) -> tuple[set[str] | None, str | None]:
    pmap, err = extract_symbol_pin_map(sym_file, symbol_name)
    if err is not None or pmap is None:
        return None, err
    return set(pmap.keys()), None


def extract_footprint_geometry(fp_file: Path) -> tuple[set[str] | None, int, dict[str, float | None], str | None]:
    """Return (unique_numbered_pads, unnumbered_mechanical_pad_count, geom_metrics, error)."""
    if not fp_file.is_file():
        return None, 0, {}, f"Footprint file not found: {fp_file}"
    try:
        tree = parse_sexpr(fp_file.read_text(encoding="utf-8", errors="replace"))
    except Exception as exc:
        return None, 0, {}, f"Failed to parse footprint {fp_file}: {exc}"

    numbered: set[str] = set()
    unnumbered = 0
    pad_xs: list[float] = []
    pad_ys: list[float] = []
    fab_xs: list[float] = []
    fab_ys: list[float] = []

    for top in tree:
        if not isinstance(top, list) or not top or top[0] not in ("footprint", "module"):
            continue
        for child in top[1:]:
            if not isinstance(child, list) or not child:
                continue
            tag = child[0]
            if tag == "pad" and len(child) >= 2:
                pnum = str(child[1]).strip()
                if pnum:
                    numbered.add(pnum)
                else:
                    unnumbered += 1
                at_x = at_y = 0.0
                pw = ph = 0.0
                for sub in child[2:]:
                    if isinstance(sub, list) and sub:
                        if sub[0] == "at" and len(sub) >= 3:
                            try:
                                at_x, at_y = float(sub[1]), float(sub[2])
                            except ValueError:
                                pass
                        elif sub[0] == "size" and len(sub) >= 3:
                            try:
                                pw, ph = float(sub[1]), float(sub[2])
                            except ValueError:
                                pass
                if pnum:
                    pad_xs.extend([at_x - pw / 2.0, at_x + pw / 2.0])
                    pad_ys.extend([at_y - ph / 2.0, at_y + ph / 2.0])
            elif tag in ("fp_line", "fp_rect"):
                is_fab = False
                pts: list[tuple[float, float]] = []
                for sub in child[1:]:
                    if isinstance(sub, list) and len(sub) >= 2:
                        if sub[0] == "layer" and str(sub[1]).endswith(".Fab"):
                            is_fab = True
                        elif sub[0] in ("start", "end") and len(sub) >= 3:
                            try:
                                pts.append((float(sub[1]), float(sub[2])))
                            except ValueError:
                                pass
                if is_fab:
                    for x, y in pts:
                        fab_xs.append(x)
                        fab_ys.append(y)

    geom: dict[str, float | None] = {
        "pad_span_x_mm": round(max(pad_xs) - min(pad_xs), 3) if pad_xs else None,
        "pad_span_y_mm": round(max(pad_ys) - min(pad_ys), 3) if pad_ys else None,
        "fab_width_mm": round(max(fab_xs) - min(fab_xs), 3) if fab_xs else None,
        "fab_height_mm": round(max(fab_ys) - min(fab_ys), 3) if fab_ys else None,
    }
    return numbered, unnumbered, geom, None


def extract_footprint_pads(fp_file: Path) -> tuple[set[str] | None, int, str | None]:
    numbered, unnumbered, _, err = extract_footprint_geometry(fp_file)
    return numbered, unnumbered, err


def extract_pcb_thickness_mm(pcb_file: Path) -> tuple[float | None, str | None]:
    """Extract board thickness (mm) from a `.kicad_pcb` file's `(general (thickness ...))` or stackup."""
    if not pcb_file.is_file():
        return None, f"PCB file not found: {pcb_file}"
    try:
        tree = parse_sexpr(pcb_file.read_text(encoding="utf-8", errors="replace"))
    except Exception as exc:
        return None, f"Failed to parse PCB file {pcb_file}: {exc}"

    stackup_sum = 0.0
    stackup_layers = 0
    for top in tree:
        if not isinstance(top, list) or not top or top[0] != "kicad_pcb":
            continue
        for child in top[1:]:
            if not isinstance(child, list) or not child:
                continue
            if child[0] == "general":
                for sub in child[1:]:
                    if isinstance(sub, list) and len(sub) >= 2 and sub[0] == "thickness":
                        try:
                            val = float(sub[1])
                            if math.isfinite(val) and val > 0:
                                return val, None
                        except ValueError:
                            pass
            elif child[0] == "setup":
                for sub in child[1:]:
                    if isinstance(sub, list) and sub and sub[0] == "stackup":
                        for lay in sub[1:]:
                            if isinstance(lay, list) and lay and lay[0] == "layer":
                                for lsub in lay[1:]:
                                    if isinstance(lsub, list) and len(lsub) >= 2 and lsub[0] == "thickness":
                                        try:
                                            t = float(lsub[1])
                                            if math.isfinite(t) and t > 0:
                                                stackup_sum += t
                                                stackup_layers += 1
                                        except ValueError:
                                            pass
    if stackup_layers > 0 and stackup_sum > 0:
        return round(stackup_sum, 3), None
    return None, f"No board thickness found in {pcb_file}"


# ---------------------------------------------------------------------------
# v7.0.0 Check (a): MPN suffix / symbol variant matching & local symbol mutation
# ---------------------------------------------------------------------------

def _strip_mpn_packaging_suffix(mpn: str) -> list[str]:
    """Return ordered candidate normalized MPN strings (preserving package/grade codes like T6/T6N)."""
    raw = mpn.strip().upper()
    if not raw:
        return []
    candidates: list[str] = [raw]
    cur = raw

    # Strip slash packaging/RoHS modifiers (/NOPB, /TR, /LF, /PB, /ROHS)
    s1 = re.sub(r"/(?:NOPB|NO_PB|PB|ROHS|LF|TR|REEL|TAPE|TUBE|TRAY|E3|E4|G4)$", "", cur)
    if s1 and s1 != cur:
        candidates.append(s1)
        cur = s1

    # Strip hyphenated tape/reel/packaging suffixes (-TR, -TR7, -TR13, -T&R, -REEL, -TUBE, -TRAY, -CT, -DKR, -T, -R)
    for _ in range(2):
        s2 = re.sub(
            r"[-\s](?:TR|T&R|REEL|TAPE|TUBE|TRAY|CT|DKR|CUT|BULK|ND|LF|PB|NOPB|E3|E4|G4|T|R)(?:\d{1,2}|[1-9]K)?$",
            "",
            cur,
        )
        if s2 and s2 != cur:
            candidates.append(s2)
            cur = s2
        else:
            break

    # Also allow trailing compact 'TR' only if MPN already had >= 6 chars and ends in 'TR' (e.g. ...T6TR -> ...T6)
    if len(cur) >= 7 and cur.endswith("TR") and not cur.endswith("STR"):
        candidates.append(cur[:-2])

    # Deduplicate preserving order
    out: list[str] = []
    for c in candidates:
        if c and c not in out:
            out.append(c)
    return out


def _symbol_pattern_to_regex(sym_short: str) -> tuple[re.Pattern[str], int]:
    """Compile a KiCad symbol naming pattern (with lowercase 'x' wildcards & [..] choices) into a regex.

    Returns (compiled_regex, literal_char_count).
    """
    parts: list[str] = ["^"]
    literal_count = 0
    i = 0
    n = len(sym_short)
    while i < n:
        ch = sym_short[i]
        if ch == "x":
            parts.append("[A-Za-z0-9]")
            i += 1
        elif ch in ("_", "-"):
            parts.append("[-_]?")
            i += 1
        elif ch == "[":
            close = sym_short.find("]", i + 1)
            if close != -1:
                inner = sym_short[i + 1 : close]
                if inner and re.fullmatch(r"[A-Za-z0-9\-]+", inner):
                    parts.append(f"[{inner}]")
                    i = close + 1
                    continue
            parts.append(re.escape(ch))
            i += 1
        else:
            parts.append(re.escape(ch))
            literal_count += 1
            i += 1
    parts.append("$")
    return re.compile("".join(parts), re.IGNORECASE), literal_count


def _symbol_matches_mpn(sym_name: str, mpn_candidates: list[str]) -> tuple[bool, int]:
    """Return (matches, specificity_score) checking if `sym_name` matches any normalized MPN candidate."""
    short = sym_name.split(":", 1)[1] if ":" in sym_name else sym_name
    short = short.strip()
    if not short or not mpn_candidates:
        return False, 0
    rx, lit_cnt = _symbol_pattern_to_regex(short)
    for cand in mpn_candidates:
        if rx.fullmatch(cand):
            return True, lit_cnt
    return False, 0


def _longest_common_prefix_len(a: str, b: str) -> int:
    lim = min(len(a), len(b))
    k = 0
    while k < lim and a[k].upper() == b[k].upper():
        k += 1
    return k


def _discover_kicad_cache_symbol_dirs() -> list[Path]:
    """Discover shared KiCad symbol library directories via pcbkit.kicad_cache and XDG/system paths."""
    dirs: list[Path] = []

    def _add(p: Path | str | None) -> None:
        if not p:
            return
        pp = Path(p)
        if pp.is_dir() and pp not in dirs:
            dirs.append(pp)

    # 1. Try core/pcbkit/kicad_cache.py dynamically (no hardcoded host user paths)
    try:
        core_dir = Path(__file__).resolve().parents[3] / "core"
        if core_dir.is_dir():
            core_str = str(core_dir)
            if core_str not in sys.path:
                sys.path.insert(0, core_str)
            from pcbkit import kicad_cache  # type: ignore[import-not-found]

            discover_fn = getattr(kicad_cache, "discover_kicad_share", None)
            if callable(discover_fn):
                res = discover_fn()
                if isinstance(res, dict):
                    _add(res.get("symbols_dir"))
                    if res.get("share_dir"):
                        _add(Path(str(res["share_dir"])) / "symbols")
                elif isinstance(res, (str, Path)):
                    _add(Path(res) / "symbols")
            find_fn = getattr(kicad_cache, "find_existing_cache", None)
            if callable(find_fn):
                res = find_fn()
                if isinstance(res, dict):
                    _add(res.get("symbols_dir"))
    except Exception:
        pass

    # 2. Explicit env overrides
    for env_key in ("KICAD_SYMBOL_DIR",):
        _add(os.environ.get(env_key, "").strip())
    for env_key in ("KICAD_SHARE_DIR", "KCE_SHARE_DIR"):
        val = os.environ.get(env_key, "").strip()
        if val:
            _add(Path(val) / "symbols")

    # 3. Shared XDG cache directories (sorted numerically descending by version, e.g. 10 > 9)
    xdg_home = Path(os.environ["XDG_CACHE_HOME"]).expanduser() if os.environ.get("XDG_CACHE_HOME") else (Path.home() / ".cache")
    cache_base = xdg_home / "pcb-agent-skills" / "kicad-share"
    if cache_base.is_dir():
        def _ver_key(p: Path) -> tuple[int, str]:
            m = re.match(r"(\d+)", p.name)
            return (int(m.group(1)) if m else -1, p.name)

        for d in sorted(cache_base.iterdir(), key=_ver_key, reverse=True):
            if d.is_dir():
                _add(d / "symbols")

    # 4. Standard system KiCad paths
    for sys_dir in (
        Path("/usr/share/kicad/symbols"),
        Path("/usr/local/share/kicad/symbols"),
        Path("/opt/kicad/share/kicad/symbols"),
        Path("/Applications/KiCad/KiCad.app/Contents/SharedSupport/symbols"),
    ):
        _add(sys_dir)

    return dirs


def _discover_symbol_lib_files(sym_lib_dirs: list[Path]) -> list[Path]:
    """Collect `.kicad_sym` files from user-supplied `--sym-lib-dir` dirs plus auto-discovered KiCad cache."""
    search_dirs: list[Path] = []
    for d in sym_lib_dirs:
        if d.is_dir() and d not in search_dirs:
            search_dirs.append(d)
    for d in _discover_kicad_cache_symbol_dirs():
        if d not in search_dirs:
            search_dirs.append(d)

    files: list[Path] = []
    seen: set[Path] = set()
    for d in search_dirs:
        for f in sorted(d.glob("*.kicad_sym")):
            rf = f.resolve()
            if rf not in seen:
                seen.add(rf)
                files.append(f)
        for sd in sorted(d.glob("*.kicad_symdir")):
            if sd.is_dir():
                for f in sorted(sd.glob("*.kicad_sym")):
                    rf = f.resolve()
                    if rf not in seen:
                        seen.add(rf)
                        files.append(f)
    return files


def _file_contains_any_bytes(path: Path, needles: list[bytes]) -> bool:
    """Fast raw-bytes prefilter to avoid S-expression parsing 200+ unrelated official KiCad libraries."""
    if not needles:
        return True
    try:
        raw = path.read_bytes()
    except OSError:
        return False
    low = raw.lower()
    return any(n in low for n in needles)


def _find_official_symbol_in_dirs(
    sym_name: str,
    local_sym_file: Path | None,
    sym_lib_files: list[Path],
    parsed_cache: dict[Path, tuple[dict[str, list[Any]] | None, dict[str, str]]],
    *,
    mpn: str = "",
) -> tuple[Path | None, dict[str, str] | None, dict[str, set[str]], list[str], str | None]:
    """Find an official reference symbol matching `sym_name` (or `mpn` pattern fallback) in library files.

    Returns (lib_file, official_pins, official_alternates, all_siblings_in_lib, matched_symbol_name).
    """
    local_resolved = local_sym_file.resolve() if (local_sym_file and local_sym_file.is_file()) else None
    lib_prefix = sym_name.split(":", 1)[0] if ":" in sym_name else None
    short_name = sym_name.split(":", 1)[1] if ":" in sym_name else sym_name

    ordered_files = list(sym_lib_files)
    if lib_prefix:
        ordered_files.sort(key=lambda p: (0 if p.stem.lower() == lib_prefix.lower() else 1, p.name))

    exact_needles = [f'(symbol "{short_name}"'.encode("utf-8").lower()]
    if sym_name != short_name:
        exact_needles.append(f'(symbol "{sym_name}"'.encode("utf-8").lower())

    for lf in ordered_files:
        if local_resolved is not None and lf.resolve() == local_resolved:
            continue
        if lf not in parsed_cache:
            if not _file_contains_any_bytes(lf, exact_needles):
                continue
            nodes, ext, err = _parse_symbol_library_file(lf)
            parsed_cache[lf] = (None, {}) if err else (nodes, ext)
        nodes, ext = parsed_cache[lf]
        if not nodes:
            continue
        if sym_name in nodes or short_name in nodes:
            resolved_name, pins, alts, rerr = _resolve_symbol_in_nodes(nodes, ext, sym_name, lf)
            if rerr is None and pins is not None:
                return lf, pins, alts, list(nodes.keys()), resolved_name

    # Fallback: if local symbol was renamed to look like an MPN (not verbatim in official libs),
    # search official libraries for a symbol whose KiCad pattern matches `mpn`!
    mpn_cands = _strip_mpn_packaging_suffix(mpn) if mpn else []
    if mpn_cands and len(mpn_cands[0]) >= 6:
        pfx = re.sub(r"[^A-Za-z0-9]", "", mpn_cands[0])[:6].lower()
        mpn_needles = [pfx.encode("ascii", errors="ignore")] if len(pfx) >= 5 else []
        best_match: tuple[int, Path, dict[str, str], dict[str, set[str]], list[str], str] | None = None
        if mpn_needles:
            for lf in ordered_files:
                if local_resolved is not None and lf.resolve() == local_resolved:
                    continue
                if lf not in parsed_cache:
                    if not _file_contains_any_bytes(lf, mpn_needles):
                        continue
                    nodes, ext, err = _parse_symbol_library_file(lf)
                    parsed_cache[lf] = (None, {}) if err else (nodes, ext)
                nodes, ext = parsed_cache[lf]
                if not nodes:
                    continue
                for sib in nodes:
                    sib_short = sib.split(":", 1)[1] if ":" in sib else sib
                    matched, score = _symbol_matches_mpn(sib_short, mpn_cands)
                    if matched and score >= 5:
                        if best_match is None or score > best_match[0]:
                            _, pins, alts, rerr = _resolve_symbol_in_nodes(nodes, ext, sib, lf)
                            if rerr is None and pins is not None:
                                best_match = (score, lf, pins, alts, list(nodes.keys()), sib)
        if best_match is not None:
            _, lf, pins, alts, sibs, matched_sym = best_match
            return lf, pins, alts, sibs, matched_sym

    return None, None, {}, [], None


def _norm_pin_name_for_diff(name: str) -> str:
    s = name.strip()
    s = re.sub(r"~\{([^}]+)\}", r"~\1", s)
    return s


def _validate_pin_overrides(raw_overrides: Any) -> dict[str, tuple[str, bool]]:
    """Parse `pin_overrides` into {pin_num: (approved_name_norm, evidence_valid)}."""
    out: dict[str, tuple[str, bool]] = {}
    if not isinstance(raw_overrides, list):
        return out
    for item in raw_overrides:
        if not isinstance(item, dict):
            continue
        pnum = str(item.get("pin") or "").strip()
        pname = _norm_pin_name_for_diff(str(item.get("name") or ""))
        ev = item.get("evidence")
        ev_ok = False
        if isinstance(ev, dict):
            sha = str(ev.get("pdf_sha256") or "").strip()
            page = ev.get("page")
            quote = str(ev.get("quote") or "").strip()
            if (
                re.fullmatch(r"[0-9a-fA-F]{64}", sha)
                and isinstance(page, int)
                and not isinstance(page, bool)
                and page >= 1
                and len(quote) >= 3
            ):
                ev_ok = True
        if pnum:
            out[pnum] = (pname, ev_ok)
    return out


# ---------------------------------------------------------------------------
# v7.0.0 Check (b): Firmware pinout CSV & datasheet AF helpers
# ---------------------------------------------------------------------------

def _parse_firmware_pinout_csv(csv_path: Path) -> tuple[dict[str, list[dict[str, str]]] | None, str | None]:
    """Parse `--firmware-pinout <csv>` with columns `ref,pin,gpio,function` or `ref,pin,net,function`."""
    if not csv_path.is_file():
        return None, f"Firmware pinout CSV not found: {csv_path}"
    try:
        text = csv_path.read_text(encoding="utf-8-sig", errors="replace")
        reader = csv.DictReader(text.splitlines())
        if not reader.fieldnames:
            return None, f"Firmware pinout CSV '{csv_path}' has no header row."
        norm_fields = {f.strip().lower(): f for f in reader.fieldnames if f}
        if "ref" not in norm_fields or "pin" not in norm_fields or "function" not in norm_fields:
            return None, (
                f"Firmware pinout CSV '{csv_path}' must contain columns 'ref', 'pin', and 'function' "
                f"(found: {reader.fieldnames})."
            )
        by_ref: dict[str, list[dict[str, str]]] = {}
        for row in reader:
            ref = str(row.get(norm_fields["ref"]) or "").strip()
            pin = str(row.get(norm_fields["pin"]) or "").strip()
            fn = str(row.get(norm_fields["function"]) or "").strip()
            gpio = str(row.get(norm_fields.get("gpio", ""), "") or "").strip()
            net = str(row.get(norm_fields.get("net", ""), "") or "").strip()
            if not ref or not pin or not fn:
                continue
            by_ref.setdefault(ref, []).append({"pin": pin, "function": fn, "gpio": gpio, "net": net})
        return by_ref, None
    except Exception as exc:
        return None, f"Failed to parse firmware pinout CSV '{csv_path}': {exc}"


def _is_valid_sha256_hex(val: Any) -> bool:
    if not isinstance(val, str):
        return False
    s = val.strip().lower()
    return bool(re.fullmatch(r"[0-9a-f]{64}", s)) and len(set(s)) >= 8


def _load_datasheet_facts_json(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    if not path.is_file():
        return None, f"datasheet_facts_file not found: {path}"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None, f"datasheet_facts_file '{path}' must contain a JSON object"
    except Exception as exc:
        return None, f"Failed to parse datasheet_facts_file '{path}': {exc}"

    tool_sha = data.get("tool_sha256")
    src_sha = data.get("source_sha256") or data.get("pdf_sha256")
    if not _is_valid_sha256_hex(tool_sha) or not _is_valid_sha256_hex(src_sha):
        return None, (
            f"datasheet_facts_file '{path}' lacks valid tool_sha256/source_sha256 provenance "
            "(regenerate via extract_datasheet_facts.py; hand-written facts JSON is rejected)."
        )

    sibling_extractor = Path(__file__).resolve().with_name("extract_datasheet_facts.py")
    if sibling_extractor.is_file():
        expected_tool_sha = _sha256_file(sibling_extractor)
        if str(tool_sha).strip().lower() != expected_tool_sha.lower():
            return None, (
                f"datasheet_facts_file '{path}' tool_sha256 ({tool_sha}) does not match "
                f"extract_datasheet_facts.py ({expected_tool_sha}); regenerate facts file."
            )

    raw_src = data.get("source")
    if isinstance(raw_src, str) and raw_src.strip():
        src_p = Path(raw_src.strip())
        if not src_p.is_absolute():
            src_p = path.parent / src_p
        if src_p.is_file():
            actual_src_sha = _sha256_file(src_p)
            if actual_src_sha.lower() != str(src_sha).strip().lower():
                return None, (
                    f"datasheet_facts_file '{path}' source_sha256 does not match '{src_p.name}' on disk."
                )

    return data, None


def _extract_af_table_from_datasheet_facts(ds_data: dict[str, Any]) -> dict[str, set[str]]:
    """Extract {pin_or_gpio_upper: set[function_tokens]} from datasheet facts JSON."""
    out: dict[str, set[str]] = {}
    candidates = [
        ds_data.get("alternate_functions"),
        ds_data.get("pin_alternate_functions"),
        (ds_data.get("facts") or {}).get("alternate_functions") if isinstance(ds_data.get("facts"), dict) else None,
        (
            ((ds_data.get("facts") or {}).get("pin_configuration") or {}).get("alternate_functions")
            if isinstance(ds_data.get("facts"), dict)
            else None
        ),
    ]
    for tbl in candidates:
        if not isinstance(tbl, dict):
            continue
        for k, v in tbl.items():
            key = str(k).strip().upper()
            if not key:
                continue
            vals = v if isinstance(v, list) else [v]
            for fn in vals:
                if fn is not None:
                    out.setdefault(key, set()).update(_canonical_pin_tokens(str(fn)))
    return out


# ---------------------------------------------------------------------------
# v7.0.0 Check (d): Netlist & KiCad schematic connectivity + capacitance parser
# ---------------------------------------------------------------------------

def _value_has_dnp_token(raw_val: str, *, include_open_nc: bool = False) -> bool:
    """Detect explicit DNP/NF tokens without mistaking capacitance units like '100 nF' for NF."""
    s_ws = re.sub(r"\s+", " ", raw_val.strip())
    if not s_ws:
        return False
    if include_open_nc:
        return bool(re.search(r"(?<![\d.] )(?<![\d.])\b(?:DNP|DNI|NF|NC|OPEN|NM)\b", s_ws, re.IGNORECASE))
    return bool(re.search(r"(?<![\d.] )(?<![\d.])\b(?:DNP|DNI|NF|NM)\b", s_ws, re.IGNORECASE))


def _parse_capacitance_uf(raw_val: str) -> float | None:
    """Parse component value strings like '10uF', '4u7', '100 nF 25V X7R', '22pF', '1mF' into microfarads."""
    s = raw_val.strip()
    if not s:
        return None
    # Reject explicit DNP / open tokens (anchored so '100 nF' is NEVER matched as NF!)
    if _value_has_dnp_token(s, include_open_nc=True):
        return None
    # Normalize micro sign
    s_norm = s.replace("µ", "u").replace("μ", "u")
    # Case 1: IEC shorthand e.g. 4u7, 2n2, 4p7, 1m5
    m_iec = re.search(r"(?<![A-Za-z0-9.])(\d+)([pnum])(\d+)(?![A-Za-z0-9])", s_norm, re.IGNORECASE)
    if m_iec:
        val = float(f"{m_iec.group(1)}.{m_iec.group(3)}")
        unit = m_iec.group(2).lower()
        mult = {"p": 1e-6, "n": 1e-3, "u": 1.0, "m": 1e3}[unit]
        return val * mult
    # Case 2: Standard value + unit e.g. 10 uF, 100nF, 0.1u, 22pF, 1000p, 1mF, 0.01F
    m_std = re.search(
        r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(pF|nF|uF|mF|p|n|u|F)(?![A-Za-z0-9])",
        s_norm,
        re.IGNORECASE,
    )
    if m_std:
        val = float(m_std.group(1))
        unit = m_std.group(2).lower()
        mult_map = {
            "pf": 1e-6,
            "p": 1e-6,
            "nf": 1e-3,
            "n": 1e-3,
            "uf": 1.0,
            "u": 1.0,
            "mf": 1e3,
            "f": 1e6,
        }
        return val * mult_map[unit]
    return None


def _parse_kicad_xml_netlist(xml_path: Path) -> tuple[dict[str, dict[str, Any]] | None, dict[str, list[tuple[str, str]]] | None, str | None]:
    """Parse KiCad XML netlist into (components_by_ref, nets_by_name, error)."""
    if not xml_path.is_file():
        return None, None, f"Netlist XML file not found: {xml_path}"
    try:
        root = ET.parse(xml_path).getroot()
    except Exception as exc:
        return None, None, f"Failed to parse netlist XML '{xml_path}': {exc}"

    components: dict[str, dict[str, Any]] = {}
    for comp in root.findall(".//components/comp"):
        ref = (comp.attrib.get("ref") or "").strip()
        if not ref:
            continue
        val_el = comp.find("value")
        val = (val_el.text or "").strip() if val_el is not None else ""
        ls = comp.find("libsource")
        lib_part = ""
        if ls is not None:
            lib = ls.attrib.get("lib", "")
            part = ls.attrib.get("part", "")
            lib_part = f"{lib}:{part}" if lib else part
        dnp = False
        for prop in comp.findall("property"):
            pn = (prop.attrib.get("name") or "").strip().lower()
            pv = (prop.attrib.get("value") or "").strip().lower()
            if pn == "dnp" and pv not in ("", "0", "false", "no"):
                dnp = True
        for fld in comp.findall(".//fields/field"):
            fn = (fld.attrib.get("name") or "").strip().lower()
            fv = (fld.text or "").strip().lower()
            if fn in ("dnp", "do not populate", "populate") and (
                (fn != "populate" and fv not in ("", "0", "false", "no"))
                or (fn == "populate" and fv in ("0", "false", "no", "dnp"))
            ):
                dnp = True
        if comp.find("dnp") is not None:
            dnp = True
        if _value_has_dnp_token(val, include_open_nc=False):
            dnp = True
        components[ref] = {"value": val, "dnp": dnp, "lib_part": lib_part}

    nets: dict[str, list[tuple[str, str]]] = {}
    for net in root.findall(".//nets/net"):
        nname = (net.attrib.get("name") or "").strip()
        if not nname:
            continue
        nodes: list[tuple[str, str]] = []
        for nd in net.findall("node"):
            r = (nd.attrib.get("ref") or "").strip()
            p = (nd.attrib.get("pin") or "").strip()
            if r and p:
                nodes.append((r, p))
        nets[nname] = nodes

    return components, nets, None


def _parse_kicad_schematic_connectivity(
    sch_path: Path,
) -> tuple[dict[str, dict[str, Any]] | None, dict[str, list[tuple[str, str]]] | None, str | None]:
    """Pure-stdlib KiCad `.kicad_sch` netlist connectivity tracer (with optional kicad-cli fallback for multi-sheet)."""
    if not sch_path.is_file():
        return None, None, f"Schematic file not found: {sch_path}"
    try:
        raw_text = sch_path.read_text(encoding="utf-8", errors="replace")
        tree = parse_sexpr(raw_text)
    except Exception as exc:
        return None, None, f"Failed to parse schematic '{sch_path}': {exc}"

    sch_root: list[Any] | None = None
    for top in tree:
        if isinstance(top, list) and top and top[0] == "kicad_sch":
            sch_root = top
            break
    if sch_root is None:
        return None, None, f"Not a valid KiCad schematic (missing kicad_sch root): {sch_path}"

    # Always prefer authoritative kicad-cli XML netlist when available (eliminates flat-tracer limitations)
    has_sheets = any(isinstance(c, list) and c and c[0] == "sheet" for c in sch_root[1:])
    kcli = os.environ.get("PCB_KICAD_CLI") or shutil.which("kicad-cli") or shutil.which("kicad10-cli")
    kcli_err: str | None = None
    if kcli:
        with tempfile.TemporaryDirectory(prefix="parts_lock_net_") as td:
            xml_out = Path(td) / "netlist.xml"
            try:
                proc = subprocess.run(
                    [kcli, "sch", "export", "netlist", "--format", "kicadxml", "--output", str(xml_out), str(sch_path)],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=60,
                )
                if proc.returncode == 0 and xml_out.is_file():
                    nc, pn, nerr = _parse_kicad_xml_netlist(xml_out)
                    if nerr is None and nc is not None and pn is not None:
                        return nc, pn, None
                    kcli_err = nerr
                else:
                    kcli_err = (proc.stderr or proc.stdout or f"rc={proc.returncode}").strip()[:200]
            except (subprocess.TimeoutExpired, OSError) as exc:
                kcli_err = str(exc)

    if has_sheets:
        return None, None, (
            f"Hierarchical schematic '{sch_path.name}' requires kicad-cli XML netlist export, "
            f"which is unavailable or failed ({kcli_err or 'kicad-cli not found'}); refusing incomplete root-only trace."
        )

    # Parse lib_symbols: {lib_id: {"is_power": bool, "units": {unit_int: [(pin_num, px, py)]}}}
    lib_defs: dict[str, dict[str, Any]] = {}
    for child in sch_root[1:]:
        if isinstance(child, list) and child and child[0] == "lib_symbols":
            for sym in child[1:]:
                if not isinstance(sym, list) or len(sym) < 2 or sym[0] != "symbol":
                    continue
                lid = str(sym[1])
                is_power = any(isinstance(s, list) and s and s[0] == "power" for s in sym[2:])
                units: dict[int, list[tuple[str, float, float]]] = {}

                def _walk_sym(node: list[Any], cur_unit: int) -> None:
                    for sub in node[2:]:
                        if not isinstance(sub, list) or not sub:
                            continue
                        if sub[0] == "symbol" and len(sub) >= 2:
                            sub_name = str(sub[1])
                            m_u = re.search(r"_(\d+)_\d+$", sub_name)
                            u_num = int(m_u.group(1)) if m_u else cur_unit
                            _walk_sym(sub, u_num)
                        elif sub[0] == "pin":
                            px = py = 0.0
                            pnum = ""
                            for psub in sub[1:]:
                                if isinstance(psub, list) and len(psub) >= 2:
                                    if psub[0] == "at" and len(psub) >= 3:
                                        try:
                                            px, py = float(psub[1]), float(psub[2])
                                        except ValueError:
                                            pass
                                    elif psub[0] == "number":
                                        pnum = str(psub[1]).strip()
                            if pnum:
                                units.setdefault(cur_unit, []).append((pnum, px, py))

                _walk_sym(sym, 0)
                lib_defs[lid] = {"is_power": is_power, "units": units}

    def _qpt(x: float, y: float) -> tuple[int, int]:
        return (int(round(x * 100.0)), int(round(y * 100.0)))

    # Union-find over schematic nodes (quantized points and named nets)
    parent: dict[Any, Any] = {}

    def _find(x: Any) -> Any:
        while parent.get(x, x) != x:
            parent[x] = parent.get(parent[x], parent[x])
            x = parent[x]
        return x

    def _union(a: Any, b: Any) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            parent[rb] = ra

    wires: list[tuple[tuple[int, int], tuple[int, int]]] = []
    all_pts: set[tuple[int, int]] = set()
    labels_at_pt: list[tuple[tuple[int, int], str]] = []
    components: dict[str, dict[str, Any]] = {}
    pin_locations: list[tuple[tuple[int, int], str, str]] = []

    for child in sch_root[1:]:
        if not isinstance(child, list) or not child:
            continue
        tag = child[0]
        if tag == "wire":
            pts: list[tuple[int, int]] = []
            for sub in child[1:]:
                if isinstance(sub, list) and sub and sub[0] == "pts":
                    for pt in sub[1:]:
                        if isinstance(pt, list) and len(pt) >= 3 and pt[0] == "xy":
                            try:
                                qp = _qpt(float(pt[1]), float(pt[2]))
                                pts.append(qp)
                                all_pts.add(qp)
                            except ValueError:
                                pass
            for i in range(len(pts) - 1):
                wires.append((pts[i], pts[i + 1]))
                _union(pts[i], pts[i + 1])
        elif tag in ("label", "global_label", "hierarchical_label") and len(child) >= 2:
            lname = str(child[1]).strip()
            lx = ly = None
            for sub in child[2:]:
                if isinstance(sub, list) and len(sub) >= 3 and sub[0] == "at":
                    try:
                        lx, ly = float(sub[1]), float(sub[2])
                    except ValueError:
                        pass
            if lname and lx is not None and ly is not None:
                qp = _qpt(lx, ly)
                all_pts.add(qp)
                labels_at_pt.append((qp, lname))
                _union(qp, ("NET", lname))
        elif tag == "symbol":
            lib_id = ""
            sx = sy = rot = 0.0
            mirror = ""
            unit = 1
            dnp = False
            ref = ""
            val = ""
            for sub in child[1:]:
                if not isinstance(sub, list) or not sub:
                    continue
                st = sub[0]
                if st == "lib_id" and len(sub) >= 2:
                    lib_id = str(sub[1])
                elif st == "at" and len(sub) >= 3:
                    try:
                        sx, sy = float(sub[1]), float(sub[2])
                        if len(sub) >= 4:
                            rot = float(sub[3])
                    except ValueError:
                        pass
                elif st == "mirror" and len(sub) >= 2:
                    mirror = str(sub[1]).strip().lower()
                elif st == "unit" and len(sub) >= 2:
                    try:
                        unit = int(sub[1])
                    except ValueError:
                        pass
                elif st == "dnp" and len(sub) >= 2:
                    dnp = str(sub[1]).strip().lower() in ("yes", "true", "1")
                elif st == "property" and len(sub) >= 3:
                    pname = str(sub[1]).strip()
                    pval = str(sub[2]).strip()
                    if pname == "Reference":
                        ref = pval
                    elif pname == "Value":
                        val = pval
                    elif pname.lower() in ("dnp", "do not populate") and pval.lower() not in ("", "0", "false", "no"):
                        dnp = True

            ldef = lib_defs.get(lib_id)
            if ldef is None:
                continue
            # Never union PWR_FLAG / #FLG power-flag symbols as a shared net across distinct rails!
            is_pwr_flag = (
                ref.upper().startswith("#FLG")
                or val.strip().upper() == "PWR_FLAG"
                or lib_id.rsplit(":", 1)[-1].strip().upper() == "PWR_FLAG"
            )
            if is_pwr_flag:
                continue
            is_power = bool(ldef["is_power"]) or ref.startswith("#PWR") or lib_id.lower().startswith("power:")
            if not is_power and ref:
                if _value_has_dnp_token(val, include_open_nc=False):
                    dnp = True
                components[ref] = {"value": val, "dnp": dnp, "lib_part": lib_id}

            # Gather pins belonging to common unit (0) + this instance's unit
            inst_pins: list[tuple[str, float, float]] = []
            for u_key in (0, unit):
                inst_pins.extend(ldef["units"].get(u_key, []))
            if not inst_pins and ldef["units"]:
                for u_pins in ldef["units"].values():
                    inst_pins.extend(u_pins)

            rad = math.radians(rot)
            ca, sa = math.cos(rad), math.sin(rad)
            for pnum, px, py in inst_pins:
                mx, my = px, py
                if mirror == "x":
                    my = -my
                elif mirror == "y":
                    mx = -mx
                rx = mx * ca - my * sa
                ry = mx * sa + my * ca
                wx = sx + rx
                wy = sy - ry
                qp = _qpt(wx, wy)
                all_pts.add(qp)
                if is_power and val:
                    labels_at_pt.append((qp, val))
                    _union(qp, ("NET", val))
                elif ref:
                    pin_locations.append((qp, ref, pnum))

    # Connect T-junction points lying collinearly on any wire segment
    for a, b in wires:
        ax, ay = a
        bx, by = b
        min_x, max_x = (ax, bx) if ax <= bx else (bx, ax)
        min_y, max_y = (ay, by) if ay <= by else (by, ay)
        for pt in all_pts:
            px, py = pt
            if min_x <= px <= max_x and min_y <= py <= max_y:
                # Collinear check with 0.02mm tolerance
                if ax == bx and abs(px - ax) <= 2:
                    _union(pt, a)
                elif ay == by and abs(py - ay) <= 2:
                    _union(pt, a)
                else:
                    cross = abs((bx - ax) * (py - ay) - (by - ay) * (px - ax))
                    seg_len = math.hypot(bx - ax, by - ay)
                    if seg_len > 0 and (cross / seg_len) <= 2.0:
                        _union(pt, a)

    # Assign a canonical net name per connected component
    root_to_names: dict[Any, list[str]] = {}
    for qp, lname in labels_at_pt:
        root_to_names.setdefault(_find(qp), []).append(lname)

    root_to_pins: dict[Any, list[tuple[str, str]]] = {}
    for qp, ref, pnum in pin_locations:
        root_to_pins.setdefault(_find(qp), []).append((ref, pnum))

    nets: dict[str, list[tuple[str, str]]] = {}
    anon_idx = 0
    for rkey, pnodes in root_to_pins.items():
        names = root_to_names.get(rkey, [])
        if names:
            # Prefer GND-like name if present, else shortest/first label
            net_name = next((n for n in names if GND_NET_RE.match(n)), names[0])
            # Also register alias lookup if multiple labels on same net
            for n in set(names):
                nets.setdefault(n, []).extend(pnodes)
        else:
            anon_idx += 1
            net_name = f"Net-({pnodes[0][0]}-Pad{pnodes[0][1]})"
            nets.setdefault(net_name, []).extend(pnodes)

    # Deduplicate node tuples per net
    for k in list(nets.keys()):
        nets[k] = sorted(set(nets[k]))
    return components, nets, None


def _canonical_pin_tokens(raw: str) -> set[str]:
    """Split multi-function pin names while STRICTLY preserving polarity (+, -, #, ~) and numeric boundaries."""
    s = raw.strip().upper()
    if not s:
        return set()
    s = re.sub(r"~\{([^}]+)\}", r"~\1", s)
    parts = [p.strip() for p in re.split(r"[/,;\s]+", s) if p.strip()]
    out: set[str] = set()
    for p in ([s] if len(parts) > 1 else []) + parts:
        cleaned = re.sub(r"[^A-Z0-9_+\-#~]", "", p)
        if not cleaned:
            continue
        out.add(cleaned)
        if cleaned.startswith("~") and len(cleaned) > 1:
            base = cleaned[1:]
            out.add(f"{base}_N")
            out.add(f"{base}#")
        elif cleaned.endswith("#") and len(cleaned) > 1:
            base = cleaned[:-1]
            out.add(f"{base}_N")
            out.add(f"~{base}")
        elif cleaned.endswith("_N") and len(cleaned) > 2:
            base = cleaned[:-2]
            out.add(f"~{base}")
            out.add(f"{base}#")
    return out


def _pin_function_matches(expected: str, actual: str) -> bool:
    exp_toks = _canonical_pin_tokens(expected)
    act_toks = _canonical_pin_tokens(actual)
    if not exp_toks or not act_toks:
        return False
    return bool(exp_toks & act_toks)


def _resolve_path(raw_path: str | None, project_dir: Path | None) -> Path | None:
    if not raw_path:
        return None
    p = Path(raw_path)
    if p.is_absolute():
        return p
    if project_dir is not None:
        return project_dir / p
    return p


def _query_jlc_catalog(lcsc_codes: list[str]) -> tuple[dict[str, dict[str, Any]], str | None]:
    if not lcsc_codes:
        return {}, None
    jlc_bin = shutil.which("jlc-catalog")
    if not jlc_bin and (Path.home() / ".local/bin/jlc-catalog").is_file():
        jlc_bin = str(Path.home() / ".local/bin/jlc-catalog")
    if not jlc_bin:
        return {}, "jlc-catalog not installed; offline tier/freshness check skipped"
    try:
        proc = subprocess.run(
            [jlc_bin, "lookup", "--json", *sorted(set(lcsc_codes))],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return {}, f"jlc-catalog lookup error: {exc}"
    if proc.returncode != 0:
        return {}, f"jlc-catalog lookup failed (rc={proc.returncode}): {(proc.stderr or '').strip()[:200]}"
    try:
        data = json.loads(proc.stdout)
    except Exception as exc:
        return {}, f"jlc-catalog returned invalid JSON: {exc}"
    by_code = {str(r.get("lcsc", "")).upper(): r for r in data.get("results", []) if isinstance(r, dict)}
    return by_code, data.get("stale_warning")


def _strict_bool_field(
    entry: dict[str, Any],
    field: str,
    ref: str,
    incomplete: list[dict[str, Any]],
    *,
    default: bool = False,
) -> bool:
    """Strictly parse a JSON boolean field (rejecting strings like 'no'/'false' that bool() would coerce to True)."""
    if field not in entry or entry[field] is None:
        return default
    raw = entry[field]
    if not isinstance(raw, bool):
        incomplete.append(
            {
                "ref": ref,
                "code": "INVALID_BOOLEAN_FIELD",
                "field": field,
                "value": raw,
                "detail": f"Part '{ref}' field '{field}' must be a JSON boolean (true/false), got {raw!r}.",
            }
        )
        return False
    return raw


def _split_af_requirement_parts(req_fn: str) -> list[str]:
    """Split a compound AF requirement like 'PB14/UCPD1_CC2' into individual required tokens."""
    s = req_fn.strip().upper()
    if not s:
        return []
    s = re.sub(r"~\{([^}]+)\}", r"~\1", s)
    return [p.strip() for p in re.split(r"[/,;\s]+", s) if p.strip()]


def _pin_supports_af_requirement(req_fn: str, pin_toks: set[str]) -> bool:
    """Require ALL parts of a compound AF requirement (e.g. 'PB14/UCPD1_CC2') to match `pin_toks`."""
    parts = _split_af_requirement_parts(req_fn)
    if not parts or not pin_toks:
        return False
    return all(bool(_canonical_pin_tokens(part) & pin_toks) for part in parts)


def _compute_net_output_cap(
    part_ref: str,
    output_pin: str | None,
    output_net: str | None,
    return_net: str | None,
    net_components: dict[str, dict[str, Any]],
    nets: dict[str, list[tuple[str, str]]],
    parts_by_ref: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any] | None, str | None, list[dict[str, Any]], list[dict[str, Any]]]:
    """Trace `output_net` (or net on `output_pin`) and sum all non-DNP capacitors connected to GND/return.

    Returns (result_dict, error, unparseable_caps, dnp_conflicts).
    """
    target_net_name: str | None = None
    target_nodes: list[tuple[str, str]] = []

    if output_net:
        want = output_net.strip()
        if want in nets:
            target_net_name = want
            target_nodes = nets[want]
        else:
            want_stripped = want.lstrip("/").upper()
            for nname, nodes in nets.items():
                if nname.lstrip("/").upper() == want_stripped:
                    target_net_name = nname
                    target_nodes = nodes
                    break
    if target_net_name is None and output_pin is not None:
        want_pin = str(output_pin).strip()
        for nname, nodes in nets.items():
            if any(r == part_ref and p == want_pin for r, p in nodes):
                target_net_name = nname
                target_nodes = nodes
                break

    if target_net_name is None:
        return None, (
            f"Could not find output net (output_net={output_net!r}, output_pin={output_pin!r}) "
            f"for {part_ref} in schematic/netlist."
        ), [], []

    # Require the target output_net to actually contain a pin of `part_ref` (prevents pointing at an unrelated/empty net!)
    if output_pin is not None:
        want_pin = str(output_pin).strip()
        has_part_pin = any(r == part_ref and p == want_pin for r, p in target_nodes)
        if not has_part_pin:
            return None, (
                f"Output net '{target_net_name}' does not contain pin '{want_pin}' of component '{part_ref}'."
            ), [], []
    else:
        if not any(r == part_ref for r, _ in target_nodes):
            return None, (
                f"Output net '{target_net_name}' does not contain any pin of component '{part_ref}'."
            ), [], []

    # Build reverse index: comp_ref -> [(pin, net_name)]
    comp_pin_nets: dict[str, list[tuple[str, str]]] = {}
    for nname, nodes in nets.items():
        for r, p in nodes:
            comp_pin_nets.setdefault(r, []).append((p, nname))

    def _is_return_net(nname: str) -> bool:
        clean = nname.lstrip("/")
        if return_net:
            if clean.upper() == return_net.strip().lstrip("/").upper():
                return True
        return bool(GND_NET_RE.match(clean))

    seen_caps: set[str] = set()
    included: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    unparseable: list[dict[str, Any]] = []
    dnp_conflicts: list[dict[str, Any]] = []
    total_uf = 0.0

    for cref, cpin in target_nodes:
        if cref == part_ref or cref in seen_caps:
            continue
        cinfo = net_components.get(cref, {})
        lib_part = str(cinfo.get("lib_part") or "")
        lib_short = lib_part.rsplit(":", 1)[-1].strip()
        lock_entry = parts_by_ref.get(cref, {})
        is_cap = (
            bool(re.match(r"^C\d+", cref, re.IGNORECASE))
            or bool(re.match(r"^C_", cref, re.IGNORECASE))
            or str(lock_entry.get("category") or "").lower() == "capacitor"
            or bool(re.fullmatch(r"(?:C|CP|C_\w+|CP_\w+|Capacitor\w*)", lib_short, re.IGNORECASE))
        )
        if not is_cap:
            continue
        seen_caps.add(cref)

        val_str = str(cinfo.get("value") or "")
        sch_dnp = bool(cinfo.get("dnp"))
        lock_dnp_val = lock_entry.get("dnp") if isinstance(lock_entry, dict) else None
        if isinstance(lock_dnp_val, bool) and lock_dnp_val != sch_dnp:
            dnp_conflicts.append(
                {
                    "ref": cref,
                    "regulator_ref": part_ref,
                    "output_net": target_net_name,
                    "lock_dnp": lock_dnp_val,
                    "schematic_dnp": sch_dnp,
                    "detail": (
                        f"Capacitor '{cref}' on net '{target_net_name}' has conflicting DNP state "
                        f"(lock dnp={lock_dnp_val} vs schematic/netlist dnp={sch_dnp}); using schematic truth."
                    ),
                }
            )
        # Schematic/netlist is ground truth for physical population (lock dnp:true cannot hide a populated cap!)
        if sch_dnp:
            excluded.append({"ref": cref, "value": val_str, "reason": "dnp"})
            continue

        # Check whether the other terminal of this capacitor connects to GND/return
        other_nets = [n for p, n in comp_pin_nets.get(cref, []) if p != cpin]
        if not any(_is_return_net(n) for n in other_nets):
            excluded.append({"ref": cref, "value": val_str, "other_nets": sorted(set(other_nets)), "reason": "not_to_gnd"})
            continue

        cap_uf = _parse_capacitance_uf(val_str)
        if cap_uf is None and lock_entry.get("capacitance_uf") is not None:
            try:
                cap_uf = float(lock_entry["capacitance_uf"])
            except (TypeError, ValueError):
                cap_uf = None
        if cap_uf is None or not math.isfinite(cap_uf) or cap_uf < 0:
            unparseable.append({"ref": cref, "value": val_str})
            excluded.append({"ref": cref, "value": val_str, "reason": "unparseable_value"})
            continue

        total_uf += cap_uf
        included.append({"ref": cref, "value": val_str, "cap_uf": round(cap_uf, 6)})

    return {
        "output_net": target_net_name,
        "computed_net_total_cap_uf": round(total_uf, 6),
        "included_refs": included,
        "excluded_refs": excluded,
    }, None, unparseable, dnp_conflicts


def validate_parts_lock(
    lock_data: Any,
    project_dir: Path | None = None,
    use_catalog: bool = True,
    strict_tier: bool = False,
    *,
    sym_lib_dirs: list[Path] | None = None,
    firmware_pinout_csv: Path | None = None,
    pcb_file: Path | None = None,
    sch_file: Path | None = None,
    netlist_file: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    sch_sha256 = _sha256_file(sch_file) if (sch_file and sch_file.is_file()) else None
    pcb_sha256 = _sha256_file(pcb_file) if (pcb_file and pcb_file.is_file()) else None

    if _has_example_template_flag(lock_data):
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "reason": "EXAMPLE_SPEC_UNMODIFIED",
            "code": "EXAMPLE_SPEC_UNMODIFIED",
            "blocking_scope": "board",
            "sch_sha256": sch_sha256,
            "pcb_sha256": pcb_sha256,
            "error": "Unmodified --example-spec template detected ('_example_template': true). Customize for your design and remove '_example_template'.",
        }
    if not isinstance(lock_data, dict) or not isinstance(lock_data.get("parts"), list):
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "blocking_scope": "board",
            "sch_sha256": sch_sha256,
            "pcb_sha256": pcb_sha256,
            "error": "parts.lock.json must be a JSON object with a 'parts' array.",
        }

    assembly_tier = str(lock_data.get("assembly_tier", "economic")).strip().lower()
    parts = lock_data["parts"]
    if not parts:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "blocking_scope": "board",
            "sch_sha256": sch_sha256,
            "pcb_sha256": pcb_sha256,
            "error": "parts.lock.json 'parts' array is empty.",
        }

    violations: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    incomplete: list[dict[str, Any]] = []
    external_confirmations: list[dict[str, Any]] = []
    seen_refs: set[str] = set()

    # Pre-index parts by ref
    parts_by_ref: dict[str, dict[str, Any]] = {}
    for p in parts:
        if isinstance(p, dict) and p.get("ref"):
            parts_by_ref[str(p["ref"]).strip()] = p

    # Discover official symbol library files for variant & local-mutation checks
    sym_lib_files = _discover_symbol_lib_files(sym_lib_dirs or [])
    parsed_sym_lib_cache: dict[Path, tuple[dict[str, list[Any]] | None, dict[str, str]]] = {}

    # Optional --firmware-pinout CSV
    fw_pinout_by_ref: dict[str, list[dict[str, str]]] = {}
    if firmware_pinout_csv is not None:
        fw_parsed, fw_err = _parse_firmware_pinout_csv(firmware_pinout_csv)
        if fw_err:
            incomplete.append({"code": "FIRMWARE_PINOUT_PARSE_ERROR", "detail": fw_err})
        elif fw_parsed is not None:
            fw_pinout_by_ref = fw_parsed
            for fw_ref in sorted(fw_pinout_by_ref):
                if fw_ref not in parts_by_ref:
                    warnings.append(
                        {
                            "ref": fw_ref,
                            "code": "FIRMWARE_PINOUT_UNKNOWN_REF",
                            "detail": f"Firmware pinout CSV references '{fw_ref}' which is not listed in parts.lock.json.",
                        }
                    )

    # Optional board_thickness_mm from lock JSON or --pcb
    board_thickness_mm: float | None = None
    raw_bt = lock_data.get("board_thickness_mm")
    if raw_bt is not None:
        if isinstance(raw_bt, bool):
            incomplete.append({"code": "INVALID_NUMERIC_FIELD", "detail": f"Invalid board_thickness_mm={raw_bt!r}."})
        else:
            try:
                bt_f = float(raw_bt)
                if math.isfinite(bt_f) and bt_f > 0:
                    board_thickness_mm = bt_f
                else:
                    incomplete.append({"code": "INVALID_NUMERIC_FIELD", "detail": f"Invalid board_thickness_mm={raw_bt!r}."})
            except (TypeError, ValueError, OverflowError):
                incomplete.append({"code": "INVALID_NUMERIC_FIELD", "detail": f"Invalid board_thickness_mm={raw_bt!r}."})

    if pcb_file is not None:
        pcb_t, pcb_err = extract_pcb_thickness_mm(pcb_file)
        if pcb_err:
            incomplete.append({"code": "PCB_PARSE_ERROR", "detail": pcb_err})
        elif pcb_t is not None:
            if board_thickness_mm is not None and abs(board_thickness_mm - pcb_t) > 0.05:
                warnings.append(
                    {
                        "code": "BOARD_THICKNESS_CONFLICT",
                        "lock_board_thickness_mm": board_thickness_mm,
                        "pcb_thickness_mm": pcb_t,
                        "detail": f"Lock board_thickness_mm={board_thickness_mm} mm differs from PCB file thickness={pcb_t} mm; using PCB thickness.",
                    }
                )
            board_thickness_mm = pcb_t

    # Optional --netlist or --sch for auto-computed output capacitance
    net_components: dict[str, dict[str, Any]] | None = None
    parsed_nets: dict[str, list[tuple[str, str]]] | None = None
    if netlist_file is not None:
        nc, pn, nerr = _parse_kicad_xml_netlist(netlist_file)
        if nerr:
            incomplete.append({"code": "NETLIST_PARSE_ERROR", "detail": nerr})
        else:
            net_components, parsed_nets = nc, pn
    elif sch_file is not None:
        nc, pn, serr = _parse_kicad_schematic_connectivity(sch_file)
        if serr:
            incomplete.append({"code": "SCHEMATIC_PARSE_ERROR", "detail": serr})
        else:
            net_components, parsed_nets = nc, pn

    # LCSC catalog batch lookup (strictly require bool True for dnp)
    lcsc_codes = []
    for p in parts:
        if isinstance(p, dict) and p.get("lcsc") and p.get("dnp") is not True:
            lcsc_codes.append(str(p["lcsc"]).strip().upper())

    catalog_map: dict[str, dict[str, Any]] = {}
    catalog_note: str | None = None
    if use_catalog and lcsc_codes:
        catalog_map, catalog_note = _query_jlc_catalog(lcsc_codes)
        if catalog_note:
            warnings.append({"code": "CATALOG_FRESHNESS_NOTE", "detail": catalog_note})

    part_reports: list[dict[str, Any]] = []
    part_ds_cache: dict[str, dict[str, Any]] = {}
    effective_dnp_by_ref: dict[str, bool] = {}
    seen_dnp_conflict_refs: set[str] = set()

    for idx, entry in enumerate(parts):
        if not isinstance(entry, dict):
            incomplete.append({"index": idx, "code": "INVALID_ENTRY", "detail": "Part entry must be a JSON object"})
            continue

        ref = str(entry.get("ref") or "").strip()
        mpn = str(entry.get("mpn") or "").strip()
        dnp = _strict_bool_field(entry, "dnp", ref or f"index_{idx}", incomplete, default=False)
        pkg = str(entry.get("package") or "").strip()
        lcsc = str(entry.get("lcsc") or "").strip().upper()
        checks_skipped: list[dict[str, str]] = []

        if not ref:
            incomplete.append({"index": idx, "code": "MISSING_REF", "detail": "Part entry missing 'ref'"})
            continue
        if ref in seen_refs:
            violations.append({"ref": ref, "code": "DUPLICATE_REF", "detail": f"Duplicate ref '{ref}' in parts.lock.json"})
        seen_refs.add(ref)

        # Flag DNP mismatch between parts.lock.json and schematic/netlist
        if net_components is not None and ref in net_components:
            sch_dnp = bool(net_components[ref].get("dnp", False))
            if dnp != sch_dnp and ref not in seen_dnp_conflict_refs:
                seen_dnp_conflict_refs.add(ref)
                violations.append(
                    {
                        "ref": ref,
                        "code": "DNP_CONFLICT",
                        "lock_dnp": dnp,
                        "schematic_dnp": sch_dnp,
                        "detail": (
                            f"Part '{ref}' has conflicting DNP state between parts.lock.json (dnp={dnp}) "
                            f"and schematic/netlist (dnp={sch_dnp})."
                        ),
                    }
                )
            # If schematic says populated while lock tries dnp:true, keep checks running on the populated part!
            if dnp and not sch_dnp:
                dnp = False
        effective_dnp_by_ref[ref] = dnp

        if not mpn and not dnp:
            incomplete.append({"ref": ref, "code": "MISSING_MPN", "detail": f"Populated part '{ref}' missing 'mpn'"})

        # Optional per-part datasheet_facts_file (strictly requires tool_sha256 + source_sha256 provenance)
        ds_data: dict[str, Any] | None = None
        ds_file_raw = entry.get("datasheet_facts_file")
        if ds_file_raw:
            ds_path = _resolve_path(str(ds_file_raw), project_dir)
            if ds_path is None:
                incomplete.append({"ref": ref, "code": "MISSING_DATASHEET_FACTS_FILE", "detail": f"Cannot resolve datasheet_facts_file '{ds_file_raw}'"})
            else:
                ds_loaded, ds_err = _load_datasheet_facts_json(ds_path)
                if ds_err:
                    err_code = "DATASHEET_FACTS_UNVERIFIED_PROVENANCE" if "provenance" in ds_err or "sha256" in ds_err else "DATASHEET_FACTS_PARSE_ERROR"
                    incomplete.append({"ref": ref, "code": err_code, "detail": ds_err})
                else:
                    ds_data = ds_loaded
                    part_ds_cache[ref] = ds_loaded

        # 1. Package compatibility with JLCPCB Economic PCBA
        pkg_norm = re.sub(r"[^0-9A-Za-z]", "", pkg).upper()
        if not dnp and assembly_tier == "economic" and pkg_norm in FORBIDDEN_ECONOMIC_PACKAGES:
            violations.append(
                {
                    "ref": ref,
                    "code": "ECONOMIC_FORBIDDEN_PACKAGE",
                    "package": pkg,
                    "detail": f"Package '{pkg}' is ineligible for JLCPCB Economic PCBA (use >=0402 or switch to Standard).",
                }
            )

        # 2. LCSC catalog lookup & tier check
        cat_info = None
        if lcsc and not dnp:
            if not re.match(r"^C\d{4,}$", lcsc):
                violations.append(
                    {
                        "ref": ref,
                        "code": "INVALID_LCSC_FORMAT",
                        "lcsc": lcsc,
                        "detail": f"LCSC code '{lcsc}' must match C<digits> (e.g. C25804).",
                    }
                )
            elif use_catalog:
                cat = catalog_map.get(lcsc)
                expected_tier = str(entry.get("expected_tier") or "").strip().lower()
                if cat:
                    cat_info = {
                        "tier": cat.get("tier"),
                        "mfr": cat.get("mfr"),
                        "package": cat.get("package"),
                        "unit_price_min_qty_usd": cat.get("unit_price_min_qty_usd"),
                        "moq": cat.get("moq"),
                        "attrition_qty": cat.get("attrition_qty"),
                        "is_stale_over_30d": bool(cat.get("is_stale_over_30d", False)),
                    }
                    if cat.get("is_stale_over_30d"):
                        warnings.append(
                            {
                                "ref": ref,
                                "code": "CATALOG_STALE_OVER_30D",
                                "lcsc": lcsc,
                                "age_days": cat.get("age_days"),
                                "detail": f"Offline catalog row for {lcsc} is {cat.get('age_days')}d old; re-verify live stock/tier before ordering.",
                            }
                        )
                    if expected_tier and expected_tier != str(cat.get("tier", "")).lower():
                        issue = {
                            "ref": ref,
                            "code": "CATALOG_TIER_MISMATCH",
                            "lcsc": lcsc,
                            "expected_tier": expected_tier,
                            "actual_tier": cat.get("tier"),
                            "detail": f"{lcsc} catalog tier is '{cat.get('tier')}', expected '{expected_tier}'.",
                        }
                        if strict_tier:
                            violations.append(issue)
                        else:
                            warnings.append(issue)
                else:
                    if expected_tier in ("basic", "preferred"):
                        issue = {
                            "ref": ref,
                            "code": "EXPECTED_BASIC_OR_PREFERRED_NOT_IN_CATALOG",
                            "lcsc": lcsc,
                            "expected_tier": expected_tier,
                            "detail": f"{lcsc} not found in offline Basic+Preferred catalog; likely Extended ($3.07 feeder fee) or low stock.",
                        }
                        if strict_tier:
                            violations.append(issue)
                        else:
                            warnings.append(issue)

        # 3. Symbol vs Footprint pin/pad cross-check + alternates + library sibling list
        sym_file_raw = entry.get("symbol_file")
        official_sym_file_raw = entry.get("official_symbol_file")
        sym_name = str(entry.get("symbol") or "").strip()
        fp_file_raw = entry.get("footprint_file")
        sym_file_path: Path | None = None
        sym_pin_map: dict[str, str] | None = None
        sym_pin_alts: dict[str, set[str]] = {}
        sym_lib_siblings: list[str] = []
        sym_pins: set[str] | None = None
        fp_pads: set[str] | None = None
        fp_geom: dict[str, float | None] = {}
        mech_pads = 0

        if sym_file_raw and sym_name:
            sf = _resolve_path(str(sym_file_raw), project_dir)
            if sf is None:
                incomplete.append({"ref": ref, "code": "MISSING_SYMBOL_FILE", "detail": f"Cannot resolve symbol_file '{sym_file_raw}'"})
            else:
                sym_file_path = sf
                sym_pin_map, sym_pin_alts, sym_lib_siblings, serr = extract_symbol_pin_map_and_alternates(sf, sym_name)
                if serr:
                    incomplete.append({"ref": ref, "code": "SYMBOL_PARSE_ERROR", "detail": serr})
                elif sym_pin_map is not None:
                    sym_pins = set(sym_pin_map.keys())

        if fp_file_raw:
            ff = _resolve_path(str(fp_file_raw), project_dir)
            if ff is None:
                incomplete.append({"ref": ref, "code": "MISSING_FOOTPRINT_FILE", "detail": f"Cannot resolve footprint_file '{fp_file_raw}'"})
            else:
                fp_pads, mech_pads, fp_geom, ferr = extract_footprint_geometry(ff)
                if ferr:
                    incomplete.append({"ref": ref, "code": "FOOTPRINT_PARSE_ERROR", "detail": ferr})

        # Extract optional verified thickness/tail/isolation facts from ds_data for fallback checks
        ds_facts_dict = ds_data.get("facts") if isinstance(ds_data, dict) and isinstance(ds_data.get("facts"), dict) else {}
        ds_rec_thick_fact = ds_facts_dict.get("recommended_pcb_thickness_mm") if isinstance(ds_facts_dict.get("recommended_pcb_thickness_mm"), dict) else {}
        ds_tail_len_fact = ds_facts_dict.get("tht_tail_length_mm") if isinstance(ds_facts_dict.get("tht_tail_length_mm"), dict) else {}
        ds_iso_fact = ds_facts_dict.get("isolation_withstand_vrms") if isinstance(ds_facts_dict.get("isolation_withstand_vrms"), dict) else {}
        has_ds_v7_facts = (
            ds_rec_thick_fact.get("status") == "VERIFIED"
            or ds_tail_len_fact.get("status") == "VERIFIED"
            or ds_iso_fact.get("status") == "VERIFIED"
        )

        # Fail closed if a non-DNP part has NO verifiable geometry/catalog/derating/v7 fields at all
        has_v7_verifiable = (
            entry.get("recommended_pcb_thickness_mm") is not None
            or entry.get("tht_tail_length_mm") is not None
            or entry.get("isolation_withstand_vrms") is not None
            or entry.get("isolation_withstand_vdc") is not None
            or entry.get("required_pin_functions") is not None
            or (ref in fw_pinout_by_ref)
            or has_ds_v7_facts
        )
        if (
            not dnp
            and sym_pins is None
            and fp_pads is None
            and not lcsc
            and entry.get("rated_voltage_v") is None
            and entry.get("output_cap_uf_range") is None
            and not has_v7_verifiable
        ):
            incomplete.append(
                {
                    "ref": ref,
                    "code": "PART_LOCK_UNVERIFIABLE_ENTRY",
                    "detail": f"Populated part '{ref}' specifies neither symbol/footprint files nor LCSC/derating/mechanical/isolation fields; refusing empty PASS.",
                }
            )

        if not dnp and (sym_pins is None or fp_pads is None):
            checks_skipped.append(
                {
                    "check": "symbol_footprint_pin_match",
                    "reason": "symbol_file/symbol or footprint_file not provided for this part",
                }
            )

        # 3a. v7.0.0 MPN Suffix / Symbol Variant & Local Symbol Mutation Check
        official_sym_path: Path | None = None
        official_pin_map: dict[str, str] | None = None
        official_pin_alts: dict[str, set[str]] = {}
        official_siblings: list[str] = []
        official_matched_sym_name: str | None = None

        if not dnp and sym_name:
            if official_sym_file_raw:
                osf = _resolve_path(str(official_sym_file_raw), project_dir)
                if osf is None:
                    incomplete.append({"ref": ref, "code": "MISSING_OFFICIAL_SYMBOL_FILE", "detail": f"Cannot resolve official_symbol_file '{official_sym_file_raw}'"})
                elif sym_file_path is not None and osf.is_file() and osf.resolve() == sym_file_path.resolve():
                    incomplete.append(
                        {
                            "ref": ref,
                            "code": "OFFICIAL_SYMBOL_SAME_AS_LOCAL",
                            "detail": f"official_symbol_file '{osf}' on {ref} points to the same file as local symbol_file.",
                        }
                    )
                else:
                    opins, oalts, osibs, oerr = extract_symbol_pin_map_and_alternates(osf, sym_name)
                    if oerr:
                        # Always fail closed when explicit official_symbol_file does not contain sym_name (no osibs bypass!)
                        official_siblings = osibs
                        incomplete.append({"ref": ref, "code": "OFFICIAL_SYMBOL_PARSE_ERROR", "detail": oerr})
                    else:
                        official_sym_path = osf
                        official_pin_map = opins
                        official_pin_alts = oalts
                        official_siblings = osibs
                        official_matched_sym_name = sym_name
            elif sym_lib_files:
                (
                    official_sym_path,
                    official_pin_map,
                    official_pin_alts,
                    official_siblings,
                    official_matched_sym_name,
                ) = _find_official_symbol_in_dirs(
                    sym_name, sym_file_path, sym_lib_files, parsed_sym_lib_cache, mpn=mpn
                )

            # Check MPN vs sibling symbol variants
            all_siblings = sorted(set(sym_lib_siblings + official_siblings))
            if mpn and len(all_siblings) >= 2:
                mpn_cands = _strip_mpn_packaging_suffix(mpn)
                chosen_short = sym_name.split(":", 1)[1] if ":" in sym_name else sym_name
                chosen_match, _ = _symbol_matches_mpn(chosen_short, mpn_cands)
                if not chosen_match:
                    # Check if the ONLY difference is a compact trailing tape-and-reel suffix 'R'/'T' (e.g. THVD1450DR vs THVD1450D)
                    reel_trimmed = [
                        c[:-1] for c in mpn_cands if len(c) >= 6 and c[-1] in ("R", "T")
                    ]
                    reel_ambig_match = bool(reel_trimmed) and _symbol_matches_mpn(chosen_short, reel_trimmed)[0]
                    if reel_ambig_match:
                        warnings.append(
                            {
                                "ref": ref,
                                "code": "MPN_TRAILING_REEL_SUFFIX_AMBIGUOUS",
                                "mpn": mpn,
                                "chosen_symbol": sym_name,
                                "detail": (
                                    f"Part {ref} MPN '{mpn}' matches symbol '{sym_name}' after stripping trailing "
                                    "compact R/T packaging character; verify package variant matches datasheet."
                                ),
                            }
                        )
                    else:
                        family_matches: list[tuple[int, str]] = []
                        for sib in all_siblings:
                            sib_short = sib.split(":", 1)[1] if ":" in sib else sib
                            if sib_short == chosen_short:
                                continue
                            lcp = _longest_common_prefix_len(chosen_short, sib_short)
                            min_len = min(len(chosen_short), len(sib_short))
                            if lcp < max(4, int(0.5 * min_len)):
                                continue
                            s_match, s_score = _symbol_matches_mpn(sib_short, mpn_cands)
                            if s_match:
                                family_matches.append((s_score, sib))
                        if family_matches:
                            family_matches.sort(key=lambda t: (-t[0], t[1]))
                            cands_out = [s for _, s in family_matches[:8]]
                            violations.append(
                                {
                                    "ref": ref,
                                    "code": "MPN_SYMBOL_VARIANT_MISMATCH",
                                    "mpn": mpn,
                                    "mpn_normalized": mpn_cands[-1] if mpn_cands else mpn,
                                    "chosen_symbol": sym_name,
                                    "matching_candidates": cands_out,
                                    "detail": (
                                        f"Part {ref} orders MPN '{mpn}' but uses symbol '{sym_name}' which does not match "
                                        f"the MPN variant; matching sibling symbol(s) in library: {cands_out}."
                                    ),
                                }
                            )
            elif mpn:
                checks_skipped.append(
                    {
                        "check": "mpn_symbol_variant",
                        "reason": "no official library siblings discovered for this symbol/MPN",
                    }
                )

            # Check local symbol mutation vs official reference library (pins AND alternates!)
            if (
                sym_pin_map is not None
                and official_pin_map is not None
                and sym_file_path is not None
                and official_sym_path is not None
                and sym_file_path.resolve() != official_sym_path.resolve()
            ):
                overrides = _validate_pin_overrides(entry.get("pin_overrides"))
                diverged: list[dict[str, Any]] = []
                all_pnums = sorted(
                    set(sym_pin_map.keys()) | set(official_pin_map.keys()),
                    key=lambda x: (0, int(x)) if x.isdecimal() else (1, x),
                )
                for pnum in all_pnums:
                    loc_nm = sym_pin_map.get(pnum)
                    off_nm = official_pin_map.get(pnum)
                    loc_norm = _norm_pin_name_for_diff(loc_nm) if loc_nm is not None else None
                    off_norm = _norm_pin_name_for_diff(off_nm) if off_nm is not None else None
                    loc_alts = sorted({_norm_pin_name_for_diff(a) for a in sym_pin_alts.get(pnum, set())})
                    off_alts = sorted({_norm_pin_name_for_diff(a) for a in official_pin_alts.get(pnum, set())})
                    name_differs = loc_norm != off_norm
                    alts_differ = loc_alts != off_alts
                    if name_differs or alts_differ:
                        ov = overrides.get(pnum)
                        if (
                            name_differs
                            and not alts_differ
                            and ov is not None
                            and ov[1]
                            and (loc_norm is not None and ov[0] == loc_norm)
                        ):
                            continue
                        if (
                            alts_differ
                            and ov is not None
                            and ov[1]
                            and (not name_differs or (loc_norm is not None and ov[0] == loc_norm))
                        ):
                            continue
                        diff_rec: dict[str, Any] = {
                            "pin": pnum,
                            "local_name": loc_nm,
                            "official_name": off_nm,
                            "override_status": "invalid_or_missing_evidence" if ov is not None else "undocumented",
                        }
                        if alts_differ:
                            diff_rec["local_alternates"] = loc_alts
                            diff_rec["official_alternates"] = off_alts
                            diff_rec["added_alternates"] = sorted(set(loc_alts) - set(off_alts))
                            diff_rec["removed_alternates"] = sorted(set(off_alts) - set(loc_alts))
                        diverged.append(diff_rec)
                if diverged:
                    violations.append(
                        {
                            "ref": ref,
                            "code": "LOCAL_SYMBOL_DIVERGES_FROM_LIBRARY",
                            "symbol": sym_name,
                            "official_symbol": official_matched_sym_name or sym_name,
                            "local_symbol_file": str(sym_file_path),
                            "official_symbol_file": str(official_sym_path),
                            "diverged_pins": diverged[:16],
                            "detail": (
                                f"Project-local symbol '{sym_name}' on {ref} mutates {len(diverged)} pin/alternate definition(s) "
                                f"relative to official library '{official_sym_path.name}' without verified pin_overrides evidence."
                            ),
                        }
                    )
            elif sym_file_path is not None and official_sym_path is None:
                checks_skipped.append(
                    {
                        "check": "local_symbol_mutation",
                        "reason": "no matching official library symbol found to diff against",
                    }
                )
        elif not dnp:
            checks_skipped.append(
                {
                    "check": "mpn_symbol_variant",
                    "reason": "symbol not provided for this part",
                }
            )

        # Pin-function alignment check (v4.1+, strictly preserves polarity +/-/#/~ & numeric boundaries!)
        exp_pin_funcs = entry.get("pin_functions")
        if isinstance(exp_pin_funcs, dict) and exp_pin_funcs:
            if sym_pin_map is None:
                incomplete.append(
                    {
                        "ref": ref,
                        "code": "PIN_FUNCTIONS_WITHOUT_SYMBOL",
                        "detail": f"Part '{ref}' declares pin_functions but no parsed symbol_file/symbol was provided.",
                    }
                )
            else:
                func_mismatches = []
                for pnum, exp_name in exp_pin_funcs.items():
                    pnum_s = str(pnum).strip()
                    exp_s = str(exp_name).strip()
                    act_s = sym_pin_map.get(pnum_s)
                    if act_s is None or not _pin_function_matches(exp_s, act_s):
                        func_mismatches.append({"pin": pnum_s, "expected": exp_s, "actual": act_s})
                if func_mismatches:
                    violations.append(
                        {
                            "ref": ref,
                            "code": "SYMBOL_PIN_FUNCTION_MISMATCH",
                            "mismatches": func_mismatches[:12],
                            "detail": f"Symbol '{sym_name}' pin names disagree with locked pin_functions on {ref}: {func_mismatches[:4]}",
                        }
                    )

        # 3b. v7.0.0 Peripheral Alternate Function (AF) Verification
        req_af_items: list[dict[str, str]] = []
        raw_req_af = entry.get("required_pin_functions")
        if isinstance(raw_req_af, dict):
            for pnum, fn in raw_req_af.items():
                if str(pnum).strip() and str(fn).strip():
                    req_af_items.append({"pin": str(pnum).strip(), "function": str(fn).strip(), "net": ""})
        elif isinstance(raw_req_af, list):
            for item in raw_req_af:
                if isinstance(item, dict) and item.get("pin") is not None and item.get("function"):
                    req_af_items.append(
                        {
                            "pin": str(item["pin"]).strip(),
                            "function": str(item["function"]).strip(),
                            "net": str(item.get("net") or "").strip(),
                        }
                    )
        if ref in fw_pinout_by_ref:
            req_af_items.extend(fw_pinout_by_ref[ref])

        if not dnp and req_af_items:
            ds_af_table = _extract_af_table_from_datasheet_facts(ds_data) if ds_data else {}
            if sym_pin_map is None and not ds_af_table:
                incomplete.append(
                    {
                        "ref": ref,
                        "code": "REQUIRED_PIN_FUNCTIONS_WITHOUT_SYMBOL",
                        "detail": f"Part '{ref}' requires peripheral AF checks but neither symbol_file/symbol nor datasheet AF table was provided.",
                    }
                )
            else:
                # Build true supported function token set per pin
                all_pin_keys: set[str] = set(sym_pin_map.keys()) if sym_pin_map else set()
                for k in ds_af_table:
                    if k.isdecimal() or re.fullmatch(r"[A-Z]{1,2}\d{1,2}", k):
                        all_pin_keys.add(k)

                supported_by_pin: dict[str, set[str]] = {}
                for pnum in all_pin_keys:
                    toks: set[str] = set()
                    if sym_pin_map and pnum in sym_pin_map:
                        toks.update(_canonical_pin_tokens(sym_pin_map[pnum]))
                    for alt in sym_pin_alts.get(pnum, set()):
                        toks.update(_canonical_pin_tokens(alt))
                    # Merge datasheet AF entries keyed by pin number OR by GPIO pin name token
                    if pnum.upper() in ds_af_table:
                        toks.update(ds_af_table[pnum.upper()])
                    for t in list(toks):
                        if t in ds_af_table:
                            toks.update(ds_af_table[t])
                    supported_by_pin[pnum] = toks

                has_af_table = bool(ds_af_table) or any(bool(v) for v in sym_pin_alts.values())
                for req in req_af_items:
                    pnum = req["pin"]
                    req_fn = req["function"]
                    pin_toks = supported_by_pin.get(pnum, set())
                    if not _pin_supports_af_requirement(req_fn, pin_toks):
                        carrying = sorted(
                            [p for p, ptoks in supported_by_pin.items() if _pin_supports_af_requirement(req_fn, ptoks)],
                            key=lambda x: (0, int(x)) if x.isdecimal() else (1, x),
                        )
                        if not has_af_table and not carrying:
                            incomplete.append(
                                {
                                    "ref": ref,
                                    "code": "AF_TABLE_UNAVAILABLE",
                                    "pin": pnum,
                                    "required_function": req_fn,
                                    **({"net": req["net"]} if req.get("net") else {}),
                                    "pin_name": sym_pin_map.get(pnum) if sym_pin_map else None,
                                    "detail": (
                                        f"Symbol '{sym_name}' on {ref} has no (alternate ...) table and no datasheet AF table "
                                        f"was supplied; cannot verify whether pin {pnum} supports '{req_fn}'."
                                    ),
                                }
                            )
                        else:
                            violations.append(
                                {
                                    "ref": ref,
                                    "code": "PIN_FUNCTION_NOT_AVAILABLE",
                                    "pin": pnum,
                                    "required_function": req_fn,
                                    **({"net": req["net"]} if req.get("net") else {}),
                                    "pin_name": sym_pin_map.get(pnum) if sym_pin_map else None,
                                    "pins_carrying_function": carrying,
                                    "detail": (
                                        f"Pin {pnum} ({sym_pin_map.get(pnum) if sym_pin_map else '?'}) on {ref} does NOT support "
                                        f"required peripheral function '{req_fn}'. "
                                        + (
                                            f"Pins carrying '{req_fn}' on this symbol: {carrying}."
                                            if carrying
                                            else f"No pin on symbol '{sym_name}' advertises '{req_fn}'."
                                        )
                                    ),
                                }
                            )
        elif not dnp:
            checks_skipped.append(
                {
                    "check": "peripheral_af",
                    "reason": "no required_pin_functions or --firmware-pinout entries for this part",
                }
            )

        # Optional mechanical package span / body width check
        if entry.get("package_span_mm") is not None:
            if fp_pads is None:
                incomplete.append({"ref": ref, "code": "PACKAGE_SPAN_WITHOUT_FOOTPRINT", "detail": f"Part '{ref}' declares package_span_mm without a parsed footprint_file."})
            else:
                try:
                    exp_span = float(entry["package_span_mm"])
                    tol_span = float(entry.get("package_span_tol_mm", 0.60))
                except (TypeError, ValueError, OverflowError):
                    incomplete.append({"ref": ref, "code": "INVALID_NUMERIC_FIELD", "detail": f"Part '{ref}' has non-numeric package_span_mm={entry['package_span_mm']!r}."})
                    exp_span = None
                    tol_span = 0.60
                if exp_span is not None:
                    sx, sy = fp_geom.get("pad_span_x_mm"), fp_geom.get("pad_span_y_mm")
                    cands = [v for v in (sx, sy) if v is not None]
                    if not cands or min(abs(v - exp_span) for v in cands) > tol_span + 1e-6:
                        violations.append(
                            {
                                "ref": ref,
                                "code": "FOOTPRINT_PACKAGE_SPAN_MISMATCH",
                                "expected_package_span_mm": exp_span,
                                "tolerance_mm": tol_span,
                                "actual_pad_span_mm": [sx, sy],
                                "detail": (
                                    f"Footprint pad outer span {sx}x{sy} mm on {ref} disagrees with locked "
                                    f"package_span_mm={exp_span:.2f} +/- {tol_span:.2f} mm (check narrow vs wide package variant!)."
                                ),
                            }
                        )

        if entry.get("body_width_mm") is not None:
            if fp_pads is None:
                incomplete.append({"ref": ref, "code": "BODY_WIDTH_WITHOUT_FOOTPRINT", "detail": f"Part '{ref}' declares body_width_mm without a parsed footprint_file."})
            else:
                try:
                    exp_bw = float(entry["body_width_mm"])
                    tol_bw = float(entry.get("body_width_tol_mm", 0.50))
                except (TypeError, ValueError, OverflowError):
                    incomplete.append({"ref": ref, "code": "INVALID_NUMERIC_FIELD", "detail": f"Part '{ref}' has non-numeric body_width_mm={entry['body_width_mm']!r}."})
                    exp_bw = None
                    tol_bw = 0.50
                if exp_bw is not None:
                    fw, fh = fp_geom.get("fab_width_mm"), fp_geom.get("fab_height_mm")
                    cands = [v for v in (fw, fh) if v is not None]
                    if not cands:
                        incomplete.append({"ref": ref, "code": "FOOTPRINT_MISSING_FAB_OUTLINE", "detail": f"Part '{ref}' declares body_width_mm but footprint lacks *.Fab outline."})
                    elif min(abs(v - exp_bw) for v in cands) > tol_bw + 1e-6:
                        violations.append(
                            {
                                "ref": ref,
                                "code": "FOOTPRINT_PACKAGE_SPAN_MISMATCH",
                                "expected_body_width_mm": exp_bw,
                                "tolerance_mm": tol_bw,
                                "actual_fab_mm": [fw, fh],
                                "detail": (
                                    f"Footprint *.Fab body {fw}x{fh} mm on {ref} disagrees with locked "
                                    f"body_width_mm={exp_bw:.2f} +/- {tol_bw:.2f} mm."
                                ),
                            }
                        )

        if entry.get("expected_pin_count") is not None and sym_pins is not None:
            try:
                exp_cnt = int(entry["expected_pin_count"])
            except (TypeError, ValueError, OverflowError):
                incomplete.append({"ref": ref, "code": "INVALID_NUMERIC_FIELD", "detail": f"Part '{ref}' has invalid expected_pin_count={entry['expected_pin_count']!r}."})
                exp_cnt = None
            if exp_cnt is not None and len(sym_pins) != exp_cnt:
                violations.append(
                    {
                        "ref": ref,
                        "code": "SYMBOL_PIN_COUNT_MISMATCH",
                        "expected": exp_cnt,
                        "actual": len(sym_pins),
                        "detail": f"Symbol '{sym_name}' has {len(sym_pins)} unique pins, expected {exp_cnt}.",
                    }
                )

        if sym_pins is not None and fp_pads is not None:
            allowed_extra = {str(x).strip() for x in entry.get("allowed_extra_pads", []) or []}
            pin_map = {str(k).strip(): str(v).strip() for k, v in (entry.get("pin_map") or {}).items()}
            mapped_sym_pins = {pin_map.get(p, p) for p in sym_pins}

            missing_in_fp = sorted(mapped_sym_pins - fp_pads)
            extra_in_fp = sorted(fp_pads - mapped_sym_pins - allowed_extra)

            if missing_in_fp or extra_in_fp:
                violations.append(
                    {
                        "ref": ref,
                        "code": "FOOTPRINT_PIN_MISMATCH",
                        "symbol_pin_count": len(mapped_sym_pins),
                        "footprint_pad_count": len(fp_pads),
                        "missing_in_footprint": missing_in_fp,
                        "extra_in_footprint": extra_in_fp,
                        "detail": (
                            f"Symbol/footprint mismatch on {ref}: symbol has {len(mapped_sym_pins)} pins, "
                            f"footprint has {len(fp_pads)} numbered pads (missing={missing_in_fp}, extra={extra_in_fp})."
                        ),
                    }
                )

        # 3c. v7.0.0 Connector PCB Thickness & Tail Protrusion Check (with fallback to verified datasheet_facts_file for connectors!)
        is_connector_part = (
            str(entry.get("category") or "").strip().lower() == "connector"
            or bool(re.match(r"^(?:J|CN|CON|P)\d+", ref, re.IGNORECASE))
            or entry.get("mount_style") is not None
            or entry.get("recommended_pcb_thickness_mm") is not None
            or entry.get("tht_tail_length_mm") is not None
        )
        raw_rec_thick = entry.get("recommended_pcb_thickness_mm")
        if raw_rec_thick is None and is_connector_part and ds_rec_thick_fact.get("status") == "VERIFIED":
            if ds_rec_thick_fact.get("parsed_range_mm") is not None:
                raw_rec_thick = ds_rec_thick_fact["parsed_range_mm"]
            elif ds_rec_thick_fact.get("parsed_value_mm") is not None:
                v_t = ds_rec_thick_fact["parsed_value_mm"]
                raw_rec_thick = [v_t, v_t]
        raw_tail_len = entry.get("tht_tail_length_mm")
        if raw_tail_len is None and is_connector_part and ds_tail_len_fact.get("status") == "VERIFIED":
            if ds_tail_len_fact.get("parsed_value_mm") is not None:
                raw_tail_len = ds_tail_len_fact["parsed_value_mm"]

        if not dnp and (raw_rec_thick is not None or raw_tail_len is not None):
            if board_thickness_mm is None:
                incomplete.append(
                    {
                        "ref": ref,
                        "code": "BOARD_THICKNESS_UNSPECIFIED",
                        "detail": f"Connector '{ref}' specifies PCB thickness / THT tail checks but neither top-level board_thickness_mm nor --pcb was provided.",
                    }
                )
            else:
                mount_style = str(entry.get("mount_style") or ("tht" if raw_tail_len is not None else "smt")).strip().lower()
                custom_approval = _strict_bool_field(entry, "custom_process_approval", ref, incomplete, default=False)
                rec_range: tuple[float, float] | None = None
                tail_len: float | None = None
                standoff: float = 0.0
                fields_ok = True

                if mount_style not in VALID_MOUNT_STYLES:
                    incomplete.append({"ref": ref, "code": "INVALID_MOUNT_STYLE", "detail": f"Part '{ref}' has invalid mount_style={mount_style!r}."})
                    fields_ok = False

                if raw_rec_thick is not None:
                    if (
                        not isinstance(raw_rec_thick, (list, tuple))
                        or len(raw_rec_thick) != 2
                        or any(isinstance(v, bool) for v in raw_rec_thick)
                    ):
                        incomplete.append({"ref": ref, "code": "INVALID_NUMERIC_FIELD", "detail": f"Part '{ref}' recommended_pcb_thickness_mm must be [min_mm, max_mm]."})
                        fields_ok = False
                    else:
                        try:
                            rmin, rmax = float(raw_rec_thick[0]), float(raw_rec_thick[1])
                            if math.isfinite(rmin) and math.isfinite(rmax) and 0.0 < rmin <= rmax:
                                rec_range = (rmin, rmax)
                            else:
                                raise ValueError("invalid range")
                        except (TypeError, ValueError, OverflowError):
                            incomplete.append({"ref": ref, "code": "INVALID_NUMERIC_FIELD", "detail": f"Part '{ref}' has invalid recommended_pcb_thickness_mm={raw_rec_thick!r}."})
                            fields_ok = False

                if raw_tail_len is not None:
                    try:
                        if isinstance(raw_tail_len, bool):
                            raise ValueError("bool")
                        tl = float(raw_tail_len)
                        if not (math.isfinite(tl) and tl > 0):
                            raise ValueError("<=0")
                        tail_len = tl
                    except (TypeError, ValueError, OverflowError):
                        incomplete.append({"ref": ref, "code": "INVALID_NUMERIC_FIELD", "detail": f"Part '{ref}' has invalid tht_tail_length_mm={raw_tail_len!r}."})
                        fields_ok = False

                raw_standoff = entry.get("seating_standoff_mm", 0.0)
                try:
                    if isinstance(raw_standoff, bool):
                        raise ValueError("bool")
                    so = float(raw_standoff)
                    if not (math.isfinite(so) and so >= 0.0):
                        raise ValueError("<0")
                    standoff = so
                except (TypeError, ValueError, OverflowError):
                    incomplete.append({"ref": ref, "code": "INVALID_NUMERIC_FIELD", "detail": f"Part '{ref}' has invalid seating_standoff_mm={raw_standoff!r}."})
                    fields_ok = False

                if fields_ok:
                    reasons: list[str] = []
                    in_rec_range = (
                        rec_range is not None
                        and (rec_range[0] - 1e-6 <= board_thickness_mm <= rec_range[1] + 1e-6)
                    )
                    if rec_range is not None and not in_rec_range:
                        reasons.append(
                            f"board_thickness_mm={board_thickness_mm:g} mm outside recommended [{rec_range[0]:g}, {rec_range[1]:g}] mm"
                        )
                    protrusion_min: float | None = None
                    tail_warning: dict[str, Any] | None = None
                    if tail_len is not None and mount_style in ("tht", "hybrid"):
                        protrusion_min = round(tail_len - standoff - board_thickness_mm, 4)
                        if protrusion_min < -0.15 - 1e-9 or tail_len < 0.75 * board_thickness_mm - 1e-9:
                            tail_msg = (
                                f"{mount_style.upper()} tail length {tail_len:g} mm (standoff {standoff:g} mm) "
                                f"gives protrusion p_min={protrusion_min:g} mm on {board_thickness_mm:g} mm PCB "
                                f"(requires p_min >= -0.15 mm and tail >= 0.75 * t_pcb)"
                            )
                            if in_rec_range:
                                # Manufacturer explicitly approved this board thickness; warn instead of hard abort!
                                tail_warning = {
                                    "ref": ref,
                                    "code": "CONNECTOR_THT_TAIL_MARGINAL",
                                    "board_thickness_mm": board_thickness_mm,
                                    "recommended_pcb_thickness_mm": list(rec_range),
                                    "tht_tail_length_mm": tail_len,
                                    "seating_standoff_mm": standoff,
                                    "protrusion_min_mm": protrusion_min,
                                    "mount_style": mount_style,
                                    "detail": f"Connector {ref} is within recommended PCB thickness range but tail protrusion is marginal: {tail_msg}.",
                                }
                            else:
                                reasons.append(tail_msg)
                    if tail_warning is not None:
                        warnings.append(tail_warning)
                    if reasons:
                        issue = {
                            "ref": ref,
                            "code": "CONNECTOR_PCB_THICKNESS_MISMATCH",
                            "board_thickness_mm": board_thickness_mm,
                            "recommended_pcb_thickness_mm": list(rec_range) if rec_range else None,
                            "tht_tail_length_mm": tail_len,
                            "seating_standoff_mm": standoff,
                            "protrusion_min_mm": protrusion_min,
                            "mount_style": mount_style,
                            "custom_process_approval": custom_approval,
                            "detail": f"Connector {ref} PCB thickness/tail mismatch: " + "; ".join(reasons) + ".",
                        }
                        if custom_approval:
                            external_confirmations.append(issue)
                        else:
                            violations.append(issue)
        elif not dnp and (str(entry.get("category") or "").lower() == "connector" or bool(re.match(r"^J\d+", ref, re.I))):
            checks_skipped.append(
                {
                    "check": "connector_pcb_thickness",
                    "reason": "no recommended_pcb_thickness_mm or tht_tail_length_mm in lock or datasheet_facts_file",
                }
            )

        # 4. Capacitor voltage derating & dielectric discipline
        is_cap = (str(entry.get("category") or "").lower() == "capacitor") or bool(re.match(r"^C\d+", ref))
        if is_cap and not dnp:
            wv = entry.get("working_voltage_v")
            rv = entry.get("rated_voltage_v")
            diel = str(entry.get("dielectric") or "").strip().upper()
            role = str(entry.get("role") or "").strip().lower()
            if wv is not None and rv is not None:
                try:
                    wv_f, rv_f = float(wv), float(rv)
                except (TypeError, ValueError, OverflowError):
                    incomplete.append({"ref": ref, "code": "INVALID_NUMERIC_FIELD", "detail": f"Capacitor '{ref}' has non-numeric voltage rating ({wv!r}, {rv!r})."})
                    wv_f, rv_f = 0.0, 0.0
                if wv_f > 0:
                    ratio = rv_f / wv_f
                    if ratio < 1.5 - 1e-9:
                        violations.append(
                            {
                                "ref": ref,
                                "code": "CAP_VOLTAGE_DERATING_INSUFFICIENT",
                                "working_voltage_v": wv_f,
                                "rated_voltage_v": rv_f,
                                "ratio": round(ratio, 3),
                                "detail": f"Capacitor {ref} rated {rv_f}V on {wv_f}V rail ({ratio:.2f}x < 1.5x minimum derating).",
                            }
                        )
                    elif ratio < 2.0 - 1e-9:
                        warnings.append(
                            {
                                "ref": ref,
                                "code": "CAP_VOLTAGE_DERATING_MARGINAL",
                                "working_voltage_v": wv_f,
                                "rated_voltage_v": rv_f,
                                "ratio": round(ratio, 3),
                                "detail": f"Capacitor {ref} derating is {ratio:.2f}x; >=2.0x recommended to limit MLCC DC-bias loss.",
                            }
                        )
            if diel in LOSSY_DIELECTRICS and not _strict_bool_field(entry, "allow_lossy_dielectric", ref, incomplete, default=False):
                violations.append(
                    {
                        "ref": ref,
                        "code": "LOSSY_CAP_DIELECTRIC",
                        "dielectric": diel,
                        "detail": f"Capacitor {ref} uses lossy dielectric '{diel}'; use C0G/NP0 or X7R/X5R.",
                    }
                )
            if role in PRECISION_CAP_ROLES and diel and diel not in ("C0G", "NP0", "COG"):
                warnings.append(
                    {
                        "ref": ref,
                        "code": "PRECISION_CAP_NOT_C0G",
                        "role": role,
                        "dielectric": diel,
                        "detail": f"Capacitor {ref} has precision role '{role}' with dielectric '{diel}'; C0G/NP0 strongly recommended.",
                    }
                )

        # 5. Output stability capacitance range check (v7.0.0 auto-computed from --sch / --netlist OR legacy net_total_cap_uf)
        raw_cap_range = entry.get("output_cap_uf_range")
        raw_net_cap = entry.get("net_total_cap_uf")
        computed_cap_info: dict[str, Any] | None = None
        if not dnp and raw_cap_range is not None:
            if (
                not isinstance(raw_cap_range, (list, tuple))
                or len(raw_cap_range) != 2
                or any(isinstance(v, bool) for v in raw_cap_range)
            ):
                incomplete.append(
                    {
                        "ref": ref,
                        "code": "INVALID_NUMERIC_FIELD",
                        "detail": f"Part '{ref}' output_cap_uf_range must be a 2-element [min_uf, max_uf] array, got {raw_cap_range!r}.",
                    }
                )
            else:
                try:
                    c_min = float(raw_cap_range[0])
                    c_max = float(raw_cap_range[1])
                    range_valid = math.isfinite(c_min) and math.isfinite(c_max) and c_min >= 0.0 and c_max > 0.0 and c_min <= c_max
                except (TypeError, ValueError, OverflowError):
                    range_valid = False
                    c_min, c_max = 0.0, 0.0
                if not range_valid:
                    incomplete.append(
                        {
                            "ref": ref,
                            "code": "INVALID_NUMERIC_FIELD",
                            "detail": f"Part '{ref}' has invalid output_cap_uf_range={raw_cap_range!r} (require 0 <= min_uf <= max_uf, max_uf > 0).",
                        }
                    )
                else:
                    # Try v7.0.0 netlist/schematic auto-computation when netlist/sch provided
                    out_pin = entry.get("output_pin")
                    out_net = entry.get("output_net")
                    ret_net = entry.get("return_net")
                    if parsed_nets is not None and net_components is not None:
                        if out_pin is None and out_net is None:
                            incomplete.append(
                                {
                                    "ref": ref,
                                    "code": "OUTPUT_PIN_OR_NET_MISSING",
                                    "detail": (
                                        f"Part '{ref}' declares output_cap_uf_range=[{c_min:g}, {c_max:g}] uF with "
                                        "--sch/--netlist supplied, but omits both output_pin and output_net."
                                    ),
                                }
                            )
                        else:
                            cap_calc, cap_err, bad_caps, cap_dnp_conflicts = _compute_net_output_cap(
                                ref,
                                str(out_pin) if out_pin is not None else None,
                                str(out_net) if out_net is not None else None,
                                str(ret_net) if ret_net is not None else None,
                                net_components,
                                parsed_nets,
                                parts_by_ref,
                            )
                            for conf in cap_dnp_conflicts:
                                cref = conf["ref"]
                                if cref not in seen_dnp_conflict_refs:
                                    seen_dnp_conflict_refs.add(cref)
                                    violations.append({"code": "DNP_CONFLICT", **conf})
                            if cap_err:
                                incomplete.append({"ref": ref, "code": "OUTPUT_NET_NOT_FOUND", "detail": cap_err})
                            elif bad_caps:
                                incomplete.append(
                                    {
                                        "ref": ref,
                                        "code": "UNPARSEABLE_CAP_VALUE",
                                        "caps": bad_caps,
                                        "detail": f"Cannot parse capacitance value(s) on output net for {ref}: {bad_caps}",
                                    }
                                )
                            elif cap_calc is not None:
                                computed_cap_info = cap_calc
                                comp_uf = cap_calc["computed_net_total_cap_uf"]
                                if comp_uf < c_min - 1e-9 or comp_uf > c_max + 1e-9:
                                    violations.append(
                                        {
                                            "ref": ref,
                                            "code": "OUTPUT_CAP_OUT_OF_RANGE",
                                            "output_net": cap_calc["output_net"],
                                            "output_cap_uf_range": [c_min, c_max],
                                            "computed_net_total_cap_uf": comp_uf,
                                            "included_refs": cap_calc["included_refs"],
                                            "excluded_refs": cap_calc["excluded_refs"],
                                            "detail": (
                                                f"Part {ref} auto-computed output capacitance on net '{cap_calc['output_net']}' "
                                                f"is {comp_uf:g} uF (outside stable range [{c_min:g}, {c_max:g}] uF)."
                                            ),
                                        }
                                    )
                                if raw_net_cap is not None:
                                    try:
                                        if isinstance(raw_net_cap, bool):
                                            raise ValueError("bool")
                                        decl_uf = float(raw_net_cap)
                                        if not (math.isfinite(decl_uf) and decl_uf >= 0.0):
                                            raise ValueError("invalid")
                                        rel_diff = (
                                            abs(decl_uf - comp_uf) / comp_uf
                                            if comp_uf > 1e-12
                                            else (0.0 if decl_uf <= 1e-12 else 1.0)
                                        )
                                        if rel_diff > 0.05 + 1e-9:
                                            violations.append(
                                                {
                                                    "ref": ref,
                                                    "code": "DECLARED_CAP_MISMATCH",
                                                    "output_net": cap_calc["output_net"],
                                                    "declared_net_total_cap_uf": decl_uf,
                                                    "computed_net_total_cap_uf": comp_uf,
                                                    "relative_diff_pct": round(rel_diff * 100.0, 2),
                                                    "included_refs": cap_calc["included_refs"],
                                                    "excluded_refs": cap_calc["excluded_refs"],
                                                    "detail": (
                                                        f"Part {ref} declared net_total_cap_uf={decl_uf:g} uF disagrees with "
                                                        f"schematic/netlist computed {comp_uf:g} uF by {rel_diff * 100:.1f}% (> 5%)."
                                                    ),
                                                }
                                            )
                                    except (TypeError, ValueError, OverflowError):
                                        incomplete.append(
                                            {
                                                "ref": ref,
                                                "code": "INVALID_NUMERIC_FIELD",
                                                "detail": f"Part '{ref}' has invalid net_total_cap_uf={raw_net_cap!r}.",
                                            }
                                        )
                    elif raw_net_cap is None:
                        checks_skipped.append(
                            {
                                "check": "output_cap_autocap",
                                "reason": "neither --sch/--netlist nor net_total_cap_uf was provided",
                            }
                        )
                        incomplete.append(
                            {
                                "ref": ref,
                                "code": "OUTPUT_CAP_NET_TOTAL_UNSPECIFIED",
                                "output_cap_uf_range": [c_min, c_max],
                                "detail": (
                                    f"Part '{ref}' declares output_cap_uf_range=[{c_min:g}, {c_max:g}] uF "
                                    "without --sch/--netlist or net_total_cap_uf."
                                ),
                            }
                        )
                    else:
                        checks_skipped.append(
                            {
                                "check": "output_cap_autocap",
                                "reason": "--sch/--netlist not provided; fell back to self-declared net_total_cap_uf",
                            }
                        )
                        try:
                            if isinstance(raw_net_cap, bool):
                                raise ValueError("bool not allowed")
                            net_cap = float(raw_net_cap)
                            cap_valid = math.isfinite(net_cap) and net_cap >= 0.0
                        except (TypeError, ValueError, OverflowError):
                            cap_valid = False
                            net_cap = 0.0
                        if not cap_valid:
                            incomplete.append(
                                {
                                    "ref": ref,
                                    "code": "INVALID_NUMERIC_FIELD",
                                    "detail": f"Part '{ref}' has invalid net_total_cap_uf={raw_net_cap!r}.",
                                }
                            )
                        elif net_cap < c_min - 1e-9 or net_cap > c_max + 1e-9:
                            violations.append(
                                {
                                    "ref": ref,
                                    "code": "OUTPUT_CAP_OUT_OF_RANGE",
                                    "output_cap_uf_range": [c_min, c_max],
                                    "net_total_cap_uf": net_cap,
                                    "detail": (
                                        f"Part {ref} output net total capacitance {net_cap:g} uF is outside "
                                        f"stable range [{c_min:g}, {c_max:g}] uF."
                                    ),
                                }
                            )

        part_reports.append(
            {
                "ref": ref,
                "mpn": mpn,
                "lcsc": lcsc or None,
                "dnp": dnp,
                "symbol_pins": len(sym_pins) if sym_pins is not None else None,
                "footprint_pads": len(fp_pads) if fp_pads is not None else None,
                "mechanical_pads": mech_pads,
                "catalog": cat_info,
                "checks_skipped": checks_skipped,
                **({"computed_output_cap": computed_cap_info} if computed_cap_info is not None else {}),
            }
        )

    # 6. v7.0.0 Isolation Barrier Withstand Rating Check
    raw_barriers = lock_data.get("isolation_barriers")
    if raw_barriers is not None:
        if not isinstance(raw_barriers, list):
            incomplete.append({"code": "INVALID_ISOLATION_BARRIERS", "detail": "Top-level 'isolation_barriers' must be a list."})
        else:
            for b_idx, barrier in enumerate(raw_barriers):
                if not isinstance(barrier, dict):
                    incomplete.append({"index": b_idx, "code": "INVALID_ISOLATION_BARRIER", "detail": "Each isolation barrier entry must be an object."})
                    continue
                b_name = str(barrier.get("name") or f"barrier_{b_idx + 1}").strip()
                raw_req_vrms = barrier.get("required_withstand_vrms")
                srefs = barrier.get("straddling_refs")
                try:
                    if isinstance(raw_req_vrms, bool) or raw_req_vrms is None:
                        raise ValueError("missing/bool")
                    req_vrms = float(raw_req_vrms)
                    if not (math.isfinite(req_vrms) and req_vrms > 0.0):
                        raise ValueError("<=0")
                except (TypeError, ValueError, OverflowError):
                    incomplete.append(
                        {
                            "barrier": b_name,
                            "code": "INVALID_NUMERIC_FIELD",
                            "detail": f"Isolation barrier '{b_name}' has invalid required_withstand_vrms={raw_req_vrms!r}.",
                        }
                    )
                    continue
                if not isinstance(srefs, list) or not srefs:
                    incomplete.append(
                        {
                            "barrier": b_name,
                            "code": "ISOLATION_BARRIER_EMPTY_REFS",
                            "detail": f"Isolation barrier '{b_name}' must list non-empty straddling_refs.",
                        }
                    )
                    continue

                for raw_sref in srefs:
                    sref = str(raw_sref).strip()
                    p_entry = parts_by_ref.get(sref)
                    if p_entry is None:
                        incomplete.append(
                            {
                                "barrier": b_name,
                                "ref": sref,
                                "code": "ISOLATION_RATING_UNVERIFIED",
                                "blocking_scope": "part",
                                "required_withstand_vrms": req_vrms,
                                "detail": f"Straddling part '{sref}' on isolation barrier '{b_name}' not found in parts.lock.json.",
                            }
                        )
                        continue
                    if effective_dnp_by_ref.get(sref, p_entry.get("dnp") is True):
                        continue

                    lock_vrms: float | None = None
                    rating_src = ""
                    raw_vrms = p_entry.get("isolation_withstand_vrms")
                    raw_vdc = p_entry.get("isolation_withstand_vdc")
                    if raw_vrms is not None:
                        try:
                            if isinstance(raw_vrms, bool):
                                raise ValueError("bool")
                            v = float(raw_vrms)
                            if math.isfinite(v) and v > 0:
                                lock_vrms = v
                                rating_src = f"{v:g} Vrms"
                            else:
                                raise ValueError("<=0")
                        except (TypeError, ValueError, OverflowError):
                            incomplete.append(
                                {
                                    "barrier": b_name,
                                    "ref": sref,
                                    "code": "INVALID_NUMERIC_FIELD",
                                    "detail": f"Part '{sref}' has invalid isolation_withstand_vrms={raw_vrms!r}.",
                                }
                            )
                            continue
                    elif raw_vdc is not None:
                        try:
                            if isinstance(raw_vdc, bool):
                                raise ValueError("bool")
                            vdc = float(raw_vdc)
                            if math.isfinite(vdc) and vdc > 0:
                                lock_vrms = vdc / math.sqrt(2.0)
                                rating_src = f"{vdc:g} Vdc (conservative {lock_vrms:.1f} Vrms = Vdc/sqrt(2))"
                            else:
                                raise ValueError("<=0")
                        except (TypeError, ValueError, OverflowError):
                            incomplete.append(
                                {
                                    "barrier": b_name,
                                    "ref": sref,
                                    "code": "INVALID_NUMERIC_FIELD",
                                    "detail": f"Part '{sref}' has invalid isolation_withstand_vdc={raw_vdc!r}.",
                                }
                            )
                            continue

                    facts_vrms: float | None = None
                    if sref in part_ds_cache:
                        iso_fact = (part_ds_cache[sref].get("facts") or {}).get("isolation_withstand_vrms") or {}
                        if iso_fact.get("status") == "VERIFIED" and iso_fact.get("parsed_value_vrms") is not None:
                            try:
                                fv = float(iso_fact["parsed_value_vrms"])
                                if math.isfinite(fv) and fv > 0:
                                    facts_vrms = fv
                            except (TypeError, ValueError, OverflowError):
                                facts_vrms = None

                    eff_vrms: float | None = None
                    if lock_vrms is not None and facts_vrms is not None:
                        if lock_vrms > facts_vrms + 1e-6:
                            violations.append(
                                {
                                    "barrier": b_name,
                                    "ref": sref,
                                    "code": "ISOLATION_RATING_CONFLICT",
                                    "lock_withstand_vrms": round(lock_vrms, 2),
                                    "datasheet_withstand_vrms": round(facts_vrms, 2),
                                    "detail": (
                                        f"Part '{sref}' lock isolation rating ({lock_vrms:g} Vrms) exceeds verified "
                                        f"datasheet_facts_file rating ({facts_vrms:g} Vrms); using conservative minimum."
                                    ),
                                }
                            )
                        eff_vrms = min(lock_vrms, facts_vrms)
                        rating_src = f"min(lock={lock_vrms:g}, datasheet={facts_vrms:g}) = {eff_vrms:g} Vrms"
                    elif lock_vrms is not None:
                        eff_vrms = lock_vrms
                    elif facts_vrms is not None:
                        eff_vrms = facts_vrms
                        rating_src = f"{eff_vrms:g} Vrms (datasheet_facts_file)"

                    if eff_vrms is None:
                        incomplete.append(
                            {
                                "barrier": b_name,
                                "ref": sref,
                                "code": "ISOLATION_RATING_UNVERIFIED",
                                "blocking_scope": "part",
                                "required_withstand_vrms": req_vrms,
                                "detail": (
                                    f"Straddling part '{sref}' on isolation barrier '{b_name}' (requires {req_vrms:g} Vrms) "
                                    "lacks a verified isolation_withstand_vrms / isolation_withstand_vdc rating."
                                ),
                            }
                        )
                    elif eff_vrms < req_vrms - 1e-6:
                        violations.append(
                            {
                                "barrier": b_name,
                                "ref": sref,
                                "code": "ISOLATION_RATING_INSUFFICIENT",
                                "required_withstand_vrms": req_vrms,
                                "effective_withstand_vrms": round(eff_vrms, 2),
                                "source_rating": rating_src,
                                "detail": (
                                    f"Straddling part '{sref}' on isolation barrier '{b_name}' rated {rating_src} "
                                    f"is below required {req_vrms:g} Vrms."
                                ),
                            }
                        )

    if incomplete:
        rc = EXIT_VALIDATION_INCOMPLETE
        status = "VALIDATION_INCOMPLETE"
        blocking_scope = "part"
    elif violations:
        rc = EXIT_DESIGN_VIOLATION
        status = "DESIGN_VIOLATION"
        blocking_scope = "part"
    elif external_confirmations:
        rc = EXIT_EXTERNAL_CONFIRMATION
        status = "EXTERNAL_CONFIRMATION"
        blocking_scope = "part"
    else:
        rc = EXIT_PASS
        status = "PASS"
        blocking_scope = "none"

    return rc, {
        "status": status,
        "blocking_scope": blocking_scope,
        "assembly_tier": assembly_tier,
        "board_thickness_mm": board_thickness_mm,
        "sch_sha256": sch_sha256,
        "pcb_sha256": pcb_sha256,
        "parts_checked": len(parts),
        "violation_count": len(violations),
        "incomplete_count": len(incomplete),
        "external_confirmation_count": len(external_confirmations),
        "warning_count": len(warnings),
        "violations": violations,
        "incomplete": incomplete,
        "external_confirmations": external_confirmations,
        "warnings": warnings,
        "parts": part_reports,
    }


def _pack_symbols_via_cli(sources: list[Path], symbols: list[str], output: Path) -> tuple[int, dict[str, Any]]:
    packer = shutil.which("kicad-sym-pack")
    if not packer and (Path.home() / ".local/bin/kicad-sym-pack").is_file():
        packer = str(Path.home() / ".local/bin/kicad-sym-pack")
    if not packer:
        return EXIT_TOOL_MISSING, {"status": "TOOL_MISSING_FAIL_CLOSED", "error": "kicad-sym-pack not found in PATH"}
    cmd = [packer, "--output", str(output)]
    for s in sources:
        cmd.extend(["--source", str(s)])
    for sym in symbols:
        cmd.extend(["--symbol", sym])
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=60)
    if proc.returncode != 0:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "error": f"kicad-sym-pack failed: {(proc.stderr or proc.stdout).strip()[:400]}",
        }
    return EXIT_PASS, {"status": "PASS", "packed_symbol_lib": str(output), "stdout": proc.stdout.strip()}


def _write_test_sym(path: Path) -> None:
    path.write_text(
        """(kicad_symbol_lib (version 20231120)
  (symbol "Base8Pin"
    (symbol "Base8Pin_1_1"
      (pin input line (at 0 0 0) (length 2.54) (name "P1") (number "1"))
      (pin input line (at 0 -2.54 0) (length 2.54) (name "P2") (number "2"))
      (pin input line (at 0 -5.08 0) (length 2.54) (name "P3") (number "3"))
      (pin power_in line (at 0 -7.62 0) (length 2.54) (name "GND") (number "4"))
      (pin output line (at 10 0 180) (length 2.54) (name "P5") (number "5"))
      (pin output line (at 10 -2.54 180) (length 2.54) (name "P6") (number "6"))
      (pin output line (at 10 -5.08 180) (length 2.54) (name "P7") (number "7"))
      (pin power_in line (at 10 -7.62 180) (length 2.54) (name "VDD") (number "8"))
    )
  )
  (symbol "Derived8Pin"
    (extends "Base8Pin")
  )
  (symbol "Cap2Pin"
    (symbol "Cap2Pin_1_1"
      (pin passive line (at 0 2.54 270) (length 1.27) (name "~") (number "1"))
      (pin passive line (at 0 -2.54 90) (length 1.27) (name "~") (number "2"))
    )
  )
)
""",
        encoding="utf-8",
    )


def _write_test_fp(path: Path, n_pads: int) -> None:
    pads = "\n".join(
        f'  (pad "{i}" smd rect (at {i * 1.27:.2f} 0) (size 0.6 1.5) (layers "F.Cu" "F.Paste" "F.Mask"))'
        for i in range(1, n_pads + 1)
    )
    path.write_text(f'(footprint "TestFP_{n_pads}" (layer "F.Cu")\n{pads}\n)\n', encoding="utf-8")


def _emit_report(report: dict[str, Any], out: Path | None, exit_code: int) -> None:
    data = _report_json(report, exit_code)
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(data + "\n", encoding="utf-8")
    print(data)


def run_self_test(out: Path | None = None) -> int:
    with tempfile.TemporaryDirectory(prefix="parts_lock_test_") as td:
        root = Path(td)
        sym_lib = root / "local.kicad_sym"
        fp8 = root / "SOIC8.kicad_mod"
        fp16 = root / "SOIC16.kicad_mod"
        fp2 = root / "C_0603.kicad_mod"
        _write_test_sym(sym_lib)
        _write_test_fp(fp8, 8)
        _write_test_fp(fp16, 16)
        _write_test_fp(fp2, 2)

        # Case 1: Clean 8-pin inherited symbol + 8-pin footprint + properly derated X7R cap
        clean_lock = {
            "assembly_tier": "economic",
            "parts": [
                {
                    "ref": "U1",
                    "mpn": "GENERIC-AMP-8",
                    "package": "SOIC-8",
                    "symbol": "Derived8Pin",
                    "symbol_file": str(sym_lib),
                    "footprint_file": str(fp8),
                    "expected_pin_count": 8,
                },
                {
                    "ref": "C1",
                    "mpn": "GENERIC-100N-25V-X7R",
                    "package": "0603",
                    "category": "capacitor",
                    "working_voltage_v": 5.0,
                    "rated_voltage_v": 25.0,
                    "dielectric": "X7R",
                    "symbol": "Cap2Pin",
                    "symbol_file": str(sym_lib),
                    "footprint_file": str(fp2),
                },
            ],
        }
        rc_clean, _ = validate_parts_lock(clean_lock, project_dir=root, use_catalog=False)

        # Case 2: 8-pin symbol mapped to 16-pin footprint -> MUST exit 3
        mismatch_lock = {
            "assembly_tier": "economic",
            "parts": [
                {
                    "ref": "U1",
                    "mpn": "GENERIC-AMP-8",
                    "package": "SOIC-16",
                    "symbol": "Derived8Pin",
                    "symbol_file": str(sym_lib),
                    "footprint_file": str(fp16),
                }
            ],
        }
        rc_mismatch, out_mismatch = validate_parts_lock(mismatch_lock, project_dir=root, use_catalog=False)

        # Case 3: Under-derated 6.3V Y5V 0201 capacitor on 5V rail -> MUST exit 3 with 3 violations
        bad_cap_lock = {
            "assembly_tier": "economic",
            "parts": [
                {
                    "ref": "C2",
                    "mpn": "BAD-CAP",
                    "package": "0201",
                    "category": "capacitor",
                    "working_voltage_v": 5.0,
                    "rated_voltage_v": 6.3,
                    "dielectric": "Y5V",
                }
            ],
        }
        rc_cap, out_cap = validate_parts_lock(bad_cap_lock, project_dir=root, use_catalog=False)

        # Case 4: Missing footprint file -> MUST exit 4
        missing_lock = {
            "assembly_tier": "economic",
            "parts": [
                {
                    "ref": "U2",
                    "mpn": "GENERIC-IC",
                    "symbol": "Derived8Pin",
                    "symbol_file": str(sym_lib),
                    "footprint_file": str(root / "does_not_exist.kicad_mod"),
                }
            ],
        }
        rc_missing, _ = validate_parts_lock(missing_lock, project_dir=root, use_catalog=False)

        # Case 5: Pin-function column shift -> MUST exit 3!
        colshift_lock = {
            "assembly_tier": "economic",
            "parts": [
                {
                    "ref": "U3",
                    "mpn": "GENERIC-AMP-8",
                    "package": "SOIC-8",
                    "symbol": "Derived8Pin",
                    "symbol_file": str(sym_lib),
                    "footprint_file": str(fp8),
                    "pin_functions": {"4": "GPIO_OUT", "8": "VDD"},
                }
            ],
        }
        rc_colshift, out_colshift = validate_parts_lock(colshift_lock, project_dir=root, use_catalog=False)

        # Case 6: Unverifiable empty part entry -> MUST exit 4!
        empty_entry_lock = {"assembly_tier": "economic", "parts": [{"ref": "U9", "mpn": "MYSTERY-IC"}]}
        rc_unverif, _ = validate_parts_lock(empty_entry_lock, project_dir=root, use_catalog=False)

        # Case 7: Unmodified --example-spec template -> MUST exit 4!
        rc_example, out_example = validate_parts_lock(json.loads(EXAMPLE_SPEC), project_dir=root, use_catalog=False)

        # Case 8: Output capacitance range check (legacy)
        cap_range_ok_lock = {
            "assembly_tier": "economic",
            "parts": [
                {
                    "ref": "U_REF_OK",
                    "mpn": "GENERIC-VREF-2V5",
                    "package": "SOT-23-5",
                    "output_cap_uf_range": [0.1, 10.0],
                    "net_total_cap_uf": 2.2,
                }
            ],
        }
        cap_range_bad_lock = {
            "assembly_tier": "economic",
            "parts": [
                {
                    "ref": "U_REF_BAD",
                    "mpn": "GENERIC-VREF-2V5",
                    "package": "SOT-23-5",
                    "output_cap_uf_range": [0.1, 10.0],
                    "net_total_cap_uf": 22.0,
                }
            ],
        }
        rc_caprng_ok, _ = validate_parts_lock(cap_range_ok_lock, project_dir=root, use_catalog=False)
        rc_caprng_bad, out_caprng_bad = validate_parts_lock(cap_range_bad_lock, project_dir=root, use_catalog=False)

        # --- v7.0.0 Self-Tests (All 5 P0 Hardware Defect Checks) ---
        # v7-a: MPN suffix / symbol variant mismatch + local symbol mutation check
        off_dir = root / "official_libs"
        off_dir.mkdir()
        off_lib = off_dir / "GenericMCU.kicad_sym"
        off_lib.write_text(
            '(kicad_symbol_lib (version 20241209)\n'
            '  (symbol "GENMCU_F40C8Tx"\n'
            '    (symbol "GENMCU_F40C8Tx_1_1"\n'
            '      (pin bidirectional line (at 0 0 0) (length 2.54) (name "PB5") (number "1")\n'
            '        (alternate "SPI1_MOSI" bidirectional line)\n'
            '        (alternate "TIM3_CH2" bidirectional line)\n'
            '      )\n'
            '      (pin bidirectional line (at 0 -2.54 0) (length 2.54) (name "PB6") (number "2")\n'
            '        (alternate "I2C1_SCL" bidirectional line)\n'
            '        (alternate "PD_CC2" bidirectional line)\n'
            '      )\n'
            '      (pin power_in line (at 0 -5.08 0) (length 2.54) (name "VDD") (number "3"))\n'
            '      (pin power_in line (at 0 -7.62 0) (length 2.54) (name "GND") (number "4"))\n'
            '    )\n'
            '  )\n'
            '  (symbol "GENMCU_F40C8TxN"\n'
            '    (symbol "GENMCU_F40C8TxN_1_1"\n'
            '      (pin bidirectional line (at 0 0 0) (length 2.54) (name "PB5") (number "1")\n'
            '        (alternate "PD_CC2" bidirectional line)\n'
            '      )\n'
            '      (pin bidirectional line (at 0 -2.54 0) (length 2.54) (name "PB6") (number "2"))\n'
            '      (pin power_in line (at 0 -5.08 0) (length 2.54) (name "VDD") (number "3"))\n'
            '      (pin power_in line (at 0 -7.62 0) (length 2.54) (name "GND") (number "4"))\n'
            '    )\n'
            '  )\n'
            ')\n',
            encoding="utf-8",
        )
        fp4 = root / "QFN4.kicad_mod"
        _write_test_fp(fp4, 4)
        # Ordering MPN GENMCU_F40C8T6N-TR with symbol GENMCU_F40C8Tx -> MUST emit MPN_SYMBOL_VARIANT_MISMATCH (exit 3)!
        v7a_var_lock = {
            "parts": [
                {
                    "ref": "U10",
                    "mpn": "GENMCU_F40C8T6N-TR",
                    "symbol": "GENMCU_F40C8Tx",
                    "symbol_file": str(off_lib),
                    "footprint_file": str(fp4),
                }
            ]
        }
        rc_v7a_var, out_v7a_var = validate_parts_lock(v7a_var_lock, project_dir=root, use_catalog=False, sym_lib_dirs=[off_dir])

        # Local symbol mutation without pin_overrides -> MUST emit LOCAL_SYMBOL_DIVERGES_FROM_LIBRARY (exit 3)!
        mut_lib = root / "project_local.kicad_sym"
        mut_lib.write_text(
            off_lib.read_text(encoding="utf-8").replace('(name "VDD")', '(name "VREF_HACK")'),
            encoding="utf-8",
        )
        v7a_mut_bad = {
            "parts": [
                {
                    "ref": "U11",
                    "mpn": "GENMCU_F40C8T6-TR",
                    "symbol": "GENMCU_F40C8Tx",
                    "symbol_file": str(mut_lib),
                    "footprint_file": str(fp4),
                }
            ]
        }
        rc_v7a_mut_bad, out_v7a_mut_bad = validate_parts_lock(v7a_mut_bad, project_dir=root, use_catalog=False, sym_lib_dirs=[off_dir])

        # Same mutation WITH valid pin_overrides evidence -> MUST PASS (exit 0)!
        v7a_mut_ok = {
            "parts": [
                {
                    "ref": "U11",
                    "mpn": "GENMCU_F40C8T6-TR",
                    "symbol": "GENMCU_F40C8Tx",
                    "symbol_file": str(mut_lib),
                    "footprint_file": str(fp4),
                    "pin_overrides": [
                        {
                            "pin": "3",
                            "name": "VREF_HACK",
                            "evidence": {"pdf_sha256": "a" * 64, "page": 12, "quote": "Pin 3 VREF_HACK"},
                        }
                    ],
                }
            ]
        }
        rc_v7a_mut_ok, _ = validate_parts_lock(v7a_mut_ok, project_dir=root, use_catalog=False, sym_lib_dirs=[off_dir])
        v7_check_a_ok = (
            rc_v7a_var == EXIT_DESIGN_VIOLATION
            and any(v["code"] == "MPN_SYMBOL_VARIANT_MISMATCH" and "GENMCU_F40C8TxN" in v.get("matching_candidates", []) for v in out_v7a_var["violations"])
            and rc_v7a_mut_bad == EXIT_DESIGN_VIOLATION
            and any(v["code"] == "LOCAL_SYMBOL_DIVERGES_FROM_LIBRARY" for v in out_v7a_mut_bad["violations"])
            and rc_v7a_mut_ok == EXIT_PASS
        )

        # v7-b: Peripheral Alternate Function (AF) verification (PB5 does NOT carry PD_CC2, pin 2 DOES!)
        fw_csv = root / "fw_pinout.csv"
        fw_csv.write_text("ref,pin,gpio,function\nU12,1,PB5,PD_CC2\n", encoding="utf-8")
        v7b_lock = {
            "parts": [
                {
                    "ref": "U12",
                    "mpn": "GENMCU_F40C8T6",
                    "symbol": "GENMCU_F40C8Tx",
                    "symbol_file": str(off_lib),
                    "footprint_file": str(fp4),
                }
            ]
        }
        rc_v7b_bad, out_v7b_bad = validate_parts_lock(v7b_lock, project_dir=root, use_catalog=False, firmware_pinout_csv=fw_csv)
        fw_csv_ok = root / "fw_pinout_ok.csv"
        fw_csv_ok.write_text("ref,pin,gpio,function\nU12,2,PB6,PD_CC2\n", encoding="utf-8")
        rc_v7b_ok, _ = validate_parts_lock(v7b_lock, project_dir=root, use_catalog=False, firmware_pinout_csv=fw_csv_ok)
        v7_check_b_ok = (
            rc_v7b_bad == EXIT_DESIGN_VIOLATION
            and any(
                v["code"] == "PIN_FUNCTION_NOT_AVAILABLE" and v.get("pins_carrying_function") == ["2"]
                for v in out_v7b_bad["violations"]
            )
            and rc_v7b_ok == EXIT_PASS
        )

        # v7-c: Connector PCB thickness & tail protrusion check (exit 3 vs exit 6 custom_process_approval vs exit 0)
        v7c_bad = {
            "board_thickness_mm": 1.6,
            "parts": [
                {
                    "ref": "J1",
                    "mpn": "GEN-CONN-THIN",
                    "recommended_pcb_thickness_mm": [0.8, 1.0],
                    "tht_tail_length_mm": 1.1,
                    "mount_style": "hybrid",
                }
            ],
        }
        rc_v7c_bad, out_v7c_bad = validate_parts_lock(v7c_bad, project_dir=root, use_catalog=False)
        v7c_ext = {
            "board_thickness_mm": 1.6,
            "parts": [
                {
                    "ref": "J1",
                    "mpn": "GEN-CONN-THIN",
                    "recommended_pcb_thickness_mm": [0.8, 1.0],
                    "tht_tail_length_mm": 1.1,
                    "mount_style": "hybrid",
                    "custom_process_approval": True,
                }
            ],
        }
        rc_v7c_ext, out_v7c_ext = validate_parts_lock(v7c_ext, project_dir=root, use_catalog=False)
        v7c_ok = {
            "parts": [
                {
                    "ref": "J1",
                    "mpn": "GEN-CONN-STD",
                    "recommended_pcb_thickness_mm": [1.2, 2.0],
                    "tht_tail_length_mm": 2.3,
                    "mount_style": "tht",
                }
            ],
        }
        pcb_16 = root / "board_16.kicad_pcb"
        pcb_16.write_text('(kicad_pcb (version 20240108) (general (thickness 1.6)))\n', encoding="utf-8")
        rc_v7c_ok, out_v7c_ok = validate_parts_lock(v7c_ok, project_dir=root, use_catalog=False, pcb_file=pcb_16)
        v7_check_c_ok = (
            rc_v7c_bad == EXIT_DESIGN_VIOLATION
            and any(v["code"] == "CONNECTOR_PCB_THICKNESS_MISMATCH" for v in out_v7c_bad["violations"])
            and rc_v7c_ext == EXIT_EXTERNAL_CONFIRMATION
            and any(v["code"] == "CONNECTOR_PCB_THICKNESS_MISMATCH" for v in out_v7c_ext["external_confirmations"])
            and rc_v7c_ok == EXIT_PASS
            and out_v7c_ok.get("board_thickness_mm") == 1.6
            and bool(out_v7c_ok.get("pcb_sha256"))
        )

        # v7-d: Netlist & .kicad_sch auto-computed output capacitance (sums non-DNP shunt caps, excludes DNP, catches OUT_OF_RANGE & DECLARED_CAP_MISMATCH)
        net_xml = root / "board.xml"
        net_xml.write_text(
            """<export version="E">
  <components>
    <comp ref="U_VREF"><value>GEN-VREF</value><libsource lib="Reg" part="VREF"/></comp>
    <comp ref="C10"><value>10uF 16V X7R</value><libsource lib="Device" part="C"/></comp>
    <comp ref="C11"><value>10uF</value><libsource lib="Device" part="C"/></comp>
    <comp ref="C12"><value>4.7uF</value><libsource lib="Device" part="C"/><property name="dnp" value="yes"/></comp>
  </components>
  <nets>
    <net code="1" name="VREF_OUT">
      <node ref="U_VREF" pin="4"/>
      <node ref="C10" pin="1"/>
      <node ref="C11" pin="1"/>
      <node ref="C12" pin="1"/>
    </net>
    <net code="2" name="GND">
      <node ref="U_VREF" pin="2"/>
      <node ref="C10" pin="2"/>
      <node ref="C11" pin="2"/>
      <node ref="C12" pin="2"/>
    </net>
  </nets>
</export>""",
            encoding="utf-8",
        )
        v7d_lock = {
            "parts": [
                {
                    "ref": "U_VREF",
                    "mpn": "GEN-VREF",
                    "output_pin": "4",
                    "output_cap_uf_range": [0.1, 10.0],
                    "net_total_cap_uf": 4.7,
                }
            ]
        }
        rc_v7d_bad, out_v7d_bad = validate_parts_lock(v7d_lock, project_dir=root, use_catalog=False, netlist_file=net_xml)
        v7d_codes = {v["code"] for v in out_v7d_bad["violations"]}
        v7d_part_rep = out_v7d_bad["parts"][0].get("computed_output_cap", {})

        # Also test direct .kicad_sch connectivity parsing + sch_sha256 stamping
        sch_test = root / "vref.kicad_sch"
        sch_test.write_text(
            """(kicad_sch (version 20231120)
  (lib_symbols
    (symbol "Reg:VREF"
      (symbol "Reg:VREF_1_1"
        (pin output line (at 10 0 180) (length 2.54) (name "OUT") (number "4"))
        (pin power_in line (at 0 -5 90) (length 2.54) (name "GND") (number "2"))
      )
    )
    (symbol "Device:C"
      (symbol "Device:C_1_1"
        (pin passive line (at 0 2.54 270) (length 1.27) (name "~") (number "1"))
        (pin passive line (at 0 -2.54 90) (length 1.27) (name "~") (number "2"))
      )
    )
    (symbol "power:GND" (power)
      (symbol "power:GND_0_1"
        (pin power_in line (at 0 0 270) (length 0) (name "GND") (number "1"))
      )
    )
  )
  (symbol (lib_id "Reg:VREF") (at 50 50 0) (unit 1)
    (property "Reference" "U_VREF")
    (property "Value" "GEN-VREF")
  )
  (symbol (lib_id "Device:C") (at 70 52.54 0) (unit 1)
    (property "Reference" "C20")
    (property "Value" "2.2uF")
  )
  (symbol (lib_id "Device:C") (at 80 52.54 0) (unit 1) (dnp yes)
    (property "Reference" "C21")
    (property "Value" "47uF")
  )
  (symbol (lib_id "power:GND") (at 70 55.08 0) (unit 1)
    (property "Reference" "#PWR01")
    (property "Value" "GND")
  )
  (symbol (lib_id "power:GND") (at 80 55.08 0) (unit 1)
    (property "Reference" "#PWR02")
    (property "Value" "GND")
  )
  (wire (pts (xy 60 50) (xy 70 50)))
  (wire (pts (xy 70 50) (xy 80 50)))
  (label "VREF_2V5" (at 65 50 0))
)
""",
            encoding="utf-8",
        )
        v7d_sch_lock = {
            "parts": [
                {
                    "ref": "U_VREF",
                    "mpn": "GEN-VREF",
                    "output_pin": "4",
                    "output_cap_uf_range": [0.1, 10.0],
                    "net_total_cap_uf": 2.2,
                }
            ]
        }
        rc_v7d_sch, out_v7d_sch = validate_parts_lock(v7d_sch_lock, project_dir=root, use_catalog=False, sch_file=sch_test)
        v7d_sch_cap = out_v7d_sch["parts"][0].get("computed_output_cap", {})
        v7_check_d_ok = (
            rc_v7d_bad == EXIT_DESIGN_VIOLATION
            and {"OUTPUT_CAP_OUT_OF_RANGE", "DECLARED_CAP_MISMATCH"}.issubset(v7d_codes)
            and abs(float(v7d_part_rep.get("computed_net_total_cap_uf", 0.0)) - 20.0) < 1e-6
            and len(v7d_part_rep.get("included_refs", [])) == 2
            and len(v7d_part_rep.get("excluded_refs", [])) == 1
            and rc_v7d_sch == EXIT_PASS
            and bool(out_v7d_sch.get("sch_sha256"))
            and abs(float(v7d_sch_cap.get("computed_net_total_cap_uf", 0.0)) - 2.2) < 1e-6
            and len(v7d_sch_cap.get("excluded_refs", [])) == 1
        )

        # v7-e: Isolation barrier withstand rating check (insufficient exit 3, unverified exit 4, Vdc/sqrt(2) pass exit 0)
        v7e_bad = {
            "isolation_barriers": [
                {"name": "HV_PRIMARY_SEC", "required_withstand_vrms": 2500, "straddling_refs": ["U_ISO1"]}
            ],
            "parts": [{"ref": "U_ISO1", "mpn": "GEN-ISO-1KV", "isolation_withstand_vrms": 1000}],
        }
        rc_v7e_bad, out_v7e_bad = validate_parts_lock(v7e_bad, project_dir=root, use_catalog=False)

        v7e_unver = {
            "isolation_barriers": [
                {"name": "HV_PRIMARY_SEC", "required_withstand_vrms": 2500, "straddling_refs": ["U_ISO2"]}
            ],
            "parts": [{"ref": "U_ISO2", "mpn": "GEN-ISO-UNK", "lcsc": "C123456"}],
        }
        rc_v7e_unver, out_v7e_unver = validate_parts_lock(v7e_unver, project_dir=root, use_catalog=False)

        v7e_ok = {
            "isolation_barriers": [
                {"name": "HV_PRIMARY_SEC", "required_withstand_vrms": 2500, "straddling_refs": ["U_ISO3"]}
            ],
            "parts": [{"ref": "U_ISO3", "mpn": "GEN-ISO-4KVDC", "isolation_withstand_vdc": 4000}],
        }
        rc_v7e_ok, _ = validate_parts_lock(v7e_ok, project_dir=root, use_catalog=False)
        v7_check_e_ok = (
            rc_v7e_bad == EXIT_DESIGN_VIOLATION
            and any(v["code"] == "ISOLATION_RATING_INSUFFICIENT" for v in out_v7e_bad["violations"])
            and rc_v7e_unver == EXIT_VALIDATION_INCOMPLETE
            and any(v["code"] == "ISOLATION_RATING_UNVERIFIED" for v in out_v7e_unver["incomplete"])
            and rc_v7e_ok == EXIT_PASS
        )

        # v7-f: P0-4/5/6/7 + P1 hardening checks
        # (1) "100 nF" (with space) is NOT DNP, and Conn_01x02 / CH340C on output net are NOT capacitors
        net_p056 = root / "p056.xml"
        net_p056.write_text(
            '<export version="E"><components>'
            '<comp ref="U_LDO"><value>GEN-LDO</value><libsource lib="Reg" part="LDO"/></comp>'
            '<comp ref="C1"><value>100 nF 25V X7R</value><libsource lib="Device" part="C"/></comp>'
            '<comp ref="C2"><value>10uF</value><libsource lib="Device" part="C"/></comp>'
            '<comp ref="J1"><value>Conn_01x02</value><libsource lib="Connector_Generic" part="Conn_01x02"/></comp>'
            '<comp ref="U_USB"><value>CH340C</value><libsource lib="Interface_USB" part="CH340C"/></comp>'
            '</components><nets>'
            '<net code="1" name="+3V3"><node ref="U_LDO" pin="5"/><node ref="C1" pin="1"/><node ref="C2" pin="1"/><node ref="J1" pin="1"/><node ref="U_USB" pin="16"/></net>'
            '<net code="2" name="GND"><node ref="U_LDO" pin="2"/><node ref="C1" pin="2"/><node ref="C2" pin="2"/><node ref="J1" pin="2"/><node ref="U_USB" pin="1"/></net>'
            '<net code="3" name="EMPTY_NET"><node ref="J1" pin="2"/></net>'
            '</nets></export>\n',
            encoding="utf-8",
        )
        lk_p056 = {
            "parts": [
                {"ref": "U_LDO", "mpn": "GEN-LDO", "output_pin": "5", "output_cap_uf_range": [1.0, 20.0], "net_total_cap_uf": 10.1}
            ]
        }
        rc_p056, out_p056 = validate_parts_lock(lk_p056, project_dir=root, use_catalog=False, netlist_file=net_p056)
        p056_cap = out_p056["parts"][0].get("computed_output_cap", {}).get("computed_net_total_cap_uf", 0.0)

        # (2) output_net pointing to net without U_LDO -> exit 4!
        lk_bad_net = {
            "parts": [
                {"ref": "U_LDO", "mpn": "GEN-LDO", "output_net": "EMPTY_NET", "output_cap_uf_range": [0.0, 10.0]}
            ]
        }
        rc_bad_net, _ = validate_parts_lock(lk_bad_net, project_dir=root, use_catalog=False, netlist_file=net_p056)

        # (3) PWR_FLAG on separate rails in flat .kicad_sch must NOT short rails together!
        sch_pwrflag = root / "pwrflag.kicad_sch"
        sch_pwrflag.write_text(
            """(kicad_sch (version 20231120)
  (lib_symbols
    (symbol "Reg:LDO"
      (symbol "Reg:LDO_1_1"
        (pin power_in line (at 0 0 0) (length 2.54) (name "IN") (number "1"))
        (pin output line (at 10 0 180) (length 2.54) (name "OUT") (number "5"))
      )
    )
    (symbol "Device:C"
      (symbol "Device:C_1_1"
        (pin passive line (at 0 2.54 270) (length 1.27) (name "~") (number "1"))
        (pin passive line (at 0 -2.54 90) (length 1.27) (name "~") (number "2"))
      )
    )
    (symbol "power:GND" (power) (symbol "power:GND_0_1" (pin power_in line (at 0 0 270) (length 0) (name "GND") (number "1"))))
    (symbol "power:PWR_FLAG" (power) (symbol "power:PWR_FLAG_0_1" (pin power_out line (at 0 0 90) (length 0) (name "pwr") (number "1"))))
  )
  (symbol (lib_id "Reg:LDO") (at 50 50 0) (unit 1) (property "Reference" "U_LDO") (property "Value" "GEN-LDO"))
  (symbol (lib_id "Device:C") (at 40 52.54 0) (unit 1) (property "Reference" "C_IN") (property "Value" "47uF"))
  (symbol (lib_id "Device:C") (at 70 52.54 0) (unit 1) (property "Reference" "C_OUT") (property "Value" "4.7uF"))
  (symbol (lib_id "power:GND") (at 40 55.08 0) (unit 1) (property "Reference" "#PWR01") (property "Value" "GND"))
  (symbol (lib_id "power:GND") (at 70 55.08 0) (unit 1) (property "Reference" "#PWR02") (property "Value" "GND"))
  (symbol (lib_id "power:PWR_FLAG") (at 40 50 0) (unit 1) (property "Reference" "#FLG01") (property "Value" "PWR_FLAG"))
  (symbol (lib_id "power:PWR_FLAG") (at 70 50 0) (unit 1) (property "Reference" "#FLG02") (property "Value" "PWR_FLAG"))
  (wire (pts (xy 40 50) (xy 50 50)))
  (wire (pts (xy 60 50) (xy 70 50)))
)
""",
            encoding="utf-8",
        )
        lk_pf = {"parts": [{"ref": "U_LDO", "mpn": "GEN-LDO", "output_pin": "5", "output_cap_uf_range": [1.0, 10.0], "net_total_cap_uf": 4.7}]}
        rc_pf, out_pf = validate_parts_lock(lk_pf, project_dir=root, use_catalog=False, sch_file=sch_pwrflag)
        pf_cap = out_pf["parts"][0].get("computed_output_cap", {}).get("computed_net_total_cap_uf", 0.0)

        # (4) Alternate mutation detected in LOCAL_SYMBOL_DIVERGES_FROM_LIBRARY + compound AF requires ALL tokens + AF_TABLE_UNAVAILABLE + BOM CSV + strict bool dnp
        alt_mut_lib = root / "alt_mut.kicad_sym"
        alt_mut_lib.write_text(
            off_lib.read_text(encoding="utf-8").replace(
                '(alternate "TIM3_CH2" bidirectional line)',
                '(alternate "TIM3_CH2" bidirectional line)\n        (alternate "PD_CC2" bidirectional line)',
            ),
            encoding="utf-8",
        )
        rc_alt_mut, out_alt_mut = validate_parts_lock(
            {"parts": [{"ref": "U11", "mpn": "GENMCU_F40C8T6", "symbol": "GENMCU_F40C8Tx", "symbol_file": str(alt_mut_lib), "footprint_file": str(fp4)}]},
            project_dir=root,
            use_catalog=False,
            sym_lib_dirs=[off_dir],
        )
        rc_comp_af, out_comp_af = validate_parts_lock(
            {"parts": [{"ref": "U12", "mpn": "GENMCU_F40C8T6", "symbol": "GENMCU_F40C8Tx", "symbol_file": str(off_lib), "footprint_file": str(fp4), "required_pin_functions": {"1": "PB5/PD_CC2"}}]},
            project_dir=root,
            use_catalog=False,
        )
        # Symbol without alternates -> AF_TABLE_UNAVAILABLE (exit 4)
        noalt_lib = root / "noalt.kicad_sym"
        noalt_lib.write_text(
            '(kicad_symbol_lib (version 20241209) (symbol "ESP_MINI" (symbol "ESP_MINI_1_1" '
            '(pin bidirectional line (at 0 0 0) (length 2.54) (name "IO4") (number "1")) '
            '(pin power_in line (at 0 -2.54 0) (length 2.54) (name "GND") (number "2")))))\n',
            encoding="utf-8",
        )
        rc_noalt, out_noalt = validate_parts_lock(
            {"parts": [{"ref": "U_ESP", "mpn": "ESP-MINI", "symbol": "ESP_MINI", "symbol_file": str(noalt_lib), "required_pin_functions": {"1": "I2C_SDA"}}]},
            project_dir=root,
            use_catalog=False,
        )
        # UTF-8 BOM CSV
        bom_csv = root / "bom_fw.csv"
        bom_csv.write_text("\ufeffref,pin,gpio,function\nU12,2,PB6,PD_CC2\n", encoding="utf-8")
        rc_bom, _ = validate_parts_lock(v7b_lock, project_dir=root, use_catalog=False, firmware_pinout_csv=bom_csv)
        # "dnp": "no" -> INVALID_BOOLEAN_FIELD exit 4
        rc_dnp_str, out_dnp_str = validate_parts_lock(
            {"parts": [{"ref": "U_DNP", "mpn": "GEN-X", "dnp": "no", "lcsc": "C123456"}]},
            project_dir=root,
            use_catalog=False,
        )
        # Unrelated official_symbol_file -> exit 4 OFFICIAL_SYMBOL_PARSE_ERROR
        rc_bad_off, out_bad_off = validate_parts_lock(
            {"parts": [{"ref": "U11", "mpn": "GENMCU_F40C8T6", "symbol": "GENMCU_F40C8Tx", "symbol_file": str(mut_lib), "official_symbol_file": str(sym_lib), "footprint_file": str(fp4)}]},
            project_dir=root,
            use_catalog=False,
        )
        # Forged datasheet_facts_file without tool_sha256/source_sha256 -> exit 4 DATASHEET_FACTS_UNVERIFIED_PROVENANCE
        forged_facts = root / "forged_facts.json"
        forged_facts.write_text(
            json.dumps({"facts": {"isolation_withstand_vrms": {"status": "VERIFIED", "parsed_value_vrms": 5000}}}),
            encoding="utf-8",
        )
        rc_forged, out_forged = validate_parts_lock(
            {
                "isolation_barriers": [{"name": "HV", "required_withstand_vrms": 3000, "straddling_refs": ["U_F"]}],
                "parts": [{"ref": "U_F", "mpn": "GEN-ISO", "datasheet_facts_file": str(forged_facts)}],
            },
            project_dir=root,
            use_catalog=False,
        )
        v7_hardening_ok = (
            rc_p056 == EXIT_PASS
            and abs(p056_cap - 10.1) < 1e-6
            and rc_bad_net == EXIT_VALIDATION_INCOMPLETE
            and rc_pf == EXIT_PASS
            and abs(pf_cap - 4.7) < 1e-6
            and rc_alt_mut == EXIT_DESIGN_VIOLATION
            and any(v["code"] == "LOCAL_SYMBOL_DIVERGES_FROM_LIBRARY" for v in out_alt_mut["violations"])
            and rc_comp_af == EXIT_DESIGN_VIOLATION
            and any(v["code"] == "PIN_FUNCTION_NOT_AVAILABLE" for v in out_comp_af["violations"])
            and rc_noalt == EXIT_VALIDATION_INCOMPLETE
            and any(v["code"] == "AF_TABLE_UNAVAILABLE" for v in out_noalt["incomplete"])
            and rc_bom == EXIT_PASS
            and rc_dnp_str == EXIT_VALIDATION_INCOMPLETE
            and any(v["code"] == "INVALID_BOOLEAN_FIELD" for v in out_dnp_str["incomplete"])
            and rc_bad_off == EXIT_VALIDATION_INCOMPLETE
            and any(v["code"] == "OFFICIAL_SYMBOL_PARSE_ERROR" for v in out_bad_off["incomplete"])
            and rc_forged == EXIT_VALIDATION_INCOMPLETE
            and any(v["code"] == "DATASHEET_FACTS_UNVERIFIED_PROVENANCE" for v in out_forged["incomplete"])
            and isinstance(out_p056["parts"][0].get("checks_skipped"), list)
        )

        cap_codes = {v["code"] for v in out_cap["violations"]}
        ok = (
            rc_clean == EXIT_PASS
            and rc_mismatch == EXIT_DESIGN_VIOLATION
            and any(v["code"] == "FOOTPRINT_PIN_MISMATCH" for v in out_mismatch["violations"])
            and rc_cap == EXIT_DESIGN_VIOLATION
            and {"ECONOMIC_FORBIDDEN_PACKAGE", "CAP_VOLTAGE_DERATING_INSUFFICIENT", "LOSSY_CAP_DIELECTRIC"}.issubset(cap_codes)
            and rc_missing == EXIT_VALIDATION_INCOMPLETE
            and rc_colshift == EXIT_DESIGN_VIOLATION
            and any(v["code"] == "SYMBOL_PIN_FUNCTION_MISMATCH" for v in out_colshift["violations"])
            and rc_unverif == EXIT_VALIDATION_INCOMPLETE
            and rc_example == EXIT_VALIDATION_INCOMPLETE
            and out_example.get("reason") == "EXAMPLE_SPEC_UNMODIFIED"
            and rc_caprng_ok == EXIT_PASS
            and rc_caprng_bad == EXIT_DESIGN_VIOLATION
            and any(v["code"] == "OUTPUT_CAP_OUT_OF_RANGE" for v in out_caprng_bad["violations"])
            and v7_check_a_ok
            and v7_check_b_ok
            and v7_check_c_ok
            and v7_check_d_ok
            and v7_check_e_ok
            and v7_hardening_ok
        )
        _emit_report(
            {
                "self_test": "PASS" if ok else "FAIL",
                "clean_rc": rc_clean,
                "pin_mismatch_rc": rc_mismatch,
                "bad_cap_rc": rc_cap,
                "bad_cap_codes": sorted(cap_codes),
                "missing_file_rc": rc_missing,
                "pin_function_colshift_rc": rc_colshift,
                "unverifiable_entry_rc": rc_unverif,
                "example_spec_rejected_rc": rc_example,
                "v7_mpn_variant_and_mutation_ok": v7_check_a_ok,
                "v7_peripheral_af_ok": v7_check_b_ok,
                "v7_connector_thickness_ok": v7_check_c_ok,
                "v7_netlist_auto_cap_ok": v7_check_d_ok,
                "v7_isolation_barrier_ok": v7_check_e_ok,
                "v7_p0_p1_hardening_ok": v7_hardening_ok,
            },
            out,
            0 if ok else 1,
        )
        return 0 if ok else 1


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Validate parts.lock.json (symbol-footprint pin match, MPN variant, AF, connector thickness, auto cap, isolation, LCSC catalog)."
    )
    parser.add_argument("--lock", type=Path, help="Path to parts.lock.json")
    parser.add_argument("--project-dir", type=Path, help="Project directory for resolving relative library paths")
    parser.add_argument("--sym-lib-dir", type=Path, action="append", default=[], help="Directory containing official .kicad_sym libraries (repeatable)")
    parser.add_argument("--firmware-pinout", type=Path, help="Optional CSV (ref,pin,gpio/net,function) for peripheral AF verification")
    parser.add_argument("--pcb", type=Path, help="Optional .kicad_pcb file for extracting board thickness and stamping pcb_sha256")
    parser.add_argument("--sch", type=Path, help="Optional .kicad_sch file for auto-computing output net capacitance and stamping sch_sha256")
    parser.add_argument("--netlist", type=Path, help="Optional KiCad XML netlist file for auto-computing output net capacitance")
    parser.add_argument("--no-catalog", action="store_true", help="Skip offline jlc-catalog lookup")
    parser.add_argument("--strict-tier", action="store_true", help="Fail (exit 3) if expected_tier mismatches offline catalog")
    parser.add_argument("--pack-symbols", type=Path, help="Optional output packed .kicad_sym built via kicad-sym-pack")
    parser.add_argument("--sym-source", type=Path, action="append", default=[], help="Source .kicad_symdir or .kicad_sym for --pack-symbols")
    parser.add_argument("--sym-name", action="append", default=[], help="Symbol name to pack (repeatable)")
    parser.add_argument("--example-spec", action="store_true", help="Print a minimal JSON specification and exit")
    parser.add_argument("--self-test", action="store_true", help="Run built-in pin-mismatch, derating, and v7 P0 hardware self-tests")
    parser.add_argument("--out", type=Path, help="Write the JSON report to this path as well as stdout")
    return parser.parse_args()


def _main_inner(args: argparse.Namespace) -> int:
    if args.example_spec:
        print(EXAMPLE_SPEC)
        return 0

    if args.self_test:
        return run_self_test(args.out)

    pack_out: dict[str, Any] | None = None
    if args.pack_symbols:
        rc, pack_out = _pack_symbols_via_cli(args.sym_source, args.sym_name, args.pack_symbols)
        if rc != EXIT_PASS or not args.lock:
            _emit_report(pack_out, args.out, rc)
            return rc

    if not args.lock:
        _emit_report(
            {"status": "VALIDATION_INCOMPLETE", "error": "Missing --lock or --pack-symbols"},
            args.out,
            EXIT_VALIDATION_INCOMPLETE,
        )
        return EXIT_VALIDATION_INCOMPLETE

    try:
        lock_raw = args.lock.read_bytes()
        spec_sha256 = hashlib.sha256(lock_raw).hexdigest()
        lock_data = json.loads(lock_raw.decode("utf-8"))
    except Exception as exc:
        _emit_report(
            {"status": "VALIDATION_INCOMPLETE", "error": f"Failed to read lock JSON: {exc}"},
            args.out,
            EXIT_VALIDATION_INCOMPLETE,
        )
        return EXIT_VALIDATION_INCOMPLETE

    pdir = args.project_dir or args.lock.parent
    rc, result = validate_parts_lock(
        lock_data,
        project_dir=pdir,
        use_catalog=not args.no_catalog,
        strict_tier=args.strict_tier,
        sym_lib_dirs=args.sym_lib_dir,
        firmware_pinout_csv=args.firmware_pinout,
        pcb_file=args.pcb,
        sch_file=args.sch,
        netlist_file=args.netlist,
    )
    result["spec_sha256"] = spec_sha256
    if pack_out is not None:
        result["symbol_pack"] = pack_out
    _emit_report(result, args.out, rc)
    return rc


def main() -> int:
    args = _parse_args()
    try:
        return _main_inner(args)
    except Exception as exc:
        report = {"status": "ERROR", "exit_code": EXIT_VALIDATION_INCOMPLETE, "error": f"{type(exc).__name__}: {exc}"}
        try:
            _emit_report(report, args.out, EXIT_VALIDATION_INCOMPLETE)
        except OSError:
            print(_report_json(report, EXIT_VALIDATION_INCOMPLETE))
        return EXIT_VALIDATION_INCOMPLETE


if __name__ == "__main__":
    sys.exit(main())

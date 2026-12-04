#!/usr/bin/env python3
"""Pure-MIT Routing & Deterministic Copper-Repair Algorithm Engine (v7.0.0).

Implements five publication-grade PCB routing and deterministic copper-repair
algorithms using 100% pure MIT Python + NumPy/SciPy/Shapely + `em_geometry_ir`
(ZERO private KRT imports, ZERO hardcoded board/IC overfitting):

  - Layer Policy Engine: Automatic inner plane-layer detection (`--layers auto`),
    Specctra DSN layer-restriction patching, and strict baseline-vs-candidate
    forbidden-layer track diffing.
  - Algorithm A (`infer_diff_pair_chain`, `route_coupled_diff_chain`):
    Multi-pad differential-pair chain inference (handling reversible connectors
    with parallel same-net pads and detecting out-of-order ESD/TVS placement
    conflicts), symmetric 45-degree fine-pitch escape fanout, octilinear
    (0/45/90-degree) coupled centerline A* with bend & obstacle-proximity
    clearance costs, exact mitered parallel offset generation (zero T-stubs
    through inline TVS pads), DRC-verified 45-degree chamfered trombone skew
    compensation, and deterministic UUID locking.
  - Algorithm B (`synthesize_staggered_fanout`):
    Heavy-copper / fine-pitch multi-row staggered dogbone fanout synthesizer
    with exact Shapely clearance, off-pad (zero VIPPO), keepout, and board-edge
    verification.
  - Algorithm C (`clean_redundant_copper`):
    Pure-MIT graph-theoretic redundant copper cleaner performing collinear
    merging, iterative 3D dangling-stub & dead-via pruning, and
    connectivity-preserving redundant cycle removal (within +5% shortest-path
    bound) while strictly protecting power/ground/zone, Kelvin/sense/guard,
    differential-pair, and locked copper.
  - Algorithm D (`stitch_isolated_islands`):
    Exact branch-and-bound `polylabel` maximum-inscribed-circle isolated
    plane-island auto-stitcher distinguishing pad-carrying vs copper-only
    islands while strictly respecting SMD pads (zero VIPPO), drills, foreign
    copper, board edge, and galvanic isolation keepout moats.
  - Algorithm E (`reinforce_via_bank`):
    Parallel off-pad via-bank reinforcer searching overlapping same-net copper
    layers in expanding radii (1.5 -> 4.0 -> 8.0 mm) with exact clearance,
    zero-VIPPO, keepout, and pairwise via-spacing enforcement.

Unified Semantic Exit Codes:
    0 = PASS
    1 = TOOL_MISSING
    3 = DESIGN_VIOLATION
    4 = VALIDATION_INCOMPLETE
"""

from __future__ import annotations

import argparse
import hashlib
import heapq
import importlib.util
import json
import math
import re
import sys
import tempfile
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from scipy import ndimage
from shapely import affinity
from shapely.geometry import (
    GeometryCollection,
    LineString,
    MultiPolygon,
    Point,
    Polygon,
    box as shp_box,
)
from shapely.ops import nearest_points, unary_union
from shapely.validation import make_valid


EXIT_PASS = 0
EXIT_TOOL_MISSING = 1
EXIT_DESIGN_VIOLATION = 3
EXIT_VALIDATION_INCOMPLETE = 4

SCHEMA_VERSION = "v7.0.0"
TOOL_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()

# Generic net-role patterns (zero board/part overfitting)
_POWER_NET_RE = re.compile(
    r"(?:^|[/_\-.])(?:GND|PGND|AGND|DGND|EGND|SGND|CHASSIS|EARTH|VSS|VDD|VCC|"
    r"VBUS|VBAT|VOUT|VIN|VSYS|VREG|PWR|POWER|RAIL|AVDD|DVDD|PVDD|AVCC|DVCC|"
    r"[+-]?\d+(?:V\d*|P\d+V|\.\d+V)|V\d+P\d+)(?:$|[/_\-.])",
    re.IGNORECASE,
)
_PROTECT_SIGNAL_RE = re.compile(
    r"(?:SENSE|KELVIN|GUARD|SHIELD|ISNS|VSNS|CSENSE|VSENSE|FEEDBACK|"
    r"(?:^|[/_\-.])(?:FB|CLK|CLOCK|MCLK|SCLK|BCLK|LRCLK|SCK|SWCLK|TCK|DQS)(?:$|[/_\-.])|"
    r"_(?:P|N|DP|DN)$|[+-]$)",
    re.IGNORECASE,
)

# 8 octilinear grid directions: E, NE, N, NW, W, SW, S, SE
_OCT_DIRS: tuple[tuple[int, int], ...] = (
    (1, 0),
    (1, 1),
    (0, 1),
    (-1, 1),
    (-1, 0),
    (-1, -1),
    (0, -1),
    (1, -1),
)
_SQRT2 = math.sqrt(2.0)


# ---------------------------------------------------------------------------
# Lazy Shared Loaders (`em_geometry_ir`, `emc_si_gate`)
# ---------------------------------------------------------------------------

_EMIR_CACHE: Any = None
_EMC_CACHE: Any = None
_BOARD_TX_CACHE: Any = None


def _load_board_transaction() -> Any:
    """Lazily load shared `BoardTransaction` from `core/pcbkit/transaction.py`."""
    global _BOARD_TX_CACHE
    if _BOARD_TX_CACHE is not None:
        return _BOARD_TX_CACHE
    tx_path = Path(__file__).resolve().parents[3] / "core" / "pcbkit" / "transaction.py"
    if not tx_path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("pcbkit_transaction_route_alg", str(tx_path))
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["pcbkit_transaction_route_alg"] = mod
    spec.loader.exec_module(mod)
    _BOARD_TX_CACHE = getattr(mod, "BoardTransaction", None)
    return _BOARD_TX_CACHE


def _load_em_geometry_ir() -> Any:
    global _EMIR_CACHE
    if _EMIR_CACHE is not None:
        return _EMIR_CACHE
    ir_path = (
        Path(__file__).resolve().parents[2]
        / "pcb-verify-sim"
        / "scripts"
        / "em_geometry_ir.py"
    )
    if not ir_path.is_file():
        raise ImportError(f"Required shared module em_geometry_ir.py not found at {ir_path}")
    spec = importlib.util.spec_from_file_location("em_geometry_ir_route_alg", str(ir_path))
    if spec is None or spec.loader is None:
        raise ImportError(f"Failed to load module spec from {ir_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["em_geometry_ir_route_alg"] = mod
    spec.loader.exec_module(mod)
    _EMIR_CACHE = mod
    return mod


def _load_emc_si_gate() -> Any:
    global _EMC_CACHE
    if _EMC_CACHE is not None:
        return _EMC_CACHE
    emc_path = Path(__file__).resolve().parent / "emc_si_gate.py"
    if not emc_path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("emc_si_gate_route_alg", str(emc_path))
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["emc_si_gate_route_alg"] = mod
    spec.loader.exec_module(mod)
    _EMC_CACHE = mod
    return mod


# ---------------------------------------------------------------------------
# Shared S-Expression, Geometry & KiCad Emission Helpers
# ---------------------------------------------------------------------------

def _net_matches(actual: str, target: str) -> bool:
    if not actual or not target:
        return False
    if actual == target:
        return True
    return actual.strip().lstrip("/") == target.strip().lstrip("/")


def _clean_polygons(geom: Any) -> list[Polygon]:
    if geom is None or geom.is_empty:
        return []
    if not geom.is_valid:
        try:
            geom = make_valid(geom)
        except Exception:
            geom = geom.buffer(0)
    out: list[Polygon] = []
    if isinstance(geom, Polygon):
        if not geom.is_empty and geom.area > 1e-10:
            out.append(geom)
    elif isinstance(geom, (MultiPolygon, GeometryCollection)):
        for g in geom.geoms:
            out.extend(_clean_polygons(g))
    return out


def _safe_union(geoms: list[Any]) -> Any:
    valid = [g for g in geoms if g is not None and not g.is_empty]
    if not valid:
        return Polygon()
    try:
        u = unary_union(valid)
    except Exception:
        cleaned = []
        for g in valid:
            try:
                cleaned.append(make_valid(g))
            except Exception:
                cleaned.append(g.buffer(0))
        u = unary_union(cleaned)
    return u


def _deterministic_uuid(seed: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, f"pcb-route-v7:{seed}"))


def _fmt_num(val: float) -> str:
    s = f"{val:.5f}".rstrip("0").rstrip(".")
    return "0" if s in ("", "-0") else s


def _find_child(node: list[Any], tag: str) -> list[Any] | None:
    for ch in node[1:]:
        if isinstance(ch, list) and ch and isinstance(ch[0], str) and ch[0] == tag:
            return ch
    return None


def _find_children(node: list[Any], tag: str) -> list[list[Any]]:
    return [ch for ch in node[1:] if isinstance(ch, list) and ch and isinstance(ch[0], str) and ch[0] == tag]


def _strip_kicad_line_comments(text: str) -> str:
    """Strip KiCad `#` line-start comments (outside quoted strings) while preserving line structure."""
    if "#" not in text:
        return text
    out: list[str] = []
    n = len(text)
    i = 0
    in_str = False
    esc = False
    line_start = True
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            if c == "\n":
                line_start = True
            i += 1
            continue
        if c == "#" and line_start:
            nl = text.find("\n", i)
            if nl == -1:
                break
            out.append("\n")
            i = nl + 1
            line_start = True
            continue
        if c == '"':
            in_str = True
            line_start = False
            out.append(c)
            i += 1
            continue
        out.append(c)
        if c == "\n":
            line_start = True
        elif c not in " \t\r":
            line_start = False
        i += 1
    return "".join(out)


def _parse_kicad_sexpr(emir: Any, text: str) -> list[Any]:
    """Parse KiCad S-expression safely handling KiCad `#` line-start comments."""
    return emir.parse_sexpr_strict(_strip_kicad_line_comments(text))


def _extract_board_ir_safe(emir: Any, pcb_path: Path) -> Any:
    """Extract BoardIR even if the PCB contains KiCad `#` line-start comments."""
    text = pcb_path.read_text(encoding="utf-8", errors="strict")
    stripped = _strip_kicad_line_comments(text)
    if stripped == text:
        return emir.extract_board_ir(pcb_path)
    with tempfile.NamedTemporaryFile(mode="w", suffix=".kicad_pcb", encoding="utf-8", delete=True) as tf:
        tf.write(stripped)
        tf.flush()
        return emir.extract_board_ir(Path(tf.name))


def _scan_top_level_kicad_pcb(pcb_text: str) -> tuple[list[tuple[str, int, int, str]], int]:
    """KiCad S-expression lexer locating top-level children and the true closing `)` of `(kicad_pcb ...)`.

    Handles quoted strings with escapes, KiCad `#` line-start comments (per `dsnlexer.cpp`),
    and `;` line comments outside quoted strings.
    Returns `(spans, root_close_idx)` where `root_close_idx` is the exact index of the
    closing `)` of `(kicad_pcb ...)` or `-1` if malformed/unclosed.
    """
    n = len(pcb_text)
    i = 0
    in_str = False
    esc = False
    line_start = True
    depth = 0
    root_entered = False
    root_close_idx = -1
    child_start = -1
    spans: list[tuple[str, int, int, str]] = []

    while i < n:
        c = pcb_text[i]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            if c == "\n":
                line_start = True
            i += 1
            continue

        if (c == "#" and line_start) or c == ";":
            nl = pcb_text.find("\n", i)
            if nl == -1:
                break
            i = nl + 1
            line_start = True
            continue
        if c == '"':
            in_str = True
            line_start = False
            i += 1
            continue
        if c == "\n":
            line_start = True
            i += 1
            continue
        if c in " \t\r":
            i += 1
            continue

        line_start = False
        if c == "(":
            depth += 1
            if depth == 1 and not root_entered:
                # Verify this top-level list is `(kicad_pcb ...)`
                j = i + 1
                while j < n and pcb_text[j] in " \t\r\n":
                    j += 1
                k = j
                while k < n and pcb_text[k] not in ' \t\r\n()"':
                    k += 1
                if pcb_text[j:k] == "kicad_pcb":
                    root_entered = True
            elif depth == 2 and root_entered:
                child_start = i
            i += 1
            continue
        if c == ")":
            if depth == 2 and root_entered and child_start >= 0:
                raw = pcb_text[child_start : i + 1]
                j = child_start + 1
                while j < i and pcb_text[j] in " \t\r\n":
                    j += 1
                k = j
                while k < i and pcb_text[k] not in ' \t\r\n()"':
                    k += 1
                tag = pcb_text[j:k]
                spans.append((tag, child_start, i + 1, raw))
                child_start = -1
            depth -= 1
            if depth == 0 and root_entered:
                root_close_idx = i
                break
            if depth < 0:
                return spans, -1
            i += 1
            continue
        i += 1
    return spans, root_close_idx


def _extract_top_level_spans(pcb_text: str) -> list[tuple[str, int, int, str]]:
    """Scan top-level child S-expressions inside `(kicad_pcb ...)` with exact char spans.

    Returns list of `(tag, start_idx, end_idx, raw_slice)` for every top-level child
    list inside the root `(kicad_pcb ...)` expression. Preserves byte-exact offsets
    for surgical deletion, locking, and inspection without reformatting the board.
    """
    spans, _ = _scan_top_level_kicad_pcb(pcb_text)
    return spans


def _parse_net_table(root: list[Any]) -> tuple[dict[int, str], dict[str, int]]:
    id_to_net: dict[int, str] = {}
    net_to_id: dict[str, int] = {}
    for nn in _find_children(root, "net"):
        if len(nn) >= 3:
            try:
                nid = int(str(nn[1]))
                name = str(nn[2])
                id_to_net[nid] = name
                if name and name not in net_to_id:
                    net_to_id[name] = nid
            except ValueError:
                pass
    return id_to_net, net_to_id


def _net_token_str(net_name: str, net_to_id: dict[str, int]) -> str:
    if net_name in net_to_id:
        return f"(net {net_to_id[net_name]})"
    for k, nid in net_to_id.items():
        if _net_matches(k, net_name):
            return f"(net {nid})"
    escaped = net_name.replace("\\", "\\\\").replace('"', '\\"')
    return f'(net "{escaped}")'


def _format_segment_sexpr(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    width: float,
    layer: str,
    net_tok: str,
    uid: str,
    *,
    locked: bool = False,
) -> str:
    lock_s = " (locked yes)" if locked else ""
    return (
        f'  (segment (start {_fmt_num(x1)} {_fmt_num(y1)}) (end {_fmt_num(x2)} {_fmt_num(y2)}) '
        f'(width {_fmt_num(width)}) (layer "{layer}") {net_tok}{lock_s} (uuid "{uid}"))'
    )


def _format_via_sexpr(
    x: float,
    y: float,
    size: float,
    drill: float,
    layers: tuple[str, str],
    net_tok: str,
    uid: str,
    *,
    locked: bool = False,
) -> str:
    lock_s = " (locked yes)" if locked else ""
    return (
        f'  (via (at {_fmt_num(x)} {_fmt_num(y)}) (size {_fmt_num(size)}) (drill {_fmt_num(drill)}) '
        f'(layers "{layers[0]}" "{layers[1]}") {net_tok}{lock_s} (uuid "{uid}"))'
    )


def _insert_primitives_into_pcb(pcb_text: str, lines: list[str]) -> str:
    if not lines:
        return pcb_text
    before_spans, root_close_idx = _scan_top_level_kicad_pcb(pcb_text)
    if root_close_idx < 0:
        raise ValueError("Malformed .kicad_pcb: missing closing parenthesis for top-level (kicad_pcb ...)")
    prefix = pcb_text[:root_close_idx]
    if prefix and not prefix.endswith("\n"):
        prefix += "\n"
    body = "\n".join(lines) + "\n"
    out_text = prefix + body + pcb_text[root_close_idx:]

    # Re-parse top-level spans to guarantee every inserted primitive landed inside `(kicad_pcb ...)`
    after_spans, after_close_idx = _scan_top_level_kicad_pcb(out_text)
    if after_close_idx < 0:
        raise ValueError("S-expression root became malformed after primitive insertion")
    exp_segs = sum(1 for ln in lines if ln.lstrip().startswith("(segment"))
    exp_vias = sum(1 for ln in lines if ln.lstrip().startswith("(via"))
    exp_arcs = sum(1 for ln in lines if ln.lstrip().startswith("(arc"))
    exp_zones = sum(1 for ln in lines if ln.lstrip().startswith("(zone"))
    before_segs = sum(1 for tag, _, _, _ in before_spans if tag == "segment")
    before_vias = sum(1 for tag, _, _, _ in before_spans if tag == "via")
    before_arcs = sum(1 for tag, _, _, _ in before_spans if tag == "arc")
    before_zones = sum(1 for tag, _, _, _ in before_spans if tag == "zone")
    after_segs = sum(1 for tag, _, _, _ in after_spans if tag == "segment")
    after_vias = sum(1 for tag, _, _, _ in after_spans if tag == "via")
    after_arcs = sum(1 for tag, _, _, _ in after_spans if tag == "arc")
    after_zones = sum(1 for tag, _, _, _ in after_spans if tag == "zone")
    if (
        after_segs != before_segs + exp_segs
        or after_vias != before_vias + exp_vias
        or after_arcs != before_arcs + exp_arcs
        or after_zones != before_zones + exp_zones
    ):
        raise ValueError(
            f"Root S-expr verification failed after insertion: "
            f"segs {before_segs}+{exp_segs}!={after_segs}, "
            f"vias {before_vias}+{exp_vias}!={after_vias}, "
            f"arcs {before_arcs}+{exp_arcs}!={after_arcs}, "
            f"zones {before_zones}+{exp_zones}!={after_zones}"
        )
    return out_text


def _apply_span_deletions(pcb_text: str, delete_spans: list[tuple[int, int]]) -> str:
    """Delete sorted or unsorted non-overlapping char spans cleanly (including trailing newline)."""
    if not delete_spans:
        return pcb_text
    spans = sorted(delete_spans, key=lambda x: x[0], reverse=True)
    out = pcb_text
    for s, e in spans:
        # Consume leading indentation on the same line if nothing precedes the node
        ls = s
        while ls > 0 and out[ls - 1] in " \t":
            ls -= 1
        le = e
        if le < len(out) and out[le] == "\r":
            le += 1
        if le < len(out) and out[le] == "\n":
            le += 1
        if ls == 0 or out[ls - 1] == "\n":
            out = out[:ls] + out[le:]
        else:
            out = out[:s] + out[e:]
    return out


def stamp_locked_by_uuids(pcb_path: Path, uuids: set[str], out_pcb: Path | None = None) -> dict[str, Any]:
    """Stamp `(locked yes)` onto top-level `(segment ...)` / `(via ...)` matching `uuids`."""
    text = pcb_path.read_text(encoding="utf-8")
    if not uuids:
        if out_pcb is not None and out_pcb != pcb_path:
            out_pcb.write_text(text, encoding="utf-8")
        return {"ok": True, "locked_count": 0, "matched_uuids": []}

    spans = _extract_top_level_spans(text)
    replacements: list[tuple[int, int, str]] = []
    matched: list[str] = []
    for tag, s, e, raw in spans:
        if tag not in ("segment", "via", "arc"):
            continue
        m_uid = re.search(r'\((?:uuid|tstamp)\s+"?([^"\s)]+)"?\)', raw)
        if not m_uid:
            continue
        uid = m_uid.group(1)
        if uid not in uuids:
            continue
        matched.append(uid)
        if re.search(r"\(locked\s+yes\)|\block\b|\(locked\)", raw):
            continue
        if re.search(r"\(locked\s+no\)", raw):
            new_raw = re.sub(r"\(locked\s+no\)", "(locked yes)", raw, count=1)
        else:
            new_raw = raw[:-1] + " (locked yes))"
        replacements.append((s, e, new_raw))

    out = text
    for s, e, new_raw in sorted(replacements, key=lambda x: x[0], reverse=True):
        out = out[:s] + new_raw + out[e:]
    target = out_pcb or pcb_path
    target.write_text(out, encoding="utf-8")
    return {"ok": True, "locked_count": len(replacements), "matched_uuids": sorted(matched)}


def _try_float(val: Any) -> float | None:
    try:
        return float(str(val))
    except (ValueError, TypeError):
        return None


def _parse_at_xy_rot(at_node: list[Any] | None) -> tuple[float, float, float]:
    """Parse KiCad `(at x y [rot] [unlocked])`, safely ignoring non-numeric flags."""
    if not at_node or len(at_node) < 3:
        return 0.0, 0.0, 0.0
    x = _try_float(at_node[1])
    y = _try_float(at_node[2])
    rot = 0.0
    for tok in at_node[3:]:
        rv = _try_float(tok)
        if rv is not None:
            rot = rv
            break
    return (x if x is not None else 0.0), (y if y is not None else 0.0), rot


def _extract_design_rules(pcb_path: Path) -> dict[str, float]:
    """Read real design rules from sibling `.kicad_pro` if available, else conservative defaults."""
    rules = {
        "clearance_mm": 0.15,
        "track_width_mm": 0.20,
        "via_dia_mm": 0.50,
        "via_drill_mm": 0.25,
        "edge_clearance_mm": 0.30,
        "min_hole_to_hole_mm": 0.25,
        "min_hole_clearance_mm": 0.20,
        "min_via_annular_mm": 0.125,
    }
    pro_path = pcb_path.with_suffix(".kicad_pro")
    if pro_path.is_file():
        try:
            pro = json.loads(pro_path.read_text(encoding="utf-8"))
            r = (pro.get("board") or {}).get("design_settings", {}).get("rules", {})
            if isinstance(r, dict):
                if r.get("min_clearance") is not None:
                    rules["clearance_mm"] = max(0.08, float(r["min_clearance"]))
                if r.get("min_track_width") is not None:
                    rules["track_width_mm"] = max(0.08, float(r["min_track_width"]))
                if r.get("min_via_diameter") is not None:
                    rules["via_dia_mm"] = max(0.25, float(r["min_via_diameter"]))
                if r.get("min_through_hole_diameter") is not None:
                    rules["via_drill_mm"] = max(0.15, float(r["min_through_hole_diameter"]))
                if r.get("min_copper_edge_clearance") is not None:
                    rules["edge_clearance_mm"] = max(0.15, float(r["min_copper_edge_clearance"]))
                if r.get("min_hole_to_hole") is not None:
                    rules["min_hole_to_hole_mm"] = max(0.0, float(r["min_hole_to_hole"]))
                if r.get("min_hole_clearance") is not None:
                    rules["min_hole_clearance_mm"] = max(0.0, float(r["min_hole_clearance"]))
                if r.get("min_via_annular_width") is not None:
                    rules["min_via_annular_mm"] = max(0.05, float(r["min_via_annular_width"]))
            # Honor Default netclass minimums if larger than board floor rules
            classes = (pro.get("net_settings") or {}).get("classes") or []
            for cls in classes:
                if isinstance(cls, dict) and str(cls.get("name", "")) == "Default":
                    if cls.get("clearance") is not None:
                        rules["clearance_mm"] = max(rules["clearance_mm"], float(cls["clearance"]))
                    if cls.get("via_diameter") is not None:
                        rules["via_dia_mm"] = max(rules["via_dia_mm"], float(cls["via_diameter"]))
                    if cls.get("via_drill") is not None:
                        rules["via_drill_mm"] = max(rules["via_drill_mm"], float(cls["via_drill"]))
                    if cls.get("track_width") is not None:
                        rules["track_width_mm"] = max(rules["track_width_mm"], float(cls["track_width"]))
        except Exception:
            pass
    # Ensure via diameter satisfies drill + 2 * annular ring
    rules["via_dia_mm"] = max(rules["via_dia_mm"], rules["via_drill_mm"] + 2.0 * rules["min_via_annular_mm"])
    rules["min_hole_clearance_mm"] = max(rules["min_hole_clearance_mm"], rules["clearance_mm"])
    return rules


def _expand_zone_layers(raw_layers: list[str], board_cu_layers: list[str]) -> set[str]:
    out: set[str] = set()
    for tok in raw_layers:
        if tok == "*.Cu":
            out.update(board_cu_layers)
        elif tok == "F&B.Cu":
            for lyr in ("F.Cu", "B.Cu"):
                if lyr in board_cu_layers:
                    out.add(lyr)
        elif tok.endswith(".Cu"):
            out.add(tok)
    return out


@dataclass
class KeepoutZone:
    layers: set[str]
    polygon: Polygon
    no_tracks: bool
    no_vias: bool
    no_copperpour: bool
    no_pads: bool = False


def _parse_keepout_zone_node(
    zn: list[Any],
    board_cu_layers: list[str],
    fp_transform: tuple[float, float, float] | None = None,
) -> list[KeepoutZone]:
    ko = _find_child(zn, "keepout")
    if ko is None:
        return []
    raw_lyrs: list[str] = []
    ln = _find_child(zn, "layer")
    if ln and len(ln) >= 2:
        raw_lyrs = [str(ln[1])]
    else:
        lsn = _find_child(zn, "layers")
        if lsn:
            raw_lyrs = [str(x) for x in lsn[1:]]
    lyrs = _expand_zone_layers(raw_lyrs, board_cu_layers)
    if not lyrs:
        lyrs = set(board_cu_layers)

    def _is_disallowed(tag: str) -> bool:
        ch = _find_child(ko, tag)
        return bool(ch and len(ch) >= 2 and str(ch[1]).lower() == "not_allowed")

    no_tracks = _is_disallowed("tracks")
    no_vias = _is_disallowed("vias")
    no_pour = _is_disallowed("copperpour")
    no_pads = _is_disallowed("pads")
    if not (no_tracks or no_vias or no_pour or no_pads):
        return []

    poly_n = _find_child(zn, "polygon")
    pts_n = _find_child(poly_n, "pts") if poly_n else None
    if not pts_n:
        return []
    coords: list[tuple[float, float]] = []
    if fp_transform is not None:
        fx, fy, frot = fp_transform
        rad = math.radians(frot)
        cos_r, sin_r = math.cos(rad), math.sin(rad)
        for xy in _find_children(pts_n, "xy"):
            if len(xy) >= 3:
                lx, ly = float(xy[1]), float(xy[2])
                wx = fx + lx * cos_r + ly * sin_r
                wy = fy - lx * sin_r + ly * cos_r
                coords.append((wx, wy))
    else:
        for xy in _find_children(pts_n, "xy"):
            if len(xy) >= 3:
                coords.append((float(xy[1]), float(xy[2])))
    if len(coords) < 3:
        return []
    out: list[KeepoutZone] = []
    for poly in _clean_polygons(Polygon(coords)):
        out.append(
            KeepoutZone(
                layers=lyrs,
                polygon=poly,
                no_tracks=no_tracks,
                no_vias=no_vias,
                no_copperpour=no_pour,
                no_pads=no_pads,
            )
        )
    return out


def _extract_keepouts(root: list[Any], board_cu_layers: list[str]) -> list[KeepoutZone]:
    """Extract BOTH top-level and footprint-local `(zone (keepout ...))` rule areas in board coordinates."""
    keepouts: list[KeepoutZone] = []
    for zn in _find_children(root, "zone"):
        keepouts.extend(_parse_keepout_zone_node(zn, board_cu_layers, fp_transform=None))
    for fp in _find_children(root, "footprint"):
        fp_zones = _find_children(fp, "zone")
        if not fp_zones:
            continue
        fx, fy, frot = _parse_at_xy_rot(_find_child(fp, "at"))
        for zn in fp_zones:
            keepouts.extend(_parse_keepout_zone_node(zn, board_cu_layers, fp_transform=(fx, fy, frot)))
    return keepouts


def _make_trapezoid_pad_polygon(
    sx: float,
    sy: float,
    rdx: float,
    rdy: float,
    wx: float,
    wy: float,
    rot_deg: float,
) -> Polygon:
    """Exact KiCad 10 trapezoid pad polygon (`pcbnew/pad.cpp` vertex formula)."""
    hx = max(sx / 2.0, 0.005)
    hy = max(sy / 2.0, 0.005)
    ddx = rdx / 2.0
    ddy = rdy / 2.0
    pts = [
        (-hx + ddy, -hy - ddx),
        (hx - ddy, -hy + ddx),
        (hx + ddy, hy - ddx),
        (-hx - ddy, hy + ddx),
    ]
    poly: Any = Polygon(pts)
    if abs(rot_deg) > 1e-9:
        poly = affinity.rotate(poly, -rot_deg, origin=(0.0, 0.0))
    poly = affinity.translate(poly, xoff=wx, yoff=wy)
    cleaned = _clean_polygons(poly)
    return cleaned[0] if cleaned else shp_box(wx - hx, wy - hy, wx + hx, wy + hy)


def _extract_exact_pads_from_root(
    root: list[Any],
    board_cu_layers: list[str],
    emir: Any,
) -> list[dict[str, Any]]:
    """Extract all copper pads with exact KiCad 10 polygons (including trapezoid `rect_delta`)."""
    id_to_net, _ = _parse_net_table(root)
    out: list[dict[str, Any]] = []
    for fp in _find_children(root, "footprint"):
        fx, fy, frot = _parse_at_xy_rot(_find_child(fp, "at"))
        rad = math.radians(frot)
        cos_r, sin_r = math.cos(rad), math.sin(rad)
        ref = ""
        for prop in _find_children(fp, "property"):
            if len(prop) >= 3 and str(prop[1]) == "Reference":
                ref = str(prop[2])
                break
        if not ref:
            for ft in _find_children(fp, "fp_text"):
                if len(ft) >= 3 and str(ft[1]) == "reference":
                    ref = str(ft[2])
                    break
        for pad in _find_children(fp, "pad"):
            if len(pad) < 4:
                continue
            pnum = str(pad[1])
            ptype = str(pad[2]).lower()
            pshape = str(pad[3]).lower()
            if ptype == "np_thru_hole":
                continue
            lyrs_n = _find_child(pad, "layers")
            raw_lyrs = [str(x) for x in lyrs_n[1:]] if lyrs_n else []
            cu_lyrs = sorted(_expand_zone_layers(raw_lyrs, board_cu_layers))
            if not cu_lyrs:
                continue
            px, py, prot = _parse_at_xy_rot(_find_child(pad, "at"))
            wx = fx + px * cos_r + py * sin_r
            wy = fy - px * sin_r + py * cos_r
            sz_n = _find_child(pad, "size")
            sx = float(sz_n[1]) if sz_n and len(sz_n) >= 3 else 0.5
            sy = float(sz_n[2]) if sz_n and len(sz_n) >= 3 else 0.5
            rr_n = _find_child(pad, "roundrect_rratio")
            rratio = float(rr_n[1]) if rr_n and len(rr_n) >= 2 else 0.25
            if pshape == "trapezoid":
                rd_n = _find_child(pad, "rect_delta")
                rdx = float(rd_n[1]) if rd_n and len(rd_n) >= 3 else 0.0
                rdy = float(rd_n[2]) if rd_n and len(rd_n) >= 3 else 0.0
                poly = _make_trapezoid_pad_polygon(sx, sy, rdx, rdy, wx, wy, prot)
            else:
                poly = emir._make_pad_polygon(pshape, sx, sy, wx, wy, prot, rratio=rratio, pad_node=pad)
            un = _find_child(pad, "uuid") or _find_child(pad, "tstamp")
            pad_uid = str(un[1]) if un and len(un) >= 2 else ""
            pad_key = f"{ref}.{pnum}#{pad_uid}" if pad_uid else f"{ref}.{pnum}@{int(round(wx*1000))},{int(round(wy*1000))}"
            net_name = emir._parse_net_node(_find_child(pad, "net"), id_to_net)
            out.append(
                {
                    "ref": ref,
                    "pin": pnum,
                    "pad_id": f"{ref}.{pnum}" if pnum else f"{ref}._",
                    "pad_key": pad_key,
                    "pad_type": ptype,
                    "shape": pshape,
                    "x_mm": wx,
                    "y_mm": wy,
                    "layers": cu_lyrs,
                    "net": net_name,
                    "polygon": poly,
                }
            )
    return out


def _patch_ir_exact_pads(ir: Any, root: list[Any], board_cu_layers: list[str], emir: Any) -> list[dict[str, Any]]:
    """Patch `ir.pads` polygons in-place with exact KiCad 10 shapes (notably trapezoid `rect_delta`)."""
    exact_pads = _extract_exact_pads_from_root(root, board_cu_layers, emir)
    trap_by_loc: dict[tuple[str, str, int, int], Polygon] = {}
    for ep in exact_pads:
        if ep["shape"] == "trapezoid" and ep["polygon"] is not None:
            trap_by_loc[(ep["ref"], ep["pin"], int(round(ep["x_mm"] * 1000)), int(round(ep["y_mm"] * 1000)))] = ep["polygon"]
    if trap_by_loc:
        for p in ir.pads:
            key = (p.ref, p.pin, int(round(p.x_mm * 1000)), int(round(p.y_mm * 1000)))
            if key in trap_by_loc:
                try:
                    p.polygon = trap_by_loc[key]
                except Exception:
                    pass
    return exact_pads


def _drill_geom_exact(x: float, y: float, dx: float, dy: float, rot_deg: float) -> Any:
    """Return exact circular or oval drill geometry (for exact hole-to-hole checks)."""
    if abs(dx - dy) <= 1e-6:
        return Point(x, y).buffer(max(0.5 * dx, 0.05), quad_segs=16)
    r = max(0.5 * min(dx, dy), 0.05)
    straight = 0.5 * abs(dx - dy)
    axis = (straight, 0.0) if dx >= dy else (0.0, straight)
    spine = LineString([(-axis[0], -axis[1]), axis])
    g = spine.buffer(r, cap_style=1, quad_segs=16)
    if abs(rot_deg) > 1e-9:
        g = affinity.rotate(g, -rot_deg, origin=(0.0, 0.0))
    return affinity.translate(g, xoff=x, yoff=y)


def extract_vippo_contacts(pcb_path: Path) -> dict[str, Any]:
    """Extract exact SMD pad VIPPO contacts `(via_x_nm, via_y_nm, pad_key, layer)` using exact KiCad 10 pad shapes."""
    emir = _load_em_geometry_ir()
    text = pcb_path.read_text(encoding="utf-8", errors="strict")
    tree = _parse_kicad_sexpr(emir, text)
    root = next((n for n in tree if isinstance(n, list) and n and n[0] == "kicad_pcb"), None)
    if root is None:
        return {"ok": False, "error": "Missing (kicad_pcb ...) root", "vippo_count": 0, "vippo_contacts": []}

    board_cu_layers: list[str] = []
    lyrs_node = _find_child(root, "layers")
    if lyrs_node:
        for ch in lyrs_node[1:]:
            if isinstance(ch, list) and len(ch) >= 2 and str(ch[1]).endswith(".Cu"):
                board_cu_layers.append(str(ch[1]))
    if not board_cu_layers:
        board_cu_layers = ["F.Cu", "B.Cu"]

    exact_pads = _extract_exact_pads_from_root(root, board_cu_layers, emir)
    smd_pads = [ep for ep in exact_pads if ep["pad_type"] == "smd" and ep["polygon"] is not None]

    contacts: set[tuple[int, int, str, str]] = set()
    for via in _find_children(root, "via"):
        vx, vy, _ = _parse_at_xy_rot(_find_child(via, "at"))
        dr_n = _find_child(via, "drill")
        drill = float(dr_n[1]) if dr_n and len(dr_n) >= 2 else 0.30
        drill_r = 0.5 * drill + 0.02
        ly_n = _find_child(via, "layers")
        if ly_n and len(ly_n) >= 3:
            l1, l2 = str(ly_n[1]), str(ly_n[2])
            if l1 in board_cu_layers and l2 in board_cu_layers:
                i1, i2 = board_cu_layers.index(l1), board_cu_layers.index(l2)
                via_lyrs = set(board_cu_layers[min(i1, i2) : max(i1, i2) + 1])
            else:
                via_lyrs = set(board_cu_layers)
        else:
            via_lyrs = set(board_cu_layers)

        vpt = Point(vx, vy)
        vx_nm = int(round(vx * 1_000_000))
        vy_nm = int(round(vy * 1_000_000))
        for sp in smd_pads:
            shared = via_lyrs.intersection(sp["layers"])
            if not shared:
                continue
            if sp["polygon"].distance(vpt) < drill_r:
                for lyr in sorted(shared):
                    contacts.add((vx_nm, vy_nm, sp["pad_key"], lyr))

    sorted_contacts = sorted(contacts)
    return {
        "ok": True,
        "vippo_count": len(sorted_contacts),
        "vippo_contacts": [list(c) for c in sorted_contacts],
    }


# ---------------------------------------------------------------------------
# Layer Policy Engine (`--layers auto|F.Cu,B.Cu`, DSN Patch, Track Diff)
# ---------------------------------------------------------------------------

def identify_allowed_layers(pcb_path: Path, layers_arg: str = "auto") -> dict[str, Any]:
    """Resolve allowed/excluded routing layers from PCB copper zones & stackup.

    Under `layers_arg == "auto"`:
      - Inner copper layers (`In*.Cu`) that are either declared `power` OR
        dominated by a single-net copper zone (>= 45% of board area, or sole
        full-layer plane zone) are classified as `plane_layers` and excluded
        from signal routing.
      - Outer layers (`F.Cu`, `B.Cu`) are always retained under `auto`.
    Under explicit CSV (e.g. `F.Cu,B.Cu`):
      - Validates all named layers exist in the PCB stackup and excludes all
        other copper layers.
    """
    emir = _load_em_geometry_ir()
    text = pcb_path.read_text(encoding="utf-8")
    tree = _parse_kicad_sexpr(emir, text)
    root = next((n for n in tree if isinstance(n, list) and n and n[0] == "kicad_pcb"), None)
    if root is None:
        return {"ok": False, "error": "Missing (kicad_pcb ...) root"}

    board_cu_layers: list[str] = []
    layer_types: dict[str, str] = {}
    lyrs_node = _find_child(root, "layers")
    if lyrs_node:
        for ch in lyrs_node[1:]:
            if isinstance(ch, list) and len(ch) >= 2:
                lname = str(ch[1])
                ltype = str(ch[2]) if len(ch) >= 3 else "signal"
                if lname.endswith(".Cu"):
                    board_cu_layers.append(lname)
                    layer_types[lname] = ltype
    if not board_cu_layers:
        board_cu_layers = ["F.Cu", "B.Cu"]

    outline = emir._extract_board_outline(root)
    board_area = float(outline.area) if outline is not None and not outline.is_empty else 0.0

    # Measure copper zone area by (layer, net)
    zone_areas: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    id_to_net, _ = _parse_net_table(root)
    for zn in _find_children(root, "zone"):
        if _find_child(zn, "keepout") is not None:
            continue
        nn = _find_child(zn, "net_name")
        z_net = str(nn[1]) if nn and len(nn) >= 2 else ""
        if not z_net:
            z_net = emir._parse_net_node(_find_child(zn, "net"), id_to_net)
        if not z_net:
            continue

        raw_lyrs: list[str] = []
        ln = _find_child(zn, "layer")
        if ln and len(ln) >= 2:
            raw_lyrs = [str(ln[1])]
        else:
            lsn = _find_child(zn, "layers")
            if lsn:
                raw_lyrs = [str(x) for x in lsn[1:]]
        cu_lyrs = _expand_zone_layers(raw_lyrs, board_cu_layers)
        if not cu_lyrs:
            continue

        # Prefer filled_polygon area per layer; fall back to zone outline polygon
        filled_by_layer: dict[str, float] = defaultdict(float)
        for fp in _find_children(zn, "filled_polygon"):
            pts_n = _find_child(fp, "pts")
            if not pts_n:
                continue
            coords = [(float(xy[1]), float(xy[2])) for xy in _find_children(pts_n, "xy") if len(xy) >= 3]
            if len(coords) < 3:
                continue
            area = sum(p.area for p in _clean_polygons(Polygon(coords)))
            fl = _find_child(fp, "layer")
            if fl and len(fl) >= 2:
                filled_by_layer[str(fl[1])] += area
            elif len(cu_lyrs) == 1:
                filled_by_layer[next(iter(cu_lyrs))] += area

        if filled_by_layer:
            for lyr, area in filled_by_layer.items():
                if lyr in cu_lyrs:
                    zone_areas[lyr][z_net] += area
        else:
            poly_n = _find_child(zn, "polygon")
            pts_n = _find_child(poly_n, "pts") if poly_n else None
            if pts_n:
                coords = [(float(xy[1]), float(xy[2])) for xy in _find_children(pts_n, "xy") if len(xy) >= 3]
                if len(coords) >= 3:
                    area = sum(p.area for p in _clean_polygons(Polygon(coords)))
                    for lyr in cu_lyrs:
                        zone_areas[lyr][z_net] += area

    plane_layers: list[str] = []
    plane_reasons: dict[str, str] = {}
    for lyr in board_cu_layers:
        is_inner = lyr not in ("F.Cu", "B.Cu")
        if not is_inner:
            continue
        net_areas = zone_areas.get(lyr, {})
        total_z_area = sum(net_areas.values())
        dom_net = max(net_areas, key=lambda k: net_areas[k]) if net_areas else ""
        dom_area = net_areas.get(dom_net, 0.0)
        dom_share = (dom_area / total_z_area) if total_z_area > 1e-6 else 0.0
        cov_ratio = (dom_area / board_area) if board_area > 1e-6 else (1.0 if dom_area > 20.0 else 0.0)
        is_pwr_type = layer_types.get(lyr, "").lower() == "power"
        is_single_net_plane = bool(dom_net) and dom_share >= 0.80 and (
            cov_ratio >= 0.45 or (board_area <= 1e-6 and dom_area > 20.0)
        )
        if is_pwr_type or is_single_net_plane:
            plane_layers.append(lyr)
            if is_single_net_plane:
                plane_reasons[lyr] = (
                    f"single-net copper zone '{dom_net}' dominates {lyr} "
                    f"(share={dom_share:.2f}, area={dom_area:.1f} mm^2)"
                )
            else:
                plane_reasons[lyr] = f"declared power plane layer in PCB stackup"

    mode = (layers_arg or "auto").strip()
    if mode.lower() == "auto":
        excluded = list(plane_layers)
        allowed = [l for l in board_cu_layers if l not in excluded]
        if not allowed:
            allowed = list(board_cu_layers)
            excluded = []
    else:
        requested = [tok.strip() for tok in mode.split(",") if tok.strip()]
        if not requested:
            return {"ok": False, "error": f"Invalid --layers value: {layers_arg!r}"}
        unknown = [l for l in requested if l not in board_cu_layers]
        if unknown:
            return {
                "ok": False,
                "error": f"Requested --layers contains unknown copper layer(s) {unknown}; board has {board_cu_layers}",
            }
        allowed = []
        for lyr in requested:
            if lyr not in allowed:
                allowed.append(lyr)
        excluded = [l for l in board_cu_layers if l not in allowed]

    return {
        "ok": True,
        "mode": mode,
        "board_copper_layers": board_cu_layers,
        "plane_layers": plane_layers,
        "plane_reasons": plane_reasons,
        "allowed_layers": allowed,
        "excluded_layers": excluded,
    }


def _mm_to_nm(val: float) -> int:
    return int(round(float(val) * 1_000_000))


def _extract_track_signatures(pcb_path: Path) -> Counter[tuple[str, str, tuple[int, ...], int, str]]:
    """Extract exact nanometer-integer multiset of `(kind, layer, coords_nm, width_nm, net)` for all segments & arcs."""
    emir = _load_em_geometry_ir()
    text = pcb_path.read_text(encoding="utf-8")
    tree = _parse_kicad_sexpr(emir, text)
    root = next((n for n in tree if isinstance(n, list) and n and n[0] == "kicad_pcb"), None)
    if root is None:
        return Counter()
    id_to_net, _ = _parse_net_table(root)
    sigs: Counter[tuple[str, str, tuple[int, ...], int, str]] = Counter()
    for seg in _find_children(root, "segment"):
        st = _find_child(seg, "start")
        en = _find_child(seg, "end")
        ln = _find_child(seg, "layer")
        wn = _find_child(seg, "width")
        if not (st and en and ln and len(st) >= 3 and len(en) >= 3 and len(ln) >= 2):
            continue
        p1 = (_mm_to_nm(float(st[1])), _mm_to_nm(float(st[2])))
        p2 = (_mm_to_nm(float(en[1])), _mm_to_nm(float(en[2])))
        ordered = (p1[0], p1[1], p2[0], p2[1]) if p1 <= p2 else (p2[0], p2[1], p1[0], p1[1])
        w = _mm_to_nm(float(wn[1])) if wn and len(wn) >= 2 else 0
        net = emir._parse_net_node(_find_child(seg, "net"), id_to_net)
        sigs[("segment", str(ln[1]), ordered, w, net)] += 1
    for arc in _find_children(root, "arc"):
        st = _find_child(arc, "start")
        md = _find_child(arc, "mid")
        en = _find_child(arc, "end")
        ln = _find_child(arc, "layer")
        wn = _find_child(arc, "width")
        if not (st and md and en and ln and len(st) >= 3 and len(md) >= 3 and len(en) >= 3 and len(ln) >= 2):
            continue
        p1 = (_mm_to_nm(float(st[1])), _mm_to_nm(float(st[2])))
        pm = (_mm_to_nm(float(md[1])), _mm_to_nm(float(md[2])))
        p2 = (_mm_to_nm(float(en[1])), _mm_to_nm(float(en[2])))
        coords = (p1[0], p1[1], pm[0], pm[1], p2[0], p2[1]) if p1 <= p2 else (p2[0], p2[1], pm[0], pm[1], p1[0], p1[1])
        w = _mm_to_nm(float(wn[1])) if wn and len(wn) >= 2 else 0
        net = emir._parse_net_node(_find_child(arc, "net"), id_to_net)
        sigs[("arc", str(ln[1]), coords, w, net)] += 1
    return sigs


def diff_tracks_on_forbidden_layers(
    base_pcb: Path,
    cand_pcb: Path,
    allowed_layers: list[str],
) -> dict[str, Any]:
    """Return violations if candidate introduces ANY new/shifted segment/arc on a forbidden layer (nm-exact)."""
    allowed_set = set(allowed_layers)
    base_sigs = _extract_track_signatures(base_pcb)
    cand_sigs = _extract_track_signatures(cand_pcb)
    by_layer: Counter[str] = Counter()
    examples: list[dict[str, Any]] = []
    for sig, c_cnt in cand_sigs.items():
        b_cnt = base_sigs.get(sig, 0)
        if c_cnt > b_cnt:
            kind, layer, coords_nm, width_nm, net = sig
            if layer not in allowed_set:
                delta = c_cnt - b_cnt
                by_layer[layer] += delta
                if len(examples) < 10:
                    examples.append(
                        {
                            "kind": kind,
                            "layer": layer,
                            "net": net,
                            "width_mm": round(width_nm / 1_000_000.0, 6),
                            "coords_mm": [round(c / 1_000_000.0, 6) for c in coords_nm],
                        }
                    )
    total = sum(by_layer.values())
    return {
        "ok": total == 0,
        "code": None if total == 0 else "FORBIDDEN_LAYER_TRACKS",
        "new_forbidden_count": total,
        "by_layer": dict(sorted(by_layer.items())),
        "examples": examples,
    }


def patch_dsn_forbidden_layers(dsn_path: Path, excluded_layers: list[str]) -> dict[str, Any]:
    """Patch Specctra `.dsn` layer definitions to mark excluded copper layers as `(type power)`."""
    if not excluded_layers or not dsn_path.is_file():
        return {"patched": False, "excluded_layers": list(excluded_layers), "layers_modified": []}
    text = dsn_path.read_text(encoding="utf-8", errors="replace")
    modified: list[str] = []
    for lyr in excluded_layers:
        # Match `(layer "In1.Cu" (type signal)` or `(layer In1.Cu (type signal)`
        pat = re.compile(
            rf'(\(layer\s+(?:"{re.escape(lyr)}"|{re.escape(lyr)})\s*\(type\s+)signal(\))',
            re.IGNORECASE,
        )
        new_text, cnt = pat.subn(r"\1power\2", text)
        if cnt > 0:
            text = new_text
            modified.append(lyr)
    if modified:
        dsn_path.write_text(text, encoding="utf-8")
    return {"patched": bool(modified), "excluded_layers": list(excluded_layers), "layers_modified": modified}


# ---------------------------------------------------------------------------
# Algorithm A: Multi-Pad Differential-Pair Chain & Octilinear Coupled A*
#              + Trombone Skew Match + Auto-Lock
# ---------------------------------------------------------------------------

def _classify_ref_role(ref: str) -> str:
    r = ref.strip().upper()
    if re.match(r"^(?:J|P|CN|CON|USB|HDR|X)\d+", r):
        return "connector"
    if re.match(r"^(?:D|TVS|ESD|Z|VR|RV)\d+", r):
        return "esd_tvs"
    if re.match(r"^(?:R|L|FB|FL|C|T|RN|CMC)\d+", r):
        return "series_passive"
    if re.match(r"^(?:U|IC|Q|M)\d+", r):
        return "ic"
    return "component"


def infer_diff_pair_chain(
    pcb_path: Path,
    net_p: str,
    net_n: str,
    emc_spec: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Infer ordered differential-pair waypoints S_0 -> S_1 -> ... -> S_m.

    Groups pads of `(net_p, net_n)` by component RefDes, merges parallel
    same-net pads on reversible connectors into tight local entry centroids,
    orders waypoints along the primary connector->IC projection axis, and
    detects out-of-order ESD/TVS placement (`DIFF_CHAIN_ORDER_PLACEMENT_CONFLICT`).
    """
    emir = _load_em_geometry_ir()
    ir = _extract_board_ir_safe(emir, pcb_path)

    by_ref_p: dict[str, list[Any]] = defaultdict(list)
    by_ref_n: dict[str, list[Any]] = defaultdict(list)
    for pad in ir.pads:
        if _net_matches(pad.net, net_p):
            by_ref_p[pad.ref].append(pad)
        elif _net_matches(pad.net, net_n):
            by_ref_n[pad.ref].append(pad)

    dual_refs = sorted(set(by_ref_p.keys()) & set(by_ref_n.keys()))
    if len(dual_refs) < 2:
        return {
            "ok": False,
            "net_p": net_p,
            "net_n": net_n,
            "waypoints": [],
            "conflicts": [],
            "reason": f"Found fewer than 2 dual-pad components for {net_p}:{net_n} (dual_refs={dual_refs})",
        }

    # Optional explicit ESD/IC hints from emc_spec (purely generic keys)
    spec_esd_refs: set[str] = set()
    spec_conn_refs: set[str] = set()
    spec_ic_refs: set[str] = set()
    if isinstance(emc_spec, dict):
        for dp in emc_spec.get("diff_pairs") or []:
            if isinstance(dp, dict) and _net_matches(str(dp.get("p", "")), net_p) and _net_matches(str(dp.get("n", "")), net_n):
                for r in dp.get("esd_refs") or []:
                    spec_esd_refs.add(str(r))
                if dp.get("connector_ref"):
                    spec_conn_refs.add(str(dp["connector_ref"]))
                if dp.get("ic_ref"):
                    spec_ic_refs.add(str(dp["ic_ref"]))

    raw_wps: list[dict[str, Any]] = []
    for ref in dual_refs:
        p_pads = sorted(by_ref_p[ref], key=lambda p: (p.x_mm, p.y_mm, p.pin))
        n_pads = sorted(by_ref_n[ref], key=lambda p: (p.x_mm, p.y_mm, p.pin))
        # Merge parallel same-net pads (e.g. reversible connector A6/B6, A7/B7)
        px = sum(p.x_mm for p in p_pads) / len(p_pads)
        py = sum(p.y_mm for p in p_pads) / len(p_pads)
        nx = sum(p.x_mm for p in n_pads) / len(n_pads)
        ny = sum(p.y_mm for p in n_pads) / len(n_pads)
        cx = 0.5 * (px + nx)
        cy = 0.5 * (py + ny)
        layers = sorted(
            set(l for p in p_pads for l in p.layers) & set(l for p in n_pads for l in p.layers)
        )
        if not layers:
            layers = sorted(set(l for p in p_pads + n_pads for l in p.layers))
        if ref in spec_conn_refs:
            role = "connector"
        elif ref in spec_esd_refs:
            role = "esd_tvs"
        elif ref in spec_ic_refs:
            role = "ic"
        else:
            role = _classify_ref_role(ref)

        def _pad_dict(p: Any) -> dict[str, Any]:
            sx, sy = 0.5, 0.5
            if getattr(p, "polygon", None) is not None and not p.polygon.is_empty:
                b = p.polygon.bounds
                sx = max(0.05, float(b[2] - b[0]))
                sy = max(0.05, float(b[3] - b[1]))
            return {
                "pin": p.pin,
                "xy": [round(p.x_mm, 5), round(p.y_mm, 5)],
                "sx": round(sx, 4),
                "sy": round(sy, 4),
                "layers": list(p.layers),
            }

        raw_wps.append(
            {
                "ref": ref,
                "role": role,
                "center_mm": [round(cx, 5), round(cy, 5)],
                "p_entry_mm": [round(px, 5), round(py, 5)],
                "n_entry_mm": [round(nx, 5), round(ny, 5)],
                "p_pads": [_pad_dict(p) for p in p_pads],
                "n_pads": [_pad_dict(p) for p in n_pads],
                "parallel_merged": len(p_pads) > 1 or len(n_pads) > 1,
                "layers": layers,
            }
        )

    # Determine primary connector -> IC projection axis
    conns = [w for w in raw_wps if w["role"] == "connector"]
    ics = [w for w in raw_wps if w["role"] == "ic"]
    if conns and ics:
        start_wp = conns[0]
        end_wp = max(
            ics,
            key=lambda w: math.hypot(
                w["center_mm"][0] - start_wp["center_mm"][0],
                w["center_mm"][1] - start_wp["center_mm"][1],
            ),
        )
    else:
        # Furthest pair of waypoints defines principal axis
        best_pair = (raw_wps[0], raw_wps[1])
        best_d = -1.0
        for i in range(len(raw_wps)):
            for j in range(i + 1, len(raw_wps)):
                d = math.hypot(
                    raw_wps[i]["center_mm"][0] - raw_wps[j]["center_mm"][0],
                    raw_wps[i]["center_mm"][1] - raw_wps[j]["center_mm"][1],
                )
                if d > best_d:
                    best_d = d
                    best_pair = (raw_wps[i], raw_wps[j])
        start_wp, end_wp = best_pair

    sx, sy = start_wp["center_mm"]
    ex, ey = end_wp["center_mm"]
    span = math.hypot(ex - sx, ey - sy)
    if span < 1e-6:
        ux, uy = 1.0, 0.0
    else:
        ux, uy = (ex - sx) / span, (ey - sy) / span

    for w in raw_wps:
        dx = w["center_mm"][0] - sx
        dy = w["center_mm"][1] - sy
        w["proj_t_mm"] = round(dx * ux + dy * uy, 4)
        w["perp_mm"] = round(-dx * uy + dy * ux, 4)

    ordered = sorted(raw_wps, key=lambda w: (w["proj_t_mm"], w["ref"]))

    # Detect out-of-order ESD/TVS placement breaking monotonic Connector -> TVS -> IC pass-through
    conflicts: list[dict[str, Any]] = []
    if conns and ics and span > 1.0:
        t_conn = start_wp["proj_t_mm"]
        t_ic = end_wp["proj_t_mm"]
        t_lo, t_hi = min(t_conn, t_ic), max(t_conn, t_ic)
        for w in ordered:
            if w["role"] != "esd_tvs":
                continue
            t_val = w["proj_t_mm"]
            perp_abs = abs(w["perp_mm"])
            behind_ic = t_val > t_hi + 0.5
            behind_conn = t_val < t_lo - 0.5
            far_off_axis = perp_abs > max(6.0, 0.85 * span)
            if behind_ic or behind_conn or far_off_axis:
                why = (
                    "placed behind IC endpoint"
                    if behind_ic
                    else ("placed behind connector endpoint" if behind_conn else "far lateral offset off pass-through corridor")
                )
                conflicts.append(
                    {
                        "code": "DIFF_CHAIN_ORDER_PLACEMENT_CONFLICT",
                        "severity": "warning",
                        "pair": f"{net_p}:{net_n}",
                        "component": w["ref"],
                        "role": w["role"],
                        "pos_mm": list(w["center_mm"]),
                        "connector_ref": start_wp["ref"],
                        "connector_pos_mm": list(start_wp["center_mm"]),
                        "ic_ref": end_wp["ref"],
                        "ic_pos_mm": list(end_wp["center_mm"]),
                        "proj_t_mm": t_val,
                        "perp_mm": w["perp_mm"],
                        "detail": (
                            f"ESD/TVS {w['ref']} at ({w['center_mm'][0]:.2f}, {w['center_mm'][1]:.2f}) mm is {why} "
                            f"relative to {start_wp['ref']}-> {end_wp['ref']} corridor; "
                            f"place inline between connector and IC for zero-stub pass-through."
                        ),
                    }
                )

    return {
        "ok": True,
        "net_p": net_p,
        "net_n": net_n,
        "waypoints": ordered,
        "conflicts": conflicts,
        "primary_axis": [round(ux, 6), round(uy, 6)],
        "span_mm": round(span, 4),
    }


def _simplify_collinear_pts(pts: list[tuple[float, float]], tol: float = 1e-4) -> list[tuple[float, float]]:
    if len(pts) <= 2:
        return list(pts)
    out = [pts[0]]
    for pt in pts[1:]:
        if math.hypot(pt[0] - out[-1][0], pt[1] - out[-1][1]) < tol:
            continue
        while len(out) >= 2:
            ax, ay = out[-2]
            bx, by = out[-1]
            cx, cy = pt
            v1x, v1y = bx - ax, by - ay
            v2x, v2y = cx - bx, cy - by
            l1 = math.hypot(v1x, v1y)
            l2 = math.hypot(v2x, v2y)
            if l1 < tol or l2 < tol:
                out.pop()
                continue
            cross = abs((v1x * v2y - v1y * v2x) / (l1 * l2))
            dot = (v1x * v2x + v1y * v2y) / (l1 * l2)
            if cross < 1e-3 and dot > 0.0:
                out.pop()
            else:
                break
        out.append(pt)
    return out


def _mitered_parallel_offsets(
    centerline: list[tuple[float, float]],
    half_pitch: float,
    side_sign: float,
) -> tuple[list[tuple[float, float]], list[tuple[float, float]]]:
    """Compute exact mitered parallel offset polylines (+/- half_pitch) from an octilinear centerline.

    Guards against short-segment inner-miter inversions and extreme-angle narrowing so P/N spacing
    never collapses below `2 * half_pitch` around diagonal 45-deg / 90-deg miter corners.
    """
    pts = _simplify_collinear_pts(centerline)
    if len(pts) < 2:
        return list(pts), list(pts)

    normals: list[tuple[float, float]] = []
    tangents: list[tuple[float, float]] = []
    for i in range(len(pts) - 1):
        dx = pts[i + 1][0] - pts[i][0]
        dy = pts[i + 1][1] - pts[i][1]
        L = math.hypot(dx, dy)
        if L < 1e-9:
            tangents.append((1.0, 0.0))
            normals.append((0.0, side_sign))
        else:
            tx, ty = dx / L, dy / L
            tangents.append((tx, ty))
            normals.append((side_sign * (-ty), side_sign * tx))

    def _build_side(sign: float) -> list[tuple[float, float]]:
        out: list[tuple[float, float]] = []
        off = sign * half_pitch
        for i, (wx, wy) in enumerate(pts):
            if i == 0:
                nx, ny = normals[0]
                out.append((wx + off * nx, wy + off * ny))
            elif i == len(pts) - 1:
                nx, ny = normals[-1]
                out.append((wx + off * nx, wy + off * ny))
            else:
                n0x, n0y = normals[i - 1]
                n1x, n1y = normals[i]
                denom = 1.0 + (n0x * n1x + n0y * n1y)
                if denom < 0.25:
                    # Bevel extreme turns cleanly instead of collapsing to a single normal
                    out.append((wx + off * n0x, wy + off * n0y))
                    out.append((wx + off * n1x, wy + off * n1y))
                else:
                    mx = (n0x + n1x) / denom
                    my = (n0y + n1y) / denom
                    out.append((wx + off * mx, wy + off * my))

        # Remove any inner-miter bow-tie inversion where a very short centerline segment
        # causes consecutive miter vertices to cross past each other.
        if len(out) == len(pts) and len(out) >= 4:
            cleaned = list(out)
            changed = True
            iters = 0
            while changed and iters < 8 and len(cleaned) >= 4:
                changed = False
                iters += 1
                for j in range(1, len(cleaned) - 2):
                    if j >= len(tangents):
                        break
                    sdx = cleaned[j + 1][0] - cleaned[j][0]
                    sdy = cleaned[j + 1][1] - cleaned[j][1]
                    tx, ty = tangents[j]
                    if sdx * tx + sdy * ty < -1e-6:
                        # Intersect incoming offset line (j-1 -> j) with outgoing (j+1 -> j+2)
                        p1, p2 = cleaned[j - 1], cleaned[j]
                        p3, p4 = cleaned[j + 1], cleaned[j + 2]
                        d1x, d1y = p2[0] - p1[0], p2[1] - p1[1]
                        d2x, d2y = p4[0] - p3[0], p4[1] - p3[1]
                        det = d1x * d2y - d1y * d2x
                        if abs(det) > 1e-9:
                            t = ((p3[0] - p1[0]) * d2y - (p3[1] - p1[1]) * d2x) / det
                            ix = p1[0] + t * d1x
                            iy = p1[1] + t * d1y
                            cleaned[j : j + 2] = [(ix, iy)]
                        else:
                            mid = (0.5 * (p2[0] + p3[0]), 0.5 * (p2[1] + p3[1]))
                            cleaned[j : j + 2] = [mid]
                        changed = True
                        break
            out = cleaned
        return _simplify_collinear_pts(out)

    return _build_side(1.0), _build_side(-1.0)


def _symmetric_45_escape(
    pad_xy: tuple[float, float],
    target_xy: tuple[float, float],
    t_hat: tuple[float, float],
    n_hat: tuple[float, float],
) -> list[tuple[float, float]]:
    """Generate a clean 0/45/90-degree escape polyline from `pad_xy` to `target_xy`."""
    dx = target_xy[0] - pad_xy[0]
    dy = target_xy[1] - pad_xy[1]
    a_par = dx * t_hat[0] + dy * t_hat[1]
    a_perp = dx * n_hat[0] + dy * n_hat[1]
    if abs(a_perp) < 1e-4 or abs(a_par) < 1e-4:
        return [pad_xy, target_xy]
    if abs(a_par) >= abs(a_perp):
        # Straight along tangent then 45 deg diagonal into target
        sgn_par = 1.0 if a_par >= 0 else -1.0
        diag = abs(a_perp)
        straight = abs(a_par) - diag
        if straight > 1e-4:
            mid = (pad_xy[0] + sgn_par * straight * t_hat[0], pad_xy[1] + sgn_par * straight * t_hat[1])
            return [pad_xy, mid, target_xy]
        return [pad_xy, target_xy]
    else:
        # 45 deg diagonal out then orthogonal jog
        sgn_perp = 1.0 if a_perp >= 0 else -1.0
        diag = abs(a_par)
        mid = (
            pad_xy[0] + a_par * t_hat[0] + sgn_perp * diag * n_hat[0],
            pad_xy[1] + a_par * t_hat[1] + sgn_perp * diag * n_hat[1],
        )
        return [pad_xy, mid, target_xy]


def _build_layer_obstacle_union(
    ir: Any,
    keepouts: list[KeepoutZone],
    layer: str,
    exclude_nets: set[str],
    extra_geoms: list[Any] | None = None,
) -> Any:
    """Build combined foreign-copper + drill + keepout Shapely obstacle union on `layer`."""
    obs: list[Any] = []
    for pad in ir.pads:
        if layer not in pad.layers and not pad.is_thru:
            continue
        if any(_net_matches(pad.net, ex) for ex in exclude_nets):
            continue
        if pad.polygon is not None and not pad.polygon.is_empty:
            obs.append(pad.polygon)
    for seg in ir.segments:
        if seg.layer != layer:
            continue
        if any(_net_matches(seg.net, ex) for ex in exclude_nets):
            continue
        obs.append(seg.centerline().buffer(max(seg.width_mm * 0.5, 0.05), cap_style=1, quad_segs=8))
    for arc in getattr(ir, "arcs", []):
        if arc.layer != layer:
            continue
        if any(_net_matches(arc.net, ex) for ex in exclude_nets):
            continue
        pts = getattr(arc, "points", None)
        if pts and len(pts) >= 2:
            obs.append(LineString(pts).buffer(max(arc.width_mm * 0.5, 0.05), cap_style=1, quad_segs=8))
    for via in ir.vias:
        if layer not in via.span_layers:
            continue
        if any(_net_matches(via.net, ex) for ex in exclude_nets):
            continue
        obs.append(Point(via.x_mm, via.y_mm).buffer(max(via.size_mm * 0.5, via.drill_mm * 0.5), quad_segs=12))
    for dr in ir.drills:
        if not dr.plated:
            obs.append(_drill_geom_exact(dr.x_mm, dr.y_mm, dr.drill_mm, dr.drill_y_mm, dr.rot_deg))
    for ko in keepouts:
        if ko.no_tracks and layer in ko.layers:
            obs.append(ko.polygon)
    if extra_geoms:
        obs.extend(extra_geoms)
    return _safe_union(obs)


def _build_single_net_existing_copper(ir: Any, net_name: str, layer: str) -> Any:
    """Build union of existing pads, segments, arcs, and vias belonging to `net_name` on `layer`."""
    geoms: list[Any] = []
    for pad in ir.pads:
        if (layer in pad.layers or pad.is_thru) and _net_matches(pad.net, net_name):
            if pad.polygon is not None and not pad.polygon.is_empty:
                geoms.append(pad.polygon)
    for seg in ir.segments:
        if seg.layer == layer and _net_matches(seg.net, net_name):
            geoms.append(seg.centerline().buffer(max(seg.width_mm * 0.5, 0.05), cap_style=1, quad_segs=8))
    for arc in getattr(ir, "arcs", []):
        if arc.layer == layer and _net_matches(arc.net, net_name):
            pts = getattr(arc, "points", None)
            if pts and len(pts) >= 2:
                geoms.append(LineString(pts).buffer(max(arc.width_mm * 0.5, 0.05), cap_style=1, quad_segs=8))
    for via in ir.vias:
        if layer in via.span_layers and _net_matches(via.net, net_name):
            geoms.append(Point(via.x_mm, via.y_mm).buffer(max(via.size_mm * 0.5, via.drill_mm * 0.5), quad_segs=12))
    return _safe_union(geoms)


def _octilinear_centerline_astar(
    start_xy: tuple[float, float],
    goal_xy: tuple[float, float],
    obstacle_union: Any,
    board_outline: Polygon | None,
    *,
    inflate_r: float,
    edge_clearance: float,
    grid_step: float = 0.20,
    max_expansions: int = 120000,
    init_dir_idx: int = -1,
) -> list[tuple[float, float]] | None:
    """8-direction octilinear coupled centerline A* with bend + obstacle-proximity clearance cost."""
    margin = max(4.0, 4.0 * inflate_r)
    if board_outline is not None and not board_outline.is_empty:
        bx0, by0, bx1, by1 = board_outline.bounds
        minx = max(bx0 - 1.0, min(start_xy[0], goal_xy[0]) - margin)
        miny = max(by0 - 1.0, min(start_xy[1], goal_xy[1]) - margin)
        maxx = min(bx1 + 1.0, max(start_xy[0], goal_xy[0]) + margin)
        maxy = min(by1 + 1.0, max(start_xy[1], goal_xy[1]) + margin)
    else:
        minx = min(start_xy[0], goal_xy[0]) - margin
        miny = min(start_xy[1], goal_xy[1]) - margin
        maxx = max(start_xy[0], goal_xy[0]) + margin
        maxy = max(start_xy[1], goal_xy[1]) + margin

    # Cap grid size to <= 260x260 for deterministic sub-100ms routing
    w_mm = max(maxx - minx, grid_step * 4)
    h_mm = max(maxy - miny, grid_step * 4)
    ds = max(grid_step, w_mm / 240.0, h_mm / 240.0)
    # Align grid origin directly to start_xy so the first A* step is strictly octilinear
    sx_pad = max(1, int(math.ceil((start_xy[0] - minx) / ds)))
    sy_pad = max(1, int(math.ceil((start_xy[1] - miny) / ds)))
    minx = start_xy[0] - sx_pad * ds
    miny = start_xy[1] - sy_pad * ds
    nx = max(4, int(math.ceil((maxx - minx) / ds)) + 1)
    ny = max(4, int(math.ceil((maxy - miny) / ds)) + 1)

    def _to_grid(xy: tuple[float, float]) -> tuple[int, int]:
        gx = max(0, min(nx - 1, int(round((xy[0] - minx) / ds))))
        gy = max(0, min(ny - 1, int(round((xy[1] - miny) / ds))))
        return gx, gy

    def _to_world(gx: int, gy: int) -> tuple[float, float]:
        return (minx + gx * ds, miny + gy * ds)

    sx, sy = _to_grid(start_xy)
    ex, ey = _to_grid(goal_xy)

    occ = np.zeros((ny, nx), dtype=bool)
    xs = minx + np.arange(nx, dtype=np.float64) * ds
    ys = miny + np.arange(ny, dtype=np.float64) * ds

    # Rasterize board exterior keepout
    if board_outline is not None and not board_outline.is_empty:
        inset = board_outline.buffer(-(edge_clearance + inflate_r * 0.5))
        if inset.is_empty:
            inset = board_outline
        try:
            from shapely import contains_xy  # Shapely 2.x vectorized C-speed check

            XX, YY = np.meshgrid(xs, ys)
            occ |= ~contains_xy(inset, XX, YY)
        except Exception:
            for r in range(ny):
                for c in range(nx):
                    if not inset.covers(Point(xs[c], ys[r])):
                        occ[r, c] = True

    # Rasterize inflated obstacles
    if obstacle_union is not None and not obstacle_union.is_empty:
        inflated = obstacle_union.buffer(inflate_r, quad_segs=6)
        if not inflated.is_empty:
            try:
                from shapely import contains_xy

                XX, YY = np.meshgrid(xs, ys)
                occ |= contains_xy(inflated, XX, YY)
            except Exception:
                for r in range(ny):
                    for c in range(nx):
                        if inflated.covers(Point(xs[c], ys[r])):
                            occ[r, c] = True

    # Ensure start & goal entry cells are passable
    occ[sy, sx] = False
    occ[ey, ex] = False

    # Euclidean distance transform in mm for smooth obstacle-proximity clearance preference
    if occ.any():
        dist_mm = ndimage.distance_transform_edt(~occ) * ds
    else:
        dist_mm = np.full((ny, nx), 999.0, dtype=np.float64)

    prox_band = max(2.5 * inflate_r, 1.0)
    step_lens = [ds * (_SQRT2 if (dx != 0 and dy != 0) else 1.0) for dx, dy in _OCT_DIRS]
    turn_45_pen = 0.35
    turn_90_pen = 1.20
    prox_weight = 0.30 * ds

    def _heur(cx: int, cy: int) -> float:
        adx = abs(ex - cx)
        ady = abs(ey - cy)
        return (max(adx, ady) + (_SQRT2 - 1.0) * min(adx, ady)) * ds

    # Priority queue entries: (f, g, x, y, dir_idx)
    start_state = (sx, sy, init_dir_idx)
    g_score: dict[tuple[int, int, int], float] = {start_state: 0.0}
    came_from: dict[tuple[int, int, int], tuple[int, int, int]] = {}
    pq: list[tuple[float, float, int, int, int]] = [(_heur(sx, sy), 0.0, sx, sy, init_dir_idx)]

    expansions = 0
    goal_state: tuple[int, int, int] | None = None
    while pq and expansions < max_expansions:
        _f, g, cx, cy, cdir = heapq.heappop(pq)
        st = (cx, cy, cdir)
        if g > g_score.get(st, math.inf) + 1e-9:
            continue
        if cx == ex and cy == ey:
            goal_state = st
            break
        expansions += 1

        for ndir, (ddx, ddy) in enumerate(_OCT_DIRS):
            if cdir != -1:
                ang_diff = min((ndir - cdir) % 8, (cdir - ndir) % 8)
                if ang_diff >= 3:
                    continue  # Strictly forbid acute (>90 deg) turns!
                t_pen = 0.0 if ang_diff == 0 else (turn_45_pen if ang_diff == 1 else turn_90_pen)
            else:
                t_pen = 0.0
            nx_i = cx + ddx
            ny_i = cy + ddy
            if not (0 <= nx_i < nx and 0 <= ny_i < ny):
                continue
            if occ[ny_i, nx_i]:
                continue
            # Prevent diagonal corner-clipping through obstacles
            if ddx != 0 and ddy != 0 and (occ[cy, nx_i] or occ[ny_i, cx]):
                continue
            d_clr = float(dist_mm[ny_i, nx_i])
            p_pen = prox_weight * max(0.0, 1.0 - d_clr / prox_band) if d_clr < prox_band else 0.0
            ng = g + step_lens[ndir] + t_pen + p_pen
            nst = (nx_i, ny_i, ndir)
            if ng + 1e-9 < g_score.get(nst, math.inf):
                g_score[nst] = ng
                came_from[nst] = st
                heapq.heappush(pq, (ng + _heur(nx_i, ny_i), ng, nx_i, ny_i, ndir))

    if goal_state is None:
        return None

    grid_path: list[tuple[int, int]] = []
    cur: tuple[int, int, int] | None = goal_state
    while cur is not None:
        grid_path.append((cur[0], cur[1]))
        cur = came_from.get(cur)
    grid_path.reverse()
    world_pts = [_to_world(gx, gy) for gx, gy in grid_path]
    world_pts[0] = start_xy
    world_pts[-1] = goal_xy
    return _simplify_collinear_pts(world_pts)


def _polyline_length(pts: list[tuple[float, float]]) -> float:
    return sum(math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1]) for i in range(len(pts) - 1))


def _segments_to_total_len(segs: list[tuple[tuple[float, float], tuple[float, float], str]]) -> float:
    return sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b, _ in segs)


def _apply_trombone_skew_match(
    short_segs: list[tuple[tuple[float, float], tuple[float, float], str]],
    partner_segs: list[tuple[tuple[float, float], tuple[float, float], str]],
    need_mm: float,
    obstacle_by_layer: dict[str, Any],
    board_outline: Polygon | None,
    *,
    track_width_mm: float,
    clearance_mm: float,
    edge_clearance_mm: float,
    partner_existing_by_layer: dict[str, Any] | None = None,
    pair_gap_mm: float | None = None,
) -> tuple[list[tuple[tuple[float, float], tuple[float, float], str]], float, int]:
    """Insert DRC-clean 45-degree chamfered trombone bump(s) on the shorter diff-pair trace."""
    if need_mm <= 1e-4:
        return short_segs, 0.0, 0

    out_segs = list(short_segs)
    total_added = 0.0
    bumps_added = 0
    buf_r = 0.5 * track_width_mm + clearance_mm
    partner_buf_r = 0.5 * track_width_mm + min(clearance_mm, pair_gap_mm if pair_gap_mm is not None else clearance_mm)

    # Sort candidate straight segments longest first
    cand_idxs = sorted(
        range(len(out_segs)),
        key=lambda i: math.hypot(out_segs[i][1][0] - out_segs[i][0][0], out_segs[i][1][1] - out_segs[i][0][1]),
        reverse=True,
    )

    partner_geoms_by_layer: dict[str, Any] = {}
    all_lyrs = {l for _, _, l in partner_segs} | {l for _, _, l in short_segs}
    for lyr in all_lyrs:
        p_pieces: list[Any] = [
            LineString([a, b]).buffer(0.5 * track_width_mm, cap_style=1, quad_segs=6)
            for a, b, ll in partner_segs
            if ll == lyr and math.hypot(b[0] - a[0], b[1] - a[1]) > 1e-6
        ]
        if partner_existing_by_layer and lyr in partner_existing_by_layer:
            pex = partner_existing_by_layer[lyr]
            if pex is not None and not pex.is_empty:
                p_pieces.append(pex)
        partner_geoms_by_layer[lyr] = _safe_union(p_pieces)

    inset_board = (
        board_outline.buffer(-(edge_clearance_mm + 0.5 * track_width_mm))
        if (board_outline is not None and not board_outline.is_empty)
        else None
    )

    # Replace at most one bump per candidate segment (iterate backwards via index map)
    replacements: dict[int, list[tuple[tuple[float, float], tuple[float, float], str]]] = {}

    for idx in cand_idxs:
        if need_mm - total_added <= 0.02:
            break
        a, b, lyr = out_segs[idx]
        seg_len = math.hypot(b[0] - a[0], b[1] - a[1])
        if seg_len < 1.2:
            continue
        ux = (b[0] - a[0]) / seg_len
        uy = (b[1] - a[1]) / seg_len
        midx, midy = 0.5 * (a[0] + b[0]), 0.5 * (a[1] + b[1])
        n_left = (-uy, ux)
        n_right = (uy, -ux)

        # Pick outward normal pointing AWAY from partner trace first
        p_geom = partner_geoms_by_layer.get(lyr)
        if p_geom is not None and not p_geom.is_empty:
            d_left = Point(midx + 0.5 * n_left[0], midy + 0.5 * n_left[1]).distance(p_geom)
            d_right = Point(midx + 0.5 * n_right[0], midy + 0.5 * n_right[1]).distance(p_geom)
            normals_try = [n_left, n_right] if d_left >= d_right else [n_right, n_left]
        else:
            normals_try = [n_left, n_right]

        rem = need_mm - total_added
        c_nom = min(0.35, max(0.15, (seg_len - 0.5) / 6.0))
        flat_len = max(0.30, min(0.80, seg_len - 2.0 * c_nom - 0.5))
        span = flat_len + 2.0 * c_nom
        if seg_len < span + 0.30:
            continue

        # Compute exact amplitude for 45-deg chamfered U-bump
        pure_45_gain = 2.0 * c_nom * (_SQRT2 - 1.0)
        if rem <= pure_45_gain:
            amp_exact = rem / (2.0 * (_SQRT2 - 1.0))
            c_use = amp_exact
            use_vertical = False
        else:
            c_use = c_nom
            amp_exact = (rem + 2.0 * c_use * (2.0 - _SQRT2)) / 2.0
            use_vertical = True

        # Build other-same-net segments (excluding current segment) to avoid self-collision
        other_self = [
            LineString([sa, sb]).buffer(0.5 * track_width_mm, cap_style=1, quad_segs=6)
            for j, (sa, sb, sl) in enumerate(out_segs)
            if j != idx and sl == lyr and math.hypot(sb[0] - sa[0], sb[1] - sa[1]) > 1e-6
        ]
        # Exclude the immediate endpoints A and B from self-clearance check via small trim
        obs_layer = obstacle_by_layer.get(lyr)
        placed = False

        for n_out in normals_try:
            # Try exact amplitude first, then progressively smaller amplitudes if obstacle blocks full height
            amp_candidates = [amp_exact]
            if amp_exact > 0.45:
                for frac in (0.75, 0.50, 0.30):
                    cand_a = max(c_use, amp_exact * frac)
                    if cand_a < amp_exact - 0.05:
                        amp_candidates.append(cand_a)

            for amp in amp_candidates:
                if use_vertical and amp > c_use + 1e-4:
                    c_eff = c_use
                    span_eff = flat_len + 2.0 * c_eff
                    q1 = (midx - 0.5 * span_eff * ux, midy - 0.5 * span_eff * uy)
                    q2 = (q1[0] + c_eff * ux + c_eff * n_out[0], q1[1] + c_eff * uy + c_eff * n_out[1])
                    q3 = (q2[0] + (amp - c_eff) * n_out[0], q2[1] + (amp - c_eff) * n_out[1])
                    q4 = (q3[0] + flat_len * ux, q3[1] + flat_len * uy)
                    q5 = (q4[0] - (amp - c_eff) * n_out[0], q4[1] - (amp - c_eff) * n_out[1])
                    q6 = (midx + 0.5 * span_eff * ux, midy + 0.5 * span_eff * uy)
                    bump_pts = [q1, q2, q3, q4, q5, q6]
                else:
                    c_eff = min(amp, c_nom)
                    span_eff = flat_len + 2.0 * c_eff
                    q1 = (midx - 0.5 * span_eff * ux, midy - 0.5 * span_eff * uy)
                    q2 = (q1[0] + c_eff * ux + c_eff * n_out[0], q1[1] + c_eff * uy + c_eff * n_out[1])
                    q3 = (q2[0] + flat_len * ux, q2[1] + flat_len * uy)
                    q4 = (midx + 0.5 * span_eff * ux, midy + 0.5 * span_eff * uy)
                    bump_pts = [q1, q2, q3, q4]

                bump_line = LineString(bump_pts)
                bump_clr = bump_line.buffer(buf_r, cap_style=1, quad_segs=6)
                bump_partner_clr = bump_line.buffer(partner_buf_r, cap_style=1, quad_segs=6)
                if inset_board is not None and not inset_board.is_empty and not inset_board.covers(bump_line):
                    continue
                if obs_layer is not None and not obs_layer.is_empty and bump_clr.intersects(obs_layer):
                    continue
                if p_geom is not None and not p_geom.is_empty and bump_partner_clr.intersects(p_geom):
                    continue
                # Check interior bump portion (excluding ends q1, q6) doesn't hit other self segments
                inner_line = LineString(bump_pts[1:-1])
                if inner_line.length > 1e-6:
                    inner_clr = inner_line.buffer(buf_r, cap_style=1, quad_segs=6)
                    if any(inner_clr.intersects(sg) for sg in other_self):
                        continue

                full_pts = _simplify_collinear_pts([a, *bump_pts, b])
                new_len = _polyline_length(full_pts)
                gain = new_len - seg_len
                if gain <= 1e-4:
                    continue
                repl = [(full_pts[k], full_pts[k + 1], lyr) for k in range(len(full_pts) - 1)]
                replacements[idx] = repl
                total_added += gain
                bumps_added += 1
                placed = True
                break
            if placed:
                break

    if not replacements:
        return short_segs, 0.0, 0

    final_segs: list[tuple[tuple[float, float], tuple[float, float], str]] = []
    for i, seg in enumerate(out_segs):
        if i in replacements:
            final_segs.extend(replacements[i])
        else:
            final_segs.append(seg)
    return final_segs, total_added, bumps_added


def _snap_cardinal_axis(vx: float, vy: float) -> tuple[float, float]:
    """Snap a non-zero vector to the nearest cardinal axis (+X, -X, +Y, -Y)."""
    if abs(vx) >= abs(vy):
        return (1.0, 0.0) if vx >= 0 else (-1.0, 0.0)
    return (0.0, 1.0) if vy >= 0 else (0.0, -1.0)


def _dir_to_oct_idx(dx: float, dy: float) -> int:
    best_i = 0
    best_dot = -2.0
    for i, (ox, oy) in enumerate(_OCT_DIRS):
        ol = math.hypot(ox, oy)
        d = (dx * ox + dy * oy) / ol
        if d > best_dot:
            best_dot = d
            best_i = i
    return best_i


def _build_aligned_pad_escape(
    p_pad: tuple[float, float],
    n_pad: tuple[float, float],
    out_axis: tuple[float, float],
    half_pitch: float,
    side_sign: float,
    pad_lead: float,
    min_bypass_lat: float = 0.0,
) -> tuple[list[tuple[float, float]], list[tuple[float, float]], tuple[float, float], tuple[float, float]]:
    """Build symmetric DRC-clean 0/45-degree escape from (p_pad, n_pad) along `out_axis`.

    Advances both pads along `out_axis` past any longitudinal pad stagger to a shared
    perpendicular launch plane, then symmetrically converges/expands at 45 degrees to
    exact coupled spacing `2 * half_pitch` around the coupled corridor centerline.
    When pads are inline/collinear along `out_axis` (`abs(lp - ln) < 2*half_pitch` with
    longitudinal offset `abs(tp - tn) > 0.15`), routes the trailing pad laterally around
    the leading pad into its own side lane so P and N never collide or narrow at 45 deg!
    Returns `(p_esc_pts, n_esc_pts, c_coupled_entry, c_corridor_launch)`.
    """
    ax, ay = out_axis
    nx, ny = side_sign * (-ay), side_sign * ax  # +side normal pointing toward P

    # Project pads onto (out_axis, +side normal)
    tp = p_pad[0] * ax + p_pad[1] * ay
    tn = n_pad[0] * ax + n_pad[1] * ay
    lp = p_pad[0] * nx + p_pad[1] * ny
    ln = n_pad[0] * nx + n_pad[1] * ny

    def _to_xy(t_val: float, l_val: float) -> tuple[float, float]:
        return (t_val * ax + l_val * nx, t_val * ay + l_val * ny)

    t_plane = max(tp, tn) + pad_lead
    l_mid = 0.5 * (lp + ln)
    lat_sep = lp - ln
    req_sep = 2.0 * half_pitch

    # Inline / collinear or laterally-overlapping longitudinally-staggered pads (e.g. rotated inline TVS)
    if lat_sep < req_sep - 1e-4 and abs(tp - tn) > 0.15:
        bypass_clear = max(req_sep + 0.10, min_bypass_lat)
        if tp < tn:
            # P is trailing, N is leading: step P laterally into +side past N's pad, step N into -side
            l_p_bypass = max(l_mid + half_pitch, ln + bypass_clear)
            l_n_lane = min(ln, l_mid - half_pitch)
            delta_p = abs(l_p_bypass - (l_mid + half_pitch))
            delta_n = abs(l_n_lane - (l_mid - half_pitch))
            t_coupled = t_plane + max(delta_p, delta_n, half_pitch, 0.15)
            t_corridor = t_coupled + 0.35
            p_pts = _simplify_collinear_pts([
                p_pad,
                _to_xy(tp, l_p_bypass),
                _to_xy(t_plane, l_p_bypass),
                _to_xy(t_coupled, l_mid + half_pitch),
            ])
            n_pts = _simplify_collinear_pts([
                n_pad,
                _to_xy(tn, l_n_lane),
                _to_xy(t_plane, l_n_lane),
                _to_xy(t_coupled, l_mid - half_pitch),
            ])
        else:
            # N is trailing, P is leading: step N laterally into -side past P's pad, step P into +side
            l_n_bypass = min(l_mid - half_pitch, lp - bypass_clear)
            l_p_lane = max(lp, l_mid + half_pitch)
            delta_p = abs(l_p_lane - (l_mid + half_pitch))
            delta_n = abs(l_n_bypass - (l_mid - half_pitch))
            t_coupled = t_plane + max(delta_p, delta_n, half_pitch, 0.15)
            t_corridor = t_coupled + 0.35
            p_pts = _simplify_collinear_pts([
                p_pad,
                _to_xy(tp, l_p_lane),
                _to_xy(t_plane, l_p_lane),
                _to_xy(t_coupled, l_mid + half_pitch),
            ])
            n_pts = _simplify_collinear_pts([
                n_pad,
                _to_xy(tn, l_n_bypass),
                _to_xy(t_plane, l_n_bypass),
                _to_xy(t_coupled, l_mid - half_pitch),
            ])
        c_coupled = _to_xy(t_coupled, l_mid)
        c_corridor = _to_xy(t_corridor, l_mid)
        return p_pts, n_pts, c_coupled, c_corridor

    # Standard well-separated (or tightly side-by-side) pads: advance to launch plane then 45-deg fan/converge
    delta_half = abs(0.5 * abs(lat_sep) - half_pitch)
    t_coupled = t_plane + max(delta_half, 0.10)
    t_corridor = t_coupled + 0.35

    p_plane = _to_xy(t_plane, lp)
    n_plane = _to_xy(t_plane, ln)
    p_coupled = _to_xy(t_coupled, l_mid + half_pitch)
    n_coupled = _to_xy(t_coupled, l_mid - half_pitch)
    c_coupled = _to_xy(t_coupled, l_mid)
    c_corridor = _to_xy(t_corridor, l_mid)

    p_pts = _simplify_collinear_pts([p_pad, p_plane, p_coupled])
    n_pts = _simplify_collinear_pts([n_pad, n_plane, n_coupled])
    return p_pts, n_pts, c_coupled, c_corridor


def _verify_diff_pair_copper(
    p_segs: list[tuple[tuple[float, float], tuple[float, float], str]],
    n_segs: list[tuple[tuple[float, float], tuple[float, float], str]],
    obstacle_by_layer: dict[str, Any],
    existing_p_by_layer: dict[str, Any],
    existing_n_by_layer: dict[str, Any],
    board_outline: Polygon | None,
    *,
    track_width_mm: float,
    clearance_mm: float,
    pair_gap_mm: float,
    edge_clearance_mm: float,
) -> list[str]:
    """Exact Shapely DRC verification of ALL generated diff-pair copper (escapes, miters, parallel runs, trombones)."""
    violations: list[str] = []
    half_w = 0.5 * track_width_mm
    req_foreign_dist = half_w + clearance_mm - 0.005
    req_pn_seg_dist = track_width_mm + min(clearance_mm, pair_gap_mm) - 0.008
    req_pn_pad_dist = half_w + min(clearance_mm, pair_gap_mm) - 0.008
    inset_board = (
        board_outline.buffer(-(edge_clearance_mm + half_w - 0.005))
        if (board_outline is not None and not board_outline.is_empty)
        else None
    )

    p_by_lyr: dict[str, list[LineString]] = defaultdict(list)
    n_by_lyr: dict[str, list[LineString]] = defaultdict(list)
    for a, b, lyr in p_segs:
        if math.hypot(b[0] - a[0], b[1] - a[1]) > 1e-6:
            p_by_lyr[lyr].append(LineString([a, b]))
    for a, b, lyr in n_segs:
        if math.hypot(b[0] - a[0], b[1] - a[1]) > 1e-6:
            n_by_lyr[lyr].append(LineString([a, b]))

    all_layers = sorted(set(p_by_lyr.keys()) | set(n_by_lyr.keys()))
    for lyr in all_layers:
        obs = obstacle_by_layer.get(lyr)
        ex_p = existing_p_by_layer.get(lyr)
        ex_n = existing_n_by_layer.get(lyr)
        p_lines = p_by_lyr.get(lyr, [])
        n_lines = n_by_lyr.get(lyr, [])

        # 1. Board edge & foreign obstacle clearance for ALL P and N segments
        for label, lines in (("P", p_lines), ("N", n_lines)):
            for ln in lines:
                if inset_board is not None and not inset_board.is_empty and not inset_board.covers(ln):
                    violations.append(f"{label} segment on {lyr} violates board edge clearance ({edge_clearance_mm:.3f} mm)")
                    return violations
                if obs is not None and not obs.is_empty:
                    d_obs = float(ln.distance(obs))
                    if d_obs < req_foreign_dist:
                        violations.append(
                            f"{label} segment on {lyr} violates foreign obstacle clearance "
                            f"(copper gap={max(0.0, d_obs - half_w):.4f} mm < {clearance_mm:.4f} mm)"
                        )
                        return violations

        # 2. P vs N segment-to-segment non-crossing & clearance
        for pl in p_lines:
            for nl in n_lines:
                if pl.intersects(nl):
                    violations.append(f"P and N diff-pair centerlines cross/overlap on {lyr}")
                    return violations
                d_pn = float(pl.distance(nl))
                if d_pn < req_pn_seg_dist:
                    violations.append(
                        f"P and N segments violate diff-pair clearance on {lyr} "
                        f"(gap={max(0.0, d_pn - track_width_mm):.4f} mm < {min(clearance_mm, pair_gap_mm):.4f} mm)"
                    )
                    return violations

        # 3. Generated P segments vs existing N copper (pads/segs/vias) & vice-versa
        if ex_n is not None and not ex_n.is_empty:
            for pl in p_lines:
                d_ex = float(pl.distance(ex_n))
                if d_ex < req_pn_pad_dist:
                    violations.append(
                        f"P segment on {lyr} violates clearance to existing N copper "
                        f"(gap={max(0.0, d_ex - half_w):.4f} mm)"
                    )
                    return violations
        if ex_p is not None and not ex_p.is_empty:
            for nl in n_lines:
                d_ex = float(nl.distance(ex_p))
                if d_ex < req_pn_pad_dist:
                    violations.append(
                        f"N segment on {lyr} violates clearance to existing P copper "
                        f"(gap={max(0.0, d_ex - half_w):.4f} mm)"
                    )
                    return violations
    return violations


def route_coupled_diff_chain(
    pcb_path: Path,
    net_p: str,
    net_n: str,
    *,
    allowed_layers: list[str] | None = None,
    target_gap_mm: float = 0.15,
    track_width_mm: float = 0.20,
    clearance_mm: float = 0.15,
    max_skew_mm: float = 0.50,
    min_coupling: float = 0.50,
    emc_spec: dict[str, Any] | None = None,
    lock_on_pass: bool = True,
    out_pcb: Path | None = None,
) -> dict[str, Any]:
    """Route a multi-pad differential-pair chain with octilinear coupled A*, trombone skew & auto-lock."""
    emir = _load_em_geometry_ir()
    ir = _extract_board_ir_safe(emir, pcb_path)
    rules = _extract_design_rules(pcb_path)
    clearance_mm = max(clearance_mm, rules["clearance_mm"])
    edge_clr = rules["edge_clearance_mm"]

    if not allowed_layers:
        lp = identify_allowed_layers(pcb_path, "auto")
        allowed_layers = lp.get("allowed_layers") or ir.copper_layer_names() or ["F.Cu", "B.Cu"]

    chain = infer_diff_pair_chain(pcb_path, net_p, net_n, emc_spec=emc_spec)
    if not chain.get("ok"):
        return {
            "ok": False,
            "net_p": net_p,
            "net_n": net_n,
            "reason": chain.get("reason", "Failed to infer differential-pair chain"),
            "conflicts": chain.get("conflicts", []),
            "segments_added": 0,
            "locked": False,
            "lock_ledger": [],
        }

    text = pcb_path.read_text(encoding="utf-8")
    tree = _parse_kicad_sexpr(emir, text)
    root = next(n for n in tree if isinstance(n, list) and n and n[0] == "kicad_pcb")
    _, net_to_id = _parse_net_table(root)
    cu_layers = ir.copper_layer_names() or ["F.Cu", "B.Cu"]
    _patch_ir_exact_pads(ir, root, cu_layers, emir)
    keepouts = _extract_keepouts(root, cu_layers)

    waypoints = chain["waypoints"]
    conflicts = list(chain["conflicts"])
    pitch = track_width_mm + target_gap_mm
    half_pitch = 0.5 * pitch
    super_width = 2.0 * track_width_mm + target_gap_mm
    inflate_r = 0.5 * super_width + clearance_mm
    # Miter-safe inflation accounts for outer corner overshoot (`half_pitch * sqrt(2)`) at 90-deg turns
    inflate_r_miter = half_pitch * _SQRT2 + 0.5 * track_width_mm + clearance_mm + 0.015

    p_segs: list[tuple[tuple[float, float], tuple[float, float], str]] = []
    n_segs: list[tuple[tuple[float, float], tuple[float, float], str]] = []
    obstacle_by_layer: dict[str, Any] = {}
    existing_p_by_layer: dict[str, Any] = {}
    existing_n_by_layer: dict[str, Any] = {}
    hop_reports: list[dict[str, Any]] = []

    def _ensure_layer_caches(lyr: str) -> None:
        if lyr not in obstacle_by_layer:
            obstacle_by_layer[lyr] = _build_layer_obstacle_union(
                ir, keepouts, lyr, exclude_nets={net_p, net_n}
            )
        if lyr not in existing_p_by_layer:
            existing_p_by_layer[lyr] = _build_single_net_existing_copper(ir, net_p, lyr)
        if lyr not in existing_n_by_layer:
            existing_n_by_layer[lyr] = _build_single_net_existing_copper(ir, net_n, lyr)

    # Connect parallel same-net pads on reversible connectors / pass-through ESD cleanly
    # (handles symmetric interleaved USB-C A6/B6 + A7/B7 rows without centroid collapse or P/N crossing!)
    wp_arrive_pn: dict[int, tuple[tuple[float, float], tuple[float, float]]] = {}
    wp_depart_pn: dict[int, tuple[tuple[float, float], tuple[float, float]]] = {}
    for wp_idx, wp in enumerate(waypoints):
        wp_allowed = [l for l in wp["layers"] if l in allowed_layers]
        if not wp_allowed:
            return {
                "ok": False,
                "net_p": net_p,
                "net_n": net_n,
                "reason": f"Waypoint {wp['ref']} has no pad layer in allowed_layers={allowed_layers}",
                "conflicts": conflicts,
                "segments_added": 0,
                "locked": False,
                "lock_ledger": [],
            }
        lyr_pref = wp_allowed[0]
        _ensure_layer_caches(lyr_pref)
        p_plist = wp["p_pads"]
        n_plist = wp["n_pads"]
        ep_def = (wp["p_entry_mm"][0], wp["p_entry_mm"][1])
        en_def = (wp["n_entry_mm"][0], wp["n_entry_mm"][1])

        if len(p_plist) <= 1 and len(n_plist) <= 1:
            wp_arrive_pn[wp_idx] = (ep_def, en_def)
            wp_depart_pn[wp_idx] = (ep_def, en_def)
            continue

        # Neighbor reference direction for polarity & bridge orientation
        if wp_idx + 1 < len(waypoints):
            nbr_wp = waypoints[wp_idx + 1]
            out_dx = nbr_wp["center_mm"][0] - wp["center_mm"][0]
            out_dy = nbr_wp["center_mm"][1] - wp["center_mm"][1]
        elif wp_idx > 0:
            nbr_wp = waypoints[wp_idx - 1]
            out_dx = nbr_wp["center_mm"][0] - wp["center_mm"][0]
            out_dy = nbr_wp["center_mm"][1] - wp["center_mm"][1]
        else:
            nbr_wp = None
            out_dx, out_dy = 1.0, 0.0
        out_len = math.hypot(out_dx, out_dy)
        out_ux, out_uy = (out_dx / out_len, out_dy / out_len) if out_len > 1e-6 else (1.0, 0.0)

        # Case A: Intermediate pass-through component (e.g., 4-pin inline ESD TVS) with 2 P + 2 N pads
        # arranged longitudinally as an entry pair facing prev_wp and an exit pair facing next_wp.
        handled_multi = False
        if 0 < wp_idx < len(waypoints) - 1 and len(p_plist) == 2 and len(n_plist) == 2:
            prev_c = waypoints[wp_idx - 1]["center_mm"]
            next_c = waypoints[wp_idx + 1]["center_mm"]
            ax_dx, ax_dy = next_c[0] - prev_c[0], next_c[1] - prev_c[1]
            ax_l = math.hypot(ax_dx, ax_dy)
            if ax_l > 1e-6:
                ax_ux, ax_uy = ax_dx / ax_l, ax_dy / ax_l
                p_sorted = sorted(p_plist, key=lambda pd: pd["xy"][0] * ax_ux + pd["xy"][1] * ax_uy)
                n_sorted = sorted(n_plist, key=lambda pd: pd["xy"][0] * ax_ux + pd["xy"][1] * ax_uy)
                p_in = (p_sorted[0]["xy"][0], p_sorted[0]["xy"][1])
                p_out = (p_sorted[1]["xy"][0], p_sorted[1]["xy"][1])
                n_in = (n_sorted[0]["xy"][0], n_sorted[0]["xy"][1])
                n_out = (n_sorted[1]["xy"][0], n_sorted[1]["xy"][1])
                sep_p = abs((p_out[0] - p_in[0]) * ax_ux + (p_out[1] - p_in[1]) * ax_uy)
                sep_n = abs((n_out[0] - n_in[0]) * ax_ux + (n_out[1] - n_in[1]) * ax_uy)
                ln_p = LineString([p_in, p_out])
                ln_n = LineString([n_in, n_out])
                if sep_p > 0.30 and sep_n > 0.30 and not ln_p.intersects(ln_n) and ln_p.distance(ln_n) >= track_width_mm + min(clearance_mm, target_gap_mm) - 0.01:
                    p_segs.append((p_in, p_out, lyr_pref))
                    n_segs.append((n_in, n_out, lyr_pref))
                    wp_arrive_pn[wp_idx] = (p_in, n_in)
                    wp_depart_pn[wp_idx] = (p_out, n_out)
                    handled_multi = True

        if handled_multi:
            continue

        # Check if simple direct-to-centroid bridging is clean (no centroid collapse & no P/N pad collision)
        direct_ok = math.hypot(ep_def[0] - en_def[0], ep_def[1] - en_def[1]) >= (track_width_mm + min(clearance_mm, target_gap_mm) - 0.01)
        if direct_ok:
            p_test_lines = [LineString([(pp["xy"][0], pp["xy"][1]), ep_def]) for pp in p_plist if math.hypot(pp["xy"][0] - ep_def[0], pp["xy"][1] - ep_def[1]) > 1e-4]
            n_test_lines = [LineString([(npad["xy"][0], npad["xy"][1]), en_def]) for npad in n_plist if math.hypot(npad["xy"][0] - en_def[0], npad["xy"][1] - en_def[1]) > 1e-4]
            min_clr = track_width_mm + min(clearance_mm, target_gap_mm) - 0.01
            for pl in p_test_lines:
                for nl in n_test_lines:
                    if pl.intersects(nl) or pl.distance(nl) < min_clr:
                        direct_ok = False
                        break
                if not direct_ok:
                    break
                for npad in n_plist:
                    if pl.distance(Point(npad["xy"][0], npad["xy"][1])) < 0.5 * max(npad.get("sx", 0.3), npad.get("sy", 0.3)) + 0.5 * track_width_mm + min(clearance_mm, target_gap_mm) - 0.02:
                        direct_ok = False
                        break
                if not direct_ok:
                    break
            if direct_ok:
                for nl in n_test_lines:
                    for pp in p_plist:
                        if nl.distance(Point(pp["xy"][0], pp["xy"][1])) < 0.5 * max(pp.get("sx", 0.3), pp.get("sy", 0.3)) + 0.5 * track_width_mm + min(clearance_mm, target_gap_mm) - 0.02:
                            direct_ok = False
                            break
                    if not direct_ok:
                        break

        if direct_ok:
            if len(p_plist) > 1:
                for pp in p_plist:
                    pxy = (pp["xy"][0], pp["xy"][1])
                    if math.hypot(pxy[0] - ep_def[0], pxy[1] - ep_def[1]) > 1e-4:
                        p_segs.append((pxy, ep_def, lyr_pref))
            if len(n_plist) > 1:
                for npad in n_plist:
                    nxy = (npad["xy"][0], npad["xy"][1])
                    if math.hypot(nxy[0] - en_def[0], nxy[1] - en_def[1]) > 1e-4:
                        n_segs.append((nxy, en_def, lyr_pref))
            wp_arrive_pn[wp_idx] = (ep_def, en_def)
            wp_depart_pn[wp_idx] = (ep_def, en_def)
            continue

        # Case B: Symmetric / interleaved reversible connector pads (e.g. USB-C B7, A6, B6, A7).
        # Determine pad-row axis and perpendicular bridge offset; bridge inner pads directly and
        # outer pads via a clean 3-segment U-bridge behind the pad row, then pick a polarity-consistent
        # adjacent (p_pad, n_pad) launch pair facing the next waypoint!
        all_wp_pads = list(p_plist) + list(n_plist)
        best_span = -1.0
        row_a = all_wp_pads[0]["xy"]
        row_b = all_wp_pads[-1]["xy"]
        for ia in range(len(all_wp_pads)):
            for ib in range(ia + 1, len(all_wp_pads)):
                d_ab = math.hypot(
                    all_wp_pads[ib]["xy"][0] - all_wp_pads[ia]["xy"][0],
                    all_wp_pads[ib]["xy"][1] - all_wp_pads[ia]["xy"][1],
                )
                if d_ab > best_span:
                    best_span = d_ab
                    row_a, row_b = all_wp_pads[ia]["xy"], all_wp_pads[ib]["xy"]
        if best_span > 1e-6:
            rux = (row_b[0] - row_a[0]) / best_span
            ruy = (row_b[1] - row_a[1]) / best_span
        else:
            rux, ruy = -out_uy, out_ux
        # Perpendicular pointing toward next waypoint
        pux, puy = -ruy, rux
        if pux * out_ux + puy * out_uy < 0.0:
            pux, puy = -pux, -puy

        p_projs = sorted((pp["xy"][0] * rux + pp["xy"][1] * ruy, pp) for pp in p_plist)
        n_projs = sorted((npad["xy"][0] * rux + npad["xy"][1] * ruy, npad) for npad in n_plist)
        p_span = (p_projs[-1][0] - p_projs[0][0]) if len(p_projs) > 1 else 0.0
        n_span = (n_projs[-1][0] - n_projs[0][0]) if len(n_projs) > 1 else 0.0
        max_pad_perp = max(
            0.5 * (abs(pd.get("sx", 0.5) * pux) + abs(pd.get("sy", 0.5) * puy))
            for pd in all_wp_pads
        )
        u_step = max_pad_perp + 0.5 * track_width_mm + max(clearance_mm, target_gap_mm) + 0.15

        def _bridge_parallel_group(
            projs: list[tuple[float, dict[str, Any]]],
            other_pads: list[dict[str, Any]],
            seg_bucket: list[tuple[tuple[float, float], tuple[float, float], str]],
        ) -> None:
            if len(projs) <= 1:
                return
            pts_chain = [(item[1]["xy"][0], item[1]["xy"][1]) for item in projs]
            # Check if direct chain clears all other_pads
            other_pts = [Point(op["xy"][0], op["xy"][1]).buffer(0.5 * max(op.get("sx", 0.4), op.get("sy", 0.4))) for op in other_pads]
            other_union = _safe_union(other_pts)
            direct_clear = True
            for k in range(len(pts_chain) - 1):
                seg_ln = LineString([pts_chain[k], pts_chain[k + 1]])
                if not other_union.is_empty and seg_ln.distance(other_union) < 0.5 * track_width_mm + min(clearance_mm, target_gap_mm) - 0.01:
                    direct_clear = False
                    break
            if direct_clear:
                for k in range(len(pts_chain) - 1):
                    seg_bucket.append((pts_chain[k], pts_chain[k + 1], lyr_pref))
                return
            # U-bridge behind pad row (-pux, -puy) first so launch corridor stays open; fallback to +pux,+puy
            obs_l = obstacle_by_layer[lyr_pref]
            chosen_sign = -1.0
            for cand_sign in (-1.0, 1.0):
                off_pts = [(pt[0] + cand_sign * u_step * pux, pt[1] + cand_sign * u_step * puy) for pt in pts_chain]
                test_segs = [(pts_chain[k], off_pts[k]) for k in range(len(pts_chain))] + [
                    (off_pts[k], off_pts[k + 1]) for k in range(len(off_pts) - 1)
                ]
                ok_cand = True
                for sa, sb in test_segs:
                    ln = LineString([sa, sb])
                    if obs_l is not None and not obs_l.is_empty and ln.distance(obs_l) < 0.5 * track_width_mm + clearance_mm - 0.01:
                        ok_cand = False
                        break
                    if ir.board_outline is not None and not ir.board_outline.is_empty:
                        if not ir.board_outline.buffer(-(edge_clr + 0.5 * track_width_mm - 0.01)).covers(ln):
                            ok_cand = False
                            break
                if ok_cand:
                    chosen_sign = cand_sign
                    break
            off_pts = [(pt[0] + chosen_sign * u_step * pux, pt[1] + chosen_sign * u_step * puy) for pt in pts_chain]
            for k in range(len(pts_chain)):
                seg_bucket.append((pts_chain[k], off_pts[k], lyr_pref))
            for k in range(len(off_pts) - 1):
                seg_bucket.append((off_pts[k], off_pts[k + 1], lyr_pref))

        # Bridge inner group first (smaller span), then outer group
        if p_span <= n_span:
            _bridge_parallel_group(p_projs, n_plist, p_segs)
            _bridge_parallel_group(n_projs, p_plist, n_segs)
        else:
            _bridge_parallel_group(n_projs, p_plist, n_segs)
            _bridge_parallel_group(p_projs, n_plist, p_segs)

        # Select adjacent (p_pad, n_pad) launch pair matching neighbor polarity
        esc_ax_ref = _snap_cardinal_axis(out_dx, out_dy)
        left_ref = (-esc_ax_ref[1], esc_ax_ref[0])
        target_side_dot = 0.0
        if nbr_wp is not None:
            np_nbr = nbr_wp["p_entry_mm"]
            nn_nbr = nbr_wp["n_entry_mm"]
            target_side_dot = (np_nbr[0] - nn_nbr[0]) * left_ref[0] + (np_nbr[1] - nn_nbr[1]) * left_ref[1]

        best_launch: tuple[tuple[float, float], tuple[float, float]] = (ep_def, en_def)
        best_score = float("inf")
        for pp in p_plist:
            pxy = (pp["xy"][0], pp["xy"][1])
            for npad in n_plist:
                nxy = (npad["xy"][0], npad["xy"][1])
                d_pn = math.hypot(pxy[0] - nxy[0], pxy[1] - nxy[1])
                if d_pn < track_width_mm + min(clearance_mm, target_gap_mm) - 0.02:
                    continue
                sdot = (pxy[0] - nxy[0]) * left_ref[0] + (pxy[1] - nxy[1]) * left_ref[1]
                pol_pen = 0.0 if (abs(target_side_dot) <= 1e-4 or sdot * target_side_dot >= 0.0) else 100.0
                score = pol_pen + d_pn
                if score < best_score:
                    best_score = score
                    best_launch = (pxy, nxy)
        wp_arrive_pn[wp_idx] = best_launch
        wp_depart_pn[wp_idx] = best_launch

    for hop_idx in range(len(waypoints) - 1):
        w0 = waypoints[hop_idx]
        w1 = waypoints[hop_idx + 1]
        shared_allowed = [l for l in w0["layers"] if l in w1["layers"] and l in allowed_layers]
        if not shared_allowed:
            return {
                "ok": False,
                "net_p": net_p,
                "net_n": net_n,
                "reason": f"No shared allowed copper layer between {w0['ref']} ({w0['layers']}) and {w1['ref']} ({w1['layers']})",
                "conflicts": conflicts,
                "segments_added": 0,
                "locked": False,
                "lock_ledger": [],
            }
        hop_layer = shared_allowed[0]
        _ensure_layer_caches(hop_layer)
        obs_layer = obstacle_by_layer[hop_layer]

        p0, n0 = wp_depart_pn[hop_idx]
        p1, n1 = wp_arrive_pn[hop_idx + 1]
        c0 = (0.5 * (p0[0] + n0[0]), 0.5 * (p0[1] + n0[1]))
        c1 = (0.5 * (p1[0] + n1[0]), 0.5 * (p1[1] + n1[1]))

        dx, dy = c1[0] - c0[0], c1[1] - c0[1]
        hop_dist = math.hypot(dx, dy)
        if hop_dist < 1e-4:
            continue

        # Snap launch/arrival axes to cardinal axis aligned with hop direction (perpendicular to pad pair)
        esc_axis_0 = _snap_cardinal_axis(dx, dy)
        esc_axis_1 = (-esc_axis_0[0], -esc_axis_0[1])  # Outward from destination pads back toward source
        left_0 = (-esc_axis_0[1], esc_axis_0[0])

        # Verify P/N polarity consistency at BOTH endpoints to strictly forbid planar P/N crossings!
        side_dot_0 = (p0[0] - n0[0]) * left_0[0] + (p0[1] - n0[1]) * left_0[1]
        side_dot_1 = (p1[0] - n1[0]) * left_0[0] + (p1[1] - n1[1]) * left_0[1]
        if abs(side_dot_0) > 1e-4 and abs(side_dot_1) > 1e-4 and (side_dot_0 * side_dot_1 < 0.0):
            conflicts.append(
                {
                    "code": "DIFF_PAIR_POLARITY_SWAP",
                    "severity": "error",
                    "pair": f"{net_p}:{net_n}",
                    "from_ref": w0["ref"],
                    "to_ref": w1["ref"],
                    "detail": (
                        f"P/N terminal polarity is reversed between {w0['ref']} and {w1['ref']} on {hop_layer}; "
                        f"planar single-layer coupled routing would cross/short P and N."
                    ),
                }
            )
            return {
                "ok": False,
                "net_p": net_p,
                "net_n": net_n,
                "reason": f"P/N polarity swap between {w0['ref']} and {w1['ref']} on {hop_layer} (would cross/short)",
                "conflicts": conflicts,
                "segments_added": 0,
                "locked": False,
                "lock_ledger": [],
            }
        if abs(side_dot_0) <= 1e-4 and abs(side_dot_1) > 1e-4:
            side_sign = 1.0 if side_dot_1 >= 0.0 else -1.0
        else:
            side_sign = 1.0 if side_dot_0 >= 0.0 else -1.0

        pad_lead = min(hop_dist * 0.15, max(0.35, 0.5 * track_width_mm + clearance_mm + 0.15))

        def _wp_pad_bypass_lat(wp_dict: dict[str, Any]) -> float:
            max_r = 0.35
            for pd in list(wp_dict.get("p_pads") or []) + list(wp_dict.get("n_pads") or []):
                sx = float(pd.get("sx", 0.5)) if isinstance(pd, dict) else 0.5
                sy = float(pd.get("sy", 0.5)) if isinstance(pd, dict) else 0.5
                max_r = max(max_r, 0.5 * max(sx, sy))
            return max(2.0 * half_pitch + 0.10, max_r + 0.5 * track_width_mm + clearance_mm + 0.15)

        p_esc_0, n_esc_0, c_coupled_0, c_start = _build_aligned_pad_escape(
            p0, n0, esc_axis_0, half_pitch, side_sign, pad_lead, min_bypass_lat=_wp_pad_bypass_lat(w0)
        )
        # Note: at destination (reversed axis esc_axis_1 = -esc_axis_0), left normal flips sign!
        p_esc_1_rev, n_esc_1_rev, c_coupled_1, c_goal = _build_aligned_pad_escape(
            p1, n1, esc_axis_1, half_pitch, -side_sign, pad_lead, min_bypass_lat=_wp_pad_bypass_lat(w1)
        )

        # If hop is very short and c_start overshoots c_goal, fall back to direct midpoint join
        if (c_goal[0] - c_start[0]) * esc_axis_0[0] + (c_goal[1] - c_start[1]) * esc_axis_0[1] < 0.2:
            c_start = c_coupled_0
            c_goal = c_coupled_1

        centerline_raw = _octilinear_centerline_astar(
            c_start,
            c_goal,
            obs_layer,
            ir.board_outline,
            inflate_r=inflate_r_miter,
            edge_clearance=edge_clr,
            grid_step=max(0.12, min(0.25, pitch * 0.6)),
            init_dir_idx=_dir_to_oct_idx(esc_axis_0[0], esc_axis_0[1]),
        )
        if centerline_raw is None or len(centerline_raw) < 2:
            centerline_raw = _octilinear_centerline_astar(
                c_start,
                c_goal,
                obs_layer,
                ir.board_outline,
                inflate_r=inflate_r,
                edge_clearance=edge_clr,
                grid_step=max(0.12, min(0.25, pitch * 0.6)),
                init_dir_idx=_dir_to_oct_idx(esc_axis_0[0], esc_axis_0[1]),
            )
        if centerline_raw is None or len(centerline_raw) < 2:
            return {
                "ok": False,
                "net_p": net_p,
                "net_n": net_n,
                "reason": f"Coupled centerline A* failed on hop {w0['ref']}->{w1['ref']} on {hop_layer}",
                "conflicts": conflicts,
                "segments_added": 0,
                "locked": False,
                "lock_ledger": [],
            }

        # Prepend/append aligned launch/arrival straight segments so mitered offsets meet escape endpoints EXACTLY!
        centerline = _simplify_collinear_pts([c_coupled_0, *centerline_raw, c_coupled_1])
        p_core, n_core = _mitered_parallel_offsets(centerline, half_pitch, side_sign)

        p_esc_end = list(reversed(p_esc_1_rev))
        n_esc_end = list(reversed(n_esc_1_rev))
        p_full = _simplify_collinear_pts([*p_esc_0[:-1], *p_core, *p_esc_end[1:]])
        n_full = _simplify_collinear_pts([*n_esc_0[:-1], *n_core, *n_esc_end[1:]])

        for i in range(len(p_full) - 1):
            p_segs.append((p_full[i], p_full[i + 1], hop_layer))
        for i in range(len(n_full) - 1):
            n_segs.append((n_full[i], n_full[i + 1], hop_layer))

        hop_reports.append(
            {
                "from_ref": w0["ref"],
                "to_ref": w1["ref"],
                "layer": hop_layer,
                "centerline_vertices": len(centerline),
                "p_len_mm": round(_polyline_length(p_full), 4),
                "n_len_mm": round(_polyline_length(n_full), 4),
            }
        )

    # Measure skew and apply 45-degree chamfered trombone skew compensation if > 0.8 * max_skew_mm
    len_p_before = _segments_to_total_len(p_segs)
    len_n_before = _segments_to_total_len(n_segs)
    skew_before = abs(len_p_before - len_n_before)
    trombone_bumps = 0
    trombone_added_mm = 0.0
    trombone_net: str | None = None

    if skew_before > 0.8 * max_skew_mm:
        if len_p_before < len_n_before:
            p_segs, trombone_added_mm, trombone_bumps = _apply_trombone_skew_match(
                p_segs,
                n_segs,
                skew_before,
                obstacle_by_layer,
                ir.board_outline,
                track_width_mm=track_width_mm,
                clearance_mm=clearance_mm,
                edge_clearance_mm=edge_clr,
                partner_existing_by_layer=existing_n_by_layer,
                pair_gap_mm=target_gap_mm,
            )
            trombone_net = net_p
        else:
            n_segs, trombone_added_mm, trombone_bumps = _apply_trombone_skew_match(
                n_segs,
                p_segs,
                skew_before,
                obstacle_by_layer,
                ir.board_outline,
                track_width_mm=track_width_mm,
                clearance_mm=clearance_mm,
                edge_clearance_mm=edge_clr,
                partner_existing_by_layer=existing_p_by_layer,
                pair_gap_mm=target_gap_mm,
            )
            trombone_net = net_n

    # Final exact full-copper DRC verification (escapes, miters, parallel runs, trombones, P-vs-N, foreign)
    drc_violations = _verify_diff_pair_copper(
        p_segs,
        n_segs,
        obstacle_by_layer,
        existing_p_by_layer,
        existing_n_by_layer,
        ir.board_outline,
        track_width_mm=track_width_mm,
        clearance_mm=clearance_mm,
        pair_gap_mm=target_gap_mm,
        edge_clearance_mm=edge_clr,
    )
    if drc_violations:
        return {
            "ok": False,
            "net_p": net_p,
            "net_n": net_n,
            "waypoints": [w["ref"] for w in waypoints],
            "hops": hop_reports,
            "conflicts": conflicts,
            "drc_violations": drc_violations,
            "reason": f"Diff-pair DRC verification failed: {drc_violations[0]}",
            "segments_added": 0,
            "emitted_uuids": [],
            "locked": False,
            "lock_ledger": [],
        }

    len_p_after = _segments_to_total_len(p_segs)
    len_n_after = _segments_to_total_len(n_segs)
    skew_after = abs(len_p_after - len_n_after)

    # Emit segments into PCB (initially unlocked so coupling can be measured identically with emc_si_gate)
    p_tok = _net_token_str(net_p, net_to_id)
    n_tok = _net_token_str(net_n, net_to_id)
    emitted_lines: list[str] = []
    emitted_uuids: list[str] = []

    for idx, (a, b, lyr) in enumerate(p_segs):
        if math.hypot(b[0] - a[0], b[1] - a[1]) < 1e-5:
            continue
        uid = _deterministic_uuid(f"diff:{net_p}:{lyr}:{idx}:{a[0]:.4f},{a[1]:.4f}:{b[0]:.4f},{b[1]:.4f}")
        emitted_uuids.append(uid)
        emitted_lines.append(_format_segment_sexpr(a[0], a[1], b[0], b[1], track_width_mm, lyr, p_tok, uid, locked=False))

    for idx, (a, b, lyr) in enumerate(n_segs):
        if math.hypot(b[0] - a[0], b[1] - a[1]) < 1e-5:
            continue
        uid = _deterministic_uuid(f"diff:{net_n}:{lyr}:{idx}:{a[0]:.4f},{a[1]:.4f}:{b[0]:.4f},{b[1]:.4f}")
        emitted_uuids.append(uid)
        emitted_lines.append(_format_segment_sexpr(a[0], a[1], b[0], b[1], track_width_mm, lyr, n_tok, uid, locked=False))

    target_pcb = out_pcb or pcb_path
    new_text = _insert_primitives_into_pcb(text, emitted_lines)
    target_pcb.write_text(new_text, encoding="utf-8")

    # Measure true symmetric coupling using emc_si_gate (or exact fallback)
    emc_mod = _load_emc_si_gate()
    coupled_ratio = 0.0
    if emc_mod is not None:
        bm = emc_mod.parse_board(target_pcb)
        bm_p = [s for s in bm.segments if emc_mod._net_matches(s.net, net_p)]
        bm_n = [s for s in bm.segments if emc_mod._net_matches(s.net, net_n)]
        coupled_ratio = float(emc_mod._calc_diff_coupling_ratio_symmetric(bm_p, bm_n, target_gap_mm))
    else:
        # Pure-Shapely symmetric coupling fallback
        max_gap = target_gap_mm * 1.5
        buf_dist = track_width_mm + max_gap
        p_union = _safe_union([LineString([a, b]).buffer(buf_dist, cap_style=2) for a, b, _ in p_segs])
        n_union = _safe_union([LineString([a, b]).buffer(buf_dist, cap_style=2) for a, b, _ in n_segs])
        cp = sum(LineString([a, b]).intersection(n_union).length for a, b, _ in p_segs)
        cn = sum(LineString([a, b]).intersection(p_union).length for a, b, _ in n_segs)
        denom = max(len_p_after, len_n_after, 1e-9)
        coupled_ratio = min(1.0, min(cp, cn) / denom)

    meets_si = (coupled_ratio + 1e-9 >= min_coupling) and (skew_after <= max_skew_mm + 1e-6) and (len(drc_violations) == 0)
    lock_ledger: list[dict[str, Any]] = []
    if lock_on_pass and meets_si and emitted_uuids:
        stamp_locked_by_uuids(target_pcb, set(emitted_uuids), out_pcb=target_pcb)
        lock_ledger.append(
            {
                "pair": f"{net_p}:{net_n}",
                "locked": True,
                "coupled_ratio": round(coupled_ratio, 4),
                "skew_mm": round(skew_after, 4),
                "uuids": list(emitted_uuids),
            }
        )

    return {
        "ok": True,
        "net_p": net_p,
        "net_n": net_n,
        "waypoints": [w["ref"] for w in waypoints],
        "hops": hop_reports,
        "conflicts": conflicts,
        "target_gap_mm": target_gap_mm,
        "track_width_mm": track_width_mm,
        "len_p_mm": round(len_p_after, 4),
        "len_n_mm": round(len_n_after, 4),
        "skew_before_mm": round(skew_before, 4),
        "skew_mm": round(skew_after, 4),
        "max_skew_mm": max_skew_mm,
        "trombone_net": trombone_net,
        "trombone_bumps": trombone_bumps,
        "trombone_added_mm": round(trombone_added_mm, 4),
        "coupled_ratio": round(coupled_ratio, 4),
        "min_coupling": min_coupling,
        "meets_si_targets": meets_si,
        "segments_added": len(emitted_lines),
        "emitted_uuids": emitted_uuids,
        "locked": bool(lock_ledger),
        "lock_ledger": lock_ledger,
    }


def _rip_nets_segments_and_vias(
    pcb_text: str,
    target_nets: set[str],
    id_to_net: dict[int, str],
    net_to_id: dict[str, int],
) -> tuple[str, int, int]:
    """Surgically remove top-level `(segment ...)`, `(arc ...)`, and `(via ...)` for `target_nets`.

    Leaves all footprints, pads, zones, and all other nets byte-identical.
    Returns `(new_pcb_text, ripped_segments, ripped_vias)`.
    """
    if not target_nets:
        return pcb_text, 0, 0
    spans = _extract_top_level_spans(pcb_text)
    delete_spans: list[tuple[int, int]] = []
    ripped_segs = 0
    ripped_vias = 0
    for tag, s, e, raw in spans:
        if tag not in ("segment", "via", "arc"):
            continue
        m_net = re.search(r'\(net\s+(?:(\d+)(?:\s+"([^"]*)")?|"([^"]*)")\)', raw)
        if not m_net:
            continue
        node_net = ""
        if m_net.group(2):
            node_net = m_net.group(2)
        elif m_net.group(3):
            node_net = m_net.group(3)
        elif m_net.group(1):
            try:
                node_net = id_to_net.get(int(m_net.group(1)), "")
            except ValueError:
                node_net = ""
        if not node_net:
            continue
        if any(_net_matches(node_net, tn) for tn in target_nets):
            delete_spans.append((s, e))
            if tag == "via":
                ripped_vias += 1
            else:
                ripped_segs += 1
    if not delete_spans:
        return pcb_text, 0, 0
    return _apply_span_deletions(pcb_text, delete_spans), ripped_segs, ripped_vias


def _compute_diffpair_worst_segments(
    pcb_path: Path,
    net_p: str,
    net_n: str,
    target_gap_mm: float,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Measure per-segment edge-to-edge partner gap for `(net_p, net_n)` and return worst segments."""
    emir = _load_em_geometry_ir()
    ir = _extract_board_ir_safe(emir, pcb_path)
    p_segs = [s for s in ir.segments if _net_matches(s.net, net_p)]
    n_segs = [s for s in ir.segments if _net_matches(s.net, net_n)]
    max_coupled_gap = max(target_gap_mm * 1.5, target_gap_mm + 0.05)

    p_by_l: dict[str, list[tuple[Any, LineString]]] = defaultdict(list)
    n_by_l: dict[str, list[tuple[Any, LineString]]] = defaultdict(list)
    for s in p_segs:
        ln = s.centerline()
        if ln.length > 1e-6:
            p_by_l[s.layer].append((s, ln))
    for s in n_segs:
        ln = s.centerline()
        if ln.length > 1e-6:
            n_by_l[s.layer].append((s, ln))

    rows: list[dict[str, Any]] = []
    for net_lbl, own_map, partner_map in ((net_p, p_by_l, n_by_l), (net_n, n_by_l, p_by_l)):
        for lyr, items in own_map.items():
            partners = partner_map.get(lyr, [])
            for seg, ln in items:
                if partners:
                    min_gap = min(
                        max(0.0, float(ln.distance(pln)) - 0.5 * (seg.width_mm + pseg.width_mm))
                        for pseg, pln in partners
                    )
                else:
                    min_gap = float("inf")
                coupled = min_gap <= max_coupled_gap + 1e-6
                c0, c1 = ln.coords[0], ln.coords[-1]
                rows.append(
                    {
                        "net": net_lbl,
                        "layer": lyr,
                        "start_mm": [round(float(c0[0]), 4), round(float(c0[1]), 4)],
                        "end_mm": [round(float(c1[0]), 4), round(float(c1[1]), 4)],
                        "length_mm": round(float(ln.length), 4),
                        "min_partner_gap_mm": None if not math.isfinite(min_gap) else round(min_gap, 4),
                        "coupled": coupled,
                    }
                )
    rows.sort(
        key=lambda r: (
            0 if not r["coupled"] else 1,
            -(float("inf") if r["min_partner_gap_mm"] is None else r["min_partner_gap_mm"]),
            -r["length_mm"],
        )
    )
    uncoupled = [r for r in rows if not r["coupled"]]
    return (uncoupled if uncoupled else rows)[:limit]


def run_diffpair_closure(
    pcb_path: Path | str,
    pairs: list[tuple[str, str]],
    *,
    rip_existing: bool = False,
    max_skew_mm: float = 0.5,
    target_gap_mm: float = 0.2,
    trace_width_mm: float = 0.25,
    layer: str = "F.Cu",
    min_coupling: float = 0.50,
    lock_on_pass: bool = True,
    dry_run: bool = False,
    out_pcb: Path | str | None = None,
) -> dict[str, Any]:
    """Rip (optionally) and deterministically close coupled differential pairs inside `BoardTransaction`."""
    pcb_p = Path(pcb_path).resolve()
    if not pcb_p.is_file():
        return {
            "schema_version": "v7.2.0",
            "ok": False,
            "passed": False,
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "error": f"PCB file not found: {pcb_p}",
            "pairs": [],
            "findings": [{"code": "PCB_NOT_FOUND", "severity": "error", "detail": f"PCB file not found: {pcb_p}"}],
        }
    if not pairs:
        return {
            "schema_version": "v7.2.0",
            "ok": False,
            "passed": False,
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "error": "At least one --pairs P,N differential pair is required for --action diffpair",
            "pairs": [],
            "findings": [{"code": "MISSING_DIFF_PAIRS", "severity": "error", "detail": "No --pairs specified"}],
        }

    emir = _load_em_geometry_ir()
    orig_text = pcb_p.read_text(encoding="utf-8", errors="strict")
    tree = _parse_kicad_sexpr(emir, orig_text)
    root = next((n for n in tree if isinstance(n, list) and n and n[0] == "kicad_pcb"), None)
    if root is None:
        return {
            "schema_version": "v7.2.0",
            "ok": False,
            "passed": False,
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "error": "Missing (kicad_pcb ...) root",
            "pairs": [],
            "findings": [{"code": "INVALID_PCB_SEXPR", "severity": "error", "detail": "Missing (kicad_pcb ...) root"}],
        }

    ir0 = _extract_board_ir_safe(emir, pcb_p)
    id_to_net, net_to_id = _parse_net_table(root)
    board_nets = sorted({p.net for p in ir0.pads if p.net} | {n for n in id_to_net.values() if n})
    board_cu = ir0.copper_layer_names() or ["F.Cu", "B.Cu"]

    layer_str = (layer or "F.Cu").strip()
    if layer_str.lower() == "auto":
        lp = identify_allowed_layers(pcb_p, "auto")
        allowed_layers = lp.get("allowed_layers") or board_cu
    else:
        allowed_layers = [x.strip() for x in layer_str.split(",") if x.strip()]
        if not allowed_layers:
            allowed_layers = ["F.Cu"]

    def _execute_on_work_pcb(work_pcb: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
        pair_reports: list[dict[str, Any]] = []
        findings_out: list[dict[str, Any]] = []
        all_ok = True
        for raw_p, raw_n in pairs:
            rp = _resolve_board_net_name(raw_p, board_nets)
            rn = _resolve_board_net_name(raw_n, board_nets)
            if not rp or not rn or rp == rn:
                all_ok = False
                detail = f"Invalid or unresolved differential pair ({raw_p!r}, {raw_n!r})"
                findings_out.append({"code": "DIFF_PAIR_NET_NOT_FOUND", "severity": "error", "detail": detail})
                pair_reports.append(
                    {
                        "net_p": rp or raw_p,
                        "net_n": rn or raw_n,
                        "ripped_segments": 0,
                        "ripped_vias": 0,
                        "added_segments": 0,
                        "len_p_mm": 0.0,
                        "len_n_mm": 0.0,
                        "skew_mm": 0.0,
                        "coupling_ratio": 0.0,
                        "worst_segments": [],
                        "passed": False,
                        "reason": detail,
                    }
                )
                continue

            ripped_segs = 0
            ripped_vias = 0
            if rip_existing:
                cur_txt = work_pcb.read_text(encoding="utf-8", errors="strict")
                cur_txt, ripped_segs, ripped_vias = _rip_nets_segments_and_vias(
                    cur_txt, {rp, rn}, id_to_net, net_to_id
                )
                work_pcb.write_text(cur_txt, encoding="utf-8")

            dp_res = route_coupled_diff_chain(
                work_pcb,
                rp,
                rn,
                allowed_layers=allowed_layers,
                target_gap_mm=float(target_gap_mm),
                track_width_mm=float(trace_width_mm),
                max_skew_mm=float(max_skew_mm),
                min_coupling=float(min_coupling),
                lock_on_pass=bool(lock_on_pass),
                out_pcb=work_pcb,
            )
            worst_segs = _compute_diffpair_worst_segments(work_pcb, rp, rn, float(target_gap_mm))
            len_p = float(dp_res.get("len_p_mm", 0.0))
            len_n = float(dp_res.get("len_n_mm", 0.0))
            skew_val = float(dp_res.get("skew_mm", abs(len_p - len_n)))
            cpl_val = float(dp_res.get("coupled_ratio", 0.0))
            added_segs = int(dp_res.get("segments_added", 0))
            pair_passed = bool(
                dp_res.get("ok")
                and added_segs > 0
                and skew_val <= float(max_skew_mm) + 1e-6
                and cpl_val + 1e-9 >= float(min_coupling)
            )
            if not pair_passed:
                all_ok = False
                findings_out.append(
                    {
                        "code": "DIFF_PAIR_CLOSURE_FAILED",
                        "severity": "error",
                        "pair": f"{rp},{rn}",
                        "detail": str(
                            dp_res.get("reason")
                            or f"Pair {rp},{rn} failed closure (skew={skew_val:.4f}mm, coupling={cpl_val:.4f})"
                        ),
                    }
                )
            for conf in dp_res.get("conflicts") or []:
                findings_out.append(conf)
            pair_reports.append(
                {
                    "net_p": rp,
                    "net_n": rn,
                    "ripped_segments": ripped_segs,
                    "ripped_vias": ripped_vias,
                    "added_segments": added_segs,
                    "len_p_mm": round(len_p, 4),
                    "len_n_mm": round(len_n, 4),
                    "skew_mm": round(skew_val, 4),
                    "coupling_ratio": round(cpl_val, 4),
                    "worst_segments": worst_segs,
                    "locked": bool(dp_res.get("locked", False)),
                    "passed": pair_passed,
                    **({"reason": dp_res["reason"]} if not dp_res.get("ok") and dp_res.get("reason") else {}),
                }
            )
        return pair_reports, findings_out, all_ok

    tx_info: dict[str, Any] = {"dry_run": bool(dry_run), "mutated": False}
    pair_reports: list[dict[str, Any]] = []
    findings: list[dict[str, Any]] = []
    all_passed = False

    if dry_run:
        with tempfile.TemporaryDirectory(prefix="pcbx_diffpair_dry_") as td_s:
            tmp_pcb = Path(td_s) / pcb_p.name
            tmp_pcb.write_text(orig_text, encoding="utf-8")
            pro_src = pcb_p.with_suffix(".kicad_pro")
            if pro_src.is_file():
                (Path(td_s) / pro_src.name).write_bytes(pro_src.read_bytes())
            pair_reports, findings, all_passed = _execute_on_work_pcb(tmp_pcb)
    elif out_pcb is not None and Path(out_pcb).resolve() != pcb_p:
        out_p = Path(out_pcb).resolve()
        with tempfile.TemporaryDirectory(prefix="pcbx_diffpair_out_") as td_s:
            tmp_pcb = Path(td_s) / pcb_p.name
            tmp_pcb.write_text(orig_text, encoding="utf-8")
            pro_src = pcb_p.with_suffix(".kicad_pro")
            if pro_src.is_file():
                (Path(td_s) / pro_src.name).write_bytes(pro_src.read_bytes())
            pair_reports, findings, all_passed = _execute_on_work_pcb(tmp_pcb)
            if all_passed:
                out_p.parent.mkdir(parents=True, exist_ok=True)
                out_p.write_text(tmp_pcb.read_text(encoding="utf-8"), encoding="utf-8")
                tx_info = {"dry_run": False, "mutated": True, "mode": "out_pcb", "out_pcb": str(out_p)}
    else:
        BoardTx = _load_board_transaction()
        if BoardTx is not None:
            def _reload_check(frozen_pcb: Path) -> tuple[bool, str]:
                txt = frozen_pcb.read_text(encoding="utf-8", errors="strict")
                _, close_idx = _scan_top_level_kicad_pcb(txt)
                if close_idx < 0:
                    return False, "Malformed (kicad_pcb ...) S-expression after diffpair closure"
                return True, "ok"

            with BoardTx(pcb_p.parent, pcb_p, mirror_prefix="pcbx_diffpair_") as tx:
                assert tx.mirror_pcb_path is not None
                pair_reports, findings, all_passed = _execute_on_work_pcb(tx.mirror_pcb_path)
                if all_passed:
                    prom = tx.promote(
                        tx.mirror_pcb_path,
                        require_pro_dru_unchanged=True,
                        require_sch_unchanged=True,
                        reload_check_fn=_reload_check,
                    )
                    tx_info = {
                        "dry_run": False,
                        "mutated": bool(prom.get("promoted")),
                        "mode": "BoardTransaction",
                        "promoted": bool(prom.get("promoted")),
                        "before_sha256": prom.get("before_sha256"),
                        "after_sha256": prom.get("after_sha256"),
                    }
                    if not prom.get("promoted"):
                        all_passed = False
                        findings.append(
                            {
                                "code": str(prom.get("code") or "TRANSACTION_FAILED"),
                                "severity": "error",
                                "detail": str(prom.get("error") or "BoardTransaction promotion failed"),
                            }
                        )
                else:
                    tx_info = {"dry_run": False, "mutated": False, "mode": "BoardTransaction", "promoted": False}
        else:
            with tempfile.TemporaryDirectory(prefix="pcbx_diffpair_loc_") as td_s:
                tmp_pcb = Path(td_s) / pcb_p.name
                tmp_pcb.write_text(orig_text, encoding="utf-8")
                pair_reports, findings, all_passed = _execute_on_work_pcb(tmp_pcb)
                if all_passed:
                    tmp_p = pcb_p.parent / f".{pcb_p.name}.diffpair.tmp"
                    tmp_p.write_text(tmp_pcb.read_text(encoding="utf-8"), encoding="utf-8")
                    tmp_p.replace(pcb_p)
                    tx_info = {"dry_run": False, "mutated": True, "mode": "atomic_replace"}

    rc = EXIT_PASS if all_passed else EXIT_DESIGN_VIOLATION
    return {
        "schema_version": "v7.2.0",
        "ok": all_passed,
        "passed": all_passed,
        "status": "PASS" if all_passed else "DESIGN_VIOLATION",
        "exit_code": rc,
        "pcb": str(pcb_p),
        "dry_run": bool(dry_run),
        "rip_existing": bool(rip_existing),
        "allowed_layers": allowed_layers,
        "target_gap_mm": float(target_gap_mm),
        "trace_width_mm": float(trace_width_mm),
        "max_skew_mm": float(max_skew_mm),
        "pairs": pair_reports,
        "transaction": tx_info,
        "findings": findings,
    }


# ---------------------------------------------------------------------------
# Algorithm B: Heavy-Copper / Fine-Pitch Multi-Row Staggered Dogbone Fanout
# ---------------------------------------------------------------------------

def _select_fine_pitch_refs(ir: Any, pitch_threshold_mm: float = 0.55) -> list[str]:
    by_ref: dict[str, list[Any]] = defaultdict(list)
    for p in ir.pads:
        if p.pad_type == "smd" and p.net:
            by_ref[p.ref].append(p)
    selected: list[str] = []
    for ref, pads in sorted(by_ref.items()):
        if len(pads) < 4:
            continue
        min_d = math.inf
        for i in range(len(pads)):
            for j in range(i + 1, len(pads)):
                d = math.hypot(pads[i].x_mm - pads[j].x_mm, pads[i].y_mm - pads[j].y_mm)
                if d > 0.05 and d < min_d:
                    min_d = d
        if min_d <= pitch_threshold_mm + 1e-4:
            selected.append(ref)
    return selected


def synthesize_staggered_fanout(
    pcb_path: Path,
    *,
    refs: list[str] | None = None,
    via_dia_mm: float | None = None,
    via_drill_mm: float | None = None,
    clearance_mm: float | None = None,
    track_width_mm: float | None = None,
    edge_clearance_mm: float | None = None,
    auto_pitch_threshold_mm: float = 0.55,
    out_pcb: Path | None = None,
) -> dict[str, Any]:
    """Synthesize DRC-clean multi-row staggered dogbone fanout for fine-pitch / heavy-copper packages."""
    emir = _load_em_geometry_ir()
    ir = _extract_board_ir_safe(emir, pcb_path)
    rules = _extract_design_rules(pcb_path)
    v_dia = float(via_dia_mm) if via_dia_mm is not None else rules["via_dia_mm"]
    v_drill = float(via_drill_mm) if via_drill_mm is not None else rules["via_drill_mm"]
    clr = float(clearance_mm) if clearance_mm is not None else rules["clearance_mm"]
    tw = float(track_width_mm) if track_width_mm is not None else rules["track_width_mm"]
    e_clr = float(edge_clearance_mm) if edge_clearance_mm is not None else rules["edge_clearance_mm"]
    min_h2h = rules["min_hole_to_hole_mm"]
    hole_clr = max(rules["min_hole_clearance_mm"], clr)
    via_r = 0.5 * v_dia

    text = pcb_path.read_text(encoding="utf-8")
    tree = _parse_kicad_sexpr(emir, text)
    root = next(n for n in tree if isinstance(n, list) and n and n[0] == "kicad_pcb")
    _, net_to_id = _parse_net_table(root)
    cu_layers = ir.copper_layer_names() or ["F.Cu", "B.Cu"]
    _patch_ir_exact_pads(ir, root, cu_layers, emir)
    keepouts = _extract_keepouts(root, cu_layers)
    via_span = (cu_layers[0], cu_layers[-1]) if len(cu_layers) >= 2 else ("F.Cu", "B.Cu")

    if not refs or (len(refs) == 1 and refs[0].lower() == "auto"):
        target_refs = _select_fine_pitch_refs(ir, pitch_threshold_mm=auto_pitch_threshold_mm)
    else:
        target_refs = [r.strip() for r in refs if r.strip()]

    # Global obstacle structures (including exact SMD pads, PTH lands, existing vias, and drills!)
    all_smd_polys: list[tuple[str, str, Polygon]] = [
        (p.net, lyr, p.polygon)
        for p in ir.pads
        if p.pad_type == "smd" and p.polygon is not None and not p.polygon.is_empty
        for lyr in (p.layers or ["F.Cu"])
    ]
    all_pth_polys: list[tuple[str, set[str], Polygon]] = [
        (p.net, set(p.layers) if p.layers else set(cu_layers), p.polygon)
        for p in ir.pads
        if p.pad_type != "smd" and p.polygon is not None and not p.polygon.is_empty
    ]
    # Existing vias: (x, y, cu_r, drill_r, span_layers, net)
    existing_vias_obs: list[tuple[float, float, float, float, set[str], str]] = [
        (v.x_mm, v.y_mm, max(0.5 * v.size_mm, 0.5 * v.drill_mm), 0.5 * v.drill_mm, set(v.span_layers), v.net)
        for v in ir.vias
    ]
    # Existing drills: (geom, x, y, drill_r, plated, net)
    drill_net_by_id = {p.pad_id: p.net for p in ir.pads}
    for v in ir.vias:
        vid = getattr(v, "via_id", "")
        if vid:
            drill_net_by_id[vid] = v.net
    existing_drills_obs: list[tuple[Any, float, float, float, bool, str]] = [
        (
            _drill_geom_exact(d.x_mm, d.y_mm, d.drill_mm, d.drill_y_mm, d.rot_deg),
            d.x_mm,
            d.y_mm,
            0.5 * max(d.drill_mm, d.drill_y_mm),
            bool(d.plated),
            drill_net_by_id.get(d.source_id, ""),
        )
        for d in ir.drills
        if not str(d.source_id).startswith("VIA_")
    ]
    existing_segs_by_layer: dict[str, list[tuple[str, Any]]] = defaultdict(list)
    for seg in ir.segments:
        existing_segs_by_layer[seg.layer].append(
            (seg.net, seg.centerline().buffer(max(0.5 * seg.width_mm, 0.05), cap_style=1, quad_segs=6))
        )
    for arc in getattr(ir, "arcs", []):
        pts = getattr(arc, "points", None)
        if pts and len(pts) >= 2:
            existing_segs_by_layer[arc.layer].append(
                (arc.net, LineString(pts).buffer(max(0.5 * arc.width_mm, 0.05), cap_style=1, quad_segs=6))
            )

    board_via_safe = (
        ir.board_outline.buffer(-(via_r + e_clr))
        if (ir.board_outline is not None and not ir.board_outline.is_empty)
        else None
    )
    board_seg_safe = (
        ir.board_outline.buffer(-(0.5 * tw + e_clr))
        if (ir.board_outline is not None and not ir.board_outline.is_empty)
        else None
    )
    ko_vias = [k.polygon for k in keepouts if k.no_vias]
    ko_tracks_by_layer: dict[str, list[Polygon]] = defaultdict(list)
    for k in keepouts:
        if k.no_tracks:
            for lyr in k.layers:
                ko_tracks_by_layer[lyr].append(k.polygon)

    # Dynamic additions from earlier fanout pads
    added_vias: list[tuple[float, float, str]] = []
    added_segs: list[tuple[str, str, Any]] = []  # (layer, net, geom)
    emitted_lines: list[str] = []
    ref_reports: list[dict[str, Any]] = []

    row_pitch = max(v_dia + clr + 0.05, v_drill + min_h2h + 0.02)

    def _pad_already_routed(pad: Any) -> bool:
        if pad.polygon is None:
            return False
        lyr = pad.layers[0] if pad.layers else "F.Cu"
        for snet, sgeom in existing_segs_by_layer.get(lyr, []):
            if _net_matches(snet, pad.net) and pad.polygon.buffer(0.01).intersects(sgeom):
                return True
        for v in ir.vias:
            if _net_matches(v.net, pad.net) and pad.polygon.buffer(0.05).covers(Point(v.x_mm, v.y_mm)):
                return True
        return False

    def _validate_via_and_stub(
        vx: float,
        vy: float,
        stub_pts: list[tuple[float, float]],
        pad: Any,
        pad_layer: str,
    ) -> bool:
        vpt = Point(vx, vy)
        if board_via_safe is not None and not board_via_safe.is_empty and not board_via_safe.covers(vpt):
            return False
        vdisk_clr = vpt.buffer(max(via_r + clr, 0.5 * v_drill + hole_clr), quad_segs=12)
        vdisk_vippo = vpt.buffer(via_r + 0.05, quad_segs=12)

        # Keepouts (board-level + footprint-local)
        for kp in ko_vias:
            if vdisk_clr.intersects(kp):
                return False

        # Existing vias & drills (enforcing BOTH copper clearance AND project min_hole_to_hole!)
        for ex_x, ex_y, ex_cur, ex_dr, _ex_span, _ex_net in existing_vias_obs:
            min_cc = max(via_r + ex_cur + clr, 0.5 * v_drill + ex_dr + min_h2h) + 0.02
            if math.hypot(vx - ex_x, vy - ex_y) < min_cc:
                return False
        for dgeom, _dx, _dy, _dr, _plated, _dnet in existing_drills_obs:
            if dgeom.distance(vpt) < max(via_r + clr, 0.5 * v_drill + min_h2h) + 0.02:
                return False
        min_new_via_cc = max(v_dia + clr + 0.04, v_drill + min_h2h + 0.02)
        for avx, avy, _anet in added_vias:
            if math.hypot(vx - avx, vy - avy) < min_new_via_cc:
                return False

        # ALL SMD pads (never VIPPO on same-net SMD pad; full clearance to foreign SMD pad)
        for pnet, _plyr, ppoly in all_smd_polys:
            if _net_matches(pnet, pad.net):
                if vdisk_vippo.intersects(ppoly):
                    return False
            else:
                if vdisk_clr.intersects(ppoly):
                    return False

        # Foreign PTH pads
        for pnet, _plyrs, ppoly in all_pth_polys:
            if not _net_matches(pnet, pad.net) and vdisk_clr.intersects(ppoly):
                return False

        # Foreign segments/arcs on all layers (through-via spans all copper layers)
        for lyr, slist in existing_segs_by_layer.items():
            for snet, sgeom in slist:
                if not _net_matches(snet, pad.net) and vdisk_clr.intersects(sgeom):
                    return False
        for alyr, anet, ageom in added_segs:
            if not _net_matches(anet, pad.net) and vdisk_clr.intersects(ageom):
                return False

        # Validate dogbone stub polyline on pad_layer
        stub_line = LineString(stub_pts)
        if board_seg_safe is not None and not board_seg_safe.is_empty and not board_seg_safe.covers(stub_line):
            return False
        stub_clr = stub_line.buffer(0.5 * tw + clr, cap_style=1, quad_segs=8)
        for kp in ko_tracks_by_layer.get(pad_layer, []):
            if stub_clr.intersects(kp):
                return False
        for pnet, plyr, ppoly in all_smd_polys:
            if plyr == pad_layer and not _net_matches(pnet, pad.net) and stub_clr.intersects(ppoly):
                return False
        # Foreign PTH lands on pad_layer
        for pnet, plyrs, ppoly in all_pth_polys:
            if pad_layer in plyrs and not _net_matches(pnet, pad.net) and stub_clr.intersects(ppoly):
                return False
        # Existing foreign vias spanning pad_layer
        for ex_x, ex_y, ex_cur, ex_dr, ex_span, ex_net in existing_vias_obs:
            if pad_layer in ex_span and not _net_matches(ex_net, pad.net):
                req_d = max(0.5 * tw + ex_cur + clr, 0.5 * tw + ex_dr + hole_clr) + 0.01
                if stub_line.distance(Point(ex_x, ex_y)) < req_d:
                    return False
        # Existing drills (NPTH and foreign PTH holes)
        for dgeom, _dx, _dy, _dr, plated, dnet in existing_drills_obs:
            if (not plated) or (not _net_matches(dnet, pad.net)):
                if stub_line.distance(dgeom) < 0.5 * tw + hole_clr + 0.01:
                    return False
        for snet, sgeom in existing_segs_by_layer.get(pad_layer, []):
            if not _net_matches(snet, pad.net) and stub_clr.intersects(sgeom):
                return False
        for alyr, anet, ageom in added_segs:
            if alyr == pad_layer and not _net_matches(anet, pad.net) and stub_clr.intersects(ageom):
                return False
        # Check stub clearance to foreign newly placed vias
        for avx, avy, anet in added_vias:
            if not _net_matches(anet, pad.net):
                if stub_line.distance(Point(avx, avy)) < max(0.5 * tw + via_r + clr, 0.5 * tw + 0.5 * v_drill + hole_clr) + 0.01:
                    return False
        return True

    for ref in target_refs:
        fp = ir.footprints.get(ref)
        fp_pads = [p for p in ir.pads if p.ref == ref and p.pad_type == "smd"]
        if not fp_pads:
            ref_reports.append(
                {
                    "ref": ref,
                    "pad_pitch_mm": None,
                    "stagger_rows": 0,
                    "pads_fanned_out": 0,
                    "pads_blocked": 0,
                    "vias_added": 0,
                    "segments_added": 0,
                }
            )
            continue

        # Identify peripheral pads (exclude large central thermal/exposed pad)
        areas = sorted(float(p.polygon.area) for p in fp_pads if p.polygon is not None)
        med_area = areas[len(areas) // 2] if areas else 0.25
        cx = fp.x_mm if fp is not None else sum(p.x_mm for p in fp_pads) / len(fp_pads)
        cy = fp.y_mm if fp is not None else sum(p.y_mm for p in fp_pads) / len(fp_pads)

        periph: list[Any] = []
        for p in fp_pads:
            if not p.net:
                continue  # Skip NC pads
            p_area = float(p.polygon.area) if p.polygon is not None else 0.0
            dist_c = math.hypot(p.x_mm - cx, p.y_mm - cy)
            if p_area > 2.5 * med_area and dist_c < max(0.5, math.sqrt(med_area)):
                continue  # Central exposed pad
            if _pad_already_routed(p):
                continue
            periph.append(p)

        # Group peripheral pads by package side (N, S, E, W) relative to package center
        sides: dict[str, list[Any]] = {"N": [], "S": [], "E": [], "W": []}
        for p in periph:
            dx = p.x_mm - cx
            dy = p.y_mm - cy
            if abs(dx) >= abs(dy):
                sides["E" if dx >= 0 else "W"].append(p)
            else:
                sides["S" if dy >= 0 else "N"].append(p)

        # Side outward normals and sort tangents (KiCad Y increases downward)
        side_axes = {
            "N": ((0.0, -1.0), (1.0, 0.0)),
            "S": ((0.0, 1.0), (1.0, 0.0)),
            "E": ((1.0, 0.0), (0.0, 1.0)),
            "W": ((-1.0, 0.0), (0.0, 1.0)),
        }

        min_pitch = math.inf
        for _sname, spads in sides.items():
            if len(spads) < 2:
                continue
            _, ut = side_axes[_sname]
            spads.sort(key=lambda p: p.x_mm * ut[0] + p.y_mm * ut[1])
            for i in range(len(spads) - 1):
                dp = math.hypot(spads[i + 1].x_mm - spads[i].x_mm, spads[i + 1].y_mm - spads[i].y_mm)
                if dp > 0.05 and dp < min_pitch:
                    min_pitch = dp
        if not math.isfinite(min_pitch):
            min_pitch = 0.50

        stagger_k = max(1, int(math.ceil(row_pitch / max(min_pitch, 0.10))))
        # Minimum lateral channel pitch so outer-row stubs clear inner-row vias under heavy-copper rules
        min_channel_pitch = max(min_pitch, via_r + 0.5 * tw + clr + 0.06)
        fanned = 0
        blocked = 0
        vias_here = 0
        segs_here = 0

        for sname, spads in sides.items():
            if not spads:
                continue
            u_out, u_tan = side_axes[sname]
            spads.sort(key=lambda p: p.x_mm * u_tan[0] + p.y_mm * u_tan[1])
            n_side = len(spads)
            i_mid = 0.5 * (n_side - 1)
            # Compute trapezoidal radial splay pitch when pad pitch is tighter than via+stub clearance channel
            splay_pitch = max(min_pitch, min_channel_pitch)
            splay_delta = max(0.0, splay_pitch - min_pitch)

            # Place outer-index pads first so splayed channels open cleanly from the perimeter inward
            order_idxs = sorted(range(n_side), key=lambda i: -abs(i - i_mid))
            for idx in order_idxs:
                pad = spads[idx]
                pad_lyr = pad.layers[0] if pad.layers else "F.Cu"
                if pad.polygon is not None and not pad.polygon.is_empty:
                    b = pad.polygon.bounds
                    half_out = 0.5 * ((b[2] - b[0]) if abs(u_out[0]) > 0.5 else (b[3] - b[1]))
                else:
                    half_out = 0.40

                row_idx = idx % stagger_k
                nom_lat = (idx - i_mid) * splay_delta
                splay_lead = abs(nom_lat)
                base_d = half_out + clr + via_r + 0.08 + splay_lead + row_idx * row_pitch
                placed_ok = False

                # Search trapezoidal-splayed stagger depth & fine lateral adjustments for DRC-clean placement
                lat_offsets = (
                    (nom_lat, nom_lat + 0.15, nom_lat - 0.15, 0.0, nom_lat + 0.35, nom_lat - 0.35)
                    if abs(nom_lat) > 1e-4
                    else (0.0, 0.15, -0.15, 0.30, -0.30)
                )
                for extra_d in (0.0, 0.25, 0.50, row_pitch):
                    for lat_shift in lat_offsets:
                        dist_out = base_d + extra_d
                        vx = pad.x_mm + dist_out * u_out[0] + lat_shift * u_tan[0]
                        vy = pad.y_mm + dist_out * u_out[1] + lat_shift * u_tan[1]
                        if abs(lat_shift) < 1e-4:
                            stub_pts = [(pad.x_mm, pad.y_mm), (vx, vy)]
                        else:
                            # Exit straight past pad tip, then 45-deg splay to splayed lane, then straight to via
                            diag = abs(lat_shift)
                            lead_out = half_out + 0.12
                            if lead_out + diag < dist_out - 0.05:
                                p_lead = (pad.x_mm + lead_out * u_out[0], pad.y_mm + lead_out * u_out[1])
                                p_splay = (
                                    p_lead[0] + diag * u_out[0] + lat_shift * u_tan[0],
                                    p_lead[1] + diag * u_out[1] + lat_shift * u_tan[1],
                                )
                                stub_pts = [(pad.x_mm, pad.y_mm), p_lead, p_splay, (vx, vy)]
                            else:
                                lead = max(0.15, dist_out - diag)
                                bend_x = pad.x_mm + lead * u_out[0]
                                bend_y = pad.y_mm + lead * u_out[1]
                                stub_pts = [(pad.x_mm, pad.y_mm), (bend_x, bend_y), (vx, vy)]

                        if _validate_via_and_stub(vx, vy, stub_pts, pad, pad_lyr):
                            net_tok = _net_token_str(pad.net, net_to_id)
                            v_uid = _deterministic_uuid(f"fanout:via:{ref}:{pad.pin}:{vx:.4f},{vy:.4f}")
                            emitted_lines.append(
                                _format_via_sexpr(vx, vy, v_dia, v_drill, via_span, net_tok, v_uid)
                            )
                            added_vias.append((vx, vy, pad.net))
                            vias_here += 1

                            for si in range(len(stub_pts) - 1):
                                sa, sb = stub_pts[si], stub_pts[si + 1]
                                if math.hypot(sb[0] - sa[0], sb[1] - sa[1]) < 1e-5:
                                    continue
                                s_uid = _deterministic_uuid(
                                    f"fanout:seg:{ref}:{pad.pin}:{si}:{sa[0]:.4f},{sa[1]:.4f}:{sb[0]:.4f},{sb[1]:.4f}"
                                )
                                emitted_lines.append(
                                    _format_segment_sexpr(sa[0], sa[1], sb[0], sb[1], tw, pad_lyr, net_tok, s_uid)
                                )
                                added_segs.append(
                                    (pad_lyr, pad.net, LineString([sa, sb]).buffer(0.5 * tw, cap_style=1, quad_segs=6))
                                )
                                segs_here += 1
                            fanned += 1
                            placed_ok = True
                            break
                    if placed_ok:
                        break
                if not placed_ok:
                    blocked += 1

        ref_reports.append(
            {
                "ref": ref,
                "pad_pitch_mm": round(min_pitch, 4),
                "stagger_rows": stagger_k,
                "row_pitch_mm": round(row_pitch, 4),
                "pads_fanned_out": fanned,
                "pads_blocked": blocked,
                "vias_added": vias_here,
                "segments_added": segs_here,
            }
        )

    target_pcb = out_pcb or pcb_path
    new_text = _insert_primitives_into_pcb(text, emitted_lines)
    target_pcb.write_text(new_text, encoding="utf-8")

    return {
        "ok": True,
        "refs": ref_reports,
        "total_pads_fanned_out": sum(r["pads_fanned_out"] for r in ref_reports),
        "total_pads_blocked": sum(r["pads_blocked"] for r in ref_reports),
        "total_vias_added": sum(r["vias_added"] for r in ref_reports),
        "total_segments_added": sum(r["segments_added"] for r in ref_reports),
    }


# ---------------------------------------------------------------------------
# Algorithm C: Pure-MIT Graph-Theoretic Redundant Copper Cleaner
# ---------------------------------------------------------------------------

@dataclass
class _RawSeg:
    idx: int
    start_off: int
    end_off: int
    x1: float
    y1: float
    x2: float
    y2: float
    width: float
    layer: str
    net: str
    locked: bool
    uuid: str
    alive: bool = True
    synthetic: bool = False

    @property
    def length(self) -> float:
        return math.hypot(self.x2 - self.x1, self.y2 - self.y1)


@dataclass
class _RawVia:
    idx: int
    start_off: int
    end_off: int
    x: float
    y: float
    size: float
    drill: float
    span_layers: list[str]
    net: str
    locked: bool
    uuid: str
    alive: bool = True


@dataclass
class _RawArc:
    idx: int
    start_off: int
    end_off: int
    x1: float
    y1: float
    xm: float
    ym: float
    x2: float
    y2: float
    width: float
    layer: str
    net: str
    locked: bool
    points: list[tuple[float, float]] = field(default_factory=list)


def _is_protected_net_for_cycle_prune(net: str, zone_nets: set[str], extra_protect: set[str]) -> bool:
    if not net:
        return True
    if any(_net_matches(net, z) for z in zone_nets):
        return True
    if any(_net_matches(net, p) for p in extra_protect):
        return True
    if _POWER_NET_RE.search(net) or _PROTECT_SIGNAL_RE.search(net):
        return True
    return False


def _is_meander_chain(
    chain_eids: list[int],
    seg_by_idx: dict[int, _RawSeg],
    end_a: int,
    nodes: list[tuple[str, float, float]],
    adj: dict[int, list[tuple[int, float, int]]],
) -> bool:
    """Detect deliberate serpentine/trombone length-tuning meanders (>=4 segments with >=2 turn sign reversals)."""
    if len(chain_eids) < 4:
        return False
    # Reconstruct ordered chain node path from end_a following chain_eids
    pts: list[tuple[float, float]] = [(nodes[end_a][1], nodes[end_a][2])]
    cur = end_a
    prev = -1
    for eid in chain_eids:
        nxt_node = -1
        for nb, _w, e in adj.get(cur, []):
            if e == eid and nb != prev:
                nxt_node = nb
                break
        if nxt_node < 0:
            # Fallback: try matching endpoint coordinates from seg_by_idx
            s = seg_by_idx.get(eid)
            if s is None:
                break
            cx, cy = pts[-1]
            if math.hypot(s.x1 - cx, s.y1 - cy) <= math.hypot(s.x2 - cx, s.y2 - cy):
                pts.append((s.x2, s.y2))
            else:
                pts.append((s.x1, s.y1))
            continue
        pts.append((nodes[nxt_node][1], nodes[nxt_node][2]))
        prev, cur = cur, nxt_node

    if len(pts) < 5:
        return False
    turn_signs: list[int] = []
    for i in range(1, len(pts) - 1):
        v1x, v1y = pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1]
        v2x, v2y = pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1]
        l1, l2 = math.hypot(v1x, v1y), math.hypot(v2x, v2y)
        if l1 < 1e-5 or l2 < 1e-5:
            continue
        sin_a = (v1x * v2y - v1y * v2x) / (l1 * l2)
        if abs(sin_a) > 0.12:
            turn_signs.append(1 if sin_a > 0 else -1)
    sign_flips = sum(1 for i in range(1, len(turn_signs)) if turn_signs[i] != turn_signs[i - 1])
    return sign_flips >= 2


def _compute_pad_connectivity_map(ir: Any) -> dict[str, dict[tuple[str, str, int, int], int]]:
    """Map each net -> {pad_loc_key: 3d_component_root_id} for exact before/after connectivity invariance."""
    out: dict[str, dict[tuple[str, str, int, int], int]] = {}
    for net in sorted(ir.all_nets):
        if not net:
            continue
        comps = _compute_net_3d_components(ir, net)
        pmap: dict[tuple[str, str, int, int], int] = {}
        for comp in comps:
            rid = int(comp["root_id"])
            for p in comp["pads"]:
                pkey = (p.ref, p.pin, int(round(p.x_mm * 1000)), int(round(p.y_mm * 1000)))
                pmap[pkey] = rid
        if len(pmap) >= 2:
            out[net] = pmap
    return out


def _find_disconnected_nets(
    before_map: dict[str, dict[tuple[str, str, int, int], int]],
    after_map: dict[str, dict[tuple[str, str, int, int], int]],
    nets_to_check: set[str],
) -> list[str]:
    """Return any net in `nets_to_check` where two pads connected BEFORE became disconnected AFTER."""
    broken: list[str] = []
    for net in sorted(nets_to_check):
        b_pmap = before_map.get(net)
        if not b_pmap:
            continue
        a_pmap = after_map.get(net, {})
        # Group before pads by component root
        by_root: dict[int, list[tuple[str, str, int, int]]] = defaultdict(list)
        for pk, rid in b_pmap.items():
            by_root[rid].append(pk)
        net_broken = False
        for pks in by_root.values():
            if len(pks) < 2:
                continue
            a_roots = {a_pmap.get(pk) for pk in pks}
            if None in a_roots or len(a_roots) > 1:
                net_broken = True
                break
        if net_broken:
            broken.append(net)
    return broken


def _collinear_merge_pair(s1: _RawSeg, s2: _RawSeg, tol_mm: float = 5e-3) -> tuple[float, float, float, float] | None:
    """If unlocked collinear same-net/layer/width segments touch or overlap, return merged endpoints."""
    dx1, dy1 = s1.x2 - s1.x1, s1.y2 - s1.y1
    l1 = math.hypot(dx1, dy1)
    dx2, dy2 = s2.x2 - s2.x1, s2.y2 - s2.y1
    l2 = math.hypot(dx2, dy2)
    if l1 < 1e-6 or l2 < 1e-6:
        return None
    u1x, u1y = dx1 / l1, dy1 / l1
    u2x, u2y = dx2 / l2, dy2 / l2
    # Parallel check
    if abs(u1x * u2y - u1y * u2x) > 1e-3:
        return None
    # Perpendicular distance from s2 endpoints to line of s1
    perp1 = abs((s2.x1 - s1.x1) * (-u1y) + (s2.y1 - s1.y1) * u1x)
    perp2 = abs((s2.x2 - s1.x1) * (-u1y) + (s2.y2 - s1.y1) * u1x)
    if max(perp1, perp2) > tol_mm:
        return None
    # 1D interval overlap / touch check along u1
    t_a0, t_a1 = 0.0, l1
    t_b0 = (s2.x1 - s1.x1) * u1x + (s2.y1 - s1.y1) * u1y
    t_b1 = (s2.x2 - s1.x1) * u1x + (s2.y2 - s1.y1) * u1y
    b_lo, b_hi = min(t_b0, t_b1), max(t_b0, t_b1)
    if b_hi + tol_mm < t_a0 or t_a1 + tol_mm < b_lo:
        return None
    m_lo = min(t_a0, b_lo)
    m_hi = max(t_a1, b_hi)
    return (
        s1.x1 + m_lo * u1x,
        s1.y1 + m_lo * u1y,
        s1.x1 + m_hi * u1x,
        s1.y1 + m_hi * u1y,
    )


def _dijkstra_distances(
    adj: dict[int, list[tuple[int, float, int]]],
    start: int,
    skip_edge_ids: set[int],
) -> dict[int, float]:
    dist: dict[int, float] = {start: 0.0}
    pq: list[tuple[float, int]] = [(0.0, start)]
    while pq:
        d, u = heapq.heappop(pq)
        if d > dist.get(u, math.inf) + 1e-9:
            continue
        for v, w, eid in adj.get(u, []):
            if eid in skip_edge_ids:
                continue
            nd = d + w
            if nd + 1e-9 < dist.get(v, math.inf):
                dist[v] = nd
                heapq.heappush(pq, (nd, v))
    return dist


def clean_redundant_copper(
    pcb_path: Path,
    *,
    out_pcb: Path | None = None,
    protect_nets: set[str] | None = None,
    max_detour_ratio: float = 1.05,
) -> dict[str, Any]:
    """Pure-MIT graph-theoretic redundant copper cleaner (zero private KRT imports).

    Stages:
      1. Collinear merge of touching/overlapping unlocked same-layer, same-net, same-width segments.
      2. Exact 3D per-net graph iterative pruning of degree-1 non-terminal dangling stubs and dead vias.
      3. Connectivity-preserving redundant cycle removal (longest non-tree cycle edge first,
         keeping all terminal pad components invariant and shortest paths within +5%)
         on non-power, unlocked signal nets.
    """
    emir = _load_em_geometry_ir()
    ir = _extract_board_ir_safe(emir, pcb_path)
    text = pcb_path.read_text(encoding="utf-8")
    tree = _parse_kicad_sexpr(emir, text)
    root = next(n for n in tree if isinstance(n, list) and n and n[0] == "kicad_pcb")
    id_to_net, net_to_id = _parse_net_table(root)
    cu_layers = ir.copper_layer_names() or ["F.Cu", "B.Cu"]
    _patch_ir_exact_pads(ir, root, cu_layers, emir)

    # Identify zone-owning nets & filled zone polygons per (net, layer)
    zone_nets: set[str] = set()
    zone_polys: dict[tuple[str, str], list[Polygon]] = defaultdict(list)
    for zn in _find_children(root, "zone"):
        if _find_child(zn, "keepout") is not None:
            continue
        nn = _find_child(zn, "net_name")
        znet = str(nn[1]) if nn and len(nn) >= 2 else emir._parse_net_node(_find_child(zn, "net"), id_to_net)
        if znet:
            zone_nets.add(znet)
            for fp in _find_children(zn, "filled_polygon"):
                pts_n = _find_child(fp, "pts")
                if not pts_n:
                    continue
                coords = [(float(xy[1]), float(xy[2])) for xy in _find_children(pts_n, "xy") if len(xy) >= 3]
                if len(coords) < 3:
                    continue
                fl = _find_child(fp, "layer")
                zlyr = str(fl[1]) if fl and len(fl) >= 2 else ""
                if not zlyr:
                    zl = _find_child(zn, "layer")
                    zlyr = str(zl[1]) if zl and len(zl) >= 2 else ""
                if zlyr:
                    zone_polys[(znet, zlyr)].extend(_clean_polygons(Polygon(coords)))

    # Parse all top-level segments, arcs & vias with exact char spans
    raw_segs: list[_RawSeg] = []
    raw_vias: list[_RawVia] = []
    raw_arcs: list[_RawArc] = []
    spans = _extract_top_level_spans(text)
    for tag, s_off, e_off, raw in spans:
        if tag == "segment":
            node = _parse_kicad_sexpr(emir, raw)[0]
            st = _find_child(node, "start")
            en = _find_child(node, "end")
            ln = _find_child(node, "layer")
            wn = _find_child(node, "width")
            if not (st and en and ln and len(st) >= 3 and len(en) >= 3 and len(ln) >= 2):
                continue
            net = emir._parse_net_node(_find_child(node, "net"), id_to_net)
            lk = _find_child(node, "locked")
            is_locked = bool(lk is not None and (len(lk) == 1 or str(lk[1]).lower() == "yes"))
            un = _find_child(node, "uuid") or _find_child(node, "tstamp")
            uid = str(un[1]) if un and len(un) >= 2 else _deterministic_uuid(f"origseg:{s_off}")
            raw_segs.append(
                _RawSeg(
                    idx=len(raw_segs),
                    start_off=s_off,
                    end_off=e_off,
                    x1=float(st[1]),
                    y1=float(st[2]),
                    x2=float(en[1]),
                    y2=float(en[2]),
                    width=float(wn[1]) if wn and len(wn) >= 2 else 0.20,
                    layer=str(ln[1]),
                    net=net,
                    locked=is_locked,
                    uuid=uid,
                )
            )
        elif tag == "arc":
            node = _parse_kicad_sexpr(emir, raw)[0]
            st = _find_child(node, "start")
            md = _find_child(node, "mid")
            en = _find_child(node, "end")
            ln = _find_child(node, "layer")
            wn = _find_child(node, "width")
            if not (st and md and en and ln and len(st) >= 3 and len(md) >= 3 and len(en) >= 3 and len(ln) >= 2):
                continue
            net = emir._parse_net_node(_find_child(node, "net"), id_to_net)
            lk = _find_child(node, "locked")
            is_locked = bool(lk is not None and (len(lk) == 1 or str(lk[1]).lower() == "yes"))
            ax1, ay1 = float(st[1]), float(st[2])
            axm, aym = float(md[1]), float(md[2])
            ax2, ay2 = float(en[1]), float(en[2])
            pts = emir.discretize_arc_3pt(ax1, ay1, axm, aym, ax2, ay2, max_chord_error_mm=0.01)
            raw_arcs.append(
                _RawArc(
                    idx=len(raw_arcs),
                    start_off=s_off,
                    end_off=e_off,
                    x1=ax1,
                    y1=ay1,
                    xm=axm,
                    ym=aym,
                    x2=ax2,
                    y2=ay2,
                    width=float(wn[1]) if wn and len(wn) >= 2 else 0.20,
                    layer=str(ln[1]),
                    net=net,
                    locked=is_locked,
                    points=pts,
                )
            )
        elif tag == "via":
            node = _parse_kicad_sexpr(emir, raw)[0]
            at = _find_child(node, "at")
            sz = _find_child(node, "size")
            dr = _find_child(node, "drill")
            ly = _find_child(node, "layers")
            if not (at and len(at) >= 3):
                continue
            vx, vy, _ = _parse_at_xy_rot(at)
            net = emir._parse_net_node(_find_child(node, "net"), id_to_net)
            lk = _find_child(node, "locked")
            is_locked = bool(lk is not None and (len(lk) == 1 or str(lk[1]).lower() == "yes"))
            un = _find_child(node, "uuid") or _find_child(node, "tstamp")
            uid = str(un[1]) if un and len(un) >= 2 else _deterministic_uuid(f"origvia:{s_off}")
            if ly and len(ly) >= 3:
                l1, l2 = str(ly[1]), str(ly[2])
                if l1 in cu_layers and l2 in cu_layers:
                    i1, i2 = cu_layers.index(l1), cu_layers.index(l2)
                    span_lyrs = cu_layers[min(i1, i2) : max(i1, i2) + 1]
                else:
                    span_lyrs = list(cu_layers)
            else:
                span_lyrs = list(cu_layers)
            raw_vias.append(
                _RawVia(
                    idx=len(raw_vias),
                    start_off=s_off,
                    end_off=e_off,
                    x=vx,
                    y=vy,
                    size=float(sz[1]) if sz and len(sz) >= 2 else 0.50,
                    drill=float(dr[1]) if dr and len(dr) >= 2 else 0.25,
                    span_layers=span_lyrs,
                    net=net,
                    locked=is_locked,
                    uuid=uid,
                )
            )

    segs_before = len(raw_segs)
    vias_before = len(raw_vias)
    new_synthetic_segs: list[_RawSeg] = []
    all_segs = raw_segs  # Extended dynamically when collinear merges add synthetic segments

    # Precompute baseline real-copper pad connectivity per net for end-to-end verification
    before_pad_conn = _compute_pad_connectivity_map(ir)

    # Group pads by (net, layer) for exact terminal contact lookup
    pads_by_net_layer: dict[tuple[str, str], list[Any]] = defaultdict(list)
    for pad in ir.pads:
        if not pad.net:
            continue
        for lyr in pad.layers:
            pads_by_net_layer[(pad.net, lyr)].append(pad)

    # Helper to build exact 3D topological graph for one net from currently alive segs/arcs/vias
    def _build_net_graph(net: str) -> dict[str, Any]:
        net_segs = [s for s in all_segs if s.alive and s.net == net]
        net_vias = [v for v in raw_vias if v.alive and v.net == net]
        net_arcs = [a for a in raw_arcs if a.net == net]
        tol = 0.015

        # Spatial node clustering per layer: list of (layer, x, y) + effective copper contact radius
        nodes: list[tuple[str, float, float]] = []
        node_radius: list[float] = []
        node_by_layer: dict[str, list[int]] = defaultdict(list)

        def _get_or_add_node(layer: str, x: float, y: float, r_touch: float = 0.03) -> int:
            for nid in node_by_layer[layer]:
                _, nx, ny = nodes[nid]
                if math.hypot(nx - x, ny - y) <= tol:
                    if r_touch > node_radius[nid]:
                        node_radius[nid] = r_touch
                    return nid
            nid = len(nodes)
            nodes.append((layer, x, y))
            node_radius.append(max(0.03, r_touch))
            node_by_layer[layer].append(nid)
            return nid

        seg_endpoints: dict[int, tuple[int, int]] = {}
        seg_lines: dict[int, LineString] = {}
        seg_interior: dict[int, dict[int, float]] = {}  # seg.idx -> {nid: normalized_t}
        for s in net_segs:
            sr = max(0.03, 0.5 * s.width + 0.01)
            u = _get_or_add_node(s.layer, s.x1, s.y1, sr)
            v = _get_or_add_node(s.layer, s.x2, s.y2, sr)
            seg_endpoints[s.idx] = (u, v)
            seg_lines[s.idx] = LineString([(s.x1, s.y1), (s.x2, s.y2)])
            seg_interior[s.idx] = {}

        arc_endpoints: dict[int, tuple[int, int]] = {}
        arc_lines: dict[int, LineString] = {}
        arc_interior: dict[int, dict[int, float]] = {}
        for a in net_arcs:
            ar = max(0.03, 0.5 * a.width + 0.01)
            u = _get_or_add_node(a.layer, a.x1, a.y1, ar)
            v = _get_or_add_node(a.layer, a.x2, a.y2, ar)
            arc_endpoints[a.idx] = (u, v)
            arc_lines[a.idx] = LineString(a.points if len(a.points) >= 2 else [(a.x1, a.y1), (a.x2, a.y2)])
            arc_interior[a.idx] = {}

        t_junction_nodes: set[int] = set()
        pad_terminals: dict[int, set[str]] = defaultdict(set)
        zone_terminals: set[int] = set()
        via_conduction_edges: list[tuple[int, int, float, int]] = []

        # 1. Detect same-layer segment-to-segment X-crossings (interior crossings without shared endpoints)
        for i in range(len(net_segs)):
            s1 = net_segs[i]
            l1 = seg_lines[s1.idx]
            u1, v1 = seg_endpoints[s1.idx]
            for j in range(i + 1, len(net_segs)):
                s2 = net_segs[j]
                if s1.layer != s2.layer:
                    continue
                u2, v2 = seg_endpoints[s2.idx]
                if u1 in (u2, v2) or v1 in (u2, v2):
                    continue
                l2 = seg_lines[s2.idx]
                if l1.intersects(l2):
                    inter = l1.intersection(l2)
                    if isinstance(inter, Point):
                        nid_x = _get_or_add_node(s1.layer, float(inter.x), float(inter.y), max(0.5 * s1.width, 0.5 * s2.width) + 0.01)
                        t_junction_nodes.add(nid_x)
                        if nid_x not in (u1, v1) and s1.length > 1e-6:
                            seg_interior[s1.idx][nid_x] = float(l1.project(inter, normalized=True))
                        if nid_x not in (u2, v2) and s2.length > 1e-6:
                            seg_interior[s2.idx][nid_x] = float(l2.project(inter, normalized=True))

        # 2. Split segments & arcs at ALL touching pad interiors and filled-zone interiors
        for s in net_segs:
            u, v = seg_endpoints[s.idx]
            sline = seg_lines[s.idx]
            if s.length <= 1e-6:
                continue
            sr = 0.5 * s.width + 0.01
            pu_pt = Point(s.x1, s.y1)
            pv_pt = Point(s.x2, s.y2)
            for pad in pads_by_net_layer.get((net, s.layer), []):
                if pad.polygon is None or pad.polygon.is_empty:
                    continue
                if pad.polygon.distance(sline) <= sr:
                    u_hits = pad.polygon.distance(pu_pt) <= sr
                    v_hits = pad.polygon.distance(pv_pt) <= sr
                    if u_hits:
                        pad_terminals[u].add(pad.pad_id)
                    if v_hits:
                        pad_terminals[v].add(pad.pad_id)
                    if not u_hits and not v_hits:
                        # True interior pad contact (e.g. pad at (10,5) on segment (5,5)->(15,5))
                        p_seg, _ = nearest_points(sline, Point(pad.x_mm, pad.y_mm))
                        nid_p = _get_or_add_node(s.layer, float(p_seg.x), float(p_seg.y), sr)
                        pad_terminals[nid_p].add(pad.pad_id)
                        if nid_p not in (u, v):
                            seg_interior[s.idx][nid_p] = float(sline.project(p_seg, normalized=True))
                            t_junction_nodes.add(nid_p)
            for zp in zone_polys.get((net, s.layer), []):
                if zp.distance(sline) <= sr:
                    u_hits = zp.distance(pu_pt) <= sr
                    v_hits = zp.distance(pv_pt) <= sr
                    if u_hits:
                        zone_terminals.add(u)
                    if v_hits:
                        zone_terminals.add(v)
                    if not u_hits and not v_hits:
                        p_seg, _ = nearest_points(sline, zp)
                        nid_z = _get_or_add_node(s.layer, float(p_seg.x), float(p_seg.y), sr)
                        zone_terminals.add(nid_z)
                        if nid_z not in (u, v):
                            seg_interior[s.idx][nid_z] = float(sline.project(p_seg, normalized=True))
                            t_junction_nodes.add(nid_z)

        for a in net_arcs:
            u, v = arc_endpoints[a.idx]
            aline = arc_lines[a.idx]
            if aline.length <= 1e-6:
                continue
            ar = 0.5 * a.width + 0.01
            au_pt = Point(a.x1, a.y1)
            av_pt = Point(a.x2, a.y2)
            for pad in pads_by_net_layer.get((net, a.layer), []):
                if pad.polygon is None or pad.polygon.is_empty:
                    continue
                if pad.polygon.distance(aline) <= ar:
                    u_hits = pad.polygon.distance(au_pt) <= ar
                    v_hits = pad.polygon.distance(av_pt) <= ar
                    if u_hits:
                        pad_terminals[u].add(pad.pad_id)
                    if v_hits:
                        pad_terminals[v].add(pad.pad_id)
                    if not u_hits and not v_hits:
                        p_arc, _ = nearest_points(aline, Point(pad.x_mm, pad.y_mm))
                        nid_p = _get_or_add_node(a.layer, float(p_arc.x), float(p_arc.y), ar)
                        pad_terminals[nid_p].add(pad.pad_id)
                        if nid_p not in (u, v):
                            arc_interior[a.idx][nid_p] = float(aline.project(p_arc, normalized=True))
                            t_junction_nodes.add(nid_p)

        # 3. Register via contacts on every layer in span AND add explicit conduction edges for off-center vias!
        via_nodes: dict[int, list[int]] = {}
        via_nid_by_layer: dict[tuple[int, str], int] = {}
        for v in net_vias:
            vpt = Point(v.x, v.y)
            vr = 0.5 * v.size + 0.01
            touched_nodes: list[int] = []
            for lyr in v.span_layers:
                touches_layer = False
                touched_pad_ids: list[str] = []
                touches_zone = False
                touched_segs: list[_RawSeg] = []
                touched_arcs: list[_RawArc] = []

                for pad in pads_by_net_layer.get((net, lyr), []):
                    if pad.polygon is not None and pad.polygon.distance(vpt) <= vr:
                        touches_layer = True
                        touched_pad_ids.append(pad.pad_id)
                for zp in zone_polys.get((net, lyr), []):
                    if zp.distance(vpt) <= vr:
                        touches_layer = True
                        touches_zone = True
                        break
                for s in net_segs:
                    if s.layer == lyr and seg_lines[s.idx].distance(vpt) <= (0.5 * v.size + 0.5 * s.width + 0.01):
                        touches_layer = True
                        touched_segs.append(s)
                for a in net_arcs:
                    if a.layer == lyr and arc_lines[a.idx].distance(vpt) <= (0.5 * v.size + 0.5 * a.width + 0.01):
                        touches_layer = True
                        touched_arcs.append(a)
                if touches_layer:
                    nid_via = _get_or_add_node(lyr, v.x, v.y, vr)
                    touched_nodes.append(nid_via)
                    via_nid_by_layer[(v.idx, lyr)] = nid_via
                    for pid in touched_pad_ids:
                        pad_terminals[nid_via].add(pid)
                    if touches_zone:
                        zone_terminals.add(nid_via)

                    # Only add explicit off-center via conduction edges when NO segment endpoint
                    # on `lyr` already lands directly on `nid_via` (prevents short-circuiting real tracks!)
                    has_direct_seg = any(
                        seg_endpoints[s.idx][0] == nid_via or seg_endpoints[s.idx][1] == nid_via
                        for s in touched_segs
                    )
                    if not has_direct_seg:
                        for s in touched_segs:
                            su, sv = seg_endpoints[s.idx]
                            sline = seg_lines[s.idx]
                            if s.length <= 1e-6:
                                if nid_via != su:
                                    via_conduction_edges.append((nid_via, su, max(0.001, math.hypot(v.x - s.x1, v.y - s.y1)), 1_000_000 + v.idx))
                                continue
                            proj_t = float(sline.project(vpt, normalized=True))
                            proj_pt = sline.interpolate(proj_t, normalized=True)
                            d_u = math.hypot(float(proj_pt.x) - s.x1, float(proj_pt.y) - s.y1)
                            d_v = math.hypot(float(proj_pt.x) - s.x2, float(proj_pt.y) - s.y2)
                            if d_u <= max(tol, 0.02):
                                if nid_via != su:
                                    via_conduction_edges.append((nid_via, su, max(0.001, math.hypot(v.x - s.x1, v.y - s.y1)), 1_000_000 + v.idx))
                            elif d_v <= max(tol, 0.02):
                                if nid_via != sv:
                                    via_conduction_edges.append((nid_via, sv, max(0.001, math.hypot(v.x - s.x2, v.y - s.y2)), 1_000_000 + v.idx))
                            else:
                                nid_proj = _get_or_add_node(lyr, float(proj_pt.x), float(proj_pt.y), max(0.5 * s.width + 0.01, 0.03))
                                if nid_proj not in (su, sv):
                                    seg_interior[s.idx][nid_proj] = proj_t
                                    t_junction_nodes.add(nid_proj)
                                if nid_via != nid_proj:
                                    via_conduction_edges.append(
                                        (nid_via, nid_proj, max(0.001, math.hypot(v.x - float(proj_pt.x), v.y - float(proj_pt.y))), 1_000_000 + v.idx)
                                    )
                    for a in touched_arcs:
                        au, av = arc_endpoints[a.idx]
                        if nid_via in (au, av):
                            continue
                        aline = arc_lines[a.idx]
                        proj_t = float(aline.project(vpt, normalized=True))
                        proj_pt = aline.interpolate(proj_t, normalized=True)
                        nid_proj = _get_or_add_node(lyr, float(proj_pt.x), float(proj_pt.y), max(0.5 * a.width + 0.01, 0.03))
                        if nid_proj not in (au, av):
                            arc_interior[a.idx][nid_proj] = proj_t
                            t_junction_nodes.add(nid_proj)
                        if nid_via != nid_proj:
                            via_conduction_edges.append(
                                (nid_via, nid_proj, max(0.001, math.hypot(v.x - float(proj_pt.x), v.y - float(proj_pt.y))), 1_000_000 + v.idx)
                            )
            via_nodes[v.idx] = touched_nodes

        # Link overlapping/touching same-net vias on the same layer
        for i in range(len(net_vias)):
            v1 = net_vias[i]
            for j in range(i + 1, len(net_vias)):
                v2 = net_vias[j]
                d12 = math.hypot(v1.x - v2.x, v1.y - v2.y)
                if d12 <= 0.5 * (v1.size + v2.size) + 0.01:
                    for lyr in set(v1.span_layers) & set(v2.span_layers):
                        n1 = via_nid_by_layer.get((v1.idx, lyr))
                        n2 = via_nid_by_layer.get((v2.idx, lyr))
                        if n1 is not None and n2 is not None and n1 != n2:
                            via_conduction_edges.append((n1, n2, max(0.001, d12), 1_000_000 + v1.idx))

        # 4. Detect interior T-junctions where ANY same-layer node lies on segment s (or arc a)
        for s in net_segs:
            u, v = seg_endpoints[s.idx]
            sline = seg_lines[s.idx]
            if s.length <= 1e-6:
                continue
            hit_tol = max(tol, 0.5 * s.width + 0.01)
            for nid in node_by_layer[s.layer]:
                if nid == u or nid == v or nid in seg_interior[s.idx]:
                    continue
                _, nx, ny = nodes[nid]
                pt = Point(nx, ny)
                if sline.distance(pt) <= hit_tol:
                    t_param = float(sline.project(pt, normalized=True))
                    seg_interior[s.idx][nid] = t_param
                    t_junction_nodes.add(nid)

        for a in net_arcs:
            u, v = arc_endpoints[a.idx]
            aline = arc_lines[a.idx]
            if aline.length <= 1e-6:
                continue
            hit_tol = max(tol, 0.5 * a.width + 0.01)
            for nid in node_by_layer[a.layer]:
                if nid == u or nid == v or nid in arc_interior[a.idx]:
                    continue
                _, nx, ny = nodes[nid]
                pt = Point(nx, ny)
                if aline.distance(pt) <= hit_tol:
                    arc_interior[a.idx][nid] = float(aline.project(pt, normalized=True))
                    t_junction_nodes.add(nid)

        # 5. Terminal classification (strict <= 0.03 mm centerline-in-pad matching KiCad DRC; via radius for vias)
        via_nid_set = set(via_nid_by_layer.values())
        for nid, (lyr, nx, ny) in enumerate(nodes):
            pt = Point(nx, ny)
            pad_tol = node_radius[nid] if nid in via_nid_set else 0.03
            for pad in pads_by_net_layer.get((net, lyr), []):
                if pad.polygon is not None and pad.polygon.distance(pt) <= pad_tol:
                    pad_terminals[nid].add(pad.pad_id)
            for zp in zone_polys.get((net, lyr), []):
                if zp.distance(pt) <= node_radius[nid]:
                    zone_terminals.add(nid)
                    break

        # Merge same-pad nodes ONLY across DISTINCT layers (THT inter-layer links -> ONLY eid < 0!)
        # NEVER link two distinct nodes on the same layer inside an elongated SMD pad (would delete pad-exit segments!)
        pad_id_layer_nodes: dict[str, dict[str, int]] = defaultdict(dict)
        for nid, pids in pad_terminals.items():
            lyr = nodes[nid][0]
            for pid in pids:
                if lyr not in pad_id_layer_nodes[pid]:
                    pad_id_layer_nodes[pid][lyr] = nid

        # 6. Build adjacency: replace (u, v) by sub-edges (u, p_1), (p_1, p_2), ..., (p_k, v) ALL with eid = s.idx!
        adj: dict[int, list[tuple[int, float, int]]] = defaultdict(list)
        seg_sub_edges: dict[int, list[tuple[int, int, float]]] = {}
        for s in net_segs:
            u, v = seg_endpoints[s.idx]
            interiors = sorted(seg_interior[s.idx].items(), key=lambda kv: kv[1])
            chain_nids = [u] + [nid for nid, _t in interiors if nid != u and nid != v] + [v]
            sub_list: list[tuple[int, int, float]] = []
            for k in range(len(chain_nids) - 1):
                na, nb = chain_nids[k], chain_nids[k + 1]
                if na == nb:
                    continue
                w = max(1e-4, math.hypot(nodes[nb][1] - nodes[na][1], nodes[nb][2] - nodes[na][2]))
                adj[na].append((nb, w, s.idx))
                adj[nb].append((na, w, s.idx))
                sub_list.append((na, nb, w))
            seg_sub_edges[s.idx] = sub_list

        # Arcs are immutable conduction edges (eid = 2_000_000 + arc.idx)
        for a in net_arcs:
            u, v = arc_endpoints[a.idx]
            interiors = sorted(arc_interior[a.idx].items(), key=lambda kv: kv[1])
            chain_nids = [u] + [nid for nid, _t in interiors if nid != u and nid != v] + [v]
            arc_eid = 2_000_000 + a.idx
            for k in range(len(chain_nids) - 1):
                na, nb = chain_nids[k], chain_nids[k + 1]
                if na == nb:
                    continue
                w = max(1e-4, math.hypot(nodes[nb][1] - nodes[na][1], nodes[nb][2] - nodes[na][2]))
                adj[na].append((nb, w, arc_eid))
                adj[nb].append((na, w, arc_eid))

        for nid_a, nid_b, w, eid in via_conduction_edges:
            if nid_a != nid_b:
                adj[nid_a].append((nid_b, w, eid))
                adj[nid_b].append((nid_a, w, eid))

        for v in net_vias:
            tnodes = via_nodes.get(v.idx, [])
            for i in range(len(tnodes) - 1):
                a, b = tnodes[i], tnodes[i + 1]
                if a != b:
                    adj[a].append((b, 0.01, 1_000_000 + v.idx))
                    adj[b].append((a, 0.01, 1_000_000 + v.idx))

        for _pid, by_lyr in pad_id_layer_nodes.items():
            pnodes = list(by_lyr.values())
            for i in range(len(pnodes) - 1):
                a, b = pnodes[i], pnodes[i + 1]
                if a != b:
                    adj[a].append((b, 0.001, -999999))
                    adj[b].append((a, 0.001, -999999))

        return {
            "nodes": nodes,
            "net_segs": net_segs,
            "net_vias": net_vias,
            "net_arcs": net_arcs,
            "seg_endpoints": seg_endpoints,
            "seg_interior": seg_interior,
            "seg_sub_edges": seg_sub_edges,
            "via_nodes": via_nodes,
            "t_junction_nodes": t_junction_nodes,
            "pad_terminals": pad_terminals,
            "zone_terminals": zone_terminals,
            "adj": adj,
        }

    # Global net protection applied across ALL pruning phases (C1 dangling, C2 collinear, C3 cycle)!
    extra_prot = set(protect_nets or set())
    all_net_names = sorted(
        {s.net for s in all_segs if s.alive and s.net}
        | {v.net for v in raw_vias if v.alive and v.net}
        | {a.net for a in raw_arcs if a.net}
    )
    protected_net_set: set[str] = set()
    for net in all_net_names:
        if _is_protected_net_for_cycle_prune(net, zone_nets, extra_prot):
            protected_net_set.add(net)
        elif any(s.locked for s in all_segs if s.net == net) or any(v.locked for v in raw_vias if v.net == net):
            protected_net_set.add(net)

    # Phase C1: Iterative Dangling Stub & Dead Via Pruning FIRST (protected nets strictly untouched!)
    dangling_stubs_removed = 0
    dead_vias_removed = 0

    def _prune_stubs_and_dead_vias(net: str) -> None:
        nonlocal dangling_stubs_removed, dead_vias_removed
        if net in protected_net_set:
            return
        while True:
            g = _build_net_graph(net)
            changed = False
            for v in g["net_vias"]:
                if v.locked:
                    continue
                tnodes = g["via_nodes"].get(v.idx, [])
                if len(tnodes) <= 1:
                    v.alive = False
                    dead_vias_removed += 1
                    changed = True

            adj = g["adj"]
            pad_terms = g["pad_terminals"]
            zone_terms = g["zone_terminals"]
            t_juncs = g["t_junction_nodes"]
            seg_int = g["seg_interior"]
            for s in g["net_segs"]:
                if s.locked or not s.alive:
                    continue
                # NEVER delete a segment that carries interior pad/via/zone/T-junction contacts!
                if seg_int.get(s.idx):
                    continue
                u, v = g["seg_endpoints"][s.idx]
                if u == v:
                    s.alive = False
                    dangling_stubs_removed += 1
                    changed = True
                    continue
                u_free = (len(adj[u]) <= 1) and (u not in pad_terms) and (u not in zone_terms) and (u not in t_juncs)
                v_free = (len(adj[v]) <= 1) and (v not in pad_terms) and (v not in zone_terms) and (v not in t_juncs)
                if u_free or v_free:
                    s.alive = False
                    dangling_stubs_removed += 1
                    changed = True
            if not changed:
                break

    for net in all_net_names:
        _prune_stubs_and_dead_vias(net)

    # Phase C2: Collinear Merge (protected nets untouched; respects pad/branch/interior junctions)
    collinear_merges = 0
    for net in all_net_names:
        if net in protected_net_set:
            continue
        g = _build_net_graph(net)
        adj = g["adj"]
        pad_terms = g["pad_terminals"]
        zone_terms = g["zone_terminals"]
        seg_ep = g["seg_endpoints"]
        seg_int = g["seg_interior"]

        def _can_merge_at_shared(s1: _RawSeg, s2: _RawSeg) -> bool:
            if seg_int.get(s1.idx) or seg_int.get(s2.idx):
                return False
            ep1 = seg_ep.get(s1.idx)
            ep2 = seg_ep.get(s2.idx)
            if ep1 and ep2:
                shared = set(ep1) & set(ep2)
                if shared:
                    # Only merge at a clean pass-through junction (not a pad terminal or multi-branch tee)
                    for sn in shared:
                        if sn in pad_terms or sn in zone_terms or len(adj.get(sn, [])) > 2:
                            # Allow if segments strictly overlap (stacked collinear copper)
                            l_sum = s1.length + s2.length
                            res_ov = _collinear_merge_pair(s1, s2)
                            if res_ov is None:
                                return False
                            m_len = math.hypot(res_ov[2] - res_ov[0], res_ov[3] - res_ov[1])
                            if m_len >= l_sum - 0.01:
                                return False
            return True

        groups: dict[tuple[str, float], list[_RawSeg]] = defaultdict(list)
        for seg in g["net_segs"]:
            if not seg.locked and seg.alive:
                groups[(seg.layer, round(seg.width, 4))].append(seg)

        for (layer, _w), grp in groups.items():
            if len(grp) < 2:
                continue
            active = list(grp)
            merged_any = True
            while merged_any:
                merged_any = False
                for i in range(len(active)):
                    if not active[i].alive:
                        continue
                    for j in range(i + 1, len(active)):
                        if not active[j].alive:
                            continue
                        res = _collinear_merge_pair(active[i], active[j])
                        if res is not None and _can_merge_at_shared(active[i], active[j]):
                            active[i].alive = False
                            active[j].alive = False
                            mx1, my1, mx2, my2 = res
                            m_seg = _RawSeg(
                                idx=len(raw_segs) + len(new_synthetic_segs),
                                start_off=-1,
                                end_off=-1,
                                x1=mx1,
                                y1=my1,
                                x2=mx2,
                                y2=my2,
                                width=active[i].width,
                                layer=layer,
                                net=net,
                                locked=False,
                                uuid=_deterministic_uuid(
                                    f"clean:merge:{net}:{layer}:{mx1:.4f},{my1:.4f}:{mx2:.4f},{my2:.4f}"
                                ),
                                alive=True,
                                synthetic=True,
                            )
                            new_synthetic_segs.append(m_seg)
                            active.append(m_seg)
                            collinear_merges += 1
                            merged_any = True
                            break
                    if merged_any:
                        break

    all_segs = raw_segs + new_synthetic_segs

    # Phase C3: Connectivity-Preserving Redundant Cycle Removal (strictly protected nets & meanders untouched!)
    protected_nets: list[str] = sorted(protected_net_set)
    redundant_cycle_removed = 0

    for net in all_net_names:
        if net in protected_net_set:
            continue

        g = _build_net_graph(net)
        net_segs = g["net_segs"]
        if len(net_segs) < 3:
            continue

        term_nodes = sorted(set(g["pad_terminals"].keys()) | g["zone_terminals"])
        if len(term_nodes) < 2:
            continue

        adj = g["adj"]
        seg_sub_edges = g["seg_sub_edges"]
        seg_int = g["seg_interior"]
        # Compute baseline shortest paths between all connected terminal pairs
        base_dists: dict[tuple[int, int], float] = {}
        for idx_a, ta in enumerate(term_nodes):
            dmap = _dijkstra_distances(adj, ta, set())
            for tb in term_nodes[idx_a + 1 :]:
                if tb in dmap and math.isfinite(dmap[tb]):
                    base_dists[(ta, tb)] = dmap[tb]
        if not base_dists:
            continue

        seg_by_idx = {s.idx: s for s in net_segs}
        # Multi-subedge trunks (segments with interior T/pad/via contacts) are handled atomically
        multi_sub_eids = {sid for sid, slist in seg_sub_edges.items() if len(slist) > 1 or bool(seg_int.get(sid))}

        # Find branch/terminal nodes (degree != 2 or terminal or touched by via/arc/THT/locked/multi-sub)
        key_nodes: set[int] = set(term_nodes) | set(g["t_junction_nodes"])
        for nid in range(len(g["nodes"])):
            deg = len(adj.get(nid, []))
            if deg != 2:
                key_nodes.add(nid)
            else:
                for _nb, _w, eid in adj[nid]:
                    if eid < 0 or eid >= 1_000_000 or eid in multi_sub_eids or (eid in seg_by_idx and seg_by_idx[eid].locked):
                        key_nodes.add(nid)
                        break

        visited_seg_ids: set[int] = set()
        chains: list[tuple[int, int, float, list[int], bool]] = []  # (end_a, end_b, total_len, seg_ids, is_meander)

        for kn in sorted(key_nodes):
            for nb, w, eid in adj.get(kn, []):
                if eid < 0 or eid >= 1_000_000 or eid in visited_seg_ids or eid in multi_sub_eids:
                    continue
                if eid not in seg_by_idx or seg_by_idx[eid].locked:
                    continue
                chain_eids = [eid]
                chain_len = w
                visited_seg_ids.add(eid)
                prev_n, cur_n = kn, nb
                while cur_n not in key_nodes:
                    nxt = [
                        (nn, nw, neid)
                        for nn, nw, neid in adj.get(cur_n, [])
                        if neid != chain_eids[-1] and 0 <= neid < 1_000_000 and neid not in multi_sub_eids
                    ]
                    if not nxt:
                        break
                    nn, nw, neid = nxt[0]
                    if neid in visited_seg_ids:
                        break
                    visited_seg_ids.add(neid)
                    chain_eids.append(neid)
                    chain_len += nw
                    prev_n, cur_n = cur_n, nn
                is_meander = _is_meander_chain(chain_eids, seg_by_idx, kn, g["nodes"], adj)
                chains.append((kn, cur_n, chain_len, chain_eids, is_meander))

        # Kruskal MST on nodes: pre-union ONLY THT inter-layer pad links (eid < 0),
        # vias/arcs (eid >= 1_000_000), locked segs, multi-contact trunks, and deliberate meanders!
        uf: dict[int, int] = {n: n for n in range(len(g["nodes"]))}

        def _uf_find(x: int) -> int:
            while uf[x] != x:
                uf[x] = uf[uf[x]]
                x = uf[x]
            return x

        def _uf_union(a: int, b: int) -> None:
            ra, rb = _uf_find(a), _uf_find(b)
            if ra != rb:
                uf[ra] = rb

        # Pre-union immutable edges (THT pad links, vias, arcs, locked segments, multi-contact trunks)
        for u, elist in adj.items():
            for v, _w, eid in elist:
                if eid < 0 or eid >= 1_000_000 or eid in multi_sub_eids or (eid in seg_by_idx and seg_by_idx[eid].locked):
                    _uf_union(u, v)

        # Pre-union deliberate length-tuning meander chains so they are NEVER pruned as redundant cycles!
        mst_chain_idxs: set[int] = set()
        for ci, (ea, eb, _clen, _eids, is_meander) in enumerate(chains):
            if is_meander:
                _uf_union(ea, eb)
                mst_chain_idxs.add(ci)

        for ci in sorted(range(len(chains)), key=lambda i: chains[i][2]):
            if ci in mst_chain_idxs:
                continue
            ea, eb, _clen, _eids, _im = chains[ci]
            if _uf_find(ea) != _uf_find(eb):
                _uf_union(ea, eb)
                mst_chain_idxs.add(ci)

        # Evaluate non-tree cycle chains longest first!
        cycle_candidates = sorted(
            [ci for ci in range(len(chains)) if ci not in mst_chain_idxs],
            key=lambda i: chains[i][2],
            reverse=True,
        )
        skipped_eids: set[int] = set()
        for ci in cycle_candidates:
            _ea, _eb, _clen, ceids, is_meander = chains[ci]
            if is_meander:
                continue
            trial_skip = skipped_eids | set(ceids)
            ok_remove = True
            for (ta, tb), d0 in base_dists.items():
                dmap = _dijkstra_distances(adj, ta, trial_skip)
                d_new = dmap.get(tb, math.inf)
                if not math.isfinite(d_new) or d_new > max_detour_ratio * d0 + 1e-6:
                    ok_remove = False
                    break
            if ok_remove:
                skipped_eids = trial_skip
                for eid in ceids:
                    seg_by_idx[eid].alive = False
                    redundant_cycle_removed += 1

    def _build_cleaned_text() -> str:
        del_spans: list[tuple[int, int]] = []
        for s in raw_segs:
            if not s.alive and s.start_off >= 0:
                del_spans.append((s.start_off, s.end_off))
        for v in raw_vias:
            if not v.alive and v.start_off >= 0:
                del_spans.append((v.start_off, v.end_off))
        c_txt = _apply_span_deletions(text, del_spans)
        add_lines: list[str] = []
        for s in new_synthetic_segs:
            if s.alive:
                ntok = _net_token_str(s.net, net_to_id)
                add_lines.append(_format_segment_sexpr(s.x1, s.y1, s.x2, s.y2, s.width, s.layer, ntok, s.uuid, locked=False))
        return _insert_primitives_into_pcb(c_txt, add_lines)

    # End-to-end terminal pad connectivity verification by re-parsing candidate PCB output!
    modified_nets = (
        {s.net for s in raw_segs if not s.alive and s.net}
        | {v.net for v in raw_vias if not v.alive and v.net}
        | {s.net for s in new_synthetic_segs if s.alive and s.net}
    )
    cleaned_text = _build_cleaned_text()
    rolled_back_nets: list[str] = []

    if modified_nets:
        with tempfile.NamedTemporaryFile(mode="w", suffix=".kicad_pcb", encoding="utf-8", delete=True) as tf:
            tf.write(cleaned_text)
            tf.flush()
            ir_cand = _extract_board_ir_safe(emir, Path(tf.name))
        after_pad_conn = _compute_pad_connectivity_map(ir_cand)
        broken_nets = _find_disconnected_nets(before_pad_conn, after_pad_conn, modified_nets)
        if broken_nets:
            broken_set = set(broken_nets)
            rolled_back_nets = sorted(broken_set)
            # Revert ALL edits on any net that would have lost terminal connectivity!
            for s in raw_segs:
                if s.net in broken_set:
                    s.alive = True
            for v in raw_vias:
                if v.net in broken_set:
                    v.alive = True
            for s in new_synthetic_segs:
                if s.net in broken_set:
                    s.alive = False
            cleaned_text = _build_cleaned_text()
            # Re-verify after surgical per-net rollback
            with tempfile.NamedTemporaryFile(mode="w", suffix=".kicad_pcb", encoding="utf-8", delete=True) as tf2:
                tf2.write(cleaned_text)
                tf2.flush()
                ir_cand2 = _extract_board_ir_safe(emir, Path(tf2.name))
            rem_broken = _find_disconnected_nets(before_pad_conn, _compute_pad_connectivity_map(ir_cand2), modified_nets)
            if rem_broken:
                # Fail closed: keep original PCB untouched if connectivity invariant cannot be guaranteed
                cleaned_text = text
                for s in raw_segs:
                    s.alive = True
                for v in raw_vias:
                    v.alive = True
                for s in new_synthetic_segs:
                    s.alive = False

    # Re-parse top-level counts from final cleaned_text so reported counts ALWAYS match real file!
    final_spans, final_close = _scan_top_level_kicad_pcb(cleaned_text)
    if final_close < 0:
        raise ValueError("Malformed cleaned .kicad_pcb after redundant copper cleanup")
    segs_after = sum(1 for tag, _, _, _ in final_spans if tag == "segment")
    vias_after = sum(1 for tag, _, _, _ in final_spans if tag == "via")

    target_pcb = out_pcb or pcb_path
    target_pcb.write_text(cleaned_text, encoding="utf-8")

    return {
        "ok": True,
        "collinear_merges": collinear_merges,
        "dangling_stubs_removed": dangling_stubs_removed,
        "dead_vias_removed": dead_vias_removed,
        "redundant_cycle_segments_removed": redundant_cycle_removed,
        "segments_before": segs_before,
        "segments_after": segs_after,
        "vias_before": vias_before,
        "vias_after": vias_after,
        "protected_nets": sorted(set(protected_nets)),
        "rolled_back_nets": rolled_back_nets,
    }


# ---------------------------------------------------------------------------
# Algorithm D: `polylabel` Maximum-Inscribed-Circle Isolated Island Stitcher
# ---------------------------------------------------------------------------

def polylabel_max_inscribed_circle(geom: Any, precision: float = 0.005) -> tuple[float, float, float] | None:
    """Exact branch-and-bound `polylabel` maximum-inscribed-circle peak inside Polygon/MultiPolygon.

    Returns `(cx, cy, radius_mm)` of the deepest interior point (maximizing distance
    to outer boundary AND all interior holes) to within `precision` mm.
    """
    polys = _clean_polygons(geom)
    if not polys:
        return None

    best_overall: tuple[float, float, float] | None = None

    for poly in polys:
        minx, miny, maxx, maxy = poly.bounds
        w = maxx - minx
        h = maxy - miny
        cell_size = min(w, h)
        if cell_size <= 1e-6:
            continue
        boundary = poly.boundary

        def _signed_dist(x: float, y: float) -> float:
            pt = Point(x, y)
            d = float(boundary.distance(pt))
            return d if poly.covers(pt) else -d

        # Seed candidates: centroid, representative_point, and initial bbox grid
        c_pt = poly.centroid
        r_pt = poly.representative_point()
        best_x, best_y, best_d = float(r_pt.x), float(r_pt.y), _signed_dist(float(r_pt.x), float(r_pt.y))
        cd = _signed_dist(float(c_pt.x), float(c_pt.y))
        if cd > best_d:
            best_x, best_y, best_d = float(c_pt.x), float(c_pt.y), cd

        half = 0.5 * cell_size
        # Max-heap via negative upper bound `-(d + half * sqrt(2))`
        pq: list[tuple[float, float, float, float, float]] = []
        x = minx
        while x < maxx:
            y = miny
            while y < maxy:
                cx = x + half
                cy = y + half
                d = _signed_dist(cx, cy)
                ub = d + half * _SQRT2
                heapq.heappush(pq, (-ub, d, cx, cy, half))
                if d > best_d:
                    best_x, best_y, best_d = cx, cy, d
                y += cell_size
            x += cell_size

        iters = 0
        while pq and iters < 6000:
            neg_ub, d, cx, cy, ch = heapq.heappop(pq)
            ub = -neg_ub
            if d > best_d:
                best_x, best_y, best_d = cx, cy, d
            if ub - best_d <= precision:
                break
            nh = 0.5 * ch
            if nh < precision * 0.25:
                continue
            for ox in (-nh, nh):
                for oy in (-nh, nh):
                    nx_c, ny_c = cx + ox, cy + oy
                    nd = _signed_dist(nx_c, ny_c)
                    nub = nd + nh * _SQRT2
                    if nub > best_d + precision * 0.25:
                        heapq.heappush(pq, (-nub, nd, nx_c, ny_c, nh))
            iters += 1

        if best_d >= 0.0:
            if best_overall is None or best_d > best_overall[2]:
                best_overall = (best_x, best_y, best_d)

    return best_overall


def _compute_net_3d_components(ir: Any, net: str) -> list[dict[str, Any]]:
    """Decompose all copper of `net` across all layers into 3D electrically connected components."""
    comp_list: list[Any] = []
    cid_to_idx: dict[str, int] = {}
    for lyr in ir.copper_layer_names():
        for comp in ir.conductors.get(lyr, {}).get(net, []):
            cid_to_idx[comp.component_id] = len(comp_list)
            comp_list.append(comp)
    if not comp_list:
        return []

    parent = list(range(len(comp_list)))

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a: int, b: int) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            parent[ra] = rb

    # Union via multi-layer contacts
    for v in ir.vias:
        if not _net_matches(v.net, net):
            continue
        idxs = [cid_to_idx[cid] for cid in v.contacts.values() if cid in cid_to_idx]
        for i in range(len(idxs) - 1):
            _union(idxs[i], idxs[i + 1])

    # Union THT pad multi-layer contacts
    pads_in_comp: dict[int, list[Any]] = defaultdict(list)
    for p in ir.pads:
        if not _net_matches(p.net, net):
            continue
        idxs = [cid_to_idx[cid] for cid in p.component_ids.values() if cid in cid_to_idx]
        for i in range(len(idxs) - 1):
            _union(idxs[i], idxs[i + 1])
        if idxs:
            pads_in_comp[idxs[0]].append(p)

    grouped: dict[int, list[int]] = defaultdict(list)
    for idx in range(len(comp_list)):
        grouped[_find(idx)].append(idx)

    out: list[dict[str, Any]] = []
    for root_id, idxs in grouped.items():
        by_layer: dict[str, list[Polygon]] = defaultdict(list)
        total_area = 0.0
        comp_pads: list[Any] = []
        for idx in idxs:
            c = comp_list[idx]
            by_layer[c.layer].append(c.polygon)
            total_area += c.area_mm2
            comp_pads.extend(pads_in_comp.get(idx, []))
        layer_geoms = {lyr: _safe_union(polys) for lyr, polys in by_layer.items()}
        out.append(
            {
                "root_id": root_id,
                "total_area_mm2": total_area,
                "layers": sorted(layer_geoms.keys()),
                "layer_geoms": layer_geoms,
                "pad_count": len(comp_pads),
                "pads": comp_pads,
            }
        )
    out.sort(key=lambda c: (c["total_area_mm2"], len(c["layers"]), c["pad_count"]), reverse=True)
    return out


def stitch_isolated_islands(
    pcb_path: Path,
    *,
    stitch_nets: list[str] | None = None,
    via_dia_mm: float | None = None,
    via_drill_mm: float | None = None,
    clearance_mm: float | None = None,
    edge_clearance_mm: float | None = None,
    max_vias_per_island: int = 2,
    out_pcb: Path | None = None,
) -> dict[str, Any]:
    """`polylabel` maximum-inscribed-circle isolated GND/plane island auto-stitcher."""
    emir = _load_em_geometry_ir()
    ir = _extract_board_ir_safe(emir, pcb_path)
    rules = _extract_design_rules(pcb_path)
    v_dia = float(via_dia_mm) if via_dia_mm is not None else rules["via_dia_mm"]
    v_drill = float(via_drill_mm) if via_drill_mm is not None else rules["via_drill_mm"]
    clr = float(clearance_mm) if clearance_mm is not None else rules["clearance_mm"]
    e_clr = float(edge_clearance_mm) if edge_clearance_mm is not None else rules["edge_clearance_mm"]
    min_h2h = rules["min_hole_to_hole_mm"]
    hole_clr = max(rules["min_hole_clearance_mm"], clr)
    via_r = 0.5 * v_dia

    text = pcb_path.read_text(encoding="utf-8")
    tree = _parse_kicad_sexpr(emir, text)
    root = next(n for n in tree if isinstance(n, list) and n and n[0] == "kicad_pcb")
    _, net_to_id = _parse_net_table(root)
    cu_layers = ir.copper_layer_names() or ["F.Cu", "B.Cu"]
    _patch_ir_exact_pads(ir, root, cu_layers, emir)
    keepouts = _extract_keepouts(root, cu_layers)
    via_span = (cu_layers[0], cu_layers[-1]) if len(cu_layers) >= 2 else ("F.Cu", "B.Cu")

    req_nets = stitch_nets or ["GND", "PGND", "AGND"]
    target_nets: list[str] = []
    for rn in req_nets:
        for bn in sorted(ir.all_nets):
            if _net_matches(bn, rn) and bn not in target_nets:
                target_nets.append(bn)

    # Precompute global non-net-specific exclusions: ALL exact SMD pads (zero VIPPO),
    # ALL drills/vias (with exact project min_hole_to_hole!), ALL keepouts (board + footprint-local!)
    via_foreign_buf = max(via_r + clr, 0.5 * v_drill + hole_clr)
    drill_exclusions = [
        Point(v.x_mm, v.y_mm).buffer(
            max(via_r + max(0.5 * v.size_mm, 0.5 * v.drill_mm) + clr, 0.5 * v_drill + 0.5 * v.drill_mm + min_h2h) + 0.02,
            quad_segs=12,
        )
        for v in ir.vias
    ] + [
        _drill_geom_exact(d.x_mm, d.y_mm, d.drill_mm, d.drill_y_mm, d.rot_deg).buffer(
            max(via_r + clr, 0.5 * v_drill + min_h2h) + 0.02,
            quad_segs=12,
        )
        for d in ir.drills
    ]
    keepout_exclusions = [
        k.polygon.buffer(via_r + clr, quad_segs=10)
        for k in keepouts
        if k.no_vias or k.no_copperpour or k.no_tracks or k.no_pads
    ]
    base_global_excl = _safe_union(drill_exclusions + keepout_exclusions)
    board_safe = (
        ir.board_outline.buffer(-(via_r + e_clr))
        if (ir.board_outline is not None and not ir.board_outline.is_empty)
        else None
    )
    new_via_spacing = max(v_dia + clr + 0.10, v_drill + min_h2h + 0.02)

    emitted_lines: list[str] = []
    placed_vias: list[dict[str, Any]] = []
    pad_carrying_islands = 0
    copper_only_islands = 0
    islands_stitched = 0
    islands_unbridgeable = 0
    pad_carrying_unbridgeable = 0
    island_details: list[dict[str, Any]] = []
    dynamic_via_exclusions: list[Any] = []

    for net in target_nets:
        comps = _compute_net_3d_components(ir, net)
        if len(comps) <= 1:
            continue
        main_comp = comps[0]

        # Exact SMD pads (including trapezoid rect_delta): zero VIPPO on same-net, full clearance on foreign
        smd_excl_list: list[Any] = []
        for p in ir.pads:
            if p.pad_type == "smd" and p.polygon is not None and not p.polygon.is_empty:
                buf = (via_r + 0.05) if _net_matches(p.net, net) else via_foreign_buf
                smd_excl_list.append(p.polygon.buffer(buf, quad_segs=12))
            elif p.pad_type != "smd" and not _net_matches(p.net, net) and p.polygon is not None and not p.polygon.is_empty:
                smd_excl_list.append(p.polygon.buffer(via_foreign_buf, quad_segs=12))
        global_excl = _safe_union([base_global_excl, *smd_excl_list])

        # Fixed foreign copper (segments, arcs, vias) on ALL spanned layers inflated by
        # max(via_r + clr, 0.5*v_drill + hole_clr). Refillable foreign copper zones (e.g.
        # inner power planes on In2.Cu) are NOT treated as immovable obstacles because
        # KiCad automatically clears antipads around through-vias upon zone refill!
        foreign_geoms: list[Any] = []
        for seg in getattr(ir, "segments", []):
            if seg.layer not in cu_layers or _net_matches(seg.net, net):
                continue
            foreign_geoms.append(
                seg.centerline().buffer(max(float(seg.width_mm) * 0.5, 0.05) + via_foreign_buf, cap_style=1, quad_segs=8)
            )
        for arc in getattr(ir, "arcs", []):
            if arc.layer not in cu_layers or _net_matches(arc.net, net):
                continue
            pts = getattr(arc, "points", None)
            if pts and len(pts) >= 2:
                foreign_geoms.append(
                    LineString(pts).buffer(max(float(arc.width_mm) * 0.5, 0.05) + via_foreign_buf, cap_style=1, quad_segs=8)
                )
        for via in getattr(ir, "vias", []):
            if _net_matches(via.net, net):
                continue
            if set(via.span_layers).intersection(cu_layers):
                vr_f = max(float(via.size_mm) * 0.5, float(via.drill_mm) * 0.5)
                foreign_geoms.append(Point(via.x_mm, via.y_mm).buffer(vr_f + via_foreign_buf, quad_segs=10))
        foreign_excl = _safe_union(foreign_geoms)
        net_tok = _net_token_str(net, net_to_id)

        for isl_idx, isl in enumerate(comps[1:], 1):
            is_pad_carrying = isl["pad_count"] > 0
            if is_pad_carrying:
                pad_carrying_islands += 1
            else:
                copper_only_islands += 1

            # Island must overlap main plane on a different layer so a through-via stitches them!
            overlaps: list[Any] = []
            for ilyr, igeom in isl["layer_geoms"].items():
                for mlyr, mgeom in main_comp["layer_geoms"].items():
                    if ilyr == mlyr:
                        continue
                    ov = igeom.intersection(mgeom)
                    if not ov.is_empty:
                        overlaps.append(ov)

            if not overlaps:
                islands_unbridgeable += 1
                if is_pad_carrying:
                    pad_carrying_unbridgeable += 1
                island_details.append(
                    {
                        "net": net,
                        "island_index": isl_idx,
                        "kind": "pad_carrying" if is_pad_carrying else "copper_only",
                        "area_mm2": round(isl["total_area_mm2"], 4),
                        "layers": isl["layers"],
                        "stitched": False,
                        "reason": "No vertical overlap with main plane component",
                    }
                )
                continue

            overlap_union = _safe_union(overlaps)
            feasible = overlap_union.buffer(-(via_r + 0.02))
            if board_safe is not None and not board_safe.is_empty:
                feasible = feasible.intersection(board_safe)
            if not global_excl.is_empty:
                feasible = feasible.difference(global_excl)
            if not foreign_excl.is_empty:
                feasible = feasible.difference(foreign_excl)
            if dynamic_via_exclusions:
                feasible = feasible.difference(_safe_union(dynamic_via_exclusions))

            vias_for_isl: list[list[float]] = []
            cur_feasible = feasible
            for k in range(max(1, max_vias_per_island)):
                peak = polylabel_max_inscribed_circle(cur_feasible, precision=0.005)
                if peak is None:
                    break
                vx, vy, margin_r = peak
                v_uid = _deterministic_uuid(f"stitch:{net}:{isl_idx}:{k}:{vx:.4f},{vy:.4f}")
                emitted_lines.append(_format_via_sexpr(vx, vy, v_dia, v_drill, via_span, net_tok, v_uid))
                v_rec = {
                    "net": net,
                    "island_index": isl_idx,
                    "x_mm": round(vx, 5),
                    "y_mm": round(vy, 5),
                    "inscribed_margin_mm": round(margin_r, 4),
                    "uuid": v_uid,
                }
                placed_vias.append(v_rec)
                vias_for_isl.append([round(vx, 5), round(vy, 5)])
                excl_disk = Point(vx, vy).buffer(new_via_spacing, quad_segs=10)
                dynamic_via_exclusions.append(excl_disk)
                cur_feasible = cur_feasible.difference(excl_disk)

            if vias_for_isl:
                islands_stitched += 1
            else:
                islands_unbridgeable += 1
                if is_pad_carrying:
                    pad_carrying_unbridgeable += 1

            island_details.append(
                {
                    "net": net,
                    "island_index": isl_idx,
                    "kind": "pad_carrying" if is_pad_carrying else "copper_only",
                    "area_mm2": round(isl["total_area_mm2"], 4),
                    "layers": isl["layers"],
                    "stitched": bool(vias_for_isl),
                    "vias_placed": vias_for_isl,
                    "reason": None if vias_for_isl else "Feasible safe via region empty (blocked by keepout/pads/other nets)",
                }
            )

    target_pcb = out_pcb or pcb_path
    new_text = _insert_primitives_into_pcb(text, emitted_lines)
    target_pcb.write_text(new_text, encoding="utf-8")

    return {
        "ok": True,
        "nets_checked": target_nets,
        "pad_carrying_islands": pad_carrying_islands,
        "copper_only_islands": copper_only_islands,
        "islands_stitched": islands_stitched,
        "islands_unbridgeable": islands_unbridgeable,
        "pad_carrying_unbridgeable": pad_carrying_unbridgeable,
        "vias_added": len(placed_vias),
        "placed_vias": placed_vias,
        "islands": island_details,
    }


# ---------------------------------------------------------------------------
# Algorithm E: Parallel Off-Pad Via-Bank Reinforcer
# ---------------------------------------------------------------------------

def _resolve_pad_spec_for_net(ir: Any, spec: str, actual_net: str) -> list[Any]:
    """Resolve `REF.PIN` (or `REF.ALIAS` falling back to REF's pads on `actual_net`)."""
    s = spec.strip()
    if "." in s:
        ref, pin = s.split(".", 1)
    elif ":" in s:
        ref, pin = s.split(":", 1)
    else:
        ref, pin = s, ""
    ref = ref.strip()
    pin = pin.strip()
    exact = [
        p for p in ir.pads
        if p.ref == ref and _net_matches(p.net, actual_net) and (not pin or p.pin == pin)
    ]
    if exact:
        return exact
    # Fallback: all pads of `ref` belonging to `actual_net` (e.g. Q4.S -> Q4 pins 1,2,3 on ASHUNT_P)
    return [p for p in ir.pads if p.ref == ref and _net_matches(p.net, actual_net)]


def _extract_foreign_refillable_zones(
    root: list[Any],
    board_cu_layers: list[str],
    exclude_net: str,
    emir: Any,
) -> dict[str, Any]:
    """Extract filled polygon unions of refillable foreign copper zones per layer."""
    id_to_net, _ = _parse_net_table(root)
    by_layer: dict[str, list[Polygon]] = defaultdict(list)
    for zn in _find_children(root, "zone"):
        if _find_child(zn, "keepout") is not None:
            continue
        nn = _find_child(zn, "net_name")
        znet = str(nn[1]) if nn and len(nn) >= 2 else emir._parse_net_node(_find_child(zn, "net"), id_to_net)
        if _net_matches(znet, exclude_net):
            continue
        raw_lyrs: list[str] = []
        ln = _find_child(zn, "layer")
        if ln and len(ln) >= 2:
            raw_lyrs = [str(ln[1])]
        else:
            lsn = _find_child(zn, "layers")
            if lsn:
                raw_lyrs = [str(x) for x in lsn[1:]]
        cu_lyrs = _expand_zone_layers(raw_lyrs, board_cu_layers)
        for fp in _find_children(zn, "filled_polygon"):
            pts_n = _find_child(fp, "pts")
            if not pts_n:
                continue
            coords = [(float(xy[1]), float(xy[2])) for xy in _find_children(pts_n, "xy") if len(xy) >= 3]
            if len(coords) < 3:
                continue
            fl = _find_child(fp, "layer")
            zlyr = str(fl[1]) if fl and len(fl) >= 2 else (next(iter(cu_lyrs)) if len(cu_lyrs) == 1 else "")
            if zlyr:
                by_layer[zlyr].extend(_clean_polygons(Polygon(coords)))
    return {lyr: _safe_union(polys) for lyr, polys in by_layer.items() if polys}


def _find_clean_strap_polyline(
    vx: float,
    vy: float,
    comp_live: Any,
    strap_obs: Any,
    board_seg_safe: Any,
    via_r: float,
    extra_targets: list[tuple[float, float]],
    max_strap_len: float = 6.0,
) -> list[tuple[float, float]] | None:
    """Find shortest DRC-clean 1- or 2-segment copper strap from `(vx, vy)` into `comp_live`."""
    vpt = Point(vx, vy)
    # Already directly inside same-net copper on this layer -> no strap needed!
    if comp_live is not None and not comp_live.is_empty and comp_live.covers(vpt.buffer(max(0.05, 0.4 * via_r))):
        return []
    if comp_live is None or comp_live.is_empty:
        return None

    targets: list[tuple[float, float]] = []
    try:
        _, np_q = nearest_points(vpt, comp_live)
        targets.append((float(np_q.x), float(np_q.y)))
    except Exception:
        pass
    for tx, ty in extra_targets:
        if math.hypot(tx - vx, ty - vy) <= max_strap_len:
            targets.append((tx, ty))

    # Deduplicate nearby targets and sort nearest first
    uniq_targets: list[tuple[float, float]] = []
    for tx, ty in sorted(targets, key=lambda t: math.hypot(t[0] - vx, t[1] - vy)):
        if math.hypot(tx - vx, ty - vy) > max_strap_len:
            continue
        if all(math.hypot(tx - ux, ty - uy) > 0.05 for ux, uy in uniq_targets):
            uniq_targets.append((tx, ty))
        if len(uniq_targets) >= 6:
            break

    def _poly_clean(pts: list[tuple[float, float]]) -> bool:
        line = LineString(pts)
        if line.length < 1e-5:
            return True
        if board_seg_safe is not None and not board_seg_safe.is_empty and not board_seg_safe.covers(line):
            return False
        if strap_obs is not None and not strap_obs.is_empty and line.intersects(strap_obs):
            return False
        return True

    best_pts: list[tuple[float, float]] | None = None
    best_len = math.inf
    for tx, ty in uniq_targets:
        dx, dy = tx - vx, ty - vy
        d_str = math.hypot(dx, dy)
        if d_str >= best_len:
            continue
        # 1. Direct straight strap
        cands: list[list[tuple[float, float]]] = [[(vx, vy), (tx, ty)]]
        # 2. Orthogonal L-doglegs and 45-degree chamfer doglegs
        if abs(dx) > 0.05 and abs(dy) > 0.05:
            cands.append([(vx, vy), (tx, vy), (tx, ty)])
            cands.append([(vx, vy), (vx, ty), (tx, ty)])
            diag = min(abs(dx), abs(dy))
            sx = 1.0 if dx >= 0 else -1.0
            sy = 1.0 if dy >= 0 else -1.0
            cands.append([(vx, vy), (vx + sx * diag, vy + sy * diag), (tx, ty)])
            cands.append([(vx, vy), (tx - sx * diag, ty - sy * diag), (tx, ty)])
        for pts in cands:
            plen = _polyline_length(pts)
            if plen >= best_len or plen > max_strap_len * 1.4:
                continue
            if _poly_clean(pts):
                best_len = plen
                best_pts = _simplify_collinear_pts(pts)
    return best_pts


def reinforce_via_bank(
    pcb_path: Path,
    *,
    net: str,
    target_a: float,
    near_xy: tuple[float, float] | None = None,
    between: tuple[str, str] | None = None,
    max_via_a: float = 1.0,
    via_dia_mm: float | None = None,
    via_drill_mm: float | None = None,
    clearance_mm: float | None = None,
    edge_clearance_mm: float | None = None,
    out_pcb: Path | None = None,
) -> dict[str, Any]:
    """Insert a DRC-clean parallel off-pad via bank (+ dual-layer straps if needed) at the real bottleneck cutset."""
    emir = _load_em_geometry_ir()
    ir = _extract_board_ir_safe(emir, pcb_path)
    rules = _extract_design_rules(pcb_path)
    v_dia = float(via_dia_mm) if via_dia_mm is not None else rules["via_dia_mm"]
    v_drill = float(via_drill_mm) if via_drill_mm is not None else rules["via_drill_mm"]
    clr = float(clearance_mm) if clearance_mm is not None else rules["clearance_mm"]
    e_clr = float(edge_clearance_mm) if edge_clearance_mm is not None else rules["edge_clearance_mm"]
    min_h2h = rules["min_hole_to_hole_mm"]
    hole_clr = max(rules["min_hole_clearance_mm"], clr)
    via_r = 0.5 * v_dia
    strap_w = max(v_dia, rules["track_width_mm"])

    actual_net = next((bn for bn in sorted(ir.all_nets) if _net_matches(bn, net)), None)
    if not actual_net:
        return {
            "ok": False,
            "net": net,
            "error": f"Net {net!r} not found in PCB",
            "vias_added": 0,
            "straps_added": 0,
            "coordinates": [],
            "estimated_max_via_a": None,
        }

    text = pcb_path.read_text(encoding="utf-8")
    tree = _parse_kicad_sexpr(emir, text)
    root = next(n for n in tree if isinstance(n, list) and n and n[0] == "kicad_pcb")
    id_to_net, net_to_id = _parse_net_table(root)
    cu_layers = ir.copper_layer_names() or ["F.Cu", "B.Cu"]
    _patch_ir_exact_pads(ir, root, cu_layers, emir)
    keepouts = _extract_keepouts(root, cu_layers)
    via_span = (cu_layers[0], cu_layers[-1]) if len(cu_layers) >= 2 else ("F.Cu", "B.Cu")

    needed_vias = max(2, int(math.ceil(float(target_a) / max(0.85 * float(max_via_a), 0.05))))
    min_spacing = max(v_dia + clr + 0.05, v_drill + min_h2h + 0.02)

    # 1. Identify substantive copper components per layer (exclude bare isolated single-via annular rings!)
    comp_by_id: dict[str, Any] = {}
    substantive_ids: set[str] = set()
    via_count_per_comp: Counter[str] = Counter()
    net_vias = [v for v in ir.vias if _net_matches(v.net, actual_net)]
    for v in net_vias:
        for cid in v.contacts.values():
            via_count_per_comp[cid] += 1

    # Gather non-via copper primitives (pads, segments, arcs, filled zones) of actual_net per layer
    non_via_prims_by_layer: dict[str, list[Any]] = defaultdict(list)
    for p in ir.pads:
        if _net_matches(p.net, actual_net) and p.polygon is not None and not p.polygon.is_empty:
            for lyr in p.layers:
                non_via_prims_by_layer[lyr].append(p.polygon)
    for s in ir.segments:
        if _net_matches(s.net, actual_net):
            non_via_prims_by_layer[s.layer].append(s.centerline().buffer(max(0.5 * s.width_mm, 0.05), cap_style=1, quad_segs=6))
    for a in getattr(ir, "arcs", []):
        if _net_matches(a.net, actual_net):
            pts = getattr(a, "points", None)
            if pts and len(pts) >= 2:
                non_via_prims_by_layer[a.layer].append(LineString(pts).buffer(max(0.5 * a.width_mm, 0.05), cap_style=1, quad_segs=6))
    for zn in _find_children(root, "zone"):
        if _find_child(zn, "keepout") is not None:
            continue
        nn = _find_child(zn, "net_name")
        znet = str(nn[1]) if nn and len(nn) >= 2 else emir._parse_net_node(_find_child(zn, "net"), id_to_net)
        if not _net_matches(znet, actual_net):
            continue
        raw_lyrs: list[str] = []
        ln = _find_child(zn, "layer")
        if ln and len(ln) >= 2:
            raw_lyrs = [str(ln[1])]
        else:
            lsn = _find_child(zn, "layers")
            if lsn:
                raw_lyrs = [str(x) for x in lsn[1:]]
        z_lyrs = _expand_zone_layers(raw_lyrs, cu_layers)
        for fp in _find_children(zn, "filled_polygon"):
            pts_n = _find_child(fp, "pts")
            if not pts_n:
                continue
            coords = [(float(xy[1]), float(xy[2])) for xy in _find_children(pts_n, "xy") if len(xy) >= 3]
            if len(coords) < 3:
                continue
            fl = _find_child(fp, "layer")
            zlyr = str(fl[1]) if fl and len(fl) >= 2 else (next(iter(z_lyrs)) if len(z_lyrs) == 1 else "")
            if zlyr:
                non_via_prims_by_layer[zlyr].extend(_clean_polygons(Polygon(coords)))

    non_via_union_by_layer = {lyr: _safe_union(gs) for lyr, gs in non_via_prims_by_layer.items() if gs}

    for lyr in cu_layers:
        nv_u = non_via_union_by_layer.get(lyr)
        for comp in ir.conductors.get(lyr, {}).get(actual_net, []):
            comp_by_id[comp.component_id] = comp
            if via_count_per_comp.get(comp.component_id, 0) >= 2:
                substantive_ids.add(comp.component_id)
            elif nv_u is not None and not nv_u.is_empty and comp.polygon.intersects(nv_u):
                substantive_ids.add(comp.component_id)

    # 2. Group existing vias into EXACT parallel cutsets bridging the SAME `(comp_id_a, comp_id_b)` pair!
    cutsets: dict[tuple[str, str], list[Any]] = defaultdict(list)
    for v in net_vias:
        sub_cids = sorted(
            [(lyr, cid) for lyr, cid in v.contacts.items() if cid in substantive_ids],
            key=lambda x: x[0],
        )
        for i in range(len(sub_cids)):
            for j in range(i + 1, len(sub_cids)):
                la, ca = sub_cids[i]
                lb, cb = sub_cids[j]
                if la != lb:
                    pair_key = (ca, cb) if ca < cb else (cb, ca)
                    cutsets[pair_key].append(v)

    # Resolve target cutset `(target_ca, target_cb)` and `anchor`
    target_pair: tuple[str, str] | None = None
    existing_cutset_vias: list[Any] = []
    anchor: tuple[float, float] | None = None

    if between is not None:
        spec_a, spec_b = between
        pads_a = _resolve_pad_spec_for_net(ir, spec_a, actual_net)
        pads_b = _resolve_pad_spec_for_net(ir, spec_b, actual_net)
        if not pads_a or not pads_b:
            return {
                "ok": False,
                "net": actual_net,
                "error": f"Could not resolve --via-bank-between pads ({spec_a}, {spec_b}) on net {actual_net!r}",
                "needed_vias": needed_vias,
                "vias_added": 0,
                "straps_added": 0,
                "coordinates": [],
                "estimated_max_via_a": None,
            }
        cids_a = {cid for p in pads_a for cid in p.component_ids.values() if cid in substantive_ids}
        cids_b = {cid for p in pads_b for cid in p.component_ids.values() if cid in substantive_ids}
        # Build 3D component graph over cutsets + THT pads and find shortest path from cids_a to cids_b
        c_adj: dict[str, list[tuple[str, tuple[str, str] | None]]] = defaultdict(list)
        for (ca, cb) in cutsets.keys():
            c_adj[ca].append((cb, (ca, cb)))
            c_adj[cb].append((ca, (ca, cb)))
        for p in ir.pads:
            if _net_matches(p.net, actual_net):
                pcids = [cid for cid in p.component_ids.values() if cid in substantive_ids]
                for i in range(len(pcids) - 1):
                    c_adj[pcids[i]].append((pcids[i + 1], None))
                    c_adj[pcids[i + 1]].append((pcids[i], None))
        # BFS to find path edges from cids_a to cids_b
        q: list[tuple[str, list[tuple[str, str]]]] = [(cid, []) for cid in sorted(cids_a)]
        seen_c: set[str] = set(cids_a)
        path_cutsets: list[tuple[str, str]] = []
        while q:
            cur_c, edges = q.pop(0)
            if cur_c in cids_b:
                path_cutsets = edges
                break
            for nxt_c, pk in c_adj.get(cur_c, []):
                if nxt_c not in seen_c:
                    seen_c.add(nxt_c)
                    q.append((nxt_c, edges + ([pk] if pk is not None else [])))
        if path_cutsets:
            mid_ab = (
                0.5 * (sum(p.x_mm for p in pads_a) / len(pads_a) + sum(p.x_mm for p in pads_b) / len(pads_b)),
                0.5 * (sum(p.y_mm for p in pads_a) / len(pads_a) + sum(p.y_mm for p in pads_b) / len(pads_b)),
            )
            ref_pt = near_xy if near_xy is not None else mid_ab
            target_pair = min(
                path_cutsets,
                key=lambda pk: (
                    len(cutsets[pk]),
                    min(math.hypot(v.x_mm - ref_pt[0], v.y_mm - ref_pt[1]) for v in cutsets[pk]),
                ),
            )
            existing_cutset_vias = list(cutsets[target_pair])
            best_v = min(existing_cutset_vias, key=lambda v: math.hypot(v.x_mm - ref_pt[0], v.y_mm - ref_pt[1]))
            anchor = near_xy if near_xy is not None else (best_v.x_mm, best_v.y_mm)

    if target_pair is None:
        if near_xy is not None and cutsets:
            # Pick the cutset whose closest existing via is nearest to near_xy
            target_pair = min(
                cutsets.keys(),
                key=lambda pk: min(math.hypot(v.x_mm - near_xy[0], v.y_mm - near_xy[1]) for v in cutsets[pk]),
            )
            existing_cutset_vias = list(cutsets[target_pair])
            anchor = (float(near_xy[0]), float(near_xy[1]))
        elif cutsets:
            # No near_xy: anchor at the bottleneck cutset (fewest parallel vias; tie-break largest copper pair)
            target_pair = min(
                cutsets.keys(),
                key=lambda pk: (
                    len(cutsets[pk]),
                    -(comp_by_id[pk[0]].area_mm2 + comp_by_id[pk[1]].area_mm2),
                ),
            )
            existing_cutset_vias = list(cutsets[target_pair])
            v0 = existing_cutset_vias[0]
            anchor = (v0.x_mm, v0.y_mm)
        else:
            # Zero existing vias on net: pick best overlapping/nearby multi-layer substantive component pair
            sub_comps = [comp_by_id[cid] for cid in sorted(substantive_ids)]
            best_score = (math.inf, 0.0)
            for i in range(len(sub_comps)):
                for j in range(i + 1, len(sub_comps)):
                    ca, cb = sub_comps[i], sub_comps[j]
                    if ca.layer == cb.layer:
                        continue
                    ov = ca.polygon.intersection(cb.polygon)
                    if ov.is_empty:
                        continue
                    if near_xy is not None:
                        d_near = float(ov.distance(Point(near_xy[0], near_xy[1])))
                        sc = (d_near, -ov.area)
                    else:
                        sc = (0.0, -ov.area)
                    if sc < best_score:
                        best_score = sc
                        target_pair = (ca.component_id, cb.component_id)
            if target_pair is None:
                return {
                    "ok": False,
                    "net": actual_net,
                    "error": f"No overlapping or bridged multi-layer copper found for net {actual_net!r}",
                    "needed_vias": needed_vias,
                    "vias_added": 0,
                    "straps_added": 0,
                    "coordinates": [],
                    "estimated_max_via_a": None,
                }
            if near_xy is not None:
                anchor = (float(near_xy[0]), float(near_xy[1]))
            else:
                ov0 = comp_by_id[target_pair[0]].polygon.intersection(comp_by_id[target_pair[1]].polygon)
                rp = ov0.representative_point()
                anchor = (float(rp.x), float(rp.y))

    assert target_pair is not None and anchor is not None
    comp_a = comp_by_id[target_pair[0]]
    comp_b = comp_by_id[target_pair[1]]
    layer_a, layer_b = comp_a.layer, comp_b.layer
    existing_parallel = len(existing_cutset_vias)
    vias_to_add = max(0, needed_vias - existing_parallel)

    # Check if already compliant before adding anything
    if existing_parallel > 0 and (float(target_a) / existing_parallel <= float(max_via_a) + 1e-6) and vias_to_add == 0:
        return {
            "ok": True,
            "net": actual_net,
            "target_a": float(target_a),
            "max_via_a": float(max_via_a),
            "anchor_mm": [round(anchor[0], 4), round(anchor[1], 4)],
            "cutset_layers": [layer_a, layer_b],
            "needed_vias": needed_vias,
            "vias_added": 0,
            "straps_added": 0,
            "existing_nearby_vias": existing_parallel,
            "existing_parallel_vias": existing_parallel,
            "coordinates": [],
            "search_radius_used_mm": 0.0,
            "estimated_max_via_a": round(float(target_a) / existing_parallel, 4),
        }

    # 3. Build EXACT hard obstacle unions (all layers for through-via barrel, plus per-layer for straps!)
    via_foreign_buf = max(via_r + clr, 0.5 * v_drill + hole_clr) + 0.01
    board_via_safe = (
        ir.board_outline.buffer(-(via_r + e_clr))
        if (ir.board_outline is not None and not ir.board_outline.is_empty)
        else None
    )
    board_seg_safe = (
        ir.board_outline.buffer(-(0.5 * strap_w + e_clr))
        if (ir.board_outline is not None and not ir.board_outline.is_empty)
        else None
    )

    hard_via_excl_list: list[Any] = []
    # ALL SMD pads (exact polygons including trapezoid -> ZERO VIPPO!)
    for p in ir.pads:
        if p.polygon is None or p.polygon.is_empty:
            continue
        if p.pad_type == "smd":
            buf = (via_r + 0.05) if _net_matches(p.net, actual_net) else via_foreign_buf
            hard_via_excl_list.append(p.polygon.buffer(buf, quad_segs=12))
        elif not _net_matches(p.net, actual_net):
            hard_via_excl_list.append(p.polygon.buffer(via_foreign_buf, quad_segs=12))
    # Foreign segments & arcs on ALL spanned layers (immovable copper!)
    for s in ir.segments:
        if not _net_matches(s.net, actual_net):
            hard_via_excl_list.append(s.centerline().buffer(max(0.5 * s.width_mm, 0.05) + via_foreign_buf, cap_style=1, quad_segs=8))
    for a in getattr(ir, "arcs", []):
        if not _net_matches(a.net, actual_net):
            pts = getattr(a, "points", None)
            if pts and len(pts) >= 2:
                hard_via_excl_list.append(LineString(pts).buffer(max(0.5 * a.width_mm, 0.05) + via_foreign_buf, cap_style=1, quad_segs=8))
    # Existing vias & drills (enforcing BOTH copper clearance AND exact project min_hole_to_hole!)
    for v in ir.vias:
        min_cc = max(via_r + max(0.5 * v.size_mm, 0.5 * v.drill_mm) + clr, 0.5 * v_drill + 0.5 * v.drill_mm + min_h2h) + 0.02
        hard_via_excl_list.append(Point(v.x_mm, v.y_mm).buffer(min_cc, quad_segs=12))
    for d in ir.drills:
        dgeom = _drill_geom_exact(d.x_mm, d.y_mm, d.drill_mm, d.drill_y_mm, d.rot_deg)
        hard_via_excl_list.append(dgeom.buffer(max(via_r + clr, 0.5 * v_drill + min_h2h) + 0.02, quad_segs=12))
    # Board-level + footprint-local keepouts
    for k in keepouts:
        if k.no_vias or k.no_copperpour or k.no_tracks or k.no_pads:
            hard_via_excl_list.append(k.polygon.buffer(via_r + clr + 0.01, quad_segs=10))
    hard_via_excl = _safe_union(hard_via_excl_list)

    # Foreign refillable zone fills (soft-avoided first, allowed when KiCad refills antipads)
    foreign_zones_by_layer = _extract_foreign_refillable_zones(root, cu_layers, actual_net, emir)
    all_foreign_zones_excl = _safe_union([g.buffer(via_foreign_buf, quad_segs=6) for g in foreign_zones_by_layer.values() if g is not None and not g.is_empty])

    # Per-layer strap obstacle unions on layer_a & layer_b (inflated by 0.5*strap_w + clr + 0.01)
    strap_half_buf = 0.5 * strap_w + clr + 0.01
    strap_hole_buf = 0.5 * strap_w + hole_clr + 0.01
    pad_net_by_id = {p.pad_id: p.net for p in ir.pads}
    strap_obs_by_layer: dict[str, Any] = {}
    for lyr in (layer_a, layer_b):
        sobs: list[Any] = []
        for p in ir.pads:
            if (lyr in p.layers or p.is_thru) and not _net_matches(p.net, actual_net) and p.polygon is not None and not p.polygon.is_empty:
                sobs.append(p.polygon.buffer(strap_half_buf, quad_segs=10))
        for s in ir.segments:
            if s.layer == lyr and not _net_matches(s.net, actual_net):
                sobs.append(s.centerline().buffer(max(0.5 * s.width_mm, 0.05) + strap_half_buf, cap_style=1, quad_segs=6))
        for a in getattr(ir, "arcs", []):
            if a.layer == lyr and not _net_matches(a.net, actual_net):
                pts = getattr(a, "points", None)
                if pts and len(pts) >= 2:
                    sobs.append(LineString(pts).buffer(max(0.5 * a.width_mm, 0.05) + strap_half_buf, cap_style=1, quad_segs=6))
        for v in ir.vias:
            if lyr in v.span_layers and not _net_matches(v.net, actual_net):
                rb = max(max(0.5 * v.size_mm, 0.5 * v.drill_mm) + strap_half_buf, 0.5 * v.drill_mm + strap_hole_buf)
                sobs.append(Point(v.x_mm, v.y_mm).buffer(rb, quad_segs=10))
        for d in ir.drills:
            # Skip via drills here (ir.vias is already checked above with exact via net!)
            if str(d.source_id).startswith("VIA_"):
                continue
            dnet = pad_net_by_id.get(d.source_id, "")
            if (not d.plated) or (not _net_matches(dnet, actual_net)):
                dgeom = _drill_geom_exact(d.x_mm, d.y_mm, d.drill_mm, d.drill_y_mm, d.rot_deg)
                sobs.append(dgeom.buffer(strap_hole_buf, quad_segs=10))
        for k in keepouts:
            if k.no_tracks and lyr in k.layers:
                sobs.append(k.polygon.buffer(strap_half_buf, quad_segs=8))
        strap_obs_by_layer[lyr] = _safe_union(sobs)

    placed_coords: list[tuple[float, float]] = []
    emitted_straps: list[tuple[tuple[float, float], tuple[float, float], str]] = []
    radius_used: float | None = None
    step = max(0.15, min(0.30, min_spacing * 0.35))

    # Phase 1: Direct overlap placement inside `comp_a ∩ comp_b` shrunk by `-(via_r + 0.02)`
    overlap_geom = comp_a.polygon.intersection(comp_b.polygon)
    if not overlap_geom.is_empty and vias_to_add > 0:
        feasible_ov = overlap_geom.buffer(-(via_r + 0.02))
        if board_via_safe is not None and not board_via_safe.is_empty:
            feasible_ov = feasible_ov.intersection(board_via_safe)
        if not hard_via_excl.is_empty:
            feasible_ov = feasible_ov.difference(hard_via_excl)
        # Prefer zone-free overlap first, then refillable-zone overlap
        pass_regions = []
        if not all_foreign_zones_excl.is_empty:
            zf = feasible_ov.difference(all_foreign_zones_excl)
            if not zf.is_empty:
                pass_regions.append(zf)
        if not feasible_ov.is_empty:
            pass_regions.append(feasible_ov)

        for preg in pass_regions:
            if len(placed_coords) >= vias_to_add:
                break
            for rad in (1.5, 4.0, 8.0, None):
                if len(placed_coords) >= vias_to_add:
                    break
                region = preg.intersection(Point(anchor).buffer(rad, quad_segs=24)) if rad is not None else preg
                if region.is_empty:
                    continue
                radius_used = rad
                minx, miny, maxx, maxy = region.bounds
                cand_pts: list[tuple[float, float, float]] = []
                y = miny
                row = 0
                row_dy = step * math.sqrt(3.0) * 0.5
                while y <= maxy + 1e-6:
                    x_off = (0.5 * step) if (row % 2 == 1) else 0.0
                    x = minx + x_off
                    while x <= maxx + 1e-6:
                        pt = Point(x, y)
                        if region.covers(pt):
                            cand_pts.append((math.hypot(x - anchor[0], y - anchor[1]), x, y))
                        x += step
                    y += row_dy
                    row += 1
                pl = polylabel_max_inscribed_circle(region, precision=0.01)
                if pl is not None:
                    cand_pts.append((math.hypot(pl[0] - anchor[0], pl[1] - anchor[1]), pl[0], pl[1]))
                cand_pts.sort(key=lambda t: t[0])
                for _d, cx, cy in cand_pts:
                    if len(placed_coords) >= vias_to_add:
                        break
                    if all(math.hypot(cx - px, cy - py) >= min_spacing for px, py in placed_coords):
                        placed_coords.append((cx, cy))

    # Phase 2: Nearby DRC-clean free-space placement + dual-layer copper straps (`width >= max(via_dia, track_width)`)!
    if len(placed_coords) < vias_to_add:
        comp_a_live = comp_a.polygon
        comp_b_live = comp_b.polygon
        for px, py in placed_coords:
            vpad = Point(px, py).buffer(via_r, quad_segs=10)
            comp_a_live = _safe_union([comp_a_live, vpad])
            comp_b_live = _safe_union([comp_b_live, vpad])

        fz_a = foreign_zones_by_layer.get(layer_a)
        fz_b = foreign_zones_by_layer.get(layer_b)
        fz_ab = _safe_union([g for g in (fz_a, fz_b) if g is not None and not g.is_empty])

        # Base free region for through-vias (hard obstacles strictly removed; refillable zones soft-penalized)
        if board_via_safe is not None and not board_via_safe.is_empty:
            free_via_base = board_via_safe.difference(hard_via_excl) if not hard_via_excl.is_empty else board_via_safe
        else:
            search_box = Point(anchor).buffer(8.5, quad_segs=24)
            free_via_base = search_box.difference(hard_via_excl) if not hard_via_excl.is_empty else search_box

        step_s = max(0.12, min(0.20, min_spacing * 0.22))
        for rad in (2.0, 4.0, 6.5, 8.0):
            if len(placed_coords) >= vias_to_add:
                break
            roi = free_via_base.intersection(Point(anchor).buffer(rad, quad_segs=24))
            if roi.is_empty:
                continue
            minx, miny, maxx, maxy = roi.bounds
            cand_pts2: list[tuple[float, float, float]] = []
            # Seed exact polylabel centers of every free pocket so narrow corridors are never skipped
            for pocket in _clean_polygons(roi):
                pl = polylabel_max_inscribed_circle(pocket, precision=0.01)
                if pl is not None:
                    px_p, py_p, _ = pl
                    pt_p = Point(px_p, py_p)
                    da = math.hypot(px_p - anchor[0], py_p - anchor[1])
                    d_ca = float(comp_a.polygon.distance(pt_p))
                    d_cb = float(comp_b.polygon.distance(pt_p))
                    z_pen = 6.0 if (not fz_ab.is_empty and fz_ab.distance(pt_p) < via_r + clr) else 0.0
                    cand_pts2.append((da + 0.5 * (d_ca + d_cb) + z_pen, px_p, py_p))
            y = miny
            row = 0
            row_dy = step_s * math.sqrt(3.0) * 0.5
            while y <= maxy + 1e-6:
                x_off = (0.5 * step_s) if (row % 2 == 1) else 0.0
                x = minx + x_off
                while x <= maxx + 1e-6:
                    pt = Point(x, y)
                    if roi.covers(pt):
                        da = math.hypot(x - anchor[0], y - anchor[1])
                        d_ca = float(comp_a.polygon.distance(pt))
                        d_cb = float(comp_b.polygon.distance(pt))
                        z_pen = 6.0 if (not fz_ab.is_empty and fz_ab.distance(pt) < via_r + clr) else 0.0
                        cand_pts2.append((da + 0.5 * (d_ca + d_cb) + z_pen, x, y))
                    x += step_s
                y += row_dy
                row += 1
            cand_pts2.sort(key=lambda t: t[0])

            for _score, cx, cy in cand_pts2:
                if len(placed_coords) >= vias_to_add:
                    break
                if any(math.hypot(cx - px, cy - py) < min_spacing for px, py in placed_coords):
                    continue
                extra_tgts = [(v.x_mm, v.y_mm) for v in existing_cutset_vias] + list(placed_coords)
                strap_a = _find_clean_strap_polyline(
                    cx, cy, comp_a_live, strap_obs_by_layer[layer_a], board_seg_safe, via_r, extra_tgts
                )
                if strap_a is None:
                    continue
                strap_b = _find_clean_strap_polyline(
                    cx, cy, comp_b_live, strap_obs_by_layer[layer_b], board_seg_safe, via_r, extra_tgts
                )
                if strap_b is None:
                    continue

                # Accept parallel via + its dual-layer copper straps!
                placed_coords.append((cx, cy))
                radius_used = rad
                vpad = Point(cx, cy).buffer(via_r, quad_segs=10)
                new_a_geoms = [comp_a_live, vpad]
                for k in range(len(strap_a) - 1):
                    sa, sb = strap_a[k], strap_a[k + 1]
                    if math.hypot(sb[0] - sa[0], sb[1] - sa[1]) > 1e-5:
                        emitted_straps.append((sa, sb, layer_a))
                        new_a_geoms.append(LineString([sa, sb]).buffer(0.5 * strap_w, cap_style=1, quad_segs=6))
                comp_a_live = _safe_union(new_a_geoms)

                new_b_geoms = [comp_b_live, vpad]
                for k in range(len(strap_b) - 1):
                    sa, sb = strap_b[k], strap_b[k + 1]
                    if math.hypot(sb[0] - sa[0], sb[1] - sa[1]) > 1e-5:
                        emitted_straps.append((sa, sb, layer_b))
                        new_b_geoms.append(LineString([sa, sb]).buffer(0.5 * strap_w, cap_style=1, quad_segs=6))
                comp_b_live = _safe_union(new_b_geoms)

    total_parallel = existing_parallel + len(placed_coords)
    est_per_via_a = round(float(target_a) / max(1, total_parallel), 4) if total_parallel > 0 else float(target_a)
    already_compliant = (existing_parallel > 0) and (float(target_a) / existing_parallel <= float(max_via_a) + 1e-6)
    ok_bank = (total_parallel > 0) and (est_per_via_a <= float(max_via_a) + 1e-6) and (len(placed_coords) > 0 or already_compliant)

    net_tok = _net_token_str(actual_net, net_to_id)
    emitted_lines: list[str] = []
    for idx, (vx, vy) in enumerate(placed_coords):
        uid = _deterministic_uuid(f"viabank:{actual_net}:{idx}:{vx:.4f},{vy:.4f}")
        emitted_lines.append(_format_via_sexpr(vx, vy, v_dia, v_drill, via_span, net_tok, uid))
    for idx, (sa, sb, slyr) in enumerate(emitted_straps):
        uid = _deterministic_uuid(f"viabank:strap:{actual_net}:{slyr}:{idx}:{sa[0]:.4f},{sa[1]:.4f}:{sb[0]:.4f},{sb[1]:.4f}")
        emitted_lines.append(_format_segment_sexpr(sa[0], sa[1], sb[0], sb[1], strap_w, slyr, net_tok, uid))

    target_pcb = out_pcb or pcb_path
    new_text = _insert_primitives_into_pcb(text, emitted_lines)
    target_pcb.write_text(new_text, encoding="utf-8")

    return {
        "ok": ok_bank,
        "net": actual_net,
        "target_a": float(target_a),
        "max_via_a": float(max_via_a),
        "anchor_mm": [round(anchor[0], 4), round(anchor[1], 4)],
        "cutset_layers": [layer_a, layer_b],
        "needed_vias": needed_vias,
        "vias_added": len(placed_coords),
        "straps_added": len(emitted_straps),
        "strap_width_mm": round(strap_w, 4),
        "existing_nearby_vias": existing_parallel,
        "existing_parallel_vias": existing_parallel,
        "coordinates": [[round(x, 5), round(y, 5)] for x, y in placed_coords],
        "search_radius_used_mm": radius_used,
        "estimated_max_via_a": est_per_via_a,
    }


# ---------------------------------------------------------------------------
# Algorithm F: Pure-MIT Off-Pad VIPPO Nudger (`nudge_vippos_off_pads`)
# ---------------------------------------------------------------------------

def _parse_node_net_info(
    node: list[Any],
    id_to_net: dict[int, str],
    net_to_id: dict[str, int],
) -> tuple[str, str]:
    nn = _find_child(node, "net")
    if not nn or len(nn) < 2:
        return "", "(net 0)"
    if len(nn) >= 3:
        name = str(nn[2])
        return name, f"(net {nn[1]})"
    raw = str(nn[1])
    try:
        nid = int(raw)
        return id_to_net.get(nid, ""), f"(net {nid})"
    except ValueError:
        return raw, _net_token_str(raw, net_to_id)


def _extract_copper_zones_from_root(
    root: list[Any],
    board_cu_layers: list[str],
    id_to_net: dict[int, str],
) -> dict[tuple[str, str], list[Polygon]]:
    """Extract non-keepout copper zone outline polygons keyed by `(net_norm, layer)`."""
    by_nl: dict[tuple[str, str], list[Polygon]] = defaultdict(list)
    for zn in _find_children(root, "zone"):
        if _find_child(zn, "keepout") is not None:
            continue
        nn_name = _find_child(zn, "net_name")
        if nn_name and len(nn_name) >= 2:
            z_net = str(nn_name[1])
        else:
            z_net, _ = _parse_node_net_info(zn, id_to_net, {})
        if not z_net:
            continue
        raw_lyrs: list[str] = []
        ln = _find_child(zn, "layer")
        if ln and len(ln) >= 2:
            raw_lyrs = [str(ln[1])]
        else:
            lsn = _find_child(zn, "layers")
            if lsn:
                raw_lyrs = [str(x) for x in lsn[1:]]
        lyrs = _expand_zone_layers(raw_lyrs, board_cu_layers)
        if not lyrs:
            continue
        poly_n = _find_child(zn, "polygon")
        pts_n = _find_child(poly_n, "pts") if poly_n else None
        if not pts_n:
            continue
        coords: list[tuple[float, float]] = []
        for xy in _find_children(pts_n, "xy"):
            if len(xy) >= 3:
                cx, cy = _try_float(xy[1]), _try_float(xy[2])
                if cx is not None and cy is not None:
                    coords.append((cx, cy))
        if len(coords) < 3:
            continue
        z_norm = z_net.strip().lstrip("/")
        for poly in _clean_polygons(Polygon(coords)):
            for lyr in lyrs:
                by_nl[(z_norm, lyr)].append(poly)
    return by_nl


def _extract_netclass_track_widths(pro_path: Path | None) -> tuple[dict[str, float], list[tuple[str, float]], float | None]:
    """Read per-net and pattern netclass track widths from a KiCad `.kicad_pro` file.

    Returns `(exact_net_widths, pattern_widths, default_class_width)`.
    """
    exact: dict[str, float] = {}
    patterns: list[tuple[str, float]] = []
    default_w: float | None = None
    if pro_path is None or not pro_path.is_file():
        return exact, patterns, default_w
    try:
        pro = json.loads(pro_path.read_text(encoding="utf-8"))
        ns = pro.get("net_settings") or {}
        class_w: dict[str, float] = {}
        for cls in ns.get("classes") or []:
            if not isinstance(cls, dict):
                continue
            cname = str(cls.get("name") or "").strip()
            tw = cls.get("track_width")
            if cname and tw is not None:
                try:
                    tw_f = float(tw)
                    if math.isfinite(tw_f) and tw_f > 0.0:
                        class_w[cname] = tw_f
                        if cname == "Default":
                            default_w = tw_f
                except Exception:
                    pass
        assigns = ns.get("netclass_assignments") or {}
        if isinstance(assigns, dict):
            for net_name, cls_val in assigns.items():
                cls_names = cls_val if isinstance(cls_val, list) else [cls_val]
                widths = [class_w[str(c)] for c in cls_names if str(c) in class_w]
                if widths:
                    norm = str(net_name).strip().lstrip("/")
                    exact[str(net_name).strip()] = max(widths)
                    if norm:
                        exact[norm] = max(widths)
        for pat_entry in ns.get("netclass_patterns") or []:
            if not isinstance(pat_entry, dict):
                continue
            pat = str(pat_entry.get("pattern") or "").strip()
            cname = str(pat_entry.get("netclass") or "").strip()
            if pat and cname in class_w:
                patterns.append((pat, class_w[cname]))
    except Exception:
        pass
    return exact, patterns, default_w


def _resolve_netclass_track_width(
    net_name: str,
    exact: dict[str, float],
    patterns: list[tuple[str, float]],
    default_w: float | None,
) -> float | None:
    import fnmatch

    raw = str(net_name or "").strip()
    norm = raw.lstrip("/")
    if raw in exact:
        return exact[raw]
    if norm in exact:
        return exact[norm]
    matched: list[float] = []
    for pat, w in patterns:
        if fnmatch.fnmatchcase(raw, pat) or fnmatch.fnmatchcase(norm, pat):
            matched.append(w)
    if matched:
        return max(matched)
    return default_w


def nudge_vippos_off_pads(
    pcb_text: str,
    clearance_mm: float = 0.20,
    search_radii_mm: tuple[float, ...] = (0.45, 0.65, 0.85, 1.10, 1.40),
    *,
    rules: dict[str, float] | None = None,
    allowed_layers: list[str] | None = None,
    baseline_vippos: list[Any] | set[Any] | tuple[Any, ...] | None = None,
    pro_path: Path | None = None,
    net_track_widths: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Deterministic pure-MIT off-pad VIPPO nudger.

    Detects unlocked newly-introduced `(via ...)` elements whose drill circle overlaps any
    SMD pad on `F.Cu`/`B.Cu` (skipping any pre-existing intentional vias-in-pad supplied via
    `baseline_vippos`), searches deterministic radial/octilinear offsets outside ALL SMD
    pads, foreign tracks/arcs/vias/pads, drills, keepouts, and board edge margin,
    relocates the via, cleanly re-attaches/bridges incident segments on every layer,
    adds a short same-layer neck segment inheriting the net's track width (or `.kicad_pro`
    netclass width, falling back to `0.25 mm`), and verifies connectivity + zero pad-overlap
    on all repaired vias.
    """
    emir = _load_em_geometry_ir()
    tree = _parse_kicad_sexpr(emir, pcb_text)
    root = next((n for n in tree if isinstance(n, list) and n and n[0] == "kicad_pcb"), None)
    if root is None:
        return {
            "ok": False,
            "error": "Missing (kicad_pcb ...) root",
            "pcb_text": pcb_text,
            "vippos_detected": 0,
            "vippos_repaired": 0,
            "vippos_remaining": 0,
            "repaired_vias": [],
            "unrepaired_vias": [],
        }

    # Extract board outline, drills, and arcs via BoardIR on a transient temp file
    with tempfile.NamedTemporaryFile(mode="w", suffix=".kicad_pcb", encoding="utf-8", delete=True) as tf:
        tf.write(pcb_text)
        tf.flush()
        tmp_path = Path(tf.name)
        ir = _extract_board_ir_safe(emir, tmp_path)
        base_rules = dict(rules) if isinstance(rules, dict) else _extract_design_rules(tmp_path)

    eff_clr = max(float(clearance_mm), float(base_rules.get("clearance_mm", 0.15)))
    edge_clr = float(base_rules.get("edge_clearance_mm", 0.30))
    hole_to_hole = float(base_rules.get("min_hole_to_hole_mm", 0.25))
    hole_clr = max(float(base_rules.get("min_hole_clearance_mm", 0.20)), eff_clr)
    nc_exact, nc_patterns, nc_default_w = _extract_netclass_track_widths(pro_path)
    if isinstance(net_track_widths, dict):
        for nk, nw_val in net_track_widths.items():
            try:
                nw_f = float(nw_val)
                if math.isfinite(nw_f) and nw_f > 0.0:
                    nc_exact[str(nk).strip()] = nw_f
                    nc_exact[str(nk).strip().lstrip("/")] = nw_f
            except Exception:
                pass
    default_track_w = float(nc_default_w) if nc_default_w is not None else float(base_rules.get("track_width_mm", 0.25))
    if not (math.isfinite(default_track_w) and default_track_w > 0.0):
        default_track_w = 0.25

    board_cu_layers: list[str] = []
    lyrs_node = _find_child(root, "layers")
    if lyrs_node:
        for ch in lyrs_node[1:]:
            if isinstance(ch, list) and len(ch) >= 2 and str(ch[1]).endswith(".Cu"):
                board_cu_layers.append(str(ch[1]))
    if not board_cu_layers:
        board_cu_layers = ["F.Cu", "B.Cu"]

    id_to_net, net_to_id = _parse_net_table(root)
    exact_pads = _extract_exact_pads_from_root(root, board_cu_layers, emir)
    keepouts = _extract_keepouts(root, board_cu_layers)
    zone_polys_by_nl = _extract_copper_zones_from_root(root, board_cu_layers, id_to_net)
    board_outline = ir.board_outline if (ir.board_outline is not None and not ir.board_outline.is_empty) else None

    # Build static per-layer pad, drill, arc, and keepout structures with bounding boxes for fast queries
    smd_pads: list[dict[str, Any]] = []
    pads_by_layer: dict[str, list[dict[str, Any]]] = defaultdict(list)
    tht_drill_items: list[tuple[Any, tuple[float, float, float, float], str]] = []
    npth_drill_items: list[tuple[Any, tuple[float, float, float, float]]] = []

    for ep in exact_pads:
        poly = ep.get("polygon")
        if poly is None or poly.is_empty:
            continue
        ep_rec = {
            "ref": str(ep.get("ref") or ""),
            "pin": str(ep.get("pin") or ""),
            "pad_id": str(ep.get("pad_id") or ""),
            "pad_key": ep["pad_key"],
            "net": ep["net"],
            "pad_type": ep["pad_type"],
            "layers": set(ep["layers"]),
            "x_mm": float(ep["x_mm"]),
            "y_mm": float(ep["y_mm"]),
            "polygon": poly,
            "bounds": poly.bounds,
        }
        if ep["pad_type"] == "smd":
            smd_pads.append(ep_rec)
        for lyr in ep_rec["layers"]:
            pads_by_layer[lyr].append(ep_rec)

    for dr in getattr(ir, "drills", []):
        dg = _drill_geom_exact(dr.x_mm, dr.y_mm, dr.drill_mm, dr.drill_y_mm, dr.rot_deg)
        if dr.plated:
            tht_drill_items.append((dg, dg.bounds, getattr(dr, "net", "") or ""))
        else:
            npth_drill_items.append((dg, dg.bounds))

    arcs_by_layer: dict[str, list[tuple[LineString, tuple[float, float, float, float], float, str]]] = defaultdict(list)
    for arc in getattr(ir, "arcs", []):
        pts = getattr(arc, "points", None)
        if pts and len(pts) >= 2:
            ls = LineString(pts)
            arcs_by_layer[arc.layer].append((ls, ls.bounds, max(float(arc.width_mm), 0.10), arc.net))
    if not arcs_by_layer:
        for seg_ir in getattr(ir, "segments", []):
            if getattr(seg_ir, "is_arc", False):
                pts = getattr(seg_ir, "polyline", None)
                if pts and len(pts) >= 2:
                    ls = LineString(pts)
                    arcs_by_layer[seg_ir.layer].append((ls, ls.bounds, max(float(seg_ir.width_mm), 0.10), seg_ir.net))

    ko_vias_by_layer: dict[str, list[tuple[Polygon, tuple[float, float, float, float]]]] = defaultdict(list)
    ko_tracks_by_layer: dict[str, list[tuple[Polygon, tuple[float, float, float, float]]]] = defaultdict(list)
    for ko in keepouts:
        kb = ko.polygon.bounds
        for lyr in ko.layers:
            if ko.no_vias:
                ko_vias_by_layer[lyr].append((ko.polygon, kb))
            if ko.no_tracks:
                ko_tracks_by_layer[lyr].append((ko.polygon, kb))

    # Index all top-level (via ...) and (segment ...) spans from exact PCB text
    top_spans = _extract_top_level_spans(pcb_text)
    via_records: list[dict[str, Any]] = []
    seg_records: list[dict[str, Any]] = []

    for span_idx, (tag, s, e, raw) in enumerate(top_spans):
        if tag == "via":
            try:
                v_nodes = _parse_kicad_sexpr(emir, raw)
                vn = v_nodes[0]
            except Exception:
                continue
            vx, vy, _ = _parse_at_xy_rot(_find_child(vn, "at"))
            sz_n = _find_child(vn, "size")
            dr_n = _find_child(vn, "drill")
            v_size = float(sz_n[1]) if sz_n and len(sz_n) >= 2 else float(base_rules.get("via_dia_mm", 0.50))
            v_drill = float(dr_n[1]) if dr_n and len(dr_n) >= 2 else float(base_rules.get("via_drill_mm", 0.25))
            ly_n = _find_child(vn, "layers")
            if ly_n and len(ly_n) >= 3:
                l1, l2 = str(ly_n[1]), str(ly_n[2])
                if l1 in board_cu_layers and l2 in board_cu_layers:
                    i1, i2 = board_cu_layers.index(l1), board_cu_layers.index(l2)
                    v_lyrs = set(board_cu_layers[min(i1, i2) : max(i1, i2) + 1])
                else:
                    v_lyrs = set(board_cu_layers)
            else:
                v_lyrs = set(board_cu_layers)
            v_net, v_net_tok = _parse_node_net_info(vn, id_to_net, net_to_id)
            v_locked = bool(re.search(r"\(locked\s+yes\)|\block\b|\(locked\)", raw))
            via_records.append(
                {
                    "id": len(via_records),
                    "span_idx": span_idx,
                    "s": s,
                    "e": e,
                    "raw": raw,
                    "vx": vx,
                    "vy": vy,
                    "orig_vx": vx,
                    "orig_vy": vy,
                    "size": v_size,
                    "drill": v_drill,
                    "layers": v_lyrs,
                    "net": v_net,
                    "net_tok": v_net_tok,
                    "locked": v_locked,
                    "moved": False,
                }
            )
        elif tag == "segment":
            try:
                s_nodes = _parse_kicad_sexpr(emir, raw)
                sn = s_nodes[0]
            except Exception:
                continue
            st_n = _find_child(sn, "start")
            en_n = _find_child(sn, "end")
            w_n = _find_child(sn, "width")
            ly_n = _find_child(sn, "layer")
            if not (st_n and en_n and ly_n and len(st_n) >= 3 and len(en_n) >= 3 and len(ly_n) >= 2):
                continue
            x1, y1 = float(st_n[1]), float(st_n[2])
            x2, y2 = float(en_n[1]), float(en_n[2])
            sw = float(w_n[1]) if w_n and len(w_n) >= 2 else default_track_w
            s_lyr = str(ly_n[1])
            s_net, s_net_tok = _parse_node_net_info(sn, id_to_net, net_to_id)
            s_locked = bool(re.search(r"\(locked\s+yes\)|\block\b|\(locked\)", raw))
            ls = LineString([(x1, y1), (x2, y2)])
            seg_records.append(
                {
                    "id": len(seg_records),
                    "span_idx": span_idx,
                    "s": s,
                    "e": e,
                    "raw": raw,
                    "x1": x1,
                    "y1": y1,
                    "x2": x2,
                    "y2": y2,
                    "width": sw,
                    "layer": s_lyr,
                    "net": s_net,
                    "net_tok": s_net_tok,
                    "locked": s_locked,
                    "line": ls,
                    "bounds": ls.bounds,
                    "modified": False,
                }
            )

    segs_by_layer: dict[str, list[dict[str, Any]]] = defaultdict(list)
    seg_widths_by_net: dict[str, list[float]] = defaultdict(list)
    for sr in seg_records:
        segs_by_layer[sr["layer"]].append(sr)
        sn_norm = str(sr["net"] or "").strip().lstrip("/")
        if sn_norm and sr["width"] > 0.0:
            seg_widths_by_net[sn_norm].append(float(sr["width"]))
    for lyr_arcs in arcs_by_layer.values():
        for _als, _ab, aw, anet in lyr_arcs:
            an_norm = str(anet or "").strip().lstrip("/")
            if an_norm and aw > 0.0:
                seg_widths_by_net[an_norm].append(float(aw))

    # Normalize optional baseline_vippos (pre-existing intentional thermal/pad vias that must NEVER be evicted).
    # Preserve `(via_xy, pad_key / (pad_ref, pad_num), layer)` identity so a new via on a different pad/layer is NOT masked!
    def _norm_pad_ref_num(val: str) -> tuple[str, str] | None:
        s = str(val or "").strip()
        if not s:
            return None
        base = re.split(r"[#@]", s, maxsplit=1)[0]
        if "." in base:
            r, p = base.split(".", 1)
            return (r.strip(), p.strip())
        if ":" in base:
            r, p = base.split(":", 1)
            return (r.strip(), p.strip())
        return None

    baseline_entries: list[tuple[float, float, str | None, tuple[str, str] | None, str | None]] = []
    if baseline_vippos:
        for entry in baseline_vippos:
            try:
                if isinstance(entry, dict):
                    bx = by = None
                    if isinstance(entry.get("via_xy"), (list, tuple)) and len(entry["via_xy"]) >= 2:
                        bx, by = float(entry["via_xy"][0]), float(entry["via_xy"][1])
                    elif "x_mm" in entry and "y_mm" in entry:
                        bx, by = float(entry["x_mm"]), float(entry["y_mm"])
                    elif "vx" in entry and "vy" in entry:
                        bx, by = float(entry["vx"]), float(entry["vy"])
                    if bx is None or by is None:
                        continue
                    pk = str(entry.get("pad_key") or "").strip() or None
                    pref = entry.get("pad_ref") if entry.get("pad_ref") is not None else entry.get("ref")
                    pnum = entry.get("pad_num") if entry.get("pad_num") is not None else entry.get("pin")
                    prn = (str(pref).strip(), str(pnum).strip()) if (pref is not None and pnum is not None) else (_norm_pad_ref_num(pk) if pk else None)
                    blyr = str(entry.get("layer") or "").strip() or None
                    baseline_entries.append((bx, by, pk, prn, blyr))
                elif isinstance(entry, (list, tuple)) and len(entry) >= 3:
                    if isinstance(entry[0], (list, tuple)) and len(entry[0]) >= 2:
                        # (via_xy, pad_ref, pad_num[, layer])
                        bx, by = float(entry[0][0]), float(entry[0][1])
                        prn = (str(entry[1]).strip(), str(entry[2]).strip())
                        blyr = str(entry[3]).strip() if len(entry) >= 4 and entry[3] else None
                        baseline_entries.append((bx, by, None, prn, blyr))
                    else:
                        # Standard extract_vippo_contacts format: [via_x_nm, via_y_nm, pad_key, layer]
                        x0, y0 = float(entry[0]), float(entry[1])
                        if isinstance(entry[0], int) and isinstance(entry[1], int) and (abs(x0) > 10000 or abs(y0) > 10000):
                            bx, by = x0 / 1_000_000.0, y0 / 1_000_000.0
                        else:
                            bx, by = x0, y0
                        pk = str(entry[2]).strip() or None
                        prn = _norm_pad_ref_num(pk) if pk else None
                        blyr = str(entry[3]).strip() if len(entry) >= 4 and entry[3] else None
                        baseline_entries.append((bx, by, pk, prn, blyr))
                elif isinstance(entry, (list, tuple)) and len(entry) == 2:
                    x0, y0 = float(entry[0]), float(entry[1])
                    if isinstance(entry[0], int) and isinstance(entry[1], int) and (abs(x0) > 10000 or abs(y0) > 10000):
                        bx, by = x0 / 1_000_000.0, y0 / 1_000_000.0
                    else:
                        bx, by = x0, y0
                    baseline_entries.append((bx, by, None, None, None))
            except Exception:
                continue

    def _is_baseline_vippo(vx_mm: float, vy_mm: float, vr_layers: set[str], hits: list[dict[str, Any]]) -> bool:
        if not baseline_entries:
            return False
        contacts: list[tuple[dict[str, Any], str]] = []
        for sp in hits:
            for lyr in sorted(vr_layers & sp["layers"]):
                contacts.append((sp, lyr))
        if not contacts:
            return False
        for sp, lyr in contacts:
            sp_key = str(sp.get("pad_key") or "")
            sp_rn = (str(sp.get("ref") or "").strip(), str(sp.get("pin") or "").strip())
            matched_contact = False
            for bx, by, b_pk, b_rn, b_lyr in baseline_entries:
                if math.hypot(vx_mm - bx, vy_mm - by) > 0.025:
                    continue
                if b_lyr is not None and b_lyr != lyr:
                    continue
                if b_pk is not None and b_pk == sp_key:
                    matched_contact = True
                    break
                if b_rn is not None and b_rn == sp_rn:
                    matched_contact = True
                    break
                if b_pk is None and b_rn is None:
                    matched_contact = True
                    break
            if not matched_contact:
                return False
        return True

    # Identify newly-introduced VIPPO vias (matching extract_vippo_contacts drill_r = 0.5*drill + 0.02)
    vippo_vias: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    baseline_vippos_preserved = 0
    for vr in via_records:
        drill_r = 0.5 * vr["drill"] + 0.02
        vpt = Point(vr["vx"], vr["vy"])
        hits: list[dict[str, Any]] = []
        for sp in smd_pads:
            if not (vr["layers"] & sp["layers"]):
                continue
            bx0, by0, bx1, by1 = sp["bounds"]
            if vr["vx"] < bx0 - drill_r - 0.05 or vr["vx"] > bx1 + drill_r + 0.05:
                continue
            if vr["vy"] < by0 - drill_r - 0.05 or vr["vy"] > by1 + drill_r + 0.05:
                continue
            if sp["polygon"].distance(vpt) < drill_r:
                hits.append(sp)
        if hits:
            if _is_baseline_vippo(vr["vx"], vr["vy"], vr["layers"], hits):
                baseline_vippos_preserved += 1
                continue
            vippo_vias.append((vr, hits))

    if not vippo_vias:
        return {
            "ok": True,
            "pcb_text": pcb_text,
            "vippos_detected": 0,
            "vippos_repaired": 0,
            "vippos_remaining": 0,
            "baseline_vippos_preserved": baseline_vippos_preserved,
            "repaired_vias": [],
            "unrepaired_vias": [],
        }

    # Helper: check whether a segment `line` of width `w` on `lyr` for `net` is DRC-clean
    def _segment_is_clean(
        line: LineString,
        w: float,
        lyr: str,
        net: str,
        *,
        ignore_seg_ids: set[int] | None = None,
        ignore_via_id: int = -1,
    ) -> bool:
        if line.length < 1e-6:
            return True
        half_w = 0.5 * w
        if board_outline is not None:
            inset_seg = board_outline.buffer(-(edge_clr + half_w + 0.005))
            if not inset_seg.is_empty and not inset_seg.covers(line):
                return False
        lx0, ly0, lx1, ly1 = line.bounds
        pad_margin = half_w + eff_clr + 0.05

        for kpoly, (kx0, ky0, kx1, ky1) in ko_tracks_by_layer.get(lyr, []):
            if lx1 + half_w + 0.02 < kx0 or lx0 - half_w - 0.02 > kx1 or ly1 + half_w + 0.02 < ky0 or ly0 - half_w - 0.02 > ky1:
                continue
            if kpoly.distance(line) < half_w + 0.01:
                return False

        for pd in pads_by_layer.get(lyr, []):
            if _net_matches(pd["net"], net):
                continue
            px0, py0, px1, py1 = pd["bounds"]
            if lx1 + pad_margin < px0 or lx0 - pad_margin > px1 or ly1 + pad_margin < py0 or ly0 - pad_margin > py1:
                continue
            if pd["polygon"].distance(line) < half_w + eff_clr + 0.008:
                return False

        for dg, (dx0, dy0, dx1, dy1) in npth_drill_items:
            m_dr = half_w + hole_clr + 0.05
            if lx1 + m_dr < dx0 or lx0 - m_dr > dx1 or ly1 + m_dr < dy0 or ly0 - m_dr > dy1:
                continue
            if dg.distance(line) < half_w + hole_clr + 0.008:
                return False

        for ov in via_records:
            if ov["id"] == ignore_via_id or lyr not in ov["layers"]:
                continue
            if _net_matches(ov["net"], net):
                continue
            req = half_w + 0.5 * ov["size"] + eff_clr + 0.008
            if ov["vx"] < lx0 - req - 0.05 or ov["vx"] > lx1 + req + 0.05 or ov["vy"] < ly0 - req - 0.05 or ov["vy"] > ly1 + req + 0.05:
                continue
            if line.distance(Point(ov["vx"], ov["vy"])) < req:
                return False

        ign = ignore_seg_ids or set()
        for sr in segs_by_layer.get(lyr, []):
            if sr["id"] in ign or _net_matches(sr["net"], net):
                continue
            req = half_w + 0.5 * sr["width"] + eff_clr + 0.008
            sx0, sy0, sx1, sy1 = sr["bounds"]
            if lx1 + req < sx0 or lx0 - req > sx1 or ly1 + req < sy0 or ly0 - req > sy1:
                continue
            if line.distance(sr["line"]) < req:
                return False

        for als, (ax0, ay0, ax1, ay1), aw, anet in arcs_by_layer.get(lyr, []):
            if _net_matches(anet, net):
                continue
            req = half_w + 0.5 * aw + eff_clr + 0.008
            if lx1 + req < ax0 or lx0 - req > ax1 or ly1 + req < ay0 or ly0 - req > ay1:
                continue
            if line.distance(als) < req:
                return False

        return True

    # 16 deterministic directions: 8 octilinear first, then 8 intermediate 22.5-deg directions
    dir_angles_deg = (
        0.0, 90.0, 180.0, 270.0,
        45.0, 135.0, 225.0, 315.0,
        22.5, 67.5, 112.5, 157.5, 202.5, 247.5, 292.5, 337.5,
    )
    dir_vecs = [(math.cos(math.radians(a)), math.sin(math.radians(a)), idx < 8) for idx, a in enumerate(dir_angles_deg)]

    # Deterministic order: process VIPPO vias sorted by (vx, vy, net)
    vippo_vias.sort(key=lambda item: (round(item[0]["vx"], 4), round(item[0]["vy"], 4), item[0]["net"]))

    new_seg_lines: list[str] = []
    repaired_vias: list[dict[str, Any]] = []
    unrepaired_vias: list[dict[str, Any]] = []
    allowed_set = set(allowed_layers) if allowed_layers else None

    for vr, hit_pads in vippo_vias:
        if vr["locked"]:
            unrepaired_vias.append({"via_xy": [vr["vx"], vr["vy"]], "net": vr["net"], "reason": "via_locked"})
            continue

        vx, vy = vr["vx"], vr["vy"]
        v_size = vr["size"]
        v_drill = vr["drill"]
        v_half_s = 0.5 * v_size
        v_half_d = 0.5 * v_drill
        v_net = vr["net"]
        v_net_norm = v_net.strip().lstrip("/")
        v_lyrs = vr["layers"]
        vpt_old = Point(vx, vy)

        # Pad layers where this via overlapped same-net SMD pad(s)
        pad_layers_needed: set[str] = set()
        pad_anchor_by_layer: dict[str, tuple[float, float]] = {}
        for sp in hit_pads:
            if _net_matches(sp["net"], v_net):
                for lyr in sorted(v_lyrs & sp["layers"]):
                    pad_layers_needed.add(lyr)
                    if lyr not in pad_anchor_by_layer:
                        if sp["polygon"].contains(vpt_old):
                            pad_anchor_by_layer[lyr] = (vx, vy)
                        else:
                            pad_anchor_by_layer[lyr] = (sp["x_mm"], sp["y_mm"])
        if not pad_layers_needed:
            # Foreign-only SMD pad overlap (rare): still try to nudge off pad
            for sp in hit_pads:
                for lyr in sorted(v_lyrs & sp["layers"]):
                    pad_layers_needed.add(lyr)
                    pad_anchor_by_layer.setdefault(lyr, (vx, vy))

        # Find all same-net segments AND arcs touching or passing through (vx, vy) per layer
        incident_by_layer: dict[str, list[tuple[dict[str, Any], str]]] = defaultdict(list)
        incident_arcs_by_layer: dict[str, list[tuple[LineString, float]]] = defaultdict(list)
        for lyr in v_lyrs:
            for sr in segs_by_layer.get(lyr, []):
                if not _net_matches(sr["net"], v_net):
                    continue
                d1 = math.hypot(sr["x1"] - vx, sr["y1"] - vy)
                d2 = math.hypot(sr["x2"] - vx, sr["y2"] - vy)
                if d1 <= 0.025 and d2 <= 0.025:
                    incident_by_layer[lyr].append((sr, "both"))
                elif d1 <= 0.025:
                    incident_by_layer[lyr].append((sr, "start"))
                elif d2 <= 0.025:
                    incident_by_layer[lyr].append((sr, "end"))
                elif sr["line"].distance(vpt_old) <= max(0.025, v_half_s + 0.5 * sr["width"]):
                    incident_by_layer[lyr].append((sr, "pass"))
            for als, _ab, aw, anet in arcs_by_layer.get(lyr, []):
                if not _net_matches(anet, v_net):
                    continue
                if als.distance(vpt_old) <= max(0.025, v_half_s + 0.5 * aw):
                    incident_arcs_by_layer[lyr].append((als, float(aw)))

        # Copper zones containing the old via (must keep moved via inside inner zones, or bridged on outer zones!)
        required_zones: list[Polygon] = []
        outer_zone_by_layer: dict[str, Polygon] = {}
        for lyr in v_lyrs:
            if lyr in pad_layers_needed or incident_by_layer.get(lyr) or incident_arcs_by_layer.get(lyr):
                continue
            for zp in zone_polys_by_nl.get((v_net_norm, lyr), []):
                if zp.contains(vpt_old):
                    if lyr in ("F.Cu", "B.Cu"):
                        outer_zone_by_layer[lyr] = zp
                    else:
                        required_zones.append(zp)
                    break

        # Combined overlapping pad union (to compute exact pad exit distance along each ray)
        hit_union = _safe_union([sp["polygon"] for sp in hit_pads])

        # Determine preferred neck width per layer: inherit net's existing track/arc width
        # (or .kicad_pro netclass width, falling back to 0.25 mm) — never clamp power nets to 0.15-0.35 mm!
        nc_w_for_net = _resolve_netclass_track_width(v_net, nc_exact, nc_patterns, nc_default_w)
        all_inc_widths = [
            float(sr["width"])
            for lst in incident_by_layer.values()
            for sr, _ in lst
            if sr["width"] > 0.0
        ] + [
            float(aw)
            for lst in incident_arcs_by_layer.values()
            for _als, aw in lst
            if aw > 0.0
        ]
        net_existing_widths = seg_widths_by_net.get(v_net_norm) or []

        def _neck_width_for_layer(lyr: str) -> float:
            inc = incident_by_layer.get(lyr) or []
            inc_a = incident_arcs_by_layer.get(lyr) or []
            lyr_ws = [float(sr["width"]) for sr, _ in inc if sr["width"] > 0.0] + [
                float(aw) for _als, aw in inc_a if aw > 0.0
            ]
            if lyr_ws:
                w = min(lyr_ws)
            elif all_inc_widths:
                w = min(all_inc_widths)
            elif net_existing_widths:
                s_ws = sorted(net_existing_widths)
                w = s_ws[len(s_ws) // 2]
            elif nc_w_for_net is not None:
                w = float(nc_w_for_net)
            else:
                w = default_track_w if default_track_w > 0.0 else 0.25
            if nc_w_for_net is not None and w < float(nc_w_for_net):
                w = float(nc_w_for_net)
            return round(max(0.10, w), 4)

        # Inset board outline for via center
        via_inset_board = (
            board_outline.buffer(-(edge_clr + v_half_s + 0.008))
            if board_outline is not None
            else None
        )

        # Evaluate candidate (nx, ny)
        best_cand: tuple[tuple[int, int, int, float], dict[str, Any]] | None = None
        seen_cands: set[tuple[int, int]] = set()

        for dx, dy, is_oct in dir_vecs:
            # Find exact ray exit distance from overlapping SMD pad(s)
            d_exit = 0.0
            if hit_union is not None and not hit_union.is_empty:
                ray = LineString([(vx, vy), (vx + 15.0 * dx, vy + 15.0 * dy)])
                inter = ray.intersection(hit_union)
                if not inter.is_empty:
                    # Furthest point of intersection from (vx, vy)
                    b = inter.bounds
                    corners = [(b[0], b[1]), (b[2], b[1]), (b[2], b[3]), (b[0], b[3])]
                    d_exit = max(
                        max(0.0, (cx - vx) * dx + (cy - vy) * dy)
                        for cx, cy in corners
                    )

            radii_try: list[float] = []
            min_r = d_exit + v_half_d + 0.055
            for r in search_radii_mm:
                if r >= min_r:
                    radii_try.append(float(r))
            for off in (v_half_s + 0.06, v_half_s + 0.18, *search_radii_mm, 1.80, 2.20):
                cand_r = d_exit + float(off)
                if cand_r >= min_r:
                    radii_try.append(cand_r)
            # Deduplicate radii within 0.02 mm
            radii_clean: list[float] = []
            for r in sorted(radii_try):
                if not radii_clean or r - radii_clean[-1] >= 0.025:
                    radii_clean.append(r)

            for r in radii_clean:
                nx = round(vx + r * dx, 4)
                ny = round(vy + r * dy, 4)
                qkey = (int(round(nx * 200)), int(round(ny * 200)))
                if qkey in seen_cands:
                    continue
                seen_cands.add(qkey)
                npt = Point(nx, ny)

                # 1. Board outline margin
                if via_inset_board is not None and not via_inset_board.is_empty and not via_inset_board.covers(npt):
                    continue

                # 2. Inner plane zone containment
                if required_zones and not all(zp.contains(npt) for zp in required_zones):
                    continue

                # 3. Via keepouts
                ko_hit = False
                for lyr in v_lyrs:
                    for kpoly, (kx0, ky0, kx1, ky1) in ko_vias_by_layer.get(lyr, []):
                        if nx + v_half_s + 0.02 < kx0 or nx - v_half_s - 0.02 > kx1 or ny + v_half_s + 0.02 < ky0 or ny - v_half_s - 0.02 > ky1:
                            continue
                        if kpoly.distance(npt) < v_half_s + 0.01:
                            ko_hit = True
                            break
                    if ko_hit:
                        break
                if ko_hit:
                    continue

                # 4. ALL SMD & THT pads on every via layer (strict 0 VIPPO + foreign clearance!)
                pad_bad = False
                annular_clear_all = True
                pad_req_f = max(v_half_s + eff_clr + 0.01, v_half_d + hole_clr + 0.01)
                for lyr in v_lyrs:
                    for pd in pads_by_layer.get(lyr, []):
                        px0, py0, px1, py1 = pd["bounds"]
                        if nx + pad_req_f + 0.05 < px0 or nx - pad_req_f - 0.05 > px1 or ny + pad_req_f + 0.05 < py0 or ny - pad_req_f - 0.05 > py1:
                            continue
                        dp = pd["polygon"].distance(npt)
                        if pd["pad_type"] == "smd":
                            if _net_matches(pd["net"], v_net):
                                if dp < v_half_d + 0.045:
                                    pad_bad = True
                                    break
                                if dp < v_half_s + 0.02:
                                    annular_clear_all = False
                            else:
                                if dp < pad_req_f:
                                    pad_bad = True
                                    break
                        else:
                            if not _net_matches(pd["net"], v_net) and dp < pad_req_f:
                                pad_bad = True
                                break
                    if pad_bad:
                        break
                if pad_bad:
                    continue

                # 5. THT & NPTH drill-to-drill and hole-to-copper clearances
                drill_bad = False
                req_h2h = v_half_d + hole_to_hole + 0.01
                for dg, (dx0, dy0, dx1, dy1), _dnet in tht_drill_items:
                    if nx + req_h2h + 0.05 < dx0 or nx - req_h2h - 0.05 > dx1 or ny + req_h2h + 0.05 < dy0 or ny - req_h2h - 0.05 > dy1:
                        continue
                    if dg.distance(npt) < req_h2h:
                        drill_bad = True
                        break
                if drill_bad:
                    continue
                req_npth = max(req_h2h, v_half_s + hole_clr + 0.01)
                for dg, (dx0, dy0, dx1, dy1) in npth_drill_items:
                    if nx + req_npth + 0.05 < dx0 or nx - req_npth - 0.05 > dx1 or ny + req_npth + 0.05 < dy0 or ny - req_npth - 0.05 > dy1:
                        continue
                    if dg.distance(npt) < req_npth:
                        drill_bad = True
                        break
                if drill_bad:
                    continue

                # 6. ALL other vias (both same-net and foreign-net)
                via_bad = False
                for ov in via_records:
                    if ov["id"] == vr["id"]:
                        continue
                    d_cc = math.hypot(nx - ov["vx"], ny - ov["vy"])
                    if d_cc < v_half_d + 0.5 * ov["drill"] + hole_to_hole + 0.01:
                        via_bad = True
                        break
                    if v_lyrs & ov["layers"]:
                        if _net_matches(ov["net"], v_net):
                            if d_cc < v_half_s + 0.5 * ov["size"] + 0.04:
                                via_bad = True
                                break
                        else:
                            if d_cc < v_half_s + 0.5 * ov["size"] + eff_clr + 0.01:
                                via_bad = True
                                break
                if via_bad:
                    continue

                # 7. Foreign segments & arcs on every via layer
                seg_bad = False
                for lyr in v_lyrs:
                    for sr in segs_by_layer.get(lyr, []):
                        if _net_matches(sr["net"], v_net):
                            continue
                        req = v_half_s + 0.5 * sr["width"] + eff_clr + 0.01
                        sx0, sy0, sx1, sy1 = sr["bounds"]
                        if nx + req + 0.05 < sx0 or nx - req - 0.05 > sx1 or ny + req + 0.05 < sy0 or ny - req - 0.05 > sy1:
                            continue
                        if sr["line"].distance(npt) < req:
                            seg_bad = True
                            break
                    if seg_bad:
                        break
                    for als, (ax0, ay0, ax1, ay1), aw, anet in arcs_by_layer.get(lyr, []):
                        if _net_matches(anet, v_net):
                            continue
                        req = v_half_s + 0.5 * aw + eff_clr + 0.01
                        if nx + req + 0.05 < ax0 or nx - req - 0.05 > ax1 or ny + req + 0.05 < ay0 or ny - req - 0.05 > ay1:
                            continue
                        if als.distance(npt) < req:
                            seg_bad = True
                            break
                    if seg_bad:
                        break
                if seg_bad:
                    continue

                # 8. Validate neck segment(s) on pad_layer(s)
                neck_plan: list[tuple[tuple[float, float], tuple[float, float], float, str]] = []
                neck_ok = True
                for plyr in sorted(pad_layers_needed):
                    if allowed_set is not None and plyr not in allowed_set:
                        neck_ok = False
                        break
                    nw = _neck_width_for_layer(plyr)
                    anchor = pad_anchor_by_layer[plyr]
                    nline = LineString([anchor, (nx, ny)])
                    if not _segment_is_clean(nline, nw, plyr, v_net, ignore_via_id=vr["id"]):
                        neck_ok = False
                        break
                    neck_plan.append((anchor, (nx, ny), nw, plyr))
                    # If anchor != (vx, vy) and there are incident segments or arcs at (vx, vy) on plyr, connect them too
                    if math.hypot(anchor[0] - vx, anchor[1] - vy) > 0.02 and (
                        incident_by_layer.get(plyr) or incident_arcs_by_layer.get(plyr)
                    ):
                        bline = LineString([(vx, vy), (nx, ny)])
                        if not _segment_is_clean(bline, nw, plyr, v_net, ignore_via_id=vr["id"]):
                            neck_ok = False
                            break
                        neck_plan.append(((vx, vy), (nx, ny), nw, plyr))
                if not neck_ok:
                    continue

                # 9. Validate incident/passing segments, arcs, and outer zones on every OTHER copper layer
                reattach_plan: list[tuple[dict[str, Any], str]] = []
                bridge_plan: list[tuple[tuple[float, float], tuple[float, float], float, str]] = []
                other_ok = True
                used_bridge = False

                other_copper_layers = sorted(
                    (set(incident_by_layer.keys()) | set(incident_arcs_by_layer.keys()) | set(outer_zone_by_layer.keys()))
                    - pad_layers_needed
                )
                for lyr in other_copper_layers:
                    inc_list = incident_by_layer.get(lyr) or []
                    inc_arcs = incident_arcs_by_layer.get(lyr) or []
                    ozp = outer_zone_by_layer.get(lyr)
                    if not inc_list and not inc_arcs:
                        if ozp is not None and not ozp.contains(npt):
                            if allowed_set is not None and lyr not in allowed_set:
                                other_ok = False
                                break
                            bw = _neck_width_for_layer(lyr)
                            bline = LineString([(vx, vy), (nx, ny)])
                            if _segment_is_clean(bline, bw, lyr, v_net, ignore_via_id=vr["id"]):
                                bridge_plan.append(((vx, vy), (nx, ny), bw, lyr))
                                used_bridge = True
                            else:
                                other_ok = False
                                break
                        continue
                    if allowed_set is not None and lyr not in allowed_set:
                        other_ok = False
                        break
                    # Try direct endpoint re-attach ONLY if there are no incident arcs and ALL incident segments
                    # on this layer are unlocked single-endpoint segments
                    can_direct = (
                        not inc_arcs
                        and bool(inc_list)
                        and all((not sr["locked"]) and (kind in ("start", "end")) for sr, kind in inc_list)
                    )
                    if can_direct:
                        for sr, kind in inc_list:
                            other_pt = (sr["x2"], sr["y2"]) if kind == "start" else (sr["x1"], sr["y1"])
                            shifted = LineString([other_pt, (nx, ny)])
                            if not _segment_is_clean(shifted, sr["width"], lyr, v_net, ignore_seg_ids={sr["id"]}, ignore_via_id=vr["id"]):
                                can_direct = False
                                break
                    if can_direct:
                        for sr, kind in inc_list:
                            reattach_plan.append((sr, kind))
                    else:
                        bw = _neck_width_for_layer(lyr)
                        bline = LineString([(vx, vy), (nx, ny)])
                        if _segment_is_clean(bline, bw, lyr, v_net, ignore_via_id=vr["id"]):
                            bridge_plan.append(((vx, vy), (nx, ny), bw, lyr))
                            used_bridge = True
                        else:
                            other_ok = False
                            break
                if not other_ok:
                    continue

                # 10. Explicit post-move copper connectivity proof across segments, arcs, pads, and zones
                planned_by_lyr: dict[str, list[tuple[tuple[float, float], tuple[float, float]]]] = defaultdict(list)
                for pa, pb, _pw, plyr_p in neck_plan + bridge_plan:
                    planned_by_lyr[plyr_p].append((pa, pb))
                reattached_ids = {sr["id"] for sr, _k in reattach_plan}
                conn_ok = True
                for plyr in pad_layers_needed:
                    anc = pad_anchor_by_layer[plyr]
                    if not any(
                        math.hypot(pa[0] - anc[0], pa[1] - anc[1]) <= 0.025 and math.hypot(pb[0] - nx, pb[1] - ny) <= 0.025
                        for pa, pb in planned_by_lyr.get(plyr, ())
                    ):
                        conn_ok = False
                        break
                if conn_ok:
                    for lyr, inc_list in incident_by_layer.items():
                        if not inc_list:
                            continue
                        if all(sr["id"] in reattached_ids for sr, _k in inc_list):
                            continue
                        if not any(
                            math.hypot(pa[0] - vx, pa[1] - vy) <= 0.025 and math.hypot(pb[0] - nx, pb[1] - ny) <= 0.025
                            for pa, pb in planned_by_lyr.get(lyr, ())
                        ):
                            conn_ok = False
                            break
                if conn_ok:
                    for lyr, inc_arcs in incident_arcs_by_layer.items():
                        if not inc_arcs:
                            continue
                        if not any(
                            math.hypot(pa[0] - vx, pa[1] - vy) <= 0.025 and math.hypot(pb[0] - nx, pb[1] - ny) <= 0.025
                            for pa, pb in planned_by_lyr.get(lyr, ())
                        ):
                            conn_ok = False
                            break
                if not conn_ok:
                    continue

                # Score candidate: prefer annular-clear off-pad > direct re-attach > octilinear > shortest move
                score = (
                    0 if annular_clear_all else 1,
                    0 if not used_bridge else 1,
                    0 if is_oct else 1,
                    round(r, 4),
                )
                if best_cand is None or score < best_cand[0]:
                    best_cand = (
                        score,
                        {
                            "nx": nx,
                            "ny": ny,
                            "dist_mm": round(r, 4),
                            "annular_clear": annular_clear_all,
                            "neck_plan": neck_plan,
                            "reattach_plan": reattach_plan,
                            "bridge_plan": bridge_plan,
                        },
                    )
                    # Early exit once we find a clean annular-clear direct octilinear spot at minimum radius
                    if score[0] == 0 and score[1] == 0 and score[2] == 0 and r <= d_exit + 0.70:
                        break
            if best_cand is not None and best_cand[0][0] == 0 and best_cand[0][1] == 0 and best_cand[0][2] == 0 and best_cand[0][3] <= 0.85:
                break

        if best_cand is None:
            unrepaired_vias.append(
                {
                    "via_xy": [round(vx, 4), round(vy, 4)],
                    "net": v_net,
                    "pads": [sp["pad_key"] for sp in hit_pads[:3]],
                    "reason": "no_drc_clean_offpad_candidate",
                }
            )
            continue

        chosen = best_cand[1]
        nx, ny = chosen["nx"], chosen["ny"]

        # Commit move to live records so subsequent VIPPOs respect this moved via & its new segments!
        vr["vx"] = nx
        vr["vy"] = ny
        vr["moved"] = True

        for sr, kind in chosen["reattach_plan"]:
            if kind == "start":
                sr["x1"], sr["y1"] = nx, ny
            else:
                sr["x2"], sr["y2"] = nx, ny
            sr["line"] = LineString([(sr["x1"], sr["y1"]), (sr["x2"], sr["y2"])])
            sr["bounds"] = sr["line"].bounds
            sr["modified"] = True

        for seg_idx, (pa, pb, sw, slyr) in enumerate(chosen["neck_plan"] + chosen["bridge_plan"]):
            if math.hypot(pb[0] - pa[0], pb[1] - pa[1]) < 1e-5:
                continue
            uid = _deterministic_uuid(f"vippo-nudge:{v_net}:{slyr}:{vr['id']}:{seg_idx}:{pa[0]:.4f},{pa[1]:.4f}:{pb[0]:.4f},{pb[1]:.4f}")
            seg_sexpr = _format_segment_sexpr(pa[0], pa[1], pb[0], pb[1], sw, slyr, vr["net_tok"], uid, locked=False)
            new_seg_lines.append(seg_sexpr)
            new_ls = LineString([pa, pb])
            new_sr = {
                "id": len(seg_records),
                "span_idx": -1,
                "s": -1,
                "e": -1,
                "raw": seg_sexpr,
                "x1": pa[0],
                "y1": pa[1],
                "x2": pb[0],
                "y2": pb[1],
                "width": sw,
                "layer": slyr,
                "net": v_net,
                "net_tok": vr["net_tok"],
                "locked": False,
                "line": new_ls,
                "bounds": new_ls.bounds,
                "modified": False,
            }
            seg_records.append(new_sr)
            segs_by_layer[slyr].append(new_sr)

        repaired_vias.append(
            {
                "old_xy": [round(vx, 4), round(vy, 4)],
                "new_xy": [nx, ny],
                "shift_mm": chosen["dist_mm"],
                "annular_clear": chosen["annular_clear"],
                "net": v_net,
                "pads": [sp["pad_key"] for sp in hit_pads[:3]],
                "necks_added": len(chosen["neck_plan"]),
                "bridges_added": len(chosen["bridge_plan"]),
                "segments_reattached": len(chosen["reattach_plan"]),
            }
        )

    # Apply surgical span replacements for moved vias and re-attached segments
    replacements: list[tuple[int, int, str]] = []
    for vr in via_records:
        if not vr["moved"]:
            continue
        new_raw = re.sub(
            r"\(at\s+[-+0-9.eE]+\s+[-+0-9.eE]+",
            f"(at {_fmt_num(vr['vx'])} {_fmt_num(vr['vy'])}",
            vr["raw"],
            count=1,
        )
        replacements.append((vr["s"], vr["e"], new_raw))

    for sr in seg_records:
        if not sr["modified"] or sr["s"] < 0:
            continue
        new_raw = re.sub(
            r"\(start\s+[-+0-9.eE]+\s+[-+0-9.eE]+",
            f"(start {_fmt_num(sr['x1'])} {_fmt_num(sr['y1'])}",
            sr["raw"],
            count=1,
        )
        new_raw = re.sub(
            r"\(end\s+[-+0-9.eE]+\s+[-+0-9.eE]+",
            f"(end {_fmt_num(sr['x2'])} {_fmt_num(sr['y2'])}",
            new_raw,
            count=1,
        )
        replacements.append((sr["s"], sr["e"], new_raw))

    out_text = pcb_text
    for s, e, new_raw in sorted(replacements, key=lambda x: x[0], reverse=True):
        out_text = out_text[:s] + new_raw + out_text[e:]
    if new_seg_lines:
        out_text = _insert_primitives_into_pcb(out_text, new_seg_lines)

    # Independent verification of exact remaining VIPPO contacts on repaired PCB text
    with tempfile.NamedTemporaryFile(mode="w", suffix=".kicad_pcb", encoding="utf-8", delete=True) as tf_ver:
        tf_ver.write(out_text)
        tf_ver.flush()
        ver = extract_vippo_contacts(Path(tf_ver.name))
    if ver.get("ok"):
        ver_contacts = ver.get("vippo_contacts") or []
        if baseline_entries:
            def _contact_in_baseline(c_item: list[Any]) -> bool:
                cx_mm = float(c_item[0]) / 1_000_000.0
                cy_mm = float(c_item[1]) / 1_000_000.0
                c_pk = str(c_item[2]).strip() if len(c_item) >= 3 else ""
                c_rn = _norm_pad_ref_num(c_pk)
                c_lyr = str(c_item[3]).strip() if len(c_item) >= 4 else ""
                for bx, by, b_pk, b_rn, b_lyr in baseline_entries:
                    if math.hypot(cx_mm - bx, cy_mm - by) > 0.025:
                        continue
                    if b_lyr is not None and c_lyr and b_lyr != c_lyr:
                        continue
                    if b_pk is not None and b_pk == c_pk:
                        return True
                    if b_rn is not None and c_rn is not None and b_rn == c_rn:
                        return True
                    if b_pk is None and b_rn is None:
                        return True
                return False

            remaining_cnt = sum(1 for c in ver_contacts if not _contact_in_baseline(c))
        else:
            remaining_cnt = int(ver.get("vippo_count", len(unrepaired_vias)))
    else:
        remaining_cnt = len(unrepaired_vias)

    return {
        "ok": bool(ver.get("ok", True)),
        "pcb_text": out_text,
        "vippos_detected": len(vippo_vias),
        "vippos_repaired": len(repaired_vias),
        "vippos_remaining": remaining_cnt,
        "baseline_vippos_preserved": baseline_vippos_preserved,
        "repaired_vias": repaired_vias,
        "unrepaired_vias": unrepaired_vias,
    }


def fanout_unconnected_zone_pads(
    pcb_text: str,
    unconnected_pad_coords: list[tuple[str, float, float]],
    *,
    clearance_mm: float = 0.20,
    search_radii_mm: tuple[float, ...] = (0.45, 0.65, 0.85, 1.10, 1.40, 1.80, 2.20),
    rules: dict[str, float] | None = None,
    allowed_layers: list[str] | None = None,
) -> dict[str, Any]:
    """Drop DRC-clean off-pad plane-stitch vias + necks for unconnected SMD pads on zone nets.

    Used when `--soft-zones` bulk routing cleanly routes all signal nets across outer layers,
    splitting outer copper pours and leaving SMD pads of a plane/zone net (e.g. GND, PWR)
    isolated from their inner plane zone. Strictly enforces zero-VIPPO, full foreign clearance,
    hole-to-hole clearance, keepouts, board outline, and zone containment.
    """
    if not unconnected_pad_coords:
        return {
            "ok": True,
            "pcb_text": pcb_text,
            "pads_targeted": 0,
            "vias_added": 0,
            "pads_fanned": 0,
            "pads_failed": 0,
        }

    emir = _load_em_geometry_ir()
    tree = _parse_kicad_sexpr(emir, pcb_text)
    root = next((n for n in tree if isinstance(n, list) and n and n[0] == "kicad_pcb"), None)
    if root is None:
        return {
            "ok": False,
            "error": "Missing (kicad_pcb ...) root",
            "pcb_text": pcb_text,
            "pads_targeted": 0,
            "vias_added": 0,
            "pads_fanned": 0,
            "pads_failed": 0,
        }

    with tempfile.NamedTemporaryFile(mode="w", suffix=".kicad_pcb", encoding="utf-8", delete=True) as tf:
        tf.write(pcb_text)
        tf.flush()
        tmp_path = Path(tf.name)
        ir = _extract_board_ir_safe(emir, tmp_path)
        base_rules = dict(rules) if isinstance(rules, dict) else _extract_design_rules(tmp_path)

    eff_clr = max(float(clearance_mm), float(base_rules.get("clearance_mm", 0.15)))
    edge_clr = float(base_rules.get("edge_clearance_mm", 0.30))
    hole_to_hole = float(base_rules.get("min_hole_to_hole_mm", 0.25))
    hole_clr = max(float(base_rules.get("min_hole_clearance_mm", 0.20)), eff_clr)
    v_size = float(base_rules.get("via_dia_mm", 0.50))
    v_drill = float(base_rules.get("via_drill_mm", 0.25))
    v_half_s = 0.5 * v_size
    v_half_d = 0.5 * v_drill
    neck_w = max(0.20, min(0.30, float(base_rules.get("track_width_mm", 0.20))))

    board_cu_layers: list[str] = []
    lyrs_node = _find_child(root, "layers")
    if lyrs_node:
        for ch in lyrs_node[1:]:
            if isinstance(ch, list) and len(ch) >= 2 and str(ch[1]).endswith(".Cu"):
                board_cu_layers.append(str(ch[1]))
    if not board_cu_layers:
        board_cu_layers = ["F.Cu", "B.Cu"]

    id_to_net, net_to_id = _parse_net_table(root)
    exact_pads = _extract_exact_pads_from_root(root, board_cu_layers, emir)
    keepouts = _extract_keepouts(root, board_cu_layers)
    zone_polys_by_nl = _extract_copper_zones_from_root(root, board_cu_layers, id_to_net)
    board_outline = ir.board_outline if (ir.board_outline is not None and not ir.board_outline.is_empty) else None
    allowed_set = set(allowed_layers) if allowed_layers else None

    smd_pads: list[dict[str, Any]] = []
    pads_by_layer: dict[str, list[dict[str, Any]]] = defaultdict(list)
    tht_drill_items: list[tuple[Any, tuple[float, float, float, float]]] = []
    npth_drill_items: list[tuple[Any, tuple[float, float, float, float]]] = []

    for ep in exact_pads:
        poly = ep.get("polygon")
        if poly is None or poly.is_empty:
            continue
        ep_rec = {
            "ref": str(ep.get("ref") or ""),
            "pin": str(ep.get("pin") or ""),
            "pad_id": str(ep.get("pad_id") or ""),
            "pad_key": ep["pad_key"],
            "net": ep["net"],
            "pad_type": ep["pad_type"],
            "layers": set(ep["layers"]),
            "x_mm": float(ep["x_mm"]),
            "y_mm": float(ep["y_mm"]),
            "polygon": poly,
            "bounds": poly.bounds,
        }
        if ep["pad_type"] == "smd":
            smd_pads.append(ep_rec)
        for lyr in ep_rec["layers"]:
            pads_by_layer[lyr].append(ep_rec)

    for dr in getattr(ir, "drills", []):
        dg = _drill_geom_exact(dr.x_mm, dr.y_mm, dr.drill_mm, dr.drill_y_mm, dr.rot_deg)
        if dr.plated:
            tht_drill_items.append((dg, dg.bounds))
        else:
            npth_drill_items.append((dg, dg.bounds))

    arcs_by_layer: dict[str, list[tuple[LineString, tuple[float, float, float, float], float, str]]] = defaultdict(list)
    for arc in getattr(ir, "arcs", []):
        pts = getattr(arc, "points", None)
        if pts and len(pts) >= 2:
            ls = LineString(pts)
            arcs_by_layer[arc.layer].append((ls, ls.bounds, max(float(arc.width_mm), 0.10), arc.net))
    if not arcs_by_layer:
        for seg_ir in getattr(ir, "segments", []):
            if getattr(seg_ir, "is_arc", False):
                pts = getattr(seg_ir, "polyline", None)
                if pts and len(pts) >= 2:
                    ls = LineString(pts)
                    arcs_by_layer[seg_ir.layer].append((ls, ls.bounds, max(float(seg_ir.width_mm), 0.10), seg_ir.net))

    ko_vias_by_layer: dict[str, list[tuple[Polygon, tuple[float, float, float, float]]]] = defaultdict(list)
    ko_tracks_by_layer: dict[str, list[tuple[Polygon, tuple[float, float, float, float]]]] = defaultdict(list)
    for ko in keepouts:
        kb = ko.polygon.bounds
        for lyr in ko.layers:
            if ko.no_vias:
                ko_vias_by_layer[lyr].append((ko.polygon, kb))
            if ko.no_tracks:
                ko_tracks_by_layer[lyr].append((ko.polygon, kb))

    via_records: list[dict[str, Any]] = []
    for via in getattr(ir, "vias", []):
        via_records.append(
            {
                "vx": float(via.x_mm),
                "vy": float(via.y_mm),
                "size": float(via.size_mm),
                "drill": float(via.drill_mm),
                "layers": set(via.span_layers),
                "net": str(via.net or ""),
            }
        )

    segs_by_layer: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for seg in getattr(ir, "segments", []):
        ls = seg.centerline()
        segs_by_layer[seg.layer].append(
            {
                "line": ls,
                "bounds": ls.bounds,
                "width": float(seg.width_mm),
                "net": str(seg.net or ""),
            }
        )

    # Match each unconnected (net, x, y) coordinate to its SMD pad
    matched_pads: list[dict[str, Any]] = []
    seen_pad_keys: set[str] = set()
    for unet, ux, uy in unconnected_pad_coords:
        best_sp: dict[str, Any] | None = None
        best_d = 1.0
        for sp in smd_pads:
            if not _net_matches(sp["net"], unet):
                continue
            d = math.hypot(sp["x_mm"] - ux, sp["y_mm"] - uy)
            if d < best_d:
                best_d = d
                best_sp = sp
        if best_sp is not None and best_sp["pad_key"] not in seen_pad_keys:
            seen_pad_keys.add(best_sp["pad_key"])
            matched_pads.append(best_sp)

    if not matched_pads:
        return {
            "ok": True,
            "pcb_text": pcb_text,
            "pads_targeted": 0,
            "vias_added": 0,
            "pads_fanned": 0,
            "pads_failed": 0,
        }

    def _neck_clean(line: LineString, lyr: str, net: str) -> bool:
        if line.length < 1e-6:
            return True
        half_w = 0.5 * neck_w
        if board_outline is not None:
            ins = board_outline.buffer(-(edge_clr + half_w + 0.005))
            if not ins.is_empty and not ins.covers(line):
                return False
        lx0, ly0, lx1, ly1 = line.bounds
        for kpoly, (kx0, ky0, kx1, ky1) in ko_tracks_by_layer.get(lyr, []):
            if lx1 + half_w + 0.02 < kx0 or lx0 - half_w - 0.02 > kx1 or ly1 + half_w + 0.02 < ky0 or ly0 - half_w - 0.02 > ky1:
                continue
            if kpoly.distance(line) < half_w + 0.01:
                return False
        pm = half_w + eff_clr + 0.05
        for pd in pads_by_layer.get(lyr, []):
            if _net_matches(pd["net"], net):
                continue
            px0, py0, px1, py1 = pd["bounds"]
            if lx1 + pm < px0 or lx0 - pm > px1 or ly1 + pm < py0 or ly0 - pm > py1:
                continue
            if pd["polygon"].distance(line) < half_w + eff_clr + 0.008:
                return False
        for dg, (dx0, dy0, dx1, dy1) in npth_drill_items:
            m_dr = half_w + hole_clr + 0.05
            if lx1 + m_dr < dx0 or lx0 - m_dr > dx1 or ly1 + m_dr < dy0 or ly0 - m_dr > dy1:
                continue
            if dg.distance(line) < half_w + hole_clr + 0.008:
                return False
        for ov in via_records:
            if lyr not in ov["layers"] or _net_matches(ov["net"], net):
                continue
            req = half_w + 0.5 * ov["size"] + eff_clr + 0.008
            if ov["vx"] < lx0 - req - 0.05 or ov["vx"] > lx1 + req + 0.05 or ov["vy"] < ly0 - req - 0.05 or ov["vy"] > ly1 + req + 0.05:
                continue
            if line.distance(Point(ov["vx"], ov["vy"])) < req:
                return False
        for sr in segs_by_layer.get(lyr, []):
            if _net_matches(sr["net"], net):
                continue
            req = half_w + 0.5 * sr["width"] + eff_clr + 0.008
            sx0, sy0, sx1, sy1 = sr["bounds"]
            if lx1 + req < sx0 or lx0 - req > sx1 or ly1 + req < sy0 or ly0 - req > sy1:
                continue
            if line.distance(sr["line"]) < req:
                return False
        for als, (ax0, ay0, ax1, ay1), aw, anet in arcs_by_layer.get(lyr, []):
            if _net_matches(anet, net):
                continue
            req = half_w + 0.5 * aw + eff_clr + 0.008
            if lx1 + req < ax0 or lx0 - req > ax1 or ly1 + req < ay0 or ly0 - req > ay1:
                continue
            if line.distance(als) < req:
                return False
        return True

    dir_angles_deg = (
        0.0, 90.0, 180.0, 270.0,
        45.0, 135.0, 225.0, 315.0,
        22.5, 67.5, 112.5, 157.5, 202.5, 247.5, 292.5, 337.5,
    )
    dir_vecs = [(math.cos(math.radians(a)), math.sin(math.radians(a)), idx < 8) for idx, a in enumerate(dir_angles_deg)]
    via_inset_board = (
        board_outline.buffer(-(edge_clr + v_half_s + 0.008))
        if board_outline is not None
        else None
    )
    via_span = (board_cu_layers[0], board_cu_layers[-1])
    v_lyrs = set(board_cu_layers)

    emitted_lines: list[str] = []
    pads_fanned = 0
    pads_failed = 0

    for sp in matched_pads:
        pnet = sp["net"]
        pnet_norm = pnet.strip().lstrip("/")
        pad_lyrs = sorted(sp["layers"] & {"F.Cu", "B.Cu"})
        if not pad_lyrs:
            pads_failed += 1
            continue
        plyr = pad_lyrs[0]
        if allowed_set is not None and plyr not in allowed_set:
            pads_failed += 1
            continue

        # Target zone polygons on OTHER layers (prefer inner planes first, then opposite outer layer)
        target_zones: list[Polygon] = []
        for lyr in board_cu_layers:
            if lyr == plyr:
                continue
            if lyr not in ("F.Cu", "B.Cu"):
                target_zones.extend(zone_polys_by_nl.get((pnet_norm, lyr), []))
        for lyr in ("F.Cu", "B.Cu"):
            if lyr != plyr:
                target_zones.extend(zone_polys_by_nl.get((pnet_norm, lyr), []))
        if not target_zones:
            pads_failed += 1
            continue

        px, py = sp["x_mm"], sp["y_mm"]
        pad_poly = sp["polygon"]
        best_cand: tuple[tuple[int, int, float], tuple[float, float, list[tuple[tuple[float, float], tuple[float, float]]]]] | None = None
        seen_cands: set[tuple[int, int]] = set()

        for dx, dy, is_oct in dir_vecs:
            d_exit = 0.0
            ray = LineString([(px, py), (px + 15.0 * dx, py + 15.0 * dy)])
            inter = ray.intersection(pad_poly)
            if not inter.is_empty:
                b = inter.bounds
                corners = [(b[0], b[1]), (b[2], b[1]), (b[2], b[3]), (b[0], b[3])]
                d_exit = max(max(0.0, (cx - px) * dx + (cy - py) * dy) for cx, cy in corners)

            radii_try: list[float] = []
            min_r = d_exit + v_half_d + 0.055
            for off in (v_half_s + 0.06, v_half_s + 0.18, *search_radii_mm):
                cand_r = d_exit + float(off)
                if cand_r >= min_r:
                    radii_try.append(cand_r)
            radii_clean: list[float] = []
            for r in sorted(radii_try):
                if not radii_clean or r - radii_clean[-1] >= 0.025:
                    radii_clean.append(r)

            for r in radii_clean:
                nx = round(px + r * dx, 4)
                ny = round(py + r * dy, 4)
                qkey = (int(round(nx * 200)), int(round(ny * 200)))
                if qkey in seen_cands:
                    continue
                seen_cands.add(qkey)
                npt = Point(nx, ny)

                if via_inset_board is not None and not via_inset_board.is_empty and not via_inset_board.covers(npt):
                    continue
                if not any(zp.contains(npt) for zp in target_zones):
                    continue

                ko_hit = False
                for lyr in v_lyrs:
                    for kpoly, (kx0, ky0, kx1, ky1) in ko_vias_by_layer.get(lyr, []):
                        if nx + v_half_s + 0.02 < kx0 or nx - v_half_s - 0.02 > kx1 or ny + v_half_s + 0.02 < ky0 or ny - v_half_s - 0.02 > ky1:
                            continue
                        if kpoly.distance(npt) < v_half_s + 0.01:
                            ko_hit = True
                            break
                    if ko_hit:
                        break
                if ko_hit:
                    continue

                pad_bad = False
                annular_clear = True
                pad_req_f = max(v_half_s + eff_clr + 0.01, v_half_d + hole_clr + 0.01)
                for lyr in v_lyrs:
                    for pd in pads_by_layer.get(lyr, []):
                        px0, py0, px1, py1 = pd["bounds"]
                        if nx + pad_req_f + 0.05 < px0 or nx - pad_req_f - 0.05 > px1 or ny + pad_req_f + 0.05 < py0 or ny - pad_req_f - 0.05 > py1:
                            continue
                        dp = pd["polygon"].distance(npt)
                        if pd["pad_type"] == "smd":
                            if _net_matches(pd["net"], pnet):
                                if dp < v_half_d + 0.045:
                                    pad_bad = True
                                    break
                                if dp < v_half_s + 0.02:
                                    annular_clear = False
                            else:
                                if dp < pad_req_f:
                                    pad_bad = True
                                    break
                        else:
                            if not _net_matches(pd["net"], pnet) and dp < pad_req_f:
                                pad_bad = True
                                break
                    if pad_bad:
                        break
                if pad_bad:
                    continue

                drill_bad = False
                req_h2h = v_half_d + hole_to_hole + 0.01
                for dg, (dx0, dy0, dx1, dy1) in tht_drill_items:
                    if nx + req_h2h + 0.05 < dx0 or nx - req_h2h - 0.05 > dx1 or ny + req_h2h + 0.05 < dy0 or ny - req_h2h - 0.05 > dy1:
                        continue
                    if dg.distance(npt) < req_h2h:
                        drill_bad = True
                        break
                if drill_bad:
                    continue
                req_npth = max(req_h2h, v_half_s + hole_clr + 0.01)
                for dg, (dx0, dy0, dx1, dy1) in npth_drill_items:
                    if nx + req_npth + 0.05 < dx0 or nx - req_npth - 0.05 > dx1 or ny + req_npth + 0.05 < dy0 or ny - req_npth - 0.05 > dy1:
                        continue
                    if dg.distance(npt) < req_npth:
                        drill_bad = True
                        break
                if drill_bad:
                    continue

                via_bad = False
                for ov in via_records:
                    d_cc = math.hypot(nx - ov["vx"], ny - ov["vy"])
                    if d_cc < v_half_d + 0.5 * ov["drill"] + hole_to_hole + 0.01:
                        via_bad = True
                        break
                    if v_lyrs & ov["layers"]:
                        if _net_matches(ov["net"], pnet):
                            if d_cc < v_half_s + 0.5 * ov["size"] + 0.04:
                                via_bad = True
                                break
                        else:
                            if d_cc < v_half_s + 0.5 * ov["size"] + eff_clr + 0.01:
                                via_bad = True
                                break
                if via_bad:
                    continue

                seg_bad = False
                for lyr in v_lyrs:
                    for sr in segs_by_layer.get(lyr, []):
                        if _net_matches(sr["net"], pnet):
                            continue
                        req = v_half_s + 0.5 * sr["width"] + eff_clr + 0.01
                        sx0, sy0, sx1, sy1 = sr["bounds"]
                        if nx + req + 0.05 < sx0 or nx - req - 0.05 > sx1 or ny + req + 0.05 < sy0 or ny - req - 0.05 > sy1:
                            continue
                        if sr["line"].distance(npt) < req:
                            seg_bad = True
                            break
                    if seg_bad:
                        break
                    for als, (ax0, ay0, ax1, ay1), aw, anet in arcs_by_layer.get(lyr, []):
                        if _net_matches(anet, pnet):
                            continue
                        req = v_half_s + 0.5 * aw + eff_clr + 0.01
                        if nx + req + 0.05 < ax0 or nx - req - 0.05 > ax1 or ny + req + 0.05 < ay0 or ny - req - 0.05 > ay1:
                            continue
                        if als.distance(npt) < req:
                            seg_bad = True
                            break
                    if seg_bad:
                        break
                if seg_bad:
                    continue

                # Straight neck check (with optional 2-segment L-bend fallback)
                neck_segs: list[tuple[tuple[float, float], tuple[float, float]]] | None = None
                if _neck_clean(LineString([(px, py), (nx, ny)]), plyr, pnet):
                    neck_segs = [((px, py), (nx, ny))]
                else:
                    for mid in ((nx, py), (px, ny)):
                        l1 = LineString([(px, py), mid])
                        l2 = LineString([mid, (nx, ny)])
                        if _neck_clean(l1, plyr, pnet) and _neck_clean(l2, plyr, pnet):
                            neck_segs = [((px, py), mid), (mid, (nx, ny))]
                            break
                if not neck_segs:
                    continue

                score = (0 if annular_clear else 1, 0 if is_oct else 1, round(r, 4))
                if best_cand is None or score < best_cand[0]:
                    best_cand = (score, (nx, ny, neck_segs))
                    if score[0] == 0 and score[1] == 0 and r <= d_exit + 0.85:
                        break
            if best_cand is not None and best_cand[0][0] == 0 and best_cand[0][1] == 0 and best_cand[0][2] <= 1.0:
                break

        if best_cand is None:
            pads_failed += 1
            continue

        nx, ny, neck_segs = best_cand[1]
        net_tok = _net_token_str(pnet, net_to_id)
        v_uid = _deterministic_uuid(f"zone-pad-fanout:via:{pnet}:{sp['pad_key']}:{nx:.4f},{ny:.4f}")
        emitted_lines.append(_format_via_sexpr(nx, ny, v_size, v_drill, via_span, net_tok, v_uid))
        via_records.append(
            {"vx": nx, "vy": ny, "size": v_size, "drill": v_drill, "layers": v_lyrs, "net": pnet}
        )
        for sidx, (pa, pb) in enumerate(neck_segs):
            if math.hypot(pb[0] - pa[0], pb[1] - pa[1]) < 1e-5:
                continue
            s_uid = _deterministic_uuid(f"zone-pad-fanout:seg:{pnet}:{sp['pad_key']}:{sidx}:{pa[0]:.4f},{pa[1]:.4f}:{pb[0]:.4f},{pb[1]:.4f}")
            emitted_lines.append(_format_segment_sexpr(pa[0], pa[1], pb[0], pb[1], neck_w, plyr, net_tok, s_uid))
            ls = LineString([pa, pb])
            segs_by_layer[plyr].append({"line": ls, "bounds": ls.bounds, "width": neck_w, "net": pnet})
        pads_fanned += 1

    out_text = _insert_primitives_into_pcb(pcb_text, emitted_lines) if emitted_lines else pcb_text
    return {
        "ok": True,
        "pcb_text": out_text,
        "pads_targeted": len(matched_pads),
        "vias_added": pads_fanned,
        "pads_fanned": pads_fanned,
        "pads_failed": pads_failed,
    }


# ---------------------------------------------------------------------------
# Algorithm G (v7.1.0): High-Current Power-Pour Pre-Router & Inductor Keepout
# ---------------------------------------------------------------------------

_HIGH_CURRENT_ZONE_RE = re.compile(
    r"(?:^|[/_\-.])(?:"
    r"VBUS\w*|VBAT\w*|PV(?:_[A-Z0-9]+|\d+)?|"
    r"SW(?:_(?!CLK|DIO|D\b|O\b)[A-Z0-9]+|\d+)?|"
    r"PHASE\w*|PH_[A-Z0-9]+|PGND\w*|"
    r"VIN(?:_[A-Z0-9]+|\d+)?|VOUT(?:_[A-Z0-9]+|\d+)?|"
    r"BAT_P\w*|BUCK_OUT\w*"
    r")(?:$|[/_\-.])",
    re.IGNORECASE,
)

_POWER_INDUCTOR_REF_RE = re.compile(r"^L\d+[A-Za-z0-9_]*$", re.IGNORECASE)

_ISO_GND_RE = re.compile(
    r"(?:^|[/_\-.])(?:"
    r"(?P<p1>ISO\d*)[_\-.]?(?:GND|RET|RETURN|COM)|"
    r"(?:GND|RET|COM)[_\-.]?(?P<p2>ISO\d*)|"
    r"(?P<p3>PRI|SEC|HV|FIELD|LINE|EARTH)[_\-.]?GND|"
    r"GND[_\-.]?(?P<p4>PRI|SEC|HV|FIELD)|"
    r"(?P<p5>ISOGND\d*)"
    r")(?:$|[/_\-.])",
    re.IGNORECASE,
)

_PRIMARY_GND_RE = re.compile(
    r"(?:^|[/_\-.])(?:GND|PGND|AGND|DGND|SGND|GND_MAIN|GND_PWR|GND_SYS|GND_REF)(?:$|[/_\-.])",
    re.IGNORECASE,
)

_MOUNTING_HOLE_REF_RE = re.compile(r"^(?:H\d+|MH\d*)[A-Za-z0-9_]*$", re.IGNORECASE)

_ANALOG_IC_NET_RE = re.compile(
    r"(?:^|[/_\-.])(?:AVDD|AVCC|AGND|VREF\w*|REFOUT|AIN\w*|IDAC\w*|RTD\w*|ADC\w*|MUX\w*|SENSE_[PN]|KELVIN\w*|ISNS\w*)(?:$|[/_\-.])",
    re.IGNORECASE,
)

_ANALOG_IC_VAL_RE = re.compile(r"(?:ADC|MUX|TMUX|ADS\d|OPA\d|INA\d|DAC\d|AFE\d|LNA\d)", re.IGNORECASE)

_KELVIN_PAIR_RES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^(?P<base>.*?(?:^|[/_\-.]))(?P<kind>SENSE_?)P$", re.IGNORECASE), "N"),
    (re.compile(r"^(?P<base>.*?(?:^|[/_\-.]))(?P<kind>FORCE_?)P$", re.IGNORECASE), "N"),
    (re.compile(r"^(?P<base>.+?)(?P<kind>_S)P$", re.IGNORECASE), "N"),
    (re.compile(r"^(?P<base>.+?)(?P<kind>_F)P$", re.IGNORECASE), "N"),
    (re.compile(r"^(?P<base>.*?KELVIN.*?)(?P<kind>_)P$", re.IGNORECASE), "N"),
    (re.compile(r"^(?P<base>.*?(?:ISNS|ISENSE|CSENSE|VSNS|VSENSE).*?)(?P<kind>_)P$", re.IGNORECASE), "N"),
)


def ipc2152_outer_track_width_mm(
    current_a: float,
    *,
    copper_oz: float = 1.0,
    temp_rise_c: float = 20.0,
) -> dict[str, float]:
    """Compute required outer-layer copper width (mm) per IPC-2221/2152.

    Formula:
        A_mil2 = (I / (k * dT^b))^(1 / c)   with k=0.048, b=0.44, c=0.725
        A_mm2  = A_mil2 * (0.0254^2)
        thickness_mm = 0.035 * copper_oz
        width_mm = A_mm2 / thickness_mm
    """
    i_a = max(0.0, float(current_a))
    oz = max(0.25, float(copper_oz))
    dt = max(1.0, float(temp_rise_c))
    k = 0.048
    b = 0.44
    c = 0.725
    thickness_mm = 0.035 * oz
    if i_a <= 0.0:
        return {
            "current_a": 0.0,
            "copper_oz": oz,
            "temp_rise_c": dt,
            "area_mil2": 0.0,
            "area_mm2": 0.0,
            "thickness_mm": round(thickness_mm, 5),
            "required_width_mm": 0.0,
        }
    area_mil2 = (i_a / (k * (dt ** b))) ** (1.0 / c)
    area_mm2 = area_mil2 * (0.0254 ** 2)
    width_mm = area_mm2 / thickness_mm
    return {
        "current_a": round(i_a, 4),
        "copper_oz": round(oz, 4),
        "temp_rise_c": round(dt, 4),
        "area_mil2": round(area_mil2, 4),
        "area_mm2": round(area_mm2, 6),
        "thickness_mm": round(thickness_mm, 5),
        "required_width_mm": round(width_mm, 4),
    }


def _load_design_intent(
    intent_path: Path | str | None,
    pcb_path: Path | None = None,
) -> tuple[dict[str, Any], Path | None]:
    """Load explicit `intent_path` or auto-discover sibling `design.intent.json`."""
    cand: Path | None = None
    if intent_path is not None:
        cand = Path(intent_path)
    elif pcb_path is not None:
        sib = Path(pcb_path).resolve().parent / "design.intent.json"
        if sib.is_file():
            cand = sib
    if cand is None or not cand.is_file():
        return {}, None
    try:
        data = json.loads(cand.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data, cand
    except Exception:
        pass
    return {}, None


def _parse_power_net_specs(
    raw_specs: dict[str, float] | list[tuple[str, float]] | list[str] | None,
) -> dict[str, float]:
    """Normalize power-net current declarations into `{net_name: amps}`."""
    out: dict[str, float] = {}
    if raw_specs is None:
        return out
    if isinstance(raw_specs, dict):
        for k, v in raw_specs.items():
            fv = _try_float(v)
            if k and fv is not None and fv > 0.0:
                out[str(k).strip()] = fv
        return out
    for item in raw_specs:
        if isinstance(item, (tuple, list)) and len(item) >= 2:
            fv = _try_float(item[1])
            if item[0] and fv is not None and fv > 0.0:
                out[str(item[0]).strip()] = fv
        elif isinstance(item, str) and ":" in item:
            net_s, amp_s = item.rsplit(":", 1)
            fv = _try_float(amp_s.strip().rstrip("Aa"))
            if net_s.strip() and fv is not None and fv > 0.0:
                out[net_s.strip()] = fv
    return out


def _extract_intent_power_nets(intent: dict[str, Any], min_current_a: float = 3.0) -> dict[str, float]:
    """Extract declared high-current nets (`>= min_current_a`) from `design.intent.json`."""
    out: dict[str, float] = {}
    if not isinstance(intent, dict):
        return out
    # Schema 1: intent["power"]["rails"] -> [{"net": ..., "peak_current_a": ...}, ...]
    pwr = intent.get("power")
    if isinstance(pwr, dict):
        for rail in pwr.get("rails") or []:
            if not isinstance(rail, dict):
                continue
            net = str(rail.get("net") or rail.get("name") or "").strip()
            if not net:
                continue
            amps = None
            for k in ("peak_current_a", "max_current_a", "current_a", "continuous_current_a", "amps"):
                fv = _try_float(rail.get(k))
                if fv is not None and fv > 0.0:
                    amps = max(amps or 0.0, fv)
            if amps is not None and amps >= min_current_a:
                out[net] = max(out.get(net, 0.0), amps)
    # Schema 2: top-level power_nets dict or list
    pn = intent.get("power_nets")
    if isinstance(pn, dict):
        for net, val in pn.items():
            fv = _try_float(val)
            if net and fv is not None and fv >= min_current_a:
                out[str(net).strip()] = max(out.get(str(net).strip(), 0.0), fv)
    elif isinstance(pn, list):
        for item in pn:
            if isinstance(item, dict):
                net = str(item.get("net") or item.get("name") or "").strip()
                fv = _try_float(item.get("current_a") or item.get("peak_current_a") or item.get("amps"))
                if net and fv is not None and fv >= min_current_a:
                    out[net] = max(out.get(net, 0.0), fv)
    return out


def _extract_intent_copper_oz(intent: dict[str, Any]) -> float | None:
    if not isinstance(intent, dict):
        return None
    fab = intent.get("fab")
    if isinstance(fab, dict):
        fv = _try_float(fab.get("copper_oz"))
        if fv is not None and fv > 0.0:
            return fv
    fv = _try_float(intent.get("copper_oz"))
    if fv is not None and fv > 0.0:
        return fv
    return None


def _resolve_board_net_name(target: str, board_nets: list[str]) -> str | None:
    if target in board_nets:
        return target
    for bn in board_nets:
        if _net_matches(bn, target):
            return bn
    return None


def _transform_fp_xy(lx: float, ly: float, fx: float, fy: float, cos_r: float, sin_r: float) -> tuple[float, float]:
    return (fx + lx * cos_r + ly * sin_r, fy - lx * sin_r + ly * cos_r)


def _find_power_inductors(
    root: list[Any],
    ir: Any,
    *,
    min_area_mm2: float = 20.0,
    clearance_mm: float = 0.25,
) -> list[dict[str, Any]]:
    """Locate power inductors (`L*` footprints with pad-span or courtyard area `>= min_area_mm2`)."""
    pads_by_ref: dict[str, list[Any]] = defaultdict(list)
    for pd in ir.pads:
        if pd.ref:
            pads_by_ref[pd.ref].append(pd)

    out: list[dict[str, Any]] = []
    for fp in _find_children(root, "footprint"):
        ref = ""
        for prop in _find_children(fp, "property"):
            if len(prop) >= 3 and str(prop[1]) == "Reference":
                ref = str(prop[2]).strip()
                break
        if not ref:
            for ft in _find_children(fp, "fp_text"):
                if len(ft) >= 3 and str(ft[1]) == "reference":
                    ref = str(ft[2]).strip()
                    break
        if not ref or not _POWER_INDUCTOR_REF_RE.match(ref):
            continue

        fp_pads = pads_by_ref.get(ref, [])
        if not fp_pads:
            continue

        fx, fy, frot = _parse_at_xy_rot(_find_child(fp, "at"))
        rad = math.radians(frot)
        cos_r, sin_r = math.cos(rad), math.sin(rad)

        lyr_n = _find_child(fp, "layer")
        fp_layer = str(lyr_n[1]) if lyr_n and len(lyr_n) >= 2 else "F.Cu"
        if fp_layer not in ("F.Cu", "B.Cu"):
            fp_layer = "B.Cu" if all("B.Cu" in pd.layers and "F.Cu" not in pd.layers for pd in fp_pads) else "F.Cu"

        # Pad-span bounding box
        pad_polys = [pd.polygon for pd in fp_pads if pd.polygon is not None and not pd.polygon.is_empty]
        if not pad_polys:
            continue
        px_min = min(g.bounds[0] for g in pad_polys)
        py_min = min(g.bounds[1] for g in pad_polys)
        px_max = max(g.bounds[2] for g in pad_polys)
        py_max = max(g.bounds[3] for g in pad_polys)
        pad_bbox = shp_box(px_min, py_min, px_max, py_max)

        # Courtyard / Fab bounding box in world coordinates
        crtyd_pts: list[tuple[float, float]] = []
        fab_pts: list[tuple[float, float]] = []
        for tag in ("fp_line", "fp_rect", "fp_poly"):
            for node in _find_children(fp, tag):
                ln = _find_child(node, "layer")
                lname = str(ln[1]) if ln and len(ln) >= 2 else ""
                if lname in ("F.CrtYd", "B.CrtYd"):
                    bucket = crtyd_pts
                elif lname in ("F.Fab", "B.Fab"):
                    bucket = fab_pts
                else:
                    continue
                if tag in ("fp_line", "fp_rect"):
                    st = _find_child(node, "start")
                    en = _find_child(node, "end")
                    if st and en and len(st) >= 3 and len(en) >= 3:
                        sx, sy = _try_float(st[1]), _try_float(st[2])
                        ex, ey = _try_float(en[1]), _try_float(en[2])
                        if None not in (sx, sy, ex, ey):
                            if tag == "fp_rect":
                                for cx, cy in ((sx, sy), (ex, sy), (ex, ey), (sx, ey)):
                                    bucket.append(_transform_fp_xy(cx, cy, fx, fy, cos_r, sin_r))
                            else:
                                bucket.append(_transform_fp_xy(sx, sy, fx, fy, cos_r, sin_r))
                                bucket.append(_transform_fp_xy(ex, ey, fx, fy, cos_r, sin_r))
                elif tag == "fp_poly":
                    pts_n = _find_child(node, "pts")
                    if pts_n:
                        for xy in _find_children(pts_n, "xy"):
                            if len(xy) >= 3:
                                cx, cy = _try_float(xy[1]), _try_float(xy[2])
                                if cx is not None and cy is not None:
                                    bucket.append(_transform_fp_xy(cx, cy, fx, fy, cos_r, sin_r))

        body_box = pad_bbox
        for pts_list in (crtyd_pts, fab_pts):
            if len(pts_list) >= 2:
                xs = [p[0] for p in pts_list]
                ys = [p[1] for p in pts_list]
                cand_box = shp_box(min(xs), min(ys), max(xs), max(ys))
                if cand_box.area > body_box.area:
                    body_box = cand_box

        area_mm2 = max(body_box.area, pad_bbox.area)
        if area_mm2 < min_area_mm2:
            continue

        # Interior box for trace-under-inductor check (inset slightly to ignore tangent exterior traces)
        bx0, by0, bx1, by1 = body_box.bounds
        inset = min(0.15, 0.05 * min(bx1 - bx0, by1 - by0))
        interior_box = shp_box(bx0 + inset, by0 + inset, bx1 - inset, by1 - inset)

        # Keepout polygon under inductor body excluding the inductor's own pads (+ clearance) so power leads can attach cleanly
        pad_union_buf = _safe_union([p.buffer(max(0.15, clearance_mm)) for p in pad_polys])
        ko_raw = body_box.difference(pad_union_buf)
        ko_polys = _clean_polygons(ko_raw)
        if ko_polys:
            ko_poly = max(ko_polys, key=lambda g: g.area)
            if ko_poly.area < 1.0:
                ko_poly = interior_box
        else:
            ko_poly = interior_box

        own_nets = sorted({pd.net for pd in fp_pads if pd.net})
        out.append(
            {
                "ref": ref,
                "layer": fp_layer,
                "own_nets": own_nets,
                "own_nets_norm": {n.strip().lstrip("/") for n in own_nets},
                "pad_count": len(fp_pads),
                "pad_bbox": pad_bbox,
                "body_box": body_box,
                "interior_box": interior_box,
                "keepout_poly": ko_poly,
                "area_mm2": round(area_mm2, 3),
            }
        )
    out.sort(key=lambda d: d["ref"])
    return out


def _polygon_to_kicad_pts(poly: Polygon, *, simplify_tol: float = 0.02) -> list[tuple[float, float]]:
    simp = poly.simplify(simplify_tol, preserve_topology=True) if simplify_tol > 0 else poly
    cleaned = _clean_polygons(simp)
    use_poly = max(cleaned, key=lambda g: g.area) if cleaned else poly
    coords = list(use_poly.exterior.coords)
    if len(coords) >= 2 and abs(coords[0][0] - coords[-1][0]) < 1e-6 and abs(coords[0][1] - coords[-1][1]) < 1e-6:
        coords = coords[:-1]
    return [(float(x), float(y)) for x, y in coords]


_HIGH_PRIO_POWER_RAIL_RE = re.compile(
    r"(?:^|[/_\-.])(?:VIN|VBUS|VOUT|SW|PHASE|VBAT|VSYS|PVIN|PVDD)(?:$|[/_\-.0-9])",
    re.IGNORECASE,
)
_PGND_POUR_NET_RE = re.compile(
    r"(?:^|[/_\-.])(?:PGND|PWR_?GND)(?:$|[/_\-.0-9])",
    re.IGNORECASE,
)
_OTHER_GND_POUR_NET_RE = re.compile(
    r"(?:^|[/_\-.])(?:GND|AGND|DGND|SGND|EGND|CHASSIS)(?:$|[/_\-.0-9])",
    re.IGNORECASE,
)


def _power_pour_priority(net_name: str, amps: float) -> int:
    """Deterministic zone priority so high-current power pours never lose to base ground fills (0/1)."""
    norm = net_name.strip().lstrip("/")
    if _PGND_POUR_NET_RE.search(norm):
        return 3
    if _HIGH_PRIO_POWER_RAIL_RE.search(norm):
        return 4
    if _OTHER_GND_POUR_NET_RE.search(norm):
        return 2
    return 4 if amps >= 3.0 else 2


def _remove_zones_for_net_layers(
    pcb_text: str,
    target_net_layers: set[tuple[str, str]],
    id_to_net: dict[int, str],
    board_cu_layers: list[str],
) -> tuple[str, list[dict[str, Any]]]:
    """Remove existing non-keepout copper `(zone ...)` blocks matching `(net_norm, layer)`."""
    if not target_net_layers:
        return pcb_text, []
    spans = _extract_top_level_spans(pcb_text)
    delete_spans: list[tuple[int, int]] = []
    removed: list[dict[str, Any]] = []
    for tag, s, e, raw in spans:
        if tag != "zone" or "(keepout" in raw:
            continue
        m_nname = re.search(r'\(net_name\s+"([^"]*)"\)', raw)
        z_net = m_nname.group(1).strip() if m_nname else ""
        if not z_net:
            m_nid = re.search(r"\(net\s+(\d+)\)", raw)
            if m_nid:
                try:
                    z_net = id_to_net.get(int(m_nid.group(1)), "")
                except ValueError:
                    z_net = ""
        if not z_net:
            continue
        z_norm = z_net.strip().lstrip("/")
        raw_lyrs: list[str] = []
        m_lyr = re.search(r'\(layer\s+"([^"]+)"\)', raw)
        if m_lyr:
            raw_lyrs = [m_lyr.group(1)]
        else:
            m_lyrs = re.search(r"\(layers\s+([^)]+)\)", raw)
            if m_lyrs:
                raw_lyrs = [tok.strip().strip('"') for tok in m_lyrs.group(1).split() if tok.strip()]
        decl_lyrs = sorted(_expand_zone_layers(raw_lyrs, board_cu_layers))
        if not decl_lyrs:
            continue
        if any((z_norm, lyr) in target_net_layers for lyr in decl_lyrs):
            delete_spans.append((s, e))
            m_name = re.search(r'\(name\s+"([^"]*)"\)', raw)
            removed.append(
                {
                    "net": z_net,
                    "layers": decl_lyrs,
                    "name": m_name.group(1) if m_name else "",
                }
            )
    if not delete_spans:
        return pcb_text, []
    return _apply_span_deletions(pcb_text, delete_spans), removed


def _format_power_zone_sexpr(
    net_id: int,
    net_name: str,
    layer: str,
    poly: Polygon,
    *,
    clearance_mm: float = 0.25,
    name: str = "",
    uid: str = "",
    priority: int = 2,
    solid_pads: bool = False,
) -> str:
    pts = _polygon_to_kicad_pts(poly)
    pts_str = " ".join(f"(xy {_fmt_num(x)} {_fmt_num(y)})" for x, y in pts)
    esc_net = net_name.replace("\\", "\\\\").replace('"', '\\"')
    esc_name = (name or f"pwr_pour_{net_name.strip().lstrip('/')}_{layer}").replace("\\", "\\\\").replace('"', '\\"')
    uid_s = uid or _deterministic_uuid(f"pwr_zone:{net_name}:{layer}:{pts_str}")
    if solid_pads:
        connect_line = f'    (connect_pads yes (clearance {_fmt_num(clearance_mm)}))\n'
        fill_line = '    (fill yes)\n'
    else:
        connect_line = f'    (connect_pads (clearance {_fmt_num(clearance_mm)}))\n'
        fill_line = '    (fill yes (thermal_gap 0.3) (thermal_bridge_width 0.5))\n'
    return (
        f'  (zone (net {net_id}) (net_name "{esc_net}") (layer "{layer}") (name "{esc_name}") (uuid "{uid_s}")\n'
        f'    (hatch edge 0.5)\n'
        f'    (priority {int(priority)})\n'
        f'{connect_line}'
        f'    (min_thickness 0.25)\n'
        f'    (filled_areas_thickness no)\n'
        f'{fill_line}'
        f'    (polygon\n'
        f'      (pts {pts_str})\n'
        f'    )\n'
        f'  )'
    )


def _format_keepout_zone_sexpr(
    layer: str,
    poly: Polygon,
    *,
    name: str = "",
    uid: str = "",
) -> str:
    pts = _polygon_to_kicad_pts(poly)
    pts_str = " ".join(f"(xy {_fmt_num(x)} {_fmt_num(y)})" for x, y in pts)
    esc_name = (name or f"inductor_keepout_{layer}").replace("\\", "\\\\").replace('"', '\\"')
    uid_s = uid or _deterministic_uuid(f"ind_ko:{esc_name}:{layer}:{pts_str}")
    return (
        f'  (zone (net 0) (net_name "") (layer "{layer}") (name "{esc_name}") (uuid "{uid_s}")\n'
        f'    (hatch edge 0.5)\n'
        f'    (keepout (tracks not_allowed) (vias not_allowed) (pads allowed) (copperpour allowed) (footprints allowed))\n'
        f'    (polygon\n'
        f'      (pts {pts_str})\n'
        f'    )\n'
        f'  )'
    )


def _extract_zone_filled_polygons(
    root: list[Any],
    board_cu_layers: list[str],
    id_to_net: dict[int, str],
    net_to_id: dict[str, int],
) -> list[dict[str, Any]]:
    """Extract all non-keepout copper zones with both outline polygon and per-layer filled polygons."""
    zones_out: list[dict[str, Any]] = []
    for z_idx, zn in enumerate(_find_children(root, "zone")):
        if _find_child(zn, "keepout") is not None:
            continue
        nn_name = _find_child(zn, "net_name")
        if nn_name and len(nn_name) >= 2 and str(nn_name[1]).strip():
            z_net = str(nn_name[1]).strip()
        else:
            z_net, _ = _parse_node_net_info(zn, id_to_net, net_to_id)
        if not z_net:
            continue

        raw_lyrs: list[str] = []
        ln = _find_child(zn, "layer")
        if ln and len(ln) >= 2:
            raw_lyrs = [str(ln[1])]
        else:
            lsn = _find_child(zn, "layers")
            if lsn:
                raw_lyrs = [str(x) for x in lsn[1:]]
        declared_lyrs = sorted(_expand_zone_layers(raw_lyrs, board_cu_layers))
        if raw_lyrs and not declared_lyrs:
            continue

        outline_poly: Polygon | None = None
        poly_n = _find_child(zn, "polygon")
        pts_n = _find_child(poly_n, "pts") if poly_n else None
        if pts_n:
            coords = [
                (cx, cy)
                for xy in _find_children(pts_n, "xy")
                if len(xy) >= 3
                for cx, cy in [(_try_float(xy[1]), _try_float(xy[2]))]
                if cx is not None and cy is not None
            ]
            if len(coords) >= 3:
                cleaned = _clean_polygons(Polygon(coords))
                if cleaned:
                    outline_poly = max(cleaned, key=lambda g: g.area)

        filled_by_layer: dict[str, list[Polygon]] = defaultdict(list)
        for fp_n in _find_children(zn, "filled_polygon"):
            fp_ln = _find_child(fp_n, "layer")
            fl = str(fp_ln[1]) if fp_ln and len(fp_ln) >= 2 else (declared_lyrs[0] if len(declared_lyrs) == 1 else "F.Cu")
            fpts = _find_child(fp_n, "pts")
            if not fpts:
                continue
            fcoords = [
                (cx, cy)
                for xy in _find_children(fpts, "xy")
                if len(xy) >= 3
                for cx, cy in [(_try_float(xy[1]), _try_float(xy[2]))]
                if cx is not None and cy is not None
            ]
            if len(fcoords) >= 3:
                for p in _clean_polygons(Polygon(fcoords)):
                    filled_by_layer[fl].append(p)

        name_n = _find_child(zn, "name")
        z_name = str(name_n[1]) if name_n and len(name_n) >= 2 else ""
        zones_out.append(
            {
                "zone_index": z_idx,
                "name": z_name,
                "net": z_net,
                "net_norm": z_net.strip().lstrip("/"),
                "declared_layers": declared_lyrs,
                "outline": outline_poly,
                "filled_by_layer": dict(filled_by_layer),
            }
        )
    return zones_out


def run_power_pour(
    pcb_path: Path | str,
    nets_current: dict[str, float] | list[tuple[str, float]] | list[str] | None = None,
    *,
    copper_oz: float = 1.0,
    temp_rise_c: float = 20.0,
    clearance_mm: float = 0.25,
    add_inductor_keepouts: bool = True,
    dry_run: bool = False,
    intent_path: Path | str | None = None,
    out_pcb: Path | str | None = None,
    edge_clearance_mm: float = 0.5,
    min_power_current_a: float = 3.0,
    replace: bool = False,
) -> dict[str, Any]:
    """Synthesize IPC-2152 high-current copper pours and power-inductor outer-layer signal keepouts.

    Mutates `pcb_path` atomically via `BoardTransaction` when `dry_run=False` and `out_pcb is None`.
    """
    pcb_p = Path(pcb_path).resolve()
    if not pcb_p.is_file():
        return {
            "schema_version": "v7.1.0",
            "ok": False,
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "error": f"PCB file not found: {pcb_p}",
            "synthesized_zones": [],
            "inductor_keepouts_added": [],
            "ipc_requirements": {},
            "findings": [{"code": "PCB_NOT_FOUND", "severity": "error", "detail": f"PCB file not found: {pcb_p}"}],
        }

    emir = _load_em_geometry_ir()
    pcb_text = pcb_p.read_text(encoding="utf-8", errors="strict")
    tree = _parse_kicad_sexpr(emir, pcb_text)
    root = next((n for n in tree if isinstance(n, list) and n and n[0] == "kicad_pcb"), None)
    if root is None:
        return {
            "schema_version": "v7.1.0",
            "ok": False,
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "error": "Missing (kicad_pcb ...) root",
            "synthesized_zones": [],
            "inductor_keepouts_added": [],
            "ipc_requirements": {},
            "findings": [{"code": "INVALID_PCB_SEXPR", "severity": "error", "detail": "Missing (kicad_pcb ...) root"}],
        }

    ir = _extract_board_ir_safe(emir, pcb_p)
    id_to_net, net_to_id = _parse_net_table(root)
    board_cu_layers = [l.name for l in ir.copper_layers] or ["F.Cu", "B.Cu"]
    board_nets = sorted({p.net for p in ir.pads if p.net} | {n for n in id_to_net.values() if n})

    # Merge intent high-current rails (>= min_power_current_a) + explicit nets_current overrides
    intent_data, resolved_intent_path = _load_design_intent(intent_path, pcb_p if nets_current is None else None)
    intent_nets = _extract_intent_power_nets(intent_data, min_current_a=min_power_current_a)
    explicit_nets = _parse_power_net_specs(nets_current)

    merged_targets: dict[str, float] = {}
    for net, amps in intent_nets.items():
        if amps >= min_power_current_a:
            merged_targets[net] = amps
    for net, amps in explicit_nets.items():
        # Explicitly passed nets are always honored when amps > 0
        merged_targets[net] = amps

    # Clip envelope strictly inside Edge.Cuts minus edge_clearance_mm
    safe_board: Any = None
    if ir.board_outline is not None and not ir.board_outline.is_empty:
        eb = ir.board_outline.buffer(-float(edge_clearance_mm))
        eb_clean = _clean_polygons(eb)
        if eb_clean:
            safe_board = _safe_union(eb_clean)

    existing_zones = _extract_zone_filled_polygons(root, board_cu_layers, id_to_net, net_to_id)
    existing_by_nl: dict[tuple[str, str], list[Polygon]] = defaultdict(list)
    for z in existing_zones:
        for lyr in z["declared_layers"]:
            if z["filled_by_layer"].get(lyr):
                existing_by_nl[(z["net_norm"], lyr)].extend(z["filled_by_layer"][lyr])
            elif z["outline"] is not None:
                existing_by_nl[(z["net_norm"], lyr)].append(z["outline"])

    ipc_requirements: dict[str, dict[str, Any]] = {}
    synthesized_zones: list[dict[str, Any]] = []
    skipped_existing_zones: list[dict[str, Any]] = []
    new_sexpr_blocks: list[str] = []
    findings: list[dict[str, Any]] = []

    for req_net, amps in sorted(merged_targets.items()):
        resolved_net = _resolve_board_net_name(req_net, board_nets)
        ipc = ipc2152_outer_track_width_mm(amps, copper_oz=copper_oz, temp_rise_c=temp_rise_c)
        key_net = resolved_net or req_net
        ipc_requirements[key_net] = ipc
        if resolved_net is None:
            findings.append(
                {
                    "code": "POWER_NET_NOT_FOUND",
                    "severity": "warning",
                    "net": req_net,
                    "detail": f"Declared power net '{req_net}' ({amps:.2f} A) not found in PCB netlist.",
                }
            )
            continue

        net_norm = resolved_net.strip().lstrip("/")
        net_id = net_to_id.get(resolved_net)
        if net_id is None:
            for k, nid in net_to_id.items():
                if _net_matches(k, resolved_net):
                    net_id = nid
                    break
        if net_id is None:
            net_id = 0

        net_pads = [pd for pd in ir.pads if _net_matches(pd.net, resolved_net) and pd.polygon is not None and not pd.polygon.is_empty]
        if not net_pads:
            findings.append(
                {
                    "code": "POWER_NET_NO_PADS",
                    "severity": "warning",
                    "net": resolved_net,
                    "detail": f"Power net '{resolved_net}' has no copper pads on board.",
                }
            )
            continue

        f_pads = [pd for pd in net_pads if "F.Cu" in pd.layers]
        b_only_pads = [pd for pd in net_pads if "B.Cu" in pd.layers and "F.Cu" not in pd.layers]
        layer_pad_groups: list[tuple[str, list[Any]]] = []
        if f_pads:
            layer_pad_groups.append(("F.Cu", f_pads))
        if b_only_pads:
            b_all = [pd for pd in net_pads if "B.Cu" in pd.layers]
            layer_pad_groups.append(("B.Cu", b_all))
        if not layer_pad_groups:
            layer_pad_groups.append(("F.Cu", net_pads))

        req_w = float(ipc["required_width_mm"])
        expand_mm = max(0.6, req_w * 0.35)

        for lyr, pads_on_lyr in layer_pad_groups:
            # Skip duplicating if an existing adequate zone already covers this net on this layer (unless replace=True)
            existing_polys = existing_by_nl.get((net_norm, lyr), [])
            if existing_polys and not replace:
                ex_union = _safe_union(existing_polys)
                covered = sum(1 for pd in pads_on_lyr if ex_union.buffer(0.1).intersects(pd.polygon))
                if covered >= max(1, int(math.ceil(0.8 * len(pads_on_lyr)))) and ex_union.area >= max(2.0, req_w * 1.5):
                    skipped_existing_zones.append(
                        {
                            "net": resolved_net,
                            "layer": lyr,
                            "reason": "adequate_zone_already_exists",
                            "existing_area_mm2": round(ex_union.area, 3),
                            "pads_covered": covered,
                            "pads_total": len(pads_on_lyr),
                        }
                    )
                    continue

            pad_union = _safe_union([pd.polygon for pd in pads_on_lyr])
            hull = pad_union.convex_hull
            expanded = hull.buffer(expand_mm, quad_segs=2, join_style=2)
            if safe_board is not None and not safe_board.is_empty:
                clipped = expanded.intersection(safe_board)
            else:
                clipped = expanded
            polys = _clean_polygons(clipped)
            if not polys:
                continue
            pour_poly = max(polys, key=lambda g: g.area)
            safe_slug = re.sub(r"[^A-Za-z0-9_]+", "_", net_norm).strip("_") or "PWR"
            z_name = f"pwr_pour_{safe_slug}_{lyr.replace('.', '_')}"
            z_uid = _deterministic_uuid(f"v71_pwr_pour:{resolved_net}:{lyr}:{round(pour_poly.area, 2)}")
            z_solid = bool(amps >= 3.0)
            z_prio = _power_pour_priority(resolved_net, amps)
            sexpr = _format_power_zone_sexpr(
                net_id,
                resolved_net,
                lyr,
                pour_poly,
                clearance_mm=clearance_mm,
                name=z_name,
                uid=z_uid,
                priority=z_prio,
                solid_pads=z_solid,
            )
            new_sexpr_blocks.append(sexpr)
            synthesized_zones.append(
                {
                    "net": resolved_net,
                    "net_id": net_id,
                    "layer": lyr,
                    "name": z_name,
                    "uuid": z_uid,
                    "priority": z_prio,
                    "solid_pads": z_solid,
                    "pad_count": len(pads_on_lyr),
                    "expand_mm": round(expand_mm, 3),
                    "required_width_mm": round(req_w, 4),
                    "area_mm2": round(pour_poly.area, 3),
                    "bbox_mm": [round(v, 3) for v in pour_poly.bounds],
                }
            )

    # Power Inductor Outer-Layer Signal Keepouts
    inductor_keepouts_added: list[dict[str, Any]] = []
    inductor_keepouts_skipped: list[dict[str, Any]] = []
    if add_inductor_keepouts:
        existing_keepouts = _extract_keepouts(root, board_cu_layers)
        inductors = _find_power_inductors(root, ir, min_area_mm2=20.0, clearance_mm=clearance_mm)
        for ind in inductors:
            ko_poly = ind["keepout_poly"]
            lyr = ind["layer"]
            if safe_board is not None and not safe_board.is_empty:
                ko_clip = _clean_polygons(ko_poly.intersection(safe_board))
                if ko_clip:
                    ko_poly = max(ko_clip, key=lambda g: g.area)
            if ko_poly.area < 0.5:
                inductor_keepouts_skipped.append({"ref": ind["ref"], "layer": lyr, "reason": "keepout_area_too_small"})
                continue

            # Check if an existing tracks keepout already protects >= 50% of this inductor body
            already_covered = False
            for ek in existing_keepouts:
                if ek.no_tracks and lyr in ek.layers:
                    inter_a = ek.polygon.intersection(ko_poly).area
                    if inter_a >= 0.5 * ko_poly.area:
                        already_covered = True
                        break
            if already_covered:
                inductor_keepouts_skipped.append({"ref": ind["ref"], "layer": lyr, "reason": "keepout_already_present"})
                continue

            ko_name = f"inductor_keepout_{ind['ref']}"
            ko_uid = _deterministic_uuid(f"v71_ind_ko:{ind['ref']}:{lyr}:{round(ko_poly.area, 2)}")
            ko_sexpr = _format_keepout_zone_sexpr(lyr, ko_poly, name=ko_name, uid=ko_uid)
            new_sexpr_blocks.append(ko_sexpr)
            inductor_keepouts_added.append(
                {
                    "ref": ind["ref"],
                    "layer": lyr,
                    "name": ko_name,
                    "uuid": ko_uid,
                    "inductor_area_mm2": ind["area_mm2"],
                    "keepout_area_mm2": round(ko_poly.area, 3),
                    "bbox_mm": [round(v, 3) for v in ko_poly.bounds],
                }
            )

    replace_target_nl: set[tuple[str, str]] = (
        {(z["net"].strip().lstrip("/"), z["layer"]) for z in synthesized_zones} if replace else set()
    )
    _, replaced_zones_preview = (
        _remove_zones_for_net_layers(pcb_text, replace_target_nl, id_to_net, board_cu_layers)
        if replace_target_nl
        else (pcb_text, [])
    )

    def _apply_power_pour_text(base_text: str) -> str:
        cur_txt = base_text
        if replace_target_nl:
            cur_txt, _ = _remove_zones_for_net_layers(cur_txt, replace_target_nl, id_to_net, board_cu_layers)
        return _insert_primitives_into_pcb(cur_txt, new_sexpr_blocks)

    tx_info: dict[str, Any] = {"dry_run": bool(dry_run), "mutated": False}
    if not dry_run and (new_sexpr_blocks or replaced_zones_preview):
        if out_pcb is not None and Path(out_pcb).resolve() != pcb_p:
            out_p = Path(out_pcb).resolve()
            updated_text = _apply_power_pour_text(pcb_text)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(updated_text, encoding="utf-8")
            tx_info = {"dry_run": False, "mutated": True, "mode": "out_pcb", "out_pcb": str(out_p)}
        else:
            BoardTx = _load_board_transaction()
            if BoardTx is not None:
                def _reload_check(frozen_pcb: Path) -> tuple[bool, str]:
                    txt = frozen_pcb.read_text(encoding="utf-8", errors="strict")
                    _, close_idx = _scan_top_level_kicad_pcb(txt)
                    if close_idx < 0:
                        return False, "Malformed (kicad_pcb ...) S-expression after power-pour insertion"
                    return True, "ok"

                with BoardTx(pcb_p.parent, pcb_p, mirror_prefix="pcbx_pwrpour_") as tx:
                    assert tx.mirror_pcb_path is not None
                    m_text = tx.mirror_pcb_path.read_text(encoding="utf-8", errors="strict")
                    m_updated = _apply_power_pour_text(m_text)
                    tx.mirror_pcb_path.write_text(m_updated, encoding="utf-8")
                    prom = tx.promote(
                        tx.mirror_pcb_path,
                        require_pro_dru_unchanged=True,
                        require_sch_unchanged=True,
                        reload_check_fn=_reload_check,
                    )
                tx_info = {
                    "dry_run": False,
                    "mutated": bool(prom.get("promoted")),
                    "mode": "BoardTransaction",
                    "promoted": bool(prom.get("promoted")),
                    "before_sha256": prom.get("before_sha256"),
                    "after_sha256": prom.get("after_sha256"),
                }
                if not prom.get("promoted"):
                    rc_fail = int(prom.get("exit_code") or EXIT_VALIDATION_INCOMPLETE)
                    return {
                        "schema_version": "v7.2.0",
                        "ok": False,
                        "status": str(prom.get("status") or "VALIDATION_INCOMPLETE"),
                        "exit_code": rc_fail,
                        "pcb": str(pcb_p),
                        "error": str(prom.get("error") or "BoardTransaction promotion failed"),
                        "synthesized_zones": synthesized_zones,
                        "replaced_zones": replaced_zones_preview,
                        "inductor_keepouts_added": inductor_keepouts_added,
                        "ipc_requirements": ipc_requirements,
                        "transaction": prom,
                        "findings": findings + [
                            {
                                "code": str(prom.get("code") or "TRANSACTION_FAILED"),
                                "severity": "error",
                                "detail": str(prom.get("error") or "BoardTransaction promotion failed"),
                            }
                        ],
                    }
            else:
                updated_text = _apply_power_pour_text(pcb_text)
                tmp_p = pcb_p.parent / f".{pcb_p.name}.pwrpour.tmp"
                tmp_p.write_text(updated_text, encoding="utf-8")
                tmp_p.replace(pcb_p)
                tx_info = {"dry_run": False, "mutated": True, "mode": "atomic_replace"}

    return {
        "schema_version": "v7.2.0",
        "ok": True,
        "status": "PASS",
        "exit_code": EXIT_PASS,
        "pcb": str(pcb_p),
        "intent_path": str(resolved_intent_path) if resolved_intent_path else None,
        "dry_run": bool(dry_run),
        "replace": bool(replace),
        "copper_oz": float(copper_oz),
        "temp_rise_c": float(temp_rise_c),
        "clearance_mm": float(clearance_mm),
        "edge_clearance_mm": float(edge_clearance_mm),
        "ipc_requirements": ipc_requirements,
        "synthesized_zones": synthesized_zones,
        "replaced_zones": replaced_zones_preview,
        "skipped_existing_zones": skipped_existing_zones,
        "inductor_keepouts_added": inductor_keepouts_added,
        "inductor_keepouts_skipped": inductor_keepouts_skipped,
        "transaction": tx_info,
        "findings": findings,
    }


# ---------------------------------------------------------------------------
# Algorithm H (v7.1.0): Copper Craftsmanship & Isolation Barrier Audit
# ---------------------------------------------------------------------------

def _classify_iso_ground_domain(net_name: str) -> str | None:
    """Return canonical isolation domain key if `net_name` is an isolated/primary ground reference."""
    m = _ISO_GND_RE.search(net_name)
    if m:
        for grp in ("p1", "p2", "p3", "p4", "p5"):
            val = m.group(grp)
            if val:
                tok = val.lower()
                if tok.startswith("isognd"):
                    suffix = tok[len("isognd"):]
                    return f"iso{suffix}" if suffix else "iso"
                return tok
    if _PRIMARY_GND_RE.search(net_name):
        return "primary"
    return None


def _resolve_isolation_domains(
    root: list[Any],
    ir: Any,
    *,
    isolation_domains: dict[str, Any] | list[dict[str, Any]] | None = None,
    intent: dict[str, Any] | None = None,
    default_creepage_mm: float = 2.5,
) -> dict[str, Any]:
    """Partition board nets into galvanic isolation domains via non-straddler component graph BFS.

    Excludes straddling isolator ICs (`U*`/`T*` whose own pins span >= 2 domains) so creepage
    and mounting-hole checks accurately measure real cross-domain copper distances.
    """
    board_nets = sorted({p.net for p in ir.pads if p.net} | {s.net for s in ir.segments if s.net})
    fp_nets: dict[str, set[str]] = defaultdict(set)
    for pd in ir.pads:
        if pd.ref and pd.net:
            fp_nets[pd.ref].add(pd.net)

    explicit_straddlers: set[str] = set()
    pair_creepage_mm: dict[tuple[str, str], float] = {}
    domain_seeds: dict[str, set[str]] = defaultdict(set)
    explicit_full_domains = False

    # 1. Explicit `isolation_domains` parameter
    if isolation_domains is not None:
        if isinstance(isolation_domains, dict):
            for dname, nets_val in isolation_domains.items():
                if not dname:
                    continue
                for n in (nets_val or []):
                    rn = _resolve_board_net_name(str(n), board_nets)
                    if rn:
                        domain_seeds[str(dname)].add(rn)
        elif isinstance(isolation_domains, list):
            for idx, entry in enumerate(isolation_domains):
                if isinstance(entry, dict):
                    dname = str(entry.get("name") or f"domain_{idx}")
                    for n in (entry.get("nets") or []):
                        rn = _resolve_board_net_name(str(n), board_nets)
                        if rn:
                            domain_seeds[dname].add(rn)
                    for ref in (entry.get("isolator_refs") or []):
                        explicit_straddlers.add(str(ref))
        # If caller explicitly enumerated full multi-net non-ground domains, keep them directly
        if domain_seeds and any(len(ns) > 2 for ns in domain_seeds.values()):
            explicit_full_domains = True

    # 2. Intent `safety.isolation_barriers` (when isolation_domains not explicitly provided)
    if not domain_seeds and isinstance(intent, dict):
        safety = intent.get("safety") or {}
        barriers = safety.get("isolation_barriers") or []
        for b in barriers:
            if not isinstance(b, dict):
                continue
            iref = str(b.get("isolator_ref") or "").strip()
            if iref:
                explicit_straddlers.add(iref)
            pri_ref = str(b.get("primary_reference") or "").strip()
            sec_ref = str(b.get("secondary_reference") or "").strip()
            req_cr = _try_float(b.get("creepage_mm")) or _try_float(b.get("min_creepage_mm"))
            if pri_ref and sec_ref:
                r_pri = _resolve_board_net_name(pri_ref, board_nets)
                r_sec = _resolve_board_net_name(sec_ref, board_nets)
                if r_pri and r_sec and r_pri != r_sec:
                    d_pri = _classify_iso_ground_domain(r_pri) or r_pri.strip().lstrip("/").lower()
                    d_sec = _classify_iso_ground_domain(r_sec) or r_sec.strip().lstrip("/").lower()
                    domain_seeds[d_pri].add(r_pri)
                    domain_seeds[d_sec].add(r_sec)
                    if req_cr is not None and req_cr > 0.0:
                        key = (min(d_pri, d_sec), max(d_pri, d_sec))
                        pair_creepage_mm[key] = max(pair_creepage_mm.get(key, 0.0), req_cr)

    # 3. Auto-detect isolated ground nets from PCB netlist (always merges any missed isolated grounds if not explicit)
    if isolation_domains is None:
        auto_seeds: dict[str, set[str]] = defaultdict(set)
        for bn in board_nets:
            dk = _classify_iso_ground_domain(bn)
            if dk:
                auto_seeds[dk].add(bn)
        iso_keys = [k for k in auto_seeds if k != "primary"]
        if iso_keys:
            for k, ns in auto_seeds.items():
                domain_seeds[k].update(ns)
            # If intent specified a single generic barrier with min_creepage_mm without primary/secondary refs
            if isinstance(intent, dict):
                for b in (intent.get("safety") or {}).get("isolation_barriers") or []:
                    if not isinstance(b, dict):
                        continue
                    req_cr = _try_float(b.get("creepage_mm")) or _try_float(b.get("min_creepage_mm"))
                    if req_cr is not None and req_cr > 0.0 and not b.get("primary_reference"):
                        for ik in iso_keys:
                            if "primary" in domain_seeds:
                                key = (min("primary", ik), max("primary", ik))
                                pair_creepage_mm[key] = max(pair_creepage_mm.get(key, 0.0), req_cr)

    if len(domain_seeds) < 2:
        return {
            "domains": {},
            "net_to_domain": {},
            "straddlers": sorted(explicit_straddlers),
            "pair_creepage_mm": {},
        }

    # Identify straddling isolator footprints (touching >= 2 seed domains, or explicitly named)
    straddlers: set[str] = set(explicit_straddlers)
    for ref, nset in fp_nets.items():
        touched = [d for d, s in domain_seeds.items() if nset & s]
        if len(touched) >= 2:
            straddlers.add(ref)

    if explicit_full_domains:
        net_to_dom: dict[str, str] = {}
        for dom, nset in domain_seeds.items():
            for n in nset:
                if n not in net_to_dom:
                    net_to_dom[n] = dom
        # Also mark any footprint spanning >= 2 explicit domains as a straddler
        for ref, nset in fp_nets.items():
            touched_d = {net_to_dom[n] for n in nset if n in net_to_dom}
            if len(touched_d) >= 2:
                straddlers.add(ref)
        dom_nets_final: dict[str, set[str]] = defaultdict(set)
        for n, d in net_to_dom.items():
            dom_nets_final[d].add(n)
    else:
        # Graph BFS across non-straddler components from each domain's ground seed(s)
        def _bfs_partition(excl_refs: set[str]) -> dict[str, set[str]]:
            adj: dict[str, set[str]] = defaultdict(set)
            for ref, nset in fp_nets.items():
                if ref in excl_refs:
                    continue
                for a in nset:
                    for b in nset:
                        if a != b:
                            adj[a].add(b)
            reached: dict[str, set[str]] = defaultdict(set)
            for dom, sset in domain_seeds.items():
                queue = list(sset)
                vis = set(sset)
                qi = 0
                while qi < len(queue):
                    cur = queue[qi]
                    qi += 1
                    reached[cur].add(dom)
                    for nxt in adj.get(cur, ()):
                        if nxt not in vis:
                            vis.add(nxt)
                            queue.append(nxt)
            return reached

        net_doms = _bfs_partition(straddlers)
        # Second pass: if an undetected isolator IC/transformer (U*/T*/OK*/OP*) bridged two domains
        # without directly sharing both GND pins, detect it and re-partition cleanly.
        ambig_nets = {n for n, ds in net_doms.items() if len(ds) >= 2}
        if ambig_nets:
            added_strad = False
            for ref, nset in fp_nets.items():
                if ref in straddlers:
                    continue
                if re.match(r"^(?:U|T|OK|OP|IC|PS|ISO)\d", ref, re.IGNORECASE):
                    if nset & ambig_nets:
                        straddlers.add(ref)
                        added_strad = True
            if added_strad:
                net_doms = _bfs_partition(straddlers)

        net_to_dom = {n: next(iter(ds)) for n, ds in net_doms.items() if len(ds) == 1}
        dom_nets_final = defaultdict(set)
        for n, d in net_to_dom.items():
            dom_nets_final[d].add(n)

    # Ensure every pair has at least default_creepage_mm
    dom_keys = sorted(dom_nets_final.keys())
    eff_pair_creepage: dict[tuple[str, str], float] = {}
    for i in range(len(dom_keys)):
        for j in range(i + 1, len(dom_keys)):
            key = (dom_keys[i], dom_keys[j])
            eff_pair_creepage[key] = max(float(default_creepage_mm), float(pair_creepage_mm.get(key, 0.0)))

    return {
        "domains": {d: sorted(ns) for d, ns in sorted(dom_nets_final.items())},
        "net_to_domain": net_to_dom,
        "straddlers": sorted(straddlers),
        "pair_creepage_mm": eff_pair_creepage,
    }


def _find_mounting_holes(root: list[Any]) -> list[dict[str, Any]]:
    """Locate mounting holes (`H*`, `MH*`, `MountingHole` footprints) with board coordinates."""
    out: list[dict[str, Any]] = []
    for fp in _find_children(root, "footprint"):
        fp_lib = str(fp[1]) if len(fp) >= 2 else ""
        ref = ""
        for prop in _find_children(fp, "property"):
            if len(prop) >= 3 and str(prop[1]) == "Reference":
                ref = str(prop[2]).strip()
                break
        if not ref:
            for ft in _find_children(fp, "fp_text"):
                if len(ft) >= 3 and str(ft[1]) == "reference":
                    ref = str(ft[2]).strip()
                    break
        is_mh = bool(
            (ref and _MOUNTING_HOLE_REF_RE.match(ref))
            or ("MOUNT" in fp_lib.upper() and "HOLE" in fp_lib.upper())
            or ("MOUNTINGHOLE" in fp_lib.upper())
        )
        if not is_mh:
            continue
        hx, hy, _ = _parse_at_xy_rot(_find_child(fp, "at"))
        drill_mm = 3.2
        for pad in _find_children(fp, "pad"):
            dr = _find_child(pad, "drill")
            if dr and len(dr) >= 2:
                dv = _try_float(dr[1])
                if dv is not None and dv > 0.0:
                    drill_mm = dv
                    break
        out.append({"ref": ref or fp_lib, "footprint": fp_lib, "x_mm": hx, "y_mm": hy, "drill_mm": drill_mm})
    out.sort(key=lambda d: d["ref"])
    return out


def _detect_kelvin_pairs(
    board_nets: list[str],
    *,
    explicit_pairs: list[tuple[str, str]] | None = None,
    intent: dict[str, Any] | None = None,
) -> list[tuple[str, str]]:
    """Resolve explicit or auto-detected Kelvin / 4-wire sense & force net pairs."""
    pairs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _add(p_raw: str, n_raw: str) -> None:
        rp = _resolve_board_net_name(p_raw, board_nets)
        rn = _resolve_board_net_name(n_raw, board_nets)
        if not rp or not rn or rp == rn:
            return
        key = (min(rp, rn), max(rp, rn))
        if key not in seen:
            seen.add(key)
            pairs.append((rp, rn))

    if explicit_pairs:
        for p_n, n_n in explicit_pairs:
            _add(p_n, n_n)
        return pairs

    # Check intent["kelvin_pairs"] if present
    if isinstance(intent, dict):
        for kp in intent.get("kelvin_pairs") or []:
            if isinstance(kp, (list, tuple)) and len(kp) >= 2:
                _add(str(kp[0]), str(kp[1]))
            elif isinstance(kp, dict) and kp.get("p") and kp.get("n"):
                _add(str(kp["p"]), str(kp["n"]))

    # Auto-detect from board net names
    net_set = set(board_nets)
    norm_to_actual: dict[str, str] = {n.strip().lstrip("/").upper(): n for n in board_nets}
    for net in sorted(board_nets):
        for pat, neg_suffix in _KELVIN_PAIR_RES:
            m = pat.match(net)
            if not m:
                continue
            cand_n = f"{m.group('base')}{m.group('kind')}{neg_suffix}"
            if cand_n in net_set:
                _add(net, cand_n)
                break
            cand_norm = cand_n.strip().lstrip("/").upper()
            if cand_norm in norm_to_actual:
                _add(net, norm_to_actual[cand_norm])
                break
    return pairs


def _detect_analog_region_bbox(
    root: list[Any],
    ir: Any,
    *,
    explicit_bbox: tuple[float, float, float, float] | None = None,
    intent: dict[str, Any] | None = None,
) -> tuple[Polygon | None, list[str]]:
    """Detect analog ADC/MUX region bbox from explicit argument, `design.intent.json`, or PCB ICs."""
    if explicit_bbox is not None and len(explicit_bbox) == 4:
        x0, y0, x1, y1 = [float(v) for v in explicit_bbox]
        if x1 > x0 and y1 > y0:
            return shp_box(x0, y0, x1, y1), ["explicit_bbox"]

    pads_by_ref: dict[str, list[Any]] = defaultdict(list)
    for pd in ir.pads:
        if pd.ref:
            pads_by_ref[pd.ref].append(pd)

    analog_refs: set[str] = set()
    # 1. From intent["analog"]["blocks"] (ADC/MUX/AFE/DAC ICs)
    if isinstance(intent, dict):
        an = intent.get("analog") or {}
        if isinstance(an, dict):
            for blk in an.get("blocks") or []:
                if not isinstance(blk, dict):
                    continue
                cats = {str(c).lower() for c in (blk.get("categories") or [])}
                if cats & {"adc", "mux", "afe", "dac"}:
                    for ref in blk.get("refs") or []:
                        if ref in pads_by_ref:
                            analog_refs.add(str(ref))
            # Also include multi-pin mux/ADC ICs (>= 12 pads) touching declared analog_nets
            an_nets_norm = {str(n).strip().lstrip("/") for n in (an.get("analog_nets") or []) if n}
            if an_nets_norm and analog_refs:
                for ref, plist in pads_by_ref.items():
                    if ref.upper().startswith("U") and len(plist) >= 12:
                        if any(pd.net.strip().lstrip("/") in an_nets_norm for pd in plist if pd.net):
                            val = str(plist[0].value or "")
                            # Avoid pulling in a main digital MCU unless it's clearly an ADC/MUX
                            if _ANALOG_IC_VAL_RE.search(val) or sum(
                                1 for pd in plist if pd.net and _ANALOG_IC_NET_RE.search(pd.net)
                            ) >= 4:
                                analog_refs.add(ref)

    # 2. Pure-PCB fallback (no intent file): look for ADC/MUX ICs (`U*`, >= 8 pads)
    if not analog_refs:
        for ref, plist in pads_by_ref.items():
            if not ref.upper().startswith("U") or len(plist) < 8:
                continue
            val = str(plist[0].value or "")
            if _ANALOG_IC_VAL_RE.search(val):
                # Require at least one analog-domain net to confirm it's an analog IC
                if any(pd.net and _ANALOG_IC_NET_RE.search(pd.net) for pd in plist):
                    analog_refs.add(ref)

    if not analog_refs:
        return None, []

    xs: list[float] = []
    ys: list[float] = []
    for ref in analog_refs:
        for pd in pads_by_ref.get(ref, []):
            if pd.polygon is not None and not pd.polygon.is_empty:
                b = pd.polygon.bounds
                xs.extend([b[0], b[2]])
                ys.extend([b[1], b[3]])
            else:
                xs.append(pd.x_mm)
                ys.append(pd.y_mm)
    if not xs or not ys:
        return None, []
    region = shp_box(min(xs) - 2.0, min(ys) - 2.0, max(xs) + 2.0, max(ys) + 2.0)
    if ir.board_outline is not None and not ir.board_outline.is_empty:
        clipped = _clean_polygons(region.intersection(ir.board_outline))
        if clipped:
            region = max(clipped, key=lambda g: g.area)
    return region, sorted(analog_refs)


def audit_copper_craftsmanship(
    pcb_path: Path | str,
    *,
    power_nets: dict[str, float] | list[tuple[str, float]] | list[str] | None = None,
    isolation_domains: dict[str, Any] | list[dict[str, Any]] | None = None,
    kelvin_pairs: list[tuple[str, str]] | None = None,
    copper_oz: float = 1.0,
    temp_rise_c: float = 20.0,
    m3_washer_radius_mm: float = 3.5,
    creepage_min_mm: float = 2.5,
    intent_path: Path | str | None = None,
    analog_region_bbox: tuple[float, float, float, float] | None = None,
    strict: bool = False,
) -> dict[str, Any]:
    """Audit copper craftsmanship, power-pour adequacy, inductor keepouts, isolation barriers & Kelvin symmetry.

    Emits deterministic structured findings with semantic exit codes:
      - `POWER_NET_MISSING_POUR` (error, exit 3)
      - `POWER_ZONE_FRAGMENTED` (error, exit 3)
      - `TRACE_UNDER_POWER_INDUCTOR` (error, exit 3)
      - `MOUNTING_HOLE_IN_ISOLATION_BARRIER` (error, exit 3)
      - `ISOLATION_CREEPAGE_PINCH` (error, exit 3)
      - `KELVIN_PAIR_LENGTH_MISMATCH` (error, exit 3)
      - `ANALOG_GROUND_VOID_EXCESSIVE` (warning, or error when `strict=True`)
    """
    pcb_p = Path(pcb_path).resolve()
    if not pcb_p.is_file():
        return {
            "schema_version": "v7.1.0",
            "ok": False,
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "error": f"PCB file not found: {pcb_p}",
            "findings": [{"code": "PCB_NOT_FOUND", "severity": "error", "detail": f"PCB file not found: {pcb_p}"}],
            "checks": {},
        }

    emir = _load_em_geometry_ir()
    pcb_text = pcb_p.read_text(encoding="utf-8", errors="strict")
    tree = _parse_kicad_sexpr(emir, pcb_text)
    root = next((n for n in tree if isinstance(n, list) and n and n[0] == "kicad_pcb"), None)
    if root is None:
        return {
            "schema_version": "v7.1.0",
            "ok": False,
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "error": "Missing (kicad_pcb ...) root",
            "findings": [{"code": "INVALID_PCB_SEXPR", "severity": "error", "detail": "Missing (kicad_pcb ...) root"}],
            "checks": {},
        }

    ir = _extract_board_ir_safe(emir, pcb_p)
    id_to_net, net_to_id = _parse_net_table(root)
    board_cu_layers = [l.name for l in ir.copper_layers] or ["F.Cu", "B.Cu"]
    board_nets = sorted({p.net for p in ir.pads if p.net} | {s.net for s in ir.segments if s.net} | {n for n in id_to_net.values() if n})

    intent_data, resolved_intent_path = _load_design_intent(intent_path, pcb_p)
    eff_copper_oz = float(copper_oz) if copper_oz is not None else float(_extract_intent_copper_oz(intent_data) or 1.0)

    findings: list[dict[str, Any]] = []
    zones = _extract_zone_filled_polygons(root, board_cu_layers, id_to_net, net_to_id)

    # Index filled zones & segment widths per normalized net
    filled_zones_by_net_norm: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for z in zones:
        if any(z["filled_by_layer"].values()):
            filled_zones_by_net_norm[z["net_norm"]].append(z)

    max_track_w_by_net_norm: dict[str, float] = defaultdict(float)
    seg_len_by_net_norm: dict[str, float] = defaultdict(float)
    via_cnt_by_net_norm: dict[str, int] = defaultdict(int)
    for s in ir.segments:
        if not s.net:
            continue
        nn = s.net.strip().lstrip("/")
        if s.width_mm > max_track_w_by_net_norm[nn]:
            max_track_w_by_net_norm[nn] = s.width_mm
        seg_len_by_net_norm[nn] += float(getattr(s, "length_mm", 0.0) or math.hypot(s.x2 - s.x1, s.y2 - s.y1))
    for v in ir.vias:
        if v.net:
            via_cnt_by_net_norm[v.net.strip().lstrip("/")] += 1

    # ------------------------------------------------------------------
    # 1. High-Current Power-Pour Adequacy & Zone Fragmentation
    # ------------------------------------------------------------------
    declared_power: dict[str, float] = {}
    if power_nets is not None:
        declared_power = _parse_power_net_specs(power_nets)
    else:
        declared_power = _extract_intent_power_nets(intent_data, min_current_a=3.0)

    declared_power_norm: set[str] = set()
    power_pour_rows: list[dict[str, Any]] = []
    for raw_net, amps in sorted(declared_power.items()):
        if amps < 3.0:
            continue
        resolved = _resolve_board_net_name(raw_net, board_nets)
        if not resolved:
            continue
        nn = resolved.strip().lstrip("/")
        declared_power_norm.add(nn)
        req = ipc2152_outer_track_width_mm(amps, copper_oz=eff_copper_oz, temp_rise_c=temp_rise_c)
        req_w = float(req["required_width_mm"])
        has_fill = bool(filled_zones_by_net_norm.get(nn))
        max_w = float(max_track_w_by_net_norm.get(nn, 0.0))
        adequate = has_fill or (max_w >= req_w - 1e-4)
        row = {
            "net": resolved,
            "current_a": round(amps, 3),
            "has_filled_zone": has_fill,
            "max_track_width_mm": round(max_w, 4),
            "required_width_mm": round(req_w, 4),
            "adequate": adequate,
        }
        power_pour_rows.append(row)
        if not adequate:
            findings.append(
                {
                    "code": "POWER_NET_MISSING_POUR",
                    "severity": "error",
                    "net": resolved,
                    "current_a": round(amps, 3),
                    "copper_oz": eff_copper_oz,
                    "temp_rise_c": float(temp_rise_c),
                    "max_track_width_mm": round(max_w, 4),
                    "required_width_mm": round(req_w, 4),
                    "has_filled_zone": False,
                    "detail": (
                        f"High-current net '{resolved}' ({amps:.2f} A) has no filled copper pour and "
                        f"max track width {max_w:.3f} mm < IPC-2152 required {req_w:.3f} mm "
                        f"({eff_copper_oz:g} oz, dT={temp_rise_c:g} C)."
                    ),
                }
            )

    # Power/switch-node zone fragmentation check
    fragmented_rows: list[dict[str, Any]] = []
    for z in zones:
        is_pwr_sw_net = (z["net_norm"] in declared_power_norm) or bool(_HIGH_CURRENT_ZONE_RE.search(z["net"]))
        if not is_pwr_sw_net:
            continue
        for lyr, polys in sorted(z["filled_by_layer"].items()):
            if len(polys) <= 1:
                continue
            # Merge touching polygons first so only genuinely disconnected islands are counted
            merged = _clean_polygons(_safe_union(polys))
            islands = [p for p in merged if p.area >= 0.01]
            if len(islands) > 1:
                areas = sorted((round(p.area, 3) for p in islands), reverse=True)
                row = {
                    "net": z["net"],
                    "layer": lyr,
                    "zone_index": z["zone_index"],
                    "zone_name": z["name"],
                    "island_count": len(islands),
                    "island_areas_mm2": areas,
                }
                fragmented_rows.append(row)
                findings.append(
                    {
                        "code": "POWER_ZONE_FRAGMENTED",
                        "severity": "error",
                        "net": z["net"],
                        "layer": lyr,
                        "zone_index": z["zone_index"],
                        "island_count": len(islands),
                        "island_areas_mm2": areas,
                        "detail": (
                            f"Power/switch-node zone '{z['net']}' on {lyr} is fragmented into "
                            f"{len(islands)} disconnected filled islands (areas_mm2={areas[:6]})."
                        ),
                    }
                )

    # ------------------------------------------------------------------
    # 2. Signal Trace Under Power Inductor (`TRACE_UNDER_POWER_INDUCTOR`)
    # ------------------------------------------------------------------
    inductors = _find_power_inductors(root, ir, min_area_mm2=20.0)
    inductor_hits: list[dict[str, Any]] = []
    for ind in inductors:
        ind_lyr = ind["layer"]
        own_norm = ind["own_nets_norm"]
        ibox = ind["interior_box"]
        by_offending_net: dict[str, list[float]] = defaultdict(list)
        for s in ir.segments:
            if s.layer != ind_lyr or not s.net:
                continue
            sn = s.net.strip().lstrip("/")
            if sn in own_norm:
                continue
            line_fn = getattr(s, "centerline", None)
            line = line_fn() if callable(line_fn) else line_fn
            if line is None or line.is_empty:
                line = LineString([(s.x1, s.y1), (s.x2, s.y2)])
            if not line.intersects(ibox):
                continue
            inter = line.intersection(ibox)
            ov_len = float(getattr(inter, "length", 0.0) or 0.0)
            if ov_len > 0.05 or ibox.contains(line):
                by_offending_net[s.net].append(max(ov_len, float(getattr(s, "length_mm", 0.0) or 0.0) if ibox.contains(line) else ov_len))
        for off_net, lens in sorted(by_offending_net.items()):
            tot_ov = round(sum(lens), 3)
            hit = {
                "inductor_ref": ind["ref"],
                "layer": ind_lyr,
                "net": off_net,
                "segment_count": len(lens),
                "overlap_length_mm": tot_ov,
                "inductor_area_mm2": ind["area_mm2"],
                "inductor_bbox_mm": [round(v, 3) for v in ind["body_box"].bounds],
            }
            inductor_hits.append(hit)
            findings.append(
                {
                    "code": "TRACE_UNDER_POWER_INDUCTOR",
                    "severity": "error",
                    **hit,
                    "detail": (
                        f"Foreign/signal net '{off_net}' routes on {ind_lyr} directly under power inductor "
                        f"{ind['ref']} ({ind['area_mm2']:.1f} mm^2; {len(lens)} segment(s), {tot_ov:.2f} mm inside body)."
                    ),
                }
            )

    # ------------------------------------------------------------------
    # 3. Mounting Hole in Isolation Barrier & Isolation Creepage Pinch
    # ------------------------------------------------------------------
    iso_info = _resolve_isolation_domains(
        root,
        ir,
        isolation_domains=isolation_domains,
        intent=intent_data,
        default_creepage_mm=creepage_min_mm,
    )
    net_to_dom: dict[str, str] = iso_info["net_to_domain"]
    straddlers_set: set[str] = set(iso_info["straddlers"])
    pair_creepage_mm: dict[tuple[str, str], float] = iso_info["pair_creepage_mm"]
    mh_violations: list[dict[str, Any]] = []
    creepage_pinches: list[dict[str, Any]] = []

    if len(iso_info["domains"]) >= 2:
        # Collect per-domain copper geometries (pads + segments + vias + filled zones)
        dom_copper_all: dict[str, list[Any]] = defaultdict(list)
        dom_features_by_layer: dict[tuple[str, str], list[tuple[Any, tuple[float, float, float, float], str, str, str]]] = defaultdict(list)
        # Tuple fields: (geom, bounds, kind, label, net)

        for pd in ir.pads:
            if pd.net not in net_to_dom or pd.polygon is None or pd.polygon.is_empty:
                continue
            dom = net_to_dom[pd.net]
            dom_copper_all[dom].append((pd.ref, pd.polygon))
            if pd.ref not in straddlers_set:
                b = pd.polygon.bounds
                for lyr in pd.layers:
                    if lyr in board_cu_layers:
                        dom_features_by_layer[(dom, lyr)].append((pd.polygon, b, "pad", pd.ref, pd.net))

        for s in ir.segments:
            if s.net not in net_to_dom:
                continue
            dom = net_to_dom[s.net]
            line_fn = getattr(s, "centerline", None)
            line = line_fn() if callable(line_fn) else line_fn
            if line is None or line.is_empty:
                line = LineString([(s.x1, s.y1), (s.x2, s.y2)])
            g = line.buffer(max(0.02, float(s.width_mm) / 2.0), quad_segs=4)
            dom_copper_all[dom].append(("", g))
            if s.layer in board_cu_layers:
                dom_features_by_layer[(dom, s.layer)].append((g, g.bounds, "track", f"track({s.net})", s.net))

        for v in ir.vias:
            if v.net not in net_to_dom:
                continue
            dom = net_to_dom[v.net]
            r = max(0.05, float(getattr(v, "size_mm", 0.5) or 0.5) / 2.0)
            g = Point(v.x_mm, v.y_mm).buffer(r, quad_segs=8)
            dom_copper_all[dom].append(("", g))
            v_lyrs = list(getattr(v, "span_layers", ()) or getattr(v, "layers", ()) or board_cu_layers)
            for lyr in v_lyrs:
                if lyr in board_cu_layers:
                    dom_features_by_layer[(dom, lyr)].append((g, g.bounds, "via", f"via({v.net})", v.net))

        for z in zones:
            if z["net"] not in net_to_dom:
                continue
            dom = net_to_dom[z["net"]]
            for lyr, polys in z["filled_by_layer"].items():
                for zp in polys:
                    dom_copper_all[dom].append(("", zp))
                    if lyr in board_cu_layers:
                        dom_features_by_layer[(dom, lyr)].append((zp, zp.bounds, "zone", f"zone({z['net']})", z["net"]))

        # 3a. Mounting holes in isolation barrier
        mounting_holes = _find_mounting_holes(root)
        mh_threshold = float(m3_washer_radius_mm) + float(creepage_min_mm)
        for mh in mounting_holes:
            hpt = Point(mh["x_mm"], mh["y_mm"])
            dom_dists: dict[str, float] = {}
            for dom, items in dom_copper_all.items():
                best_d = float("inf")
                for iref, geom in items:
                    if iref == mh["ref"]:
                        continue
                    d = hpt.distance(geom)
                    if d < best_d:
                        best_d = d
                if math.isfinite(best_d):
                    dom_dists[dom] = round(best_d, 3)

            bridged = [d for d, dist in sorted(dom_dists.items()) if dist < mh_threshold - 1e-4]
            if len(bridged) >= 2:
                # Also verify pairwise effective threshold for the closest two bridged domains
                d_a, d_b = bridged[0], bridged[1]
                eff_cr = pair_creepage_mm.get((min(d_a, d_b), max(d_a, d_b)), float(creepage_min_mm))
                eff_thr = float(m3_washer_radius_mm) + eff_cr
                row = {
                    "ref": mh["ref"],
                    "position_mm": [round(mh["x_mm"], 3), round(mh["y_mm"], 3)],
                    "washer_radius_mm": float(m3_washer_radius_mm),
                    "creepage_min_mm": float(eff_cr),
                    "threshold_mm": round(eff_thr, 3),
                    "domain_distances_mm": dom_dists,
                    "bridged_domains": bridged,
                }
                mh_violations.append(row)
                findings.append(
                    {
                        "code": "MOUNTING_HOLE_IN_ISOLATION_BARRIER",
                        "severity": "error",
                        **row,
                        "detail": (
                            f"Mounting hole {mh['ref']} at ({mh['x_mm']:.2f}, {mh['y_mm']:.2f}) mm lies within "
                            f"{mh_threshold:.2f} mm (washer {m3_washer_radius_mm:.2f} + creepage {creepage_min_mm:.2f}) "
                            f"of multiple isolation domains: "
                            + ", ".join(f"{d}={dom_dists[d]:.2f}mm" for d in bridged)
                            + "."
                        ),
                    }
                )

        # 3b. Cross-domain copper-to-copper / pad-to-pad creepage pinch (excluding straddling isolators)
        dom_names = sorted(iso_info["domains"].keys())
        best_pinch_by_pair_key: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        for i in range(len(dom_names)):
            for j in range(i + 1, len(dom_names)):
                d1, d2 = dom_names[i], dom_names[j]
                req_cr = pair_creepage_mm.get((d1, d2), float(creepage_min_mm))
                for lyr in board_cu_layers:
                    f1_list = dom_features_by_layer.get((d1, lyr), [])
                    f2_list = dom_features_by_layer.get((d2, lyr), [])
                    if not f1_list or not f2_list:
                        continue
                    for g1, b1, k1, lbl1, net1 in f1_list:
                        x10, y10, x11, y11 = b1
                        for g2, b2, k2, lbl2, net2 in f2_list:
                            x20, y20, x21, y21 = b2
                            # Fast bbox distance lower-bound prune
                            dx = max(0.0, x20 - x11, x10 - x21)
                            if dx >= req_cr:
                                continue
                            dy = max(0.0, y20 - y11, y10 - y21)
                            if dy >= req_cr or (dx * dx + dy * dy) >= req_cr * req_cr:
                                continue
                            dist = g1.distance(g2)
                            if dist < req_cr - 1e-3:
                                a_lbl, b_lbl = (lbl1, lbl2) if lbl1 <= lbl2 else (lbl2, lbl1)
                                pkey = (d1, d2, a_lbl, b_lbl)
                                prev = best_pinch_by_pair_key.get(pkey)
                                if prev is None or dist < prev["distance_mm"]:
                                    best_pinch_by_pair_key[pkey] = {
                                        "domains": [d1, d2],
                                        "layer": lyr,
                                        "ref_a": lbl1,
                                        "ref_b": lbl2,
                                        "kind_a": k1,
                                        "kind_b": k2,
                                        "net_a": net1,
                                        "net_b": net2,
                                        "distance_mm": round(dist, 3),
                                        "required_creepage_mm": round(req_cr, 3),
                                    }

        creepage_pinches = sorted(best_pinch_by_pair_key.values(), key=lambda r: (r["distance_mm"], r["ref_a"], r["ref_b"]))
        for row in creepage_pinches:
            findings.append(
                {
                    "code": "ISOLATION_CREEPAGE_PINCH",
                    "severity": "error",
                    **row,
                    "detail": (
                        f"Isolation creepage pinch on {row['layer']} between {row['ref_a']} ({row['net_a']}, {row['domains'][0]}) "
                        f"and {row['ref_b']} ({row['net_b']}, {row['domains'][1]}): "
                        f"{row['distance_mm']:.3f} mm < required {row['required_creepage_mm']:.2f} mm."
                    ),
                }
            )

    # ------------------------------------------------------------------
    # 4. Kelvin Pair Length Symmetry (`KELVIN_PAIR_LENGTH_MISMATCH`)
    # ------------------------------------------------------------------
    resolved_kelvin_pairs = _detect_kelvin_pairs(board_nets, explicit_pairs=kelvin_pairs, intent=intent_data)
    kelvin_rows: list[dict[str, Any]] = []
    for p_net, n_net in resolved_kelvin_pairs:
        pn = p_net.strip().lstrip("/")
        nn = n_net.strip().lstrip("/")
        len_p = float(seg_len_by_net_norm.get(pn, 0.0))
        len_n = float(seg_len_by_net_norm.get(nn, 0.0))
        vias_p = int(via_cnt_by_net_norm.get(pn, 0))
        vias_n = int(via_cnt_by_net_norm.get(nn, 0))
        if len_p <= 1e-6 and len_n <= 1e-6:
            continue
        delta_mm = abs(len_p - len_n)
        max_len = max(len_p, len_n)
        delta_pct = (delta_mm / max_len * 100.0) if max_len > 1e-6 else 0.0
        mismatch = (delta_mm > 5.0) or (delta_pct > 30.0 and delta_mm > 1.0)
        row = {
            "net_p": p_net,
            "net_n": n_net,
            "length_p_mm": round(len_p, 3),
            "length_n_mm": round(len_n, 3),
            "delta_mm": round(delta_mm, 3),
            "delta_pct": round(delta_pct, 2),
            "vias_p": vias_p,
            "vias_n": vias_n,
            "mismatch": mismatch,
        }
        kelvin_rows.append(row)
        if mismatch:
            findings.append(
                {
                    "code": "KELVIN_PAIR_LENGTH_MISMATCH",
                    "severity": "error",
                    **row,
                    "detail": (
                        f"Kelvin/sense pair '{p_net}' ({len_p:.2f} mm, {vias_p} via(s)) vs "
                        f"'{n_net}' ({len_n:.2f} mm, {vias_n} via(s)) has length mismatch "
                        f"{delta_mm:.2f} mm ({delta_pct:.1f}%) exceeding 5.0 mm / 30% limit."
                    ),
                }
            )

    # ------------------------------------------------------------------
    # 5. Analog Ground Copper Voiding (`ANALOG_GROUND_VOID_EXCESSIVE`)
    # ------------------------------------------------------------------
    analog_bbox, analog_refs = _detect_analog_region_bbox(
        root, ir, explicit_bbox=analog_region_bbox, intent=intent_data
    )
    analog_void_rows: list[dict[str, Any]] = []
    if analog_bbox is not None and analog_bbox.area > 1.0:
        gnd_filled_by_layer: dict[str, list[Polygon]] = defaultdict(list)
        gnd_outline_by_layer: dict[str, list[Polygon]] = defaultdict(list)
        for z in zones:
            if not _PRIMARY_GND_RE.search(z["net"]):
                continue
            for lyr in z["declared_layers"]:
                if z["outline"] is not None:
                    gnd_outline_by_layer[lyr].append(z["outline"])
            for lyr, polys in z["filled_by_layer"].items():
                gnd_filled_by_layer[lyr].extend(polys)

        # Evaluate reference/bottom ground planes (B.Cu and inner plane layers) whose GND zone covers >= 50% of analog bbox
        candidate_layers = [lyr for lyr in board_cu_layers if lyr == "B.Cu" or lyr.startswith("In")]
        for lyr in candidate_layers:
            outlines = gnd_outline_by_layer.get(lyr, [])
            fills = gnd_filled_by_layer.get(lyr, [])
            if not outlines and not fills:
                continue
            if outlines:
                cov = _safe_union(outlines).intersection(analog_bbox).area / analog_bbox.area
                if cov < 0.50:
                    continue
            fill_area = _safe_union(fills).intersection(analog_bbox).area if fills else 0.0
            fill_frac = fill_area / analog_bbox.area
            void_frac = max(0.0, 1.0 - fill_frac)
            row = {
                "layer": lyr,
                "analog_refs": analog_refs,
                "analog_bbox_mm": [round(v, 3) for v in analog_bbox.bounds],
                "fill_fraction": round(fill_frac, 4),
                "void_fraction": round(void_frac, 4),
                "min_required_fill_fraction": 0.70,
                "excessive_void": fill_frac < 0.70,
            }
            analog_void_rows.append(row)
            if fill_frac < 0.70:
                findings.append(
                    {
                        "code": "ANALOG_GROUND_VOID_EXCESSIVE",
                        "severity": "error" if strict else "warning",
                        **row,
                        "detail": (
                            f"Analog region ({', '.join(analog_refs)}) ground plane on {lyr} has only "
                            f"{fill_frac * 100.0:.1f}% copper fill ({void_frac * 100.0:.1f}% voided; min 70.0% required)."
                        ),
                    }
                )

    has_error = any(f.get("severity") == "error" for f in findings)
    rc = EXIT_DESIGN_VIOLATION if has_error else EXIT_PASS
    status = "DESIGN_VIOLATION" if has_error else "PASS"
    code_counts = dict(Counter(f["code"] for f in findings))

    return {
        "schema_version": "v7.1.0",
        "ok": not has_error,
        "status": status,
        "exit_code": rc,
        "pcb": str(pcb_p),
        "intent_path": str(resolved_intent_path) if resolved_intent_path else None,
        "copper_oz": eff_copper_oz,
        "temp_rise_c": float(temp_rise_c),
        "strict": bool(strict),
        "finding_counts": code_counts,
        "findings": findings,
        "checks": {
            "power_pour_adequacy": power_pour_rows,
            "power_zone_fragmentation": fragmented_rows,
            "trace_under_power_inductor": inductor_hits,
            "isolation_domains": {
                "domains": iso_info["domains"],
                "straddlers": iso_info["straddlers"],
                "mounting_hole_violations": mh_violations,
                "creepage_pinches": creepage_pinches,
            },
            "kelvin_pairs": kelvin_rows,
            "analog_ground_voiding": analog_void_rows,
        },
        "summary": {
            "status": status,
            "exit_code": rc,
            "error_count": sum(1 for f in findings if f.get("severity") == "error"),
            "warning_count": sum(1 for f in findings if f.get("severity") == "warning"),
            "finding_counts": code_counts,
        },
    }


# ---------------------------------------------------------------------------
# Comprehensive Self-Test Suite (All Algorithms on Synthetic KiCad 10 PCBs)
# ---------------------------------------------------------------------------

def run_self_test() -> tuple[int, dict[str, Any]]:
    tests: list[dict[str, Any]] = []
    try:
        with tempfile.TemporaryDirectory(prefix="route_algorithms_selftest_") as td_str:
            td = Path(td_str)

            # Test 1: Layer policy `--layers auto` detects inner GND/PWR plane zones & rejects forbidden-layer tracks
            p_layers = td / "layers_4l.kicad_pcb"
            p_layers.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "In2.Cu" power) (31 "B.Cu" signal))\n'
                '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (net 0 "") (net 1 "GND") (net 2 "VDD") (net 3 "SIG1")\n'
                '  (zone (net 1) (net_name "GND") (layer "In1.Cu")\n'
                '    (polygon (pts (xy 1 1) (xy 39 1) (xy 39 29) (xy 1 29)))\n'
                '    (filled_polygon (layer "In1.Cu") (pts (xy 1 1) (xy 39 1) (xy 39 29) (xy 1 29)))\n'
                '  )\n'
                '  (zone (net 2) (net_name "VDD") (layer "In2.Cu")\n'
                '    (polygon (pts (xy 1 1) (xy 39 1) (xy 39 29) (xy 1 29)))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            lp = identify_allowed_layers(p_layers, "auto")
            p_layers_bad = td / "layers_4l_bad.kicad_pcb"
            p_layers_bad.write_text(
                _insert_primitives_into_pcb(
                    p_layers.read_text(encoding="utf-8"),
                    ['  (segment (start 5 5) (end 15 5) (width 0.2) (layer "In1.Cu") (net 3))'],
                ),
                encoding="utf-8",
            )
            diff_forb = diff_tracks_on_forbidden_layers(p_layers, p_layers_bad, lp["allowed_layers"])
            dsn_f = td / "test.dsn"
            dsn_f.write_text('(pcb board (structure (layer "F.Cu" (type signal)) (layer "In1.Cu" (type signal))))\n', encoding="utf-8")
            dsn_patch = patch_dsn_forbidden_layers(dsn_f, lp["excluded_layers"])
            tests.append(
                {
                    "name": "layer_policy_auto_plane_detect_forbidden_diff_and_dsn_patch",
                    "passed": (
                        lp["ok"] is True
                        and lp["allowed_layers"] == ["F.Cu", "B.Cu"]
                        and set(lp["excluded_layers"]) == {"In1.Cu", "In2.Cu"}
                        and diff_forb["ok"] is False
                        and diff_forb["code"] == "FORBIDDEN_LAYER_TRACKS"
                        and diff_forb["by_layer"].get("In1.Cu") == 1
                        and dsn_patch["patched"] is True
                        and '(layer "In1.Cu" (type power))' in dsn_f.read_text(encoding="utf-8")
                    ),
                    "allowed_layers": lp.get("allowed_layers"),
                    "excluded_layers": lp.get("excluded_layers"),
                }
            )

            # Test 2: Algorithm A — 3-pad Connector -> TVS -> IC coupled centerline A* + obstacle detour + trombone skew + auto-lock
            p_diff = td / "diff_3pad.kicad_pcb"
            p_diff.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (31 "B.Cu" signal))\n'
                '  (gr_rect (start 0 0) (end 50 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (net 0 "") (net 1 "DIFF_P") (net 2 "DIFF_N") (net 3 "OBS_NET") (net 4 "GND")\n'
                '  (footprint "Conn:Reversible" (layer "F.Cu") (at 6 12)\n'
                '    (property "Reference" "J1")\n'
                '    (pad "A6" smd rect (at 0 0.25) (size 0.35 0.30) (layers "F.Cu") (net 1 "DIFF_P"))\n'
                '    (pad "B6" smd rect (at 0.5 0.25) (size 0.35 0.30) (layers "F.Cu") (net 1 "DIFF_P"))\n'
                '    (pad "A7" smd rect (at 0 -0.25) (size 0.35 0.30) (layers "F.Cu") (net 2 "DIFF_N"))\n'
                '    (pad "B7" smd rect (at 0.5 -0.25) (size 0.35 0.30) (layers "F.Cu") (net 2 "DIFF_N"))\n'
                '  )\n'
                '  (footprint "Prot:TVS" (layer "F.Cu") (at 18 12)\n'
                '    (property "Reference" "D1")\n'
                '    (pad "1" smd rect (at 0 0.25) (size 0.40 0.30) (layers "F.Cu") (net 1 "DIFF_P"))\n'
                '    (pad "2" smd rect (at 0 -0.25) (size 0.40 0.30) (layers "F.Cu") (net 2 "DIFF_N"))\n'
                '  )\n'
                '  (footprint "Block:Obstacle" (layer "F.Cu") (at 28 14)\n'
                '    (property "Reference" "R9")\n'
                '    (pad "1" smd rect (at 0 0) (size 2.0 2.0) (layers "F.Cu") (net 3 "OBS_NET"))\n'
                '  )\n'
                '  (footprint "Pkg:IC" (layer "F.Cu") (at 40 16)\n'
                '    (property "Reference" "U1")\n'
                '    (pad "10" smd rect (at 0 0.90) (size 0.40 0.30) (layers "F.Cu") (net 1 "DIFF_P"))\n'
                '    (pad "11" smd rect (at 0 -0.25) (size 0.40 0.30) (layers "F.Cu") (net 2 "DIFF_N"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            p_diff_out = td / "diff_3pad_routed.kicad_pcb"
            res_a = route_coupled_diff_chain(
                p_diff,
                "DIFF_P",
                "DIFF_N",
                allowed_layers=["F.Cu", "B.Cu"],
                target_gap_mm=0.15,
                track_width_mm=0.20,
                clearance_mm=0.15,
                max_skew_mm=0.25,
                min_coupling=0.70,
                lock_on_pass=True,
                out_pcb=p_diff_out,
            )
            routed_txt = p_diff_out.read_text(encoding="utf-8")
            tests.append(
                {
                    "name": "algo_a_coupled_3pad_chain_obstacle_trombone_and_autolock",
                    "passed": (
                        res_a["ok"] is True
                        and res_a["waypoints"] == ["J1", "D1", "U1"]
                        and res_a["coupled_ratio"] >= 0.70
                        and res_a["skew_mm"] <= 0.25
                        and res_a["locked"] is True
                        and len(res_a["lock_ledger"]) == 1
                        and "(locked yes)" in routed_txt
                    ),
                    "coupled_ratio": res_a.get("coupled_ratio"),
                    "skew_before_mm": res_a.get("skew_before_mm"),
                    "skew_mm": res_a.get("skew_mm"),
                    "trombone_bumps": res_a.get("trombone_bumps"),
                }
            )

            # Test 2b: Algorithm A — Intentional asymmetric pad offset triggers DRC-clean 45-deg trombone skew match!
            p_tromb = td / "diff_trombone.kicad_pcb"
            p_tromb.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
                '  (gr_rect (start 0 0) (end 45 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (net 0 "") (net 1 "DP_SKEW") (net 2 "DN_SKEW")\n'
                '  (footprint "Conn:J" (layer "F.Cu") (at 6 12)\n'
                '    (property "Reference" "J1")\n'
                '    (pad "1" smd rect (at 0 0.25) (size 0.35 0.30) (layers "F.Cu") (net 1 "DP_SKEW"))\n'
                '    (pad "2" smd rect (at 0 -0.25) (size 0.35 0.30) (layers "F.Cu") (net 2 "DN_SKEW"))\n'
                '  )\n'
                '  (footprint "Pkg:U" (layer "F.Cu") (at 34 12)\n'
                '    (property "Reference" "U1")\n'
                '    (pad "1" smd rect (at 1.5 0.25) (size 0.35 0.30) (layers "F.Cu") (net 1 "DP_SKEW"))\n'
                '    (pad "2" smd rect (at 0.0 -0.25) (size 0.35 0.30) (layers "F.Cu") (net 2 "DN_SKEW"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            p_tromb_out = td / "diff_trombone_out.kicad_pcb"
            res_tr = route_coupled_diff_chain(
                p_tromb,
                "DP_SKEW",
                "DN_SKEW",
                allowed_layers=["F.Cu", "B.Cu"],
                target_gap_mm=0.15,
                track_width_mm=0.20,
                clearance_mm=0.15,
                max_skew_mm=0.20,
                min_coupling=0.70,
                lock_on_pass=True,
                out_pcb=p_tromb_out,
            )
            tests.append(
                {
                    "name": "algo_a_trombone_skew_match_reduces_skew_below_limit",
                    "passed": (
                        res_tr["ok"] is True
                        and res_tr["trombone_bumps"] >= 1
                        and res_tr["skew_before_mm"] > 0.5
                        and res_tr["skew_mm"] <= 0.20
                        and res_tr["coupled_ratio"] >= 0.70
                        and res_tr["locked"] is True
                    ),
                    "skew_before_mm": res_tr.get("skew_before_mm"),
                    "skew_mm": res_tr.get("skew_mm"),
                    "trombone_bumps": res_tr.get("trombone_bumps"),
                    "coupled_ratio": res_tr.get("coupled_ratio"),
                }
            )

            # Test 3: Algorithm A placement conflict detector (ESD TVS placed behind IC -> DIFF_CHAIN_ORDER_PLACEMENT_CONFLICT)
            p_bad_esd = td / "diff_bad_esd.kicad_pcb"
            p_bad_esd.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
                '  (net 0 "") (net 1 "DP") (net 2 "DN")\n'
                '  (footprint "Conn:C" (layer "F.Cu") (at 5 10)\n'
                '    (property "Reference" "J1")\n'
                '    (pad "1" smd rect (at 0 0.25) (size 0.4 0.3) (layers "F.Cu") (net 1 "DP"))\n'
                '    (pad "2" smd rect (at 0 -0.25) (size 0.4 0.3) (layers "F.Cu") (net 2 "DN"))\n'
                '  )\n'
                '  (footprint "Pkg:IC" (layer "F.Cu") (at 20 10)\n'
                '    (property "Reference" "U1")\n'
                '    (pad "1" smd rect (at 0 0.25) (size 0.4 0.3) (layers "F.Cu") (net 1 "DP"))\n'
                '    (pad "2" smd rect (at 0 -0.25) (size 0.4 0.3) (layers "F.Cu") (net 2 "DN"))\n'
                '  )\n'
                '  (footprint "Prot:TVS" (layer "F.Cu") (at 32 10)\n'
                '    (property "Reference" "D1")\n'
                '    (pad "1" smd rect (at 0 0.25) (size 0.4 0.3) (layers "F.Cu") (net 1 "DP"))\n'
                '    (pad "2" smd rect (at 0 -0.25) (size 0.4 0.3) (layers "F.Cu") (net 2 "DN"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            ch_bad = infer_diff_pair_chain(p_bad_esd, "DP", "DN")
            tests.append(
                {
                    "name": "algo_a_detects_tvs_behind_ic_placement_conflict",
                    "passed": (
                        ch_bad["ok"] is True
                        and any(c["code"] == "DIFF_CHAIN_ORDER_PLACEMENT_CONFLICT" and c["component"] == "D1" for c in ch_bad["conflicts"])
                    ),
                    "conflicts": ch_bad.get("conflicts"),
                }
            )

            # Test 4: Algorithm B — 0.50 mm pitch QFN under 2oz heavy-copper rules (0.19 mm clr, 0.50 mm via -> 2 staggered rows)
            qfn_pads: list[str] = []
            net_decls = ['  (net 0 "")', '  (net 1 "GND")']
            nid = 2
            # 4 sides x 4 pads @ 0.50 mm pitch around (20, 20), plus central EP pad
            qfn_pads.append('    (pad "17" smd rect (at 0 0) (size 2.0 2.0) (layers "F.Cu") (net 1 "GND"))')
            pnum = 1
            for k in range(4):
                off = -0.75 + k * 0.50
                for px, py, sx, sy in (
                    (off, -2.0, 0.25, 0.65),
                    (off, 2.0, 0.25, 0.65),
                    (-2.0, off, 0.65, 0.25),
                    (2.0, off, 0.65, 0.25),
                ):
                    net_decls.append(f'  (net {nid} "IO_{pnum}")')
                    qfn_pads.append(
                        f'    (pad "{pnum}" smd rect (at {px:.2f} {py:.2f}) (size {sx:.2f} {sy:.2f}) (layers "F.Cu") (net {nid} "IO_{pnum}"))'
                    )
                    nid += 1
                    pnum += 1
            p_qfn = td / "qfn_2oz.kicad_pcb"
            p_qfn.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (31 "B.Cu" signal))\n'
                '  (gr_rect (start 0 0) (end 40 40) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                + "\n".join(net_decls) + "\n"
                '  (footprint "Pkg:QFN16_0.5mm" (layer "F.Cu") (at 20 20)\n'
                '    (property "Reference" "U1")\n'
                + "\n".join(qfn_pads) + "\n"
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            p_qfn_out = td / "qfn_2oz_fanned.kicad_pcb"
            res_b = synthesize_staggered_fanout(
                p_qfn,
                refs=["U1"],
                via_dia_mm=0.50,
                via_drill_mm=0.25,
                clearance_mm=0.19,
                track_width_mm=0.19,
                out_pcb=p_qfn_out,
            )
            r_u1 = res_b["refs"][0]
            tests.append(
                {
                    "name": "algo_b_qfn_0p5mm_2oz_multi_row_staggered_fanout",
                    "passed": (
                        res_b["ok"] is True
                        and r_u1["stagger_rows"] == 2
                        and r_u1["pads_fanned_out"] == 16
                        and r_u1["pads_blocked"] == 0
                        and r_u1["vias_added"] == 16
                    ),
                    "u1_summary": r_u1,
                }
            )

            # Test 5: Algorithm C — Collinear merge + dangling stub + dead via + redundant signal cycle removal, PRESERVING power loop!
            p_clean = td / "clean_copper.kicad_pcb"
            p_clean.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
                '  (net 0 "") (net 1 "SIG_LOOP") (net 2 "VDD_5V")\n'
                '  (footprint "R:1" (layer "F.Cu") (at 10 10)\n'
                '    (property "Reference" "R1")\n'
                '    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 1 "SIG_LOOP"))\n'
                '    (pad "2" smd rect (at 0 6) (size 0.8 0.8) (layers "F.Cu") (net 2 "VDD_5V"))\n'
                '  )\n'
                '  (footprint "R:2" (layer "F.Cu") (at 20 10)\n'
                '    (property "Reference" "R2")\n'
                '    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 1 "SIG_LOOP"))\n'
                '    (pad "2" smd rect (at 0 6) (size 0.8 0.8) (layers "F.Cu") (net 2 "VDD_5V"))\n'
                '  )\n'
                # Collinear pair on SIG_LOOP direct path (10,10)->(15,10)->(20,10)
                '  (segment (start 10 10) (end 15 10) (width 0.2) (layer "F.Cu") (net 1))\n'
                '  (segment (start 15 10) (end 20 10) (width 0.2) (layer "F.Cu") (net 1))\n'
                # Redundant long cycle detour on SIG_LOOP (10,10)->(10,5)->(20,5)->(20,10)
                '  (segment (start 10 10) (end 10 5) (width 0.2) (layer "F.Cu") (net 1))\n'
                '  (segment (start 10 5) (end 20 5) (width 0.2) (layer "F.Cu") (net 1))\n'
                '  (segment (start 20 5) (end 20 10) (width 0.2) (layer "F.Cu") (net 1))\n'
                # Dangling stub + dead via on SIG_LOOP
                '  (segment (start 20 10) (end 24 10) (width 0.2) (layer "F.Cu") (net 1))\n'
                '  (via (at 24 10) (size 0.5) (drill 0.25) (layers "F.Cu" "B.Cu") (net 1))\n'
                # Power loop on VDD_5V MUST BE PRESERVED!
                '  (segment (start 10 16) (end 20 16) (width 0.5) (layer "F.Cu") (net 2))\n'
                '  (segment (start 10 16) (end 10 20) (width 0.5) (layer "F.Cu") (net 2))\n'
                '  (segment (start 10 20) (end 20 20) (width 0.5) (layer "F.Cu") (net 2))\n'
                '  (segment (start 20 20) (end 20 16) (width 0.5) (layer "F.Cu") (net 2))\n'
                ')\n',
                encoding="utf-8",
            )
            p_clean_out = td / "clean_copper_out.kicad_pcb"
            res_c = clean_redundant_copper(p_clean, out_pcb=p_clean_out)
            emir = _load_em_geometry_ir()
            ir_cleaned = emir.extract_board_ir(p_clean_out)
            pwr_segs_left = [s for s in ir_cleaned.segments if s.net == "VDD_5V"]
            sig_segs_left = [s for s in ir_cleaned.segments if s.net == "SIG_LOOP"]
            tests.append(
                {
                    "name": "algo_c_collinear_stub_dead_via_cycle_and_power_loop_preserve",
                    "passed": (
                        res_c["ok"] is True
                        and res_c["collinear_merges"] >= 1
                        and res_c["dangling_stubs_removed"] >= 1
                        and res_c["dead_vias_removed"] == 1
                        and res_c["redundant_cycle_segments_removed"] == 3
                        and len(pwr_segs_left) == 4
                        and len(sig_segs_left) == 1
                        and "VDD_5V" in res_c["protected_nets"]
                    ),
                    "cleaner_stats": res_c,
                }
            )

            # Test 6: Algorithm D — `polylabel` GND island stitcher respecting galvanic isolation keepout moat!
            p_isl = td / "gnd_islands.kicad_pcb"
            p_isl.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (31 "B.Cu" signal))\n'
                '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (net 0 "") (net 1 "GND")\n'
                '  (zone (net 1) (net_name "GND") (layer "In1.Cu")\n'
                '    (polygon (pts (xy 1 1) (xy 39 1) (xy 39 29) (xy 1 29)))\n'
                '    (filled_polygon (layer "In1.Cu") (pts (xy 1 1) (xy 39 1) (xy 39 29) (xy 1 29)))\n'
                '  )\n'
                # Safe isolated GND island on F.Cu at [5..13, 5..13] (overlaps In1.Cu) -> SHOULD BE STITCHED!
                '  (zone (net 1) (net_name "GND") (layer "F.Cu")\n'
                '    (polygon (pts (xy 5 5) (xy 13 5) (xy 13 13) (xy 5 13)))\n'
                '    (filled_polygon (layer "F.Cu") (pts (xy 5 5) (xy 13 5) (xy 13 13) (xy 5 13)))\n'
                '  )\n'
                # Isolated GND island inside a galvanic isolation keepout moat at [25..33, 5..13] -> MUST NOT BE STITCHED!
                '  (zone (net 1) (net_name "GND") (layer "F.Cu")\n'
                '    (polygon (pts (xy 25 5) (xy 33 5) (xy 33 13) (xy 25 13)))\n'
                '    (filled_polygon (layer "F.Cu") (pts (xy 25 5) (xy 33 5) (xy 33 13) (xy 25 13)))\n'
                '  )\n'
                '  (zone (net 0) (net_name "") (layers "*.Cu")\n'
                '    (keepout (tracks not_allowed) (vias not_allowed) (pads allowed) (copperpour not_allowed) (footprints allowed))\n'
                '    (polygon (pts (xy 24 4) (xy 34 4) (xy 34 14) (xy 24 14)))\n'
                '  )\n'
                '  (footprint "C:1" (layer "F.Cu") (at 9 9)\n'
                '    (property "Reference" "C1")\n'
                '    (pad "1" smd rect (at 0 0) (size 1.0 1.0) (layers "F.Cu") (net 1 "GND"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            p_isl_out = td / "gnd_islands_stitched.kicad_pcb"
            res_d = stitch_isolated_islands(p_isl, stitch_nets=["GND"], out_pcb=p_isl_out)
            # Ensure NO via landed inside the keepout moat [24..34, 4..14] nor on pad C1.1 at (9,9)
            no_moat_hit = all(not (23.5 <= v["x_mm"] <= 34.5 and 3.5 <= v["y_mm"] <= 14.5) for v in res_d["placed_vias"])
            no_vippo = all(math.hypot(v["x_mm"] - 9.0, v["y_mm"] - 9.0) > 0.75 for v in res_d["placed_vias"])
            tests.append(
                {
                    "name": "algo_d_polylabel_gnd_island_stitcher_respects_keepout_and_vippo",
                    "passed": (
                        res_d["ok"] is True
                        and res_d["pad_carrying_islands"] == 1
                        and res_d["copper_only_islands"] == 1
                        and res_d["islands_stitched"] == 1
                        and res_d["islands_unbridgeable"] == 1
                        and res_d["vias_added"] >= 1
                        and no_moat_hit
                        and no_vippo
                    ),
                    "stitch_result": res_d,
                }
            )

            # Test 7: Algorithm E — Parallel off-pad via-bank reinforcer for 3.0 A @ 1.0 A/via -> needs ceil(3/0.85)=4 vias off-pad!
            p_vb = td / "via_bank.kicad_pcb"
            p_vb.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (31 "B.Cu" signal))\n'
                '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (net 0 "") (net 1 "VBUS_20V")\n'
                '  (zone (net 1) (net_name "VBUS_20V") (layer "F.Cu")\n'
                '    (polygon (pts (xy 5 5) (xy 20 5) (xy 20 20) (xy 5 20)))\n'
                '    (filled_polygon (layer "F.Cu") (pts (xy 5 5) (xy 20 5) (xy 20 20) (xy 5 20)))\n'
                '  )\n'
                '  (zone (net 1) (net_name "VBUS_20V") (layer "B.Cu")\n'
                '    (polygon (pts (xy 5 5) (xy 20 5) (xy 20 20) (xy 5 20)))\n'
                '    (filled_polygon (layer "B.Cu") (pts (xy 5 5) (xy 20 5) (xy 20 20) (xy 5 20)))\n'
                '  )\n'
                '  (footprint "FET:Q1" (layer "F.Cu") (at 12 12)\n'
                '    (property "Reference" "Q1")\n'
                '    (pad "1" smd rect (at 0 0) (size 2.0 2.0) (layers "F.Cu") (net 1 "VBUS_20V"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            p_vb_out = td / "via_bank_out.kicad_pcb"
            res_e = reinforce_via_bank(
                p_vb,
                net="VBUS_20V",
                target_a=3.0,
                near_xy=(12.0, 12.0),
                max_via_a=1.0,
                out_pcb=p_vb_out,
            )
            coords = res_e["coordinates"]
            off_pad = all(max(abs(x - 12.0) - 1.0, 0.0) > 0.25 or max(abs(y - 12.0) - 1.0, 0.0) > 0.25 for x, y in coords)
            pairwise_ok = all(
                math.hypot(coords[i][0] - coords[j][0], coords[i][1] - coords[j][1]) >= 0.69
                for i in range(len(coords))
                for j in range(i + 1, len(coords))
            )
            tests.append(
                {
                    "name": "algo_e_parallel_offpad_via_bank_reinforcer",
                    "passed": (
                        res_e["ok"] is True
                        and res_e["needed_vias"] == 4
                        and res_e["vias_added"] == 4
                        and res_e["estimated_max_via_a"] <= 0.85
                        and off_pad
                        and pairwise_ok
                    ),
                    "via_bank_result": res_e,
                }
            )

            # Test 8: Regression — Trailing `#` S-expr comment, P/N polarity swap, fanout vs foreign via,
            # midpoint pad + T-branch + meander + footprint-local keepout + trapezoid rect_delta + min_hole_to_hole + 40nm shift
            p_cmt = td / "trailing_hash_cmt.kicad_pcb"
            p_cmt.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
                '  (net 0 "") (net 1 "SIG_CMT")\n'
                '  (footprint "R:1" (layer "F.Cu") (at 10 10)\n'
                '    (property "Reference" "R1")\n'
                '    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 1 "SIG_CMT"))\n'
                '  )\n'
                '  (footprint "R:2" (layer "F.Cu") (at 20 10)\n'
                '    (property "Reference" "R2")\n'
                '    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 1 "SIG_CMT"))\n'
                '  )\n'
                '  (segment (start 10 10) (end 15 10) (width 0.2) (layer "F.Cu") (net 1))\n'
                '  (segment (start 15 10) (end 20 10) (width 0.2) (layer "F.Cu") (net 1))\n'
                ')\n'
                '# audit note (example)\n',
                encoding="utf-8",
            )
            p_cmt_out = td / "trailing_hash_cmt_out.kicad_pcb"
            res_cmt = clean_redundant_copper(p_cmt, out_pcb=p_cmt_out)
            ir_cmt = _extract_board_ir_safe(emir, p_cmt_out)

            # 40 nm shift on forbidden layer must be detected
            p_nm_a = td / "nm_a.kicad_pcb"
            p_nm_b = td / "nm_b.kicad_pcb"
            p_nm_a.write_text(
                '(kicad_pcb (version 20241229) (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (31 "B.Cu" signal)) '
                '(net 0 "") (net 1 "N1") (segment (start 10.00000 10.00000) (end 20.00000 10.00000) (width 0.2) (layer "In1.Cu") (net 1)))\n',
                encoding="utf-8",
            )
            p_nm_b.write_text(
                '(kicad_pcb (version 20241229) (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (31 "B.Cu" signal)) '
                '(net 0 "") (net 1 "N1") (segment (start 10.00000 10.00004) (end 20.00000 10.00004) (width 0.2) (layer "In1.Cu") (net 1)))\n',
                encoding="utf-8",
            )
            nm_res = diff_tracks_on_forbidden_layers(p_nm_a, p_nm_b, ["F.Cu", "B.Cu"])

            # Swapped P/N polarity must NOT lock or pass
            p_sw = td / "diff_swapped.kicad_pcb"
            p_sw.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
                '  (gr_rect (start 0 0) (end 45 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (net 0 "") (net 1 "DP") (net 2 "DN")\n'
                '  (footprint "C:J" (layer "F.Cu") (at 6 12) (property "Reference" "J1")\n'
                '    (pad "1" smd rect (at 0 0.25) (size 0.35 0.30) (layers "F.Cu") (net 1 "DP"))\n'
                '    (pad "2" smd rect (at 0 -0.25) (size 0.35 0.30) (layers "F.Cu") (net 2 "DN"))\n'
                '  )\n'
                '  (footprint "P:U" (layer "F.Cu") (at 34 12) (property "Reference" "U1")\n'
                '    (pad "1" smd rect (at 0 -0.25) (size 0.35 0.30) (layers "F.Cu") (net 1 "DP"))\n'
                '    (pad "2" smd rect (at 0 0.25) (size 0.35 0.30) (layers "F.Cu") (net 2 "DN"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            res_sw = route_coupled_diff_chain(p_sw, "DP", "DN", lock_on_pass=True, out_pcb=td / "diff_swapped_out.kicad_pcb")

            # Trapezoid rect_delta VIPPO + footprint-local keepout + min_hole_to_hole=0.60mm
            p_tr = td / "trap_ko_h2h.kicad_pcb"
            p_tr.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (31 "B.Cu" signal))\n'
                '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (net 0 "") (net 1 "GND")\n'
                '  (zone (net 1) (net_name "GND") (layer "In1.Cu")\n'
                '    (polygon (pts (xy 1 1) (xy 39 1) (xy 39 29) (xy 1 29)))\n'
                '    (filled_polygon (layer "In1.Cu") (pts (xy 1 1) (xy 39 1) (xy 39 29) (xy 1 29)))\n'
                '  )\n'
                '  (zone (net 1) (net_name "GND") (layer "F.Cu")\n'
                '    (polygon (pts (xy 5 5) (xy 15 5) (xy 15 15) (xy 5 15)))\n'
                '    (filled_polygon (layer "F.Cu") (pts (xy 5 5) (xy 15 5) (xy 15 15) (xy 5 15)))\n'
                '  )\n'
                '  (footprint "KO:FP" (layer "F.Cu") (at 10 10) (property "Reference" "M1")\n'
                '    (zone (net 0) (net_name "") (layers "*.Cu")\n'
                '      (keepout (tracks not_allowed) (vias not_allowed) (pads allowed) (copperpour allowed) (footprints allowed))\n'
                '      (polygon (pts (xy -6 -6) (xy 6 -6) (xy 6 6) (xy -6 6)))\n'
                '    )\n'
                '  )\n'
                '  (zone (net 1) (net_name "GND") (layer "F.Cu")\n'
                '    (polygon (pts (xy 20 8) (xy 32 8) (xy 32 18) (xy 20 18)))\n'
                '    (filled_polygon (layer "F.Cu") (pts (xy 20 8) (xy 32 8) (xy 32 18) (xy 20 18)))\n'
                '  )\n'
                '  (footprint "T:FP" (layer "F.Cu") (at 26 13) (property "Reference" "T1")\n'
                '    (pad "1" smd trapezoid (at 0 0) (size 4 2) (rect_delta 0 3.6) (layers "F.Cu") (net 1 "GND"))\n'
                '  )\n'
                '  (via (at 21.5 13) (size 0.5) (drill 0.3) (layers "F.Cu" "B.Cu") (net 0))\n'
                ')\n',
                encoding="utf-8",
            )
            (td / "trap_ko_h2h.kicad_pro").write_text(
                json.dumps({"board": {"design_settings": {"rules": {"min_hole_to_hole": 0.60, "min_via_diameter": 0.50, "min_through_hole_diameter": 0.25}}}}),
                encoding="utf-8",
            )
            p_tr_out = td / "trap_ko_h2h_out.kicad_pcb"
            res_tr_ko = stitch_isolated_islands(p_tr, stitch_nets=["GND"], out_pcb=p_tr_out)
            no_fp_ko = all(not (4.0 <= v["x_mm"] <= 16.0 and 4.0 <= v["y_mm"] <= 16.0) for v in res_tr_ko["placed_vias"])
            h2h_ok = all(math.hypot(v["x_mm"] - 21.5, v["y_mm"] - 13.0) - 0.15 - 0.125 >= 0.595 for v in res_tr_ko["placed_vias"])
            vippo_tr_clean = extract_vippo_contacts(p_tr_out)["vippo_count"] == 0
            p_tr_bad = td / "trap_bad_vippo.kicad_pcb"
            p_tr_bad.write_text(
                _insert_primitives_into_pcb(p_tr.read_text(encoding="utf-8"), ['  (via (at 29.0 13.8) (size 0.5) (drill 0.25) (layers "F.Cu" "B.Cu") (net 1))']),
                encoding="utf-8",
            )
            vippo_tr_caught = extract_vippo_contacts(p_tr_bad)["vippo_count"] == 1

            tests.append(
                {
                    "name": "p7b_audit_regressions_sexpr_40nm_polarity_fpko_trapezoid_h2h",
                    "passed": (
                        res_cmt["ok"] is True
                        and res_cmt["segments_after"] == 1
                        and len(ir_cmt.segments) == 1
                        and nm_res["ok"] is False
                        and res_sw["ok"] is False
                        and res_sw["locked"] is False
                        and res_tr_ko["vias_added"] >= 1
                        and no_fp_ko
                        and h2h_ok
                        and vippo_tr_clean
                        and vippo_tr_caught
                    ),
                    "details": {
                        "cmt_segs": len(ir_cmt.segments),
                        "nm_caught": not nm_res["ok"],
                        "swap_rejected": (not res_sw["ok"]) and (not res_sw["locked"]),
                        "no_fp_ko": no_fp_ko,
                        "h2h_ok": h2h_ok,
                        "vippo_tr_clean": vippo_tr_clean,
                        "vippo_tr_caught": vippo_tr_caught,
                    },
                }
            )

            # Test 9 (rc2): Algorithm F — Off-Pad VIPPO Nudger (`nudge_vippos_off_pads`) + Inline-pad Diff-Pair Escape
            p_vippo = td / "vippo_nudge.kicad_pcb"
            p_vippo_txt = (
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (31 "B.Cu" signal))\n'
                '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (net 0 "") (net 1 "SIG1") (net 2 "GND") (net 3 "OBS")\n'
                '  (zone (net 2) (net_name "GND") (layer "In1.Cu")\n'
                '    (polygon (pts (xy 1 1) (xy 39 1) (xy 39 29) (xy 1 29)))\n'
                '  )\n'
                '  (footprint "R:0603" (layer "F.Cu") (at 12 12)\n'
                '    (property "Reference" "R1")\n'
                '    (pad "1" smd rect (at 0 0) (size 0.9 0.9) (layers "F.Cu") (net 1 "SIG1"))\n'
                '    (pad "2" smd rect (at 2.0 0) (size 0.9 0.9) (layers "F.Cu") (net 2 "GND"))\n'
                '  )\n'
                '  (footprint "R:0603" (layer "F.Cu") (at 24 12)\n'
                '    (property "Reference" "R2")\n'
                '    (pad "1" smd rect (at 0 0) (size 0.9 0.9) (layers "F.Cu") (net 1 "SIG1"))\n'
                '  )\n'
                '  (segment (start 12 10.6) (end 14 10.6) (width 0.2) (layer "F.Cu") (net 3))\n'
                '  (via (at 12 12) (size 0.5) (drill 0.25) (layers "F.Cu" "B.Cu") (net 1))\n'
                '  (segment (start 12 12) (end 24 12) (width 0.2) (layer "B.Cu") (net 1))\n'
                '  (via (at 14 12) (size 0.5) (drill 0.25) (layers "F.Cu" "B.Cu") (net 2))\n'
                ')\n'
            )
            p_vippo.write_text(p_vippo_txt, encoding="utf-8")
            vippo_before = extract_vippo_contacts(p_vippo)["vippo_count"]
            nudge_res = nudge_vippos_off_pads(p_vippo_txt, clearance_mm=0.20, allowed_layers=["F.Cu", "B.Cu"])
            p_vippo_out = td / "vippo_nudge_out.kicad_pcb"
            p_vippo_out.write_text(nudge_res["pcb_text"], encoding="utf-8")
            vippo_after = extract_vippo_contacts(p_vippo_out)["vippo_count"]
            ir_nudged = _extract_board_ir_safe(emir, p_vippo_out)
            # Verify SIG1 and GND both got F.Cu neck segments and B.Cu remained connected
            sig1_f_segs = [s for s in ir_nudged.segments if s.net == "SIG1" and s.layer == "F.Cu"]
            gnd_f_segs = [s for s in ir_nudged.segments if s.net == "GND" and s.layer == "F.Cu"]
            sig1_b_segs = [s for s in ir_nudged.segments if s.net == "SIG1" and s.layer == "B.Cu"]

            # Inline-pad TVS diff-pair chain (D1 has P & N inline on same Y, consistent polarity J1->D1->U1)
            p_inline = td / "diff_inline_tvs.kicad_pcb"
            p_inline.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
                '  (gr_rect (start 0 0) (end 45 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (net 0 "") (net 1 "CAN_H") (net 2 "CAN_L")\n'
                '  (footprint "Conn:J" (layer "F.Cu") (at 6 15) (property "Reference" "J1")\n'
                '    (pad "1" smd rect (at 0 -0.8) (size 0.5 0.5) (layers "F.Cu") (net 1 "CAN_H"))\n'
                '    (pad "2" smd rect (at 0 0.8) (size 0.5 0.5) (layers "F.Cu") (net 2 "CAN_L"))\n'
                '  )\n'
                '  (footprint "Prot:TVS" (layer "F.Cu") (at 20 15) (property "Reference" "D1")\n'
                '    (pad "1" smd rect (at -0.9 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "CAN_H"))\n'
                '    (pad "2" smd rect (at 0.9 0) (size 0.5 0.5) (layers "F.Cu") (net 2 "CAN_L"))\n'
                '  )\n'
                '  (footprint "Pkg:U" (layer "F.Cu") (at 34 15) (property "Reference" "U1")\n'
                '    (pad "1" smd rect (at 0 -0.6) (size 0.5 0.5) (layers "F.Cu") (net 1 "CAN_H"))\n'
                '    (pad "2" smd rect (at 0 0.6) (size 0.5 0.5) (layers "F.Cu") (net 2 "CAN_L"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            res_inline = route_coupled_diff_chain(
                p_inline,
                "CAN_H",
                "CAN_L",
                allowed_layers=["F.Cu", "B.Cu"],
                target_gap_mm=0.20,
                track_width_mm=0.20,
                clearance_mm=0.20,
                lock_on_pass=False,
                out_pcb=td / "diff_inline_tvs_out.kicad_pcb",
            )
            tests.append(
                {
                    "name": "rc2_vippo_nudger_and_inline_tvs_diff_escape",
                    "passed": (
                        vippo_before == 2
                        and nudge_res["ok"] is True
                        and nudge_res["vippos_detected"] == 2
                        and nudge_res["vippos_repaired"] == 2
                        and nudge_res["vippos_remaining"] == 0
                        and vippo_after == 0
                        and len(sig1_f_segs) >= 1
                        and len(gnd_f_segs) >= 1
                        and len(sig1_b_segs) >= 1
                        and res_inline["ok"] is True
                        and res_inline["segments_added"] > 0
                    ),
                    "vippo_before": vippo_before,
                    "vippo_after": vippo_after,
                    "vippo_repaired": nudge_res.get("vippos_repaired"),
                    "inline_diff_ok": res_inline.get("ok"),
                    "inline_diff_reason": res_inline.get("reason"),
                }
            )

            # Test 10 (v7.1.0): Algorithm G — High-Current Power-Pour Pre-Router + Inductor Keepout + BoardTransaction
            p_pp_dir = td / "v71_power_pour"
            p_pp_dir.mkdir()
            p_pp = p_pp_dir / "pwr_stage.kicad_pcb"
            p_pp.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (31 "B.Cu" signal))\n'
                '  (gr_rect (start 0 0) (end 60 40) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (net 0 "") (net 1 "VBUS") (net 2 "SW") (net 3 "VOUT") (net 4 "GND")\n'
                '  (footprint "FET:Q1" (layer "F.Cu") (at 10 20)\n'
                '    (property "Reference" "Q1")\n'
                '    (pad "1" smd rect (at 0 -2) (size 2.0 2.0) (layers "F.Cu") (net 1 "VBUS"))\n'
                '    (pad "2" smd rect (at 0 2) (size 2.0 2.0) (layers "F.Cu") (net 2 "SW"))\n'
                '  )\n'
                '  (footprint "Cap:C1" (layer "F.Cu") (at 18 18)\n'
                '    (property "Reference" "C1")\n'
                '    (pad "1" smd rect (at 0 0) (size 1.6 1.6) (layers "F.Cu") (net 1 "VBUS"))\n'
                '    (pad "2" smd rect (at 0 4) (size 1.6 1.6) (layers "F.Cu") (net 4 "GND"))\n'
                '  )\n'
                '  (footprint "Ind:L_PWR" (layer "F.Cu") (at 32 20)\n'
                '    (property "Reference" "L1")\n'
                '    (pad "1" smd rect (at -5 0) (size 3.0 6.0) (layers "F.Cu") (net 2 "SW"))\n'
                '    (pad "2" smd rect (at 5 0) (size 3.0 6.0) (layers "F.Cu") (net 3 "VOUT"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            (p_pp_dir / "pwr_stage.kicad_pro").write_text('{"board":{}}', encoding="utf-8")
            pp_sha_before = hashlib.sha256(p_pp.read_bytes()).hexdigest()
            res_pp_dry = run_power_pour(
                p_pp,
                {"VBUS": 10.0, "SW": 10.0},
                copper_oz=2.0,
                temp_rise_c=20.0,
                dry_run=True,
            )
            pp_sha_after_dry = hashlib.sha256(p_pp.read_bytes()).hexdigest()
            res_pp_apply = run_power_pour(
                p_pp,
                {"VBUS": 10.0, "SW": 10.0},
                copper_oz=2.0,
                temp_rise_c=20.0,
                dry_run=False,
            )
            # Re-run must be idempotent (no duplicate zones or keepouts!)
            res_pp_rerun = run_power_pour(
                p_pp,
                {"VBUS": 10.0, "SW": 10.0},
                copper_oz=2.0,
                temp_rise_c=20.0,
                dry_run=False,
            )
            # Re-run with replace=True must remove old zones and re-emit cleanly without duplicating!
            res_pp_replace = run_power_pour(
                p_pp,
                {"VBUS": 10.0, "SW": 10.0},
                copper_oz=2.0,
                temp_rise_c=20.0,
                dry_run=False,
                replace=True,
            )
            pp_txt_after = p_pp.read_text(encoding="utf-8")
            pp_zone_count_after_replace = sum(
                1 for tag, _, _, raw in _extract_top_level_spans(pp_txt_after) if tag == "zone" and "(keepout" not in raw
            )
            ipc_10a_2oz = ipc2152_outer_track_width_mm(10.0, copper_oz=2.0, temp_rise_c=20.0)["required_width_mm"]
            tests.append(
                {
                    "name": "v71_power_pour_ipc2152_zone_inductor_keepout_and_idempotency",
                    "passed": (
                        2.0 < ipc_10a_2oz < 3.0
                        and res_pp_dry["ok"] is True
                        and pp_sha_after_dry == pp_sha_before
                        and len(res_pp_dry["synthesized_zones"]) == 2
                        and len(res_pp_dry["inductor_keepouts_added"]) == 1
                        and res_pp_apply["ok"] is True
                        and res_pp_apply["transaction"]["mutated"] is True
                        and "(keepout (tracks not_allowed)" in pp_txt_after
                        and "(connect_pads yes (clearance 0.25))" in pp_txt_after
                        and "(priority 4)" in pp_txt_after
                        and "thermal_bridge_width 0.5" not in pp_txt_after
                        and len(res_pp_rerun["synthesized_zones"]) == 0
                        and len(res_pp_rerun["inductor_keepouts_added"]) == 0
                        and res_pp_replace["ok"] is True
                        and len(res_pp_replace["replaced_zones"]) == 2
                        and len(res_pp_replace["synthesized_zones"]) == 2
                        and pp_zone_count_after_replace == 2
                    ),
                    "ipc_10a_2oz_mm": ipc_10a_2oz,
                    "zones_added": len(res_pp_apply["synthesized_zones"]),
                    "keepouts_added": len(res_pp_apply["inductor_keepouts_added"]),
                    "rerun_zones": len(res_pp_rerun["synthesized_zones"]),
                    "rerun_keepouts": len(res_pp_rerun["inductor_keepouts_added"]),
                    "replaced_zones": len(res_pp_replace["replaced_zones"]),
                    "zone_count_after_replace": pp_zone_count_after_replace,
                }
            )

            # Test 11 (v7.1.0): Algorithm H — Copper Craftsmanship & Isolation Barrier Audit (all 7 codes)
            p_aud = td / "v71_audit.kicad_pcb"
            p_aud.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (31 "B.Cu" signal))\n'
                '  (gr_rect (start 0 0) (end 80 60) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (net 0 "") (net 1 "VBUS") (net 2 "SW") (net 3 "VOUT") (net 4 "GND")\n'
                '  (net 5 "SIG_NOISY") (net 6 "ISO_GND") (net 7 "ISO_SIG") (net 8 "PRI_SIG")\n'
                '  (net 9 "CH1_SP") (net 10 "CH1_SN") (net 11 "AVDD")\n'
                # High-current VBUS with only 1.0mm trace (no pour -> POWER_NET_MISSING_POUR)
                '  (segment (start 5 10) (end 20 10) (width 1.0) (layer "F.Cu") (net 1))\n'
                # Fragmented SW zone on F.Cu (2 disconnected filled_polygons -> POWER_ZONE_FRAGMENTED)
                '  (zone (net 2) (net_name "SW") (layer "F.Cu")\n'
                '    (polygon (pts (xy 5 15) (xy 25 15) (xy 25 25) (xy 5 25)))\n'
                '    (filled_polygon (layer "F.Cu") (pts (xy 5 15) (xy 12 15) (xy 12 22) (xy 5 22)))\n'
                '    (filled_polygon (layer "F.Cu") (pts (xy 18 15) (xy 25 15) (xy 25 22) (xy 18 22)))\n'
                '  )\n'
                # Power inductor L1 with foreign F.Cu signal trace SIG_NOISY underneath (-> TRACE_UNDER_POWER_INDUCTOR)
                '  (footprint "Ind:L1" (layer "F.Cu") (at 35 15)\n'
                '    (property "Reference" "L1")\n'
                '    (pad "1" smd rect (at -5 0) (size 3 6) (layers "F.Cu") (net 2 "SW"))\n'
                '    (pad "2" smd rect (at 5 0) (size 3 6) (layers "F.Cu") (net 3 "VOUT"))\n'
                '  )\n'
                '  (segment (start 30 15) (end 40 15) (width 0.2) (layer "F.Cu") (net 5))\n'
                # Isolation barrier: straddler U_ISO, primary diode D1, isolated diode D4 at 1.2 mm (-> ISOLATION_CREEPAGE_PINCH)
                '  (footprint "ISO:U_ISO" (layer "F.Cu") (at 55 30)\n'
                '    (property "Reference" "U2")\n'
                '    (pad "1" smd rect (at -4 0) (size 1 1) (layers "F.Cu") (net 4 "GND"))\n'
                '    (pad "2" smd rect (at 4 0) (size 1 1) (layers "F.Cu") (net 6 "ISO_GND"))\n'
                '  )\n'
                '  (footprint "Diode:D1" (layer "F.Cu") (at 52 15)\n'
                '    (property "Reference" "D1")\n'
                '    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 4 "GND"))\n'
                '    (pad "2" smd rect (at 0 2) (size 1 1) (layers "F.Cu") (net 8 "PRI_SIG"))\n'
                '  )\n'
                '  (footprint "Diode:D4" (layer "F.Cu") (at 54.2 15)\n'
                '    (property "Reference" "D4")\n'
                '    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 6 "ISO_GND"))\n'
                '    (pad "2" smd rect (at 0 2) (size 1 1) (layers "F.Cu") (net 7 "ISO_SIG"))\n'
                '  )\n'
                # Mounting hole H3 bridging GND and ISO_GND within washer+creepage (-> MOUNTING_HOLE_IN_ISOLATION_BARRIER)
                '  (footprint "MountingHole:MountingHole_3.2mm_M3" (layer "F.Cu") (at 55 45)\n'
                '    (property "Reference" "H3")\n'
                '    (pad "" np_thru_hole circle (at 0 0) (size 3.2 3.2) (drill 3.2) (layers "*.Cu" "*.Mask"))\n'
                '  )\n'
                '  (zone (net 4) (net_name "GND") (layer "B.Cu")\n'
                '    (polygon (pts (xy 2 2) (xy 53 2) (xy 53 58) (xy 2 58)))\n'
                '    (filled_polygon (layer "B.Cu") (pts (xy 2 2) (xy 53 2) (xy 53 20) (xy 2 20)))\n'
                '    (filled_polygon (layer "B.Cu") (pts (xy 48 40) (xy 53 40) (xy 53 50) (xy 48 50)))\n'
                '  )\n'
                '  (zone (net 6) (net_name "ISO_GND") (layer "B.Cu")\n'
                '    (polygon (pts (xy 57 38) (xy 78 38) (xy 78 58) (xy 57 58)))\n'
                '    (filled_polygon (layer "B.Cu") (pts (xy 57 38) (xy 78 38) (xy 78 58) (xy 57 58)))\n'
                '  )\n'
                # Kelvin pair CH1_SP (10mm) vs CH1_SN (25mm) -> delta 15mm (-> KELVIN_PAIR_LENGTH_MISMATCH)
                '  (segment (start 10 35) (end 20 35) (width 0.2) (layer "F.Cu") (net 9))\n'
                '  (segment (start 10 38) (end 35 38) (width 0.2) (layer "F.Cu") (net 10))\n'
                # Analog ADC U1 in voided B.Cu ground region [10..30, 30..50] (-> ANALOG_GROUND_VOID_EXCESSIVE)
                '  (footprint "Pkg:QFP32" (layer "F.Cu") (at 20 40)\n'
                '    (property "Reference" "U1")\n'
                '    (property "Value" "ADC24_8CH")\n'
                '    (pad "1" smd rect (at -3 -3) (size 0.5 0.5) (layers "F.Cu") (net 9 "CH1_SP"))\n'
                '    (pad "2" smd rect (at -2 -3) (size 0.5 0.5) (layers "F.Cu") (net 10 "CH1_SN"))\n'
                '    (pad "3" smd rect (at -1 -3) (size 0.5 0.5) (layers "F.Cu") (net 11 "AVDD"))\n'
                '    (pad "4" smd rect (at 0 -3) (size 0.5 0.5) (layers "F.Cu") (net 4 "GND"))\n'
                '    (pad "5" smd rect (at 1 -3) (size 0.5 0.5) (layers "F.Cu") (net 4 "GND"))\n'
                '    (pad "6" smd rect (at 2 -3) (size 0.5 0.5) (layers "F.Cu") (net 4 "GND"))\n'
                '    (pad "7" smd rect (at 3 -3) (size 0.5 0.5) (layers "F.Cu") (net 4 "GND"))\n'
                '    (pad "8" smd rect (at 3 3) (size 0.5 0.5) (layers "F.Cu") (net 4 "GND"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            res_aud = audit_copper_craftsmanship(
                p_aud,
                power_nets={"VBUS": 10.0, "SW": 10.0},
                copper_oz=1.0,
                temp_rise_c=20.0,
                m3_washer_radius_mm=3.5,
                creepage_min_mm=2.5,
            )
            aud_codes = {f["code"] for f in res_aud["findings"]}
            expected_codes = {
                "POWER_NET_MISSING_POUR",
                "POWER_ZONE_FRAGMENTED",
                "TRACE_UNDER_POWER_INDUCTOR",
                "MOUNTING_HOLE_IN_ISOLATION_BARRIER",
                "ISOLATION_CREEPAGE_PINCH",
                "KELVIN_PAIR_LENGTH_MISMATCH",
                "ANALOG_GROUND_VOID_EXCESSIVE",
            }
            pinch_refs = {(f.get("ref_a"), f.get("ref_b")) for f in res_aud["findings"] if f["code"] == "ISOLATION_CREEPAGE_PINCH"}
            tests.append(
                {
                    "name": "v71_copper_craftsmanship_and_isolation_audit_all_7_gates",
                    "passed": (
                        res_aud["exit_code"] == EXIT_DESIGN_VIOLATION
                        and expected_codes.issubset(aud_codes)
                        and (("D1", "D4") in pinch_refs or ("D4", "D1") in pinch_refs)
                    ),
                    "detected_codes": sorted(aud_codes),
                    "missing_codes": sorted(expected_codes - aud_codes),
                    "pinch_refs": sorted(pinch_refs),
                }
            )

            # Test 12 (v7.2.0): Power-Pour v2 PGND priority 3 + Diff-Pair Closure (`--rip-existing`, dual USB-C pads + inline ESD)
            p_dp_dir = td / "v72_diffpair"
            p_dp_dir.mkdir()
            p_dp = p_dp_dir / "usb_dp.kicad_pcb"
            p_dp.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
                '  (gr_rect (start 0 0) (end 55 35) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (net 0 "") (net 1 "USB_DP") (net 2 "USB_DN") (net 3 "PGND") (net 4 "SIG_OTHER")\n'
                # Symmetric reversible connector J1 (B7=DN, A6=DP, B6=DP, A7=DN along Y)
                '  (footprint "Conn:USB_C" (layer "F.Cu") (at 8 18)\n'
                '    (property "Reference" "J1")\n'
                '    (pad "B7" smd rect (at 0 -1.5) (size 0.35 0.35) (layers "F.Cu") (net 2 "USB_DN"))\n'
                '    (pad "A6" smd rect (at 0 -0.5) (size 0.35 0.35) (layers "F.Cu") (net 1 "USB_DP"))\n'
                '    (pad "B6" smd rect (at 0 0.5) (size 0.35 0.35) (layers "F.Cu") (net 1 "USB_DP"))\n'
                '    (pad "A7" smd rect (at 0 1.5) (size 0.35 0.35) (layers "F.Cu") (net 2 "USB_DN"))\n'
                '  )\n'
                # Inline ESD diode D1
                '  (footprint "Prot:TVS" (layer "F.Cu") (at 24 18)\n'
                '    (property "Reference" "D1")\n'
                '    (pad "1" smd rect (at 0 -0.5) (size 0.45 0.45) (layers "F.Cu") (net 1 "USB_DP"))\n'
                '    (pad "2" smd rect (at 0 0.5) (size 0.45 0.45) (layers "F.Cu") (net 2 "USB_DN"))\n'
                '  )\n'
                # Destination IC U1
                '  (footprint "Pkg:MCU" (layer "F.Cu") (at 42 18)\n'
                '    (property "Reference" "U1")\n'
                '    (pad "1" smd rect (at 0 -0.5) (size 0.45 0.45) (layers "F.Cu") (net 1 "USB_DP"))\n'
                '    (pad "2" smd rect (at 0 0.5) (size 0.45 0.45) (layers "F.Cu") (net 2 "USB_DN"))\n'
                '    (pad "3" smd rect (at 0 4.0) (size 1.5 1.5) (layers "F.Cu") (net 3 "PGND"))\n'
                '  )\n'
                # Pre-existing uncoupled garbage tracks on USB_DP / USB_DN (plus an untouched foreign SIG_OTHER track)
                '  (segment (start 8 17.5) (end 24 10) (width 0.2) (layer "F.Cu") (net 1) (uuid "old-dp-1"))\n'
                '  (segment (start 24 10) (end 42 17.5) (width 0.2) (layer "F.Cu") (net 1) (uuid "old-dp-2"))\n'
                '  (segment (start 8 19.5) (end 24 26) (width 0.2) (layer "F.Cu") (net 2) (uuid "old-dn-1"))\n'
                '  (segment (start 24 26) (end 42 18.5) (width 0.2) (layer "F.Cu") (net 2) (uuid "old-dn-2"))\n'
                '  (via (at 24 26) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 2) (uuid "old-dn-via"))\n'
                '  (segment (start 5 30) (end 45 30) (width 0.2) (layer "F.Cu") (net 4) (uuid "keep-other"))\n'
                ')\n',
                encoding="utf-8",
            )
            (p_dp_dir / "usb_dp.kicad_pro").write_text('{"board":{}}', encoding="utf-8")
            res_pgnd = run_power_pour(p_dp, {"PGND": 8.0}, copper_oz=2.0, dry_run=True)
            pgnd_prio = (res_pgnd.get("synthesized_zones") or [{}])[0].get("priority")
            pgnd_solid = (res_pgnd.get("synthesized_zones") or [{}])[0].get("solid_pads")

            res_dp = run_diffpair_closure(
                p_dp,
                [("USB_DP", "USB_DN")],
                rip_existing=True,
                max_skew_mm=0.5,
                target_gap_mm=0.2,
                trace_width_mm=0.20,
                layer="F.Cu",
                dry_run=False,
            )
            dp_after_txt = p_dp.read_text(encoding="utf-8")
            dp_pair_row = (res_dp.get("pairs") or [{}])[0]
            tests.append(
                {
                    "name": "v72_diffpair_closure_rip_existing_usbc_dual_pads_and_pgnd_prio3",
                    "passed": (
                        pgnd_prio == 3
                        and pgnd_solid is True
                        and res_dp["passed"] is True
                        and dp_pair_row.get("passed") is True
                        and dp_pair_row.get("ripped_segments") == 4
                        and dp_pair_row.get("ripped_vias") == 1
                        and dp_pair_row.get("added_segments", 0) > 0
                        and dp_pair_row.get("skew_mm", 99.0) <= 0.5
                        and dp_pair_row.get("coupling_ratio", 0.0) >= 0.5
                        and "old-dp-1" not in dp_after_txt
                        and "old-dn-via" not in dp_after_txt
                        and "keep-other" in dp_after_txt
                    ),
                    "pgnd_prio": pgnd_prio,
                    "pgnd_solid": pgnd_solid,
                    "pair_result": dp_pair_row,
                }
            )

    except Exception as exc:
        return EXIT_VALIDATION_INCOMPLETE, {
            "schema_version": SCHEMA_VERSION,
            "status": "VALIDATION_INCOMPLETE",
            "self_test": True,
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "error": f"Uncaught exception in route_algorithms self-test: {type(exc).__name__}: {exc}",
            "tests": tests,
        }

    all_passed = all(t["passed"] for t in tests)
    rc = EXIT_PASS if all_passed else EXIT_DESIGN_VIOLATION
    passed_cnt = sum(1 for t in tests if t["passed"])
    return rc, {
        "schema_version": SCHEMA_VERSION,
        "status": "PASS" if all_passed else "FAIL",
        "self_test": True,
        "tests_passed": passed_cnt,
        "tests_total": len(tests),
        "summary": {
            "status": "PASS" if all_passed else "FAIL",
            "exit_code": rc,
            "tests_passed": passed_cnt,
            "tests_total": len(tests),
        },
        "tests": tests,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Pure-MIT PCB Routing & Copper-Repair Algorithm Engine (v7.2.0).")
    p.add_argument("--self-test", action="store_true", help="Run built-in algorithm self-test suite")
    p.add_argument("--example-spec", action="store_true", help="Print a valid example JSON specification and exit")
    p.add_argument("--pcb", type=Path, default=None, help="Target .kicad_pcb file")
    p.add_argument(
        "--action",
        choices=["power-pour", "audit-copper", "diffpair"],
        default=None,
        help="Standalone algorithm action to run directly",
    )
    p.add_argument("--power-pour", action="store_true", help="Run high-current power-pour pre-router & inductor keepouts")
    p.add_argument("--audit-copper", action="store_true", help="Run copper craftsmanship & isolation barrier audit")
    p.add_argument(
        "--power-net",
        action="append",
        default=[],
        help="High-current power net spec 'NET:AMPS' (repeatable, e.g. --power-net VBUS:10.0)",
    )
    p.add_argument("--copper-oz", type=float, default=None, help="Outer copper weight in oz (default: intent fab.copper_oz or 1.0)")
    p.add_argument("--temp-rise-c", type=float, default=20.0, help="Allowed IPC-2152 temperature rise in C (default: 20.0)")
    p.add_argument("--clearance-mm", type=float, default=0.25, help="Synthesized power-pour clearance in mm (default: 0.25)")
    p.add_argument("--replace", action="store_true", help="Replace existing zones for target power nets before inserting updated pours")
    p.add_argument("--no-inductor-keepouts", action="store_true", help="Skip adding F.Cu signal keepouts under power inductors")
    p.add_argument("--intent", type=Path, default=None, help="Optional design.intent.json path")
    p.add_argument("--dry-run", action="store_true", help="Compute synthesis/routing without mutating the .kicad_pcb")
    p.add_argument("--out-pcb", type=Path, default=None, help="Optional output .kicad_pcb path (default: atomic in-place)")
    p.add_argument(
        "--pairs",
        action="append",
        default=[],
        help="Differential pair 'NET_P,NET_N' (or 'NET_P:NET_N') for --action diffpair (repeatable)",
    )
    p.add_argument("--rip-existing", action="store_true", help="Rip existing segments & vias on specified diff-pair nets before re-routing")
    p.add_argument("--max-skew-mm", type=float, default=0.5, help="Maximum allowed diff-pair length skew in mm (default: 0.5)")
    p.add_argument("--target-gap-mm", type=float, default=0.2, help="Target coupled diff-pair edge-to-edge gap in mm (default: 0.2)")
    p.add_argument("--trace-width-mm", type=float, default=0.25, help="Diff-pair trace width in mm (default: 0.25)")
    p.add_argument("--layer", default="F.Cu", help="Routing copper layer(s) for --action diffpair (default: F.Cu)")
    p.add_argument("--min-coupling", type=float, default=0.50, help="Minimum symmetric coupling ratio for --action diffpair (default: 0.50)")
    p.add_argument("--no-lock", action="store_true", help="Do not stamp (locked yes) on routed diff-pair tracks")
    p.add_argument("--m3-washer-radius-mm", type=float, default=3.5, help="M3 washer radius in mm for isolation barrier audit (default: 3.5)")
    p.add_argument("--creepage-min-mm", type=float, default=2.5, help="Minimum isolation creepage in mm (default: 2.5)")
    p.add_argument("--kelvin-pair", action="append", default=[], help="Explicit Kelvin pair 'NET_P:NET_N' (repeatable)")
    p.add_argument("--isolation-domain", action="append", default=[], help="Explicit isolation domain 'NAME:NET1,NET2' (repeatable)")
    p.add_argument("--analog-bbox", default="", help="Optional analog region bbox 'XMIN,YMIN,XMAX,YMAX' in mm")
    p.add_argument("--strict", action="store_true", help="Treat warning-level copper craftsmanship issues (e.g. analog voiding) as errors")
    p.add_argument("--output-json", "--out", type=Path, help="Optional JSON output report path")
    return p.parse_args(argv)


def _parse_cli_diff_pairs(raw_pairs: list[str]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for item in raw_pairs:
        s = item.strip()
        if not s:
            continue
        if "," in s:
            a, b = s.split(",", 1)
        elif ":" in s:
            a, b = s.split(":", 1)
        else:
            raise ValueError(f"Invalid --pairs entry {item!r}; expected 'NET_P,NET_N' or 'NET_P:NET_N'")
        if not a.strip() or not b.strip():
            raise ValueError(f"Invalid --pairs entry {item!r}; both P and N nets must be non-empty")
        out.append((a.strip(), b.strip()))
    return out


_EXAMPLE_SPEC_TEMPLATE: dict[str, Any] = {
    "_example_template": True,
    "copper_oz": 2.0,
    "temp_rise_c": 20.0,
    "clearance_mm": 0.25,
    "power_nets": {"VBUS": 5.0, "SW": 5.0, "VOUT": 5.0, "PGND": 5.0},
    "creepage_min_mm": 2.5,
    "m3_washer_radius_mm": 3.5,
    "kelvin_pairs": [["ISNS_P", "ISNS_N"]],
    "diff_pairs": [
        {
            "p": "USB_DP",
            "n": "USB_DN",
            "target_gap_mm": 0.2,
            "trace_width_mm": 0.25,
            "max_skew_mm": 0.5,
            "layer": "F.Cu",
        }
    ],
}


def _parse_cli_kelvin_pairs(raw_pairs: list[str]) -> list[tuple[str, str]] | None:
    if not raw_pairs:
        return None
    out: list[tuple[str, str]] = []
    for item in raw_pairs:
        if ":" in item:
            a, b = item.split(":", 1)
            if a.strip() and b.strip():
                out.append((a.strip(), b.strip()))
    return out or None


def _parse_cli_isolation_domains(raw_domains: list[str]) -> dict[str, list[str]] | None:
    if not raw_domains:
        return None
    out: dict[str, list[str]] = {}
    for item in raw_domains:
        if ":" in item:
            name, nets_csv = item.split(":", 1)
            nets = [x.strip() for x in nets_csv.split(",") if x.strip()]
            if name.strip() and nets:
                out[name.strip()] = nets
    return out or None


def _parse_cli_bbox(raw_bbox: str) -> tuple[float, float, float, float] | None:
    if not raw_bbox or not raw_bbox.strip():
        return None
    parts = [s.strip() for s in raw_bbox.split(",")]
    if len(parts) != 4:
        raise ValueError(f"Invalid --analog-bbox {raw_bbox!r}; expected 'XMIN,YMIN,XMAX,YMAX'")
    return (float(parts[0]), float(parts[1]), float(parts[2]), float(parts[3]))


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.example_spec:
        print(json.dumps(_EXAMPLE_SPEC_TEMPLATE, indent=2))
        return EXIT_PASS

    action = args.action
    if args.power_pour:
        action = "power-pour"
    elif args.audit_copper:
        action = "audit-copper"

    if args.self_test:
        rc, report = run_self_test()
    elif action in ("power-pour", "audit-copper", "diffpair"):
        if not args.pcb:
            rc = EXIT_VALIDATION_INCOMPLETE
            report = {
                "schema_version": "v7.2.0",
                "status": "VALIDATION_INCOMPLETE",
                "error": f"--pcb is required for --action {action}",
            }
        elif action == "diffpair":
            try:
                parsed_pairs = _parse_cli_diff_pairs(args.pairs)
            except ValueError as exc:
                rc = EXIT_VALIDATION_INCOMPLETE
                report = {
                    "schema_version": "v7.2.0",
                    "ok": False,
                    "passed": False,
                    "status": "VALIDATION_INCOMPLETE",
                    "error": str(exc),
                    "pairs": [],
                }
            else:
                report = run_diffpair_closure(
                    args.pcb,
                    parsed_pairs,
                    rip_existing=args.rip_existing,
                    max_skew_mm=args.max_skew_mm,
                    target_gap_mm=args.target_gap_mm,
                    trace_width_mm=args.trace_width_mm,
                    layer=args.layer,
                    min_coupling=args.min_coupling,
                    lock_on_pass=not args.no_lock,
                    dry_run=args.dry_run,
                    out_pcb=args.out_pcb,
                )
                rc = int(report.get("exit_code", EXIT_PASS if report.get("passed") else EXIT_DESIGN_VIOLATION))
        else:
            intent_data, _ = _load_design_intent(args.intent, args.pcb)
            eff_oz = float(args.copper_oz) if args.copper_oz is not None else float(_extract_intent_copper_oz(intent_data) or 1.0)
            p_nets = _parse_power_net_specs(args.power_net) if args.power_net else None
            if action == "power-pour":
                report = run_power_pour(
                    args.pcb,
                    p_nets,
                    copper_oz=eff_oz,
                    temp_rise_c=args.temp_rise_c,
                    clearance_mm=args.clearance_mm,
                    add_inductor_keepouts=not args.no_inductor_keepouts,
                    dry_run=args.dry_run,
                    intent_path=args.intent,
                    out_pcb=args.out_pcb,
                    replace=args.replace,
                )
                rc = int(report.get("exit_code", EXIT_PASS if report.get("ok") else EXIT_VALIDATION_INCOMPLETE))
            else:
                report = audit_copper_craftsmanship(
                    args.pcb,
                    power_nets=p_nets,
                    isolation_domains=_parse_cli_isolation_domains(args.isolation_domain),
                    kelvin_pairs=_parse_cli_kelvin_pairs(args.kelvin_pair),
                    copper_oz=eff_oz,
                    temp_rise_c=args.temp_rise_c,
                    m3_washer_radius_mm=args.m3_washer_radius_mm,
                    creepage_min_mm=args.creepage_min_mm,
                    intent_path=args.intent,
                    analog_region_bbox=_parse_cli_bbox(args.analog_bbox),
                    strict=args.strict,
                )
                rc = int(report.get("exit_code", EXIT_PASS if report.get("ok") else EXIT_DESIGN_VIOLATION))
    else:
        rc = EXIT_VALIDATION_INCOMPLETE
        report = {
            "schema_version": SCHEMA_VERSION,
            "status": "VALIDATION_INCOMPLETE",
            "error": "Invoke via staged_route.py CLI or pass --self-test / --example-spec / --power-pour / --action audit-copper|diffpair",
        }
    report["exit_code"] = rc
    report["tool_sha256"] = TOOL_SHA256
    report.setdefault("findings", [t for t in report.get("tests", []) if not t.get("passed")])
    out_txt = json.dumps(report, indent=2)
    if args.output_json:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(out_txt + "\n", encoding="utf-8")
    print(out_txt)
    return rc


if __name__ == "__main__":
    sys.exit(main())

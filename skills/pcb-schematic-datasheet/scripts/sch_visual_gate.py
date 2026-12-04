#!/usr/bin/env python3
"""Deterministic Schematic Readability & Visual DRC Gate (`sch_visual_gate.py`).

Pure-stdlib + `pcbkit.sexpr` + `pcbkit.report` gate (with optional `kicad-cli`
SVG text-bbox verification) that catches unreadable schematic patterns before
PCB layout or release signoff:

  1. Recursive multi-sheet loader (follows `(sheet ... (property "Sheetfile" ...))`).
  2. Anti-label-soup direct-wire connectivity (`SCH_LABEL_SOUP_RATIO`):
     builds exact 2D wire/junction/pin/label connectivity graphs and rejects
     100%-stub "label-soup" grids lacking direct pin-to-pin wires.
  3. Power symbol enforcement (`SCH_POWER_RAIL_TEXT_ONLY`):
     flags supply rails drawn solely as plain net labels with zero real
     `power:*` supply symbols (excluding `power:PWR_FLAG`).
  4. Empty hierarchical sheet boxes (`SCH_EMPTY_HIERARCHICAL_SHEET`):
     flags hierarchical `(sheet ...)` instances with zero `(pin ...)` entries.
  5. Text / property / label / wire collision detection (`SCH_TEXT_COLLISION`):
     axis-aligned bounding-box collision check across visible properties, labels,
     notes, pins, and wires (plus optional exact SVG `<text>`/`stroked-text`
     parsing via `--check-svg`).
  6. Title block & canvas utilization checks (`SCH_TITLE_BLOCK_INCOMPLETE`,
     `SCH_CANVAS_UNDERUTILIZED`).

Semantic Exit Codes (pcb.report.v7):
  0 = PASS
  1 = TOOL_MISSING
  3 = DESIGN_VIOLATION
  4 = VALIDATION_INCOMPLETE
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


# ---------------------------------------------------------------------------
# Bootstrap pure-stdlib pcbkit import
# ---------------------------------------------------------------------------


def _bootstrap_pcbkit() -> None:
    candidates: list[Path] = []
    env_core = os.environ.get("PCBX_CORE_DIR", "").strip()
    if env_core:
        candidates.append(Path(env_core).expanduser())
    here = Path(__file__).resolve()
    # skills/<skill>/scripts/sch_visual_gate.py -> repo_root/core
    if len(here.parents) >= 4:
        candidates.append(here.parents[3] / "core")
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    data_home = Path(xdg).expanduser() if xdg else (Path.home() / ".local" / "share")
    candidates.append(data_home / "pcb-agent-skills" / "core")
    for c in candidates:
        if (c / "pcbkit" / "__init__.py").is_file():
            s = str(c.resolve())
            if s not in sys.path:
                sys.path.insert(0, s)
            return


_bootstrap_pcbkit()

from pcbkit import report, sexpr  # noqa: E402


SCHEMA_VERSION = "pcb.sch_visual.v1"
TOOL_NAME = "sch_visual_gate.py"

PAPER_SIZES_MM: dict[str, tuple[float, float]] = {
    "A4": (297.0, 210.0),
    "A3": (420.0, 297.0),
    "A2": (594.0, 420.0),
    "A1": (841.0, 594.0),
    "A0": (1189.0, 841.0),
    "A": (279.4, 215.9),
    "B": (431.8, 279.4),
    "C": (558.8, 431.8),
    "D": (863.6, 558.8),
    "E": (1117.6, 863.6),
    "USLetter": (279.4, 215.9),
    "USLegal": (355.6, 215.9),
    "USLedger": (431.8, 279.4),
}

EXPLICIT_SUPPLY_RAILS: set[str] = {
    "GND", "AGND", "DGND", "PGND", "GNDA", "GNDD", "GNDP", "GND_ISO", "ISO_GND",
    "GND_ISO1", "GND_ISO2", "CHASSIS", "EARTH", "PE",
    "+3V3", "+3.3V", "3V3", "3.3V", "+5V", "5V", "+12V", "12V", "+24V", "24V",
    "+48V", "48V", "+15V", "-15V", "-12V", "-5V", "+1V8", "1V8", "+2V5", "2V5",
    "+1V2", "+3V0", "+9V", "+36V",
    "VCC", "VDD", "VBUS", "AVDD", "DVDD", "AVCC", "DVCC", "VBAT", "VIN", "VOUT",
    "VSS", "VEE", "PVDD", "PVIN", "VREF", "VDD_3V3", "VCC_3V3", "VDD_5V", "VCC_5V",
}

SUPPLY_RAIL_RE = re.compile(
    r"^(?:[+-]\d+(?:\.\d+)?V\d*|\d+V\d+|[ADP]?GND(?:_[A-Z0-9]+)?|GND_[A-Z0-9]+|"
    r"[ADP]?V(?:CC|DD|SS|EE|BUS|BAT|IN|OUT|REF)(?:_[A-Z0-9]+)?)$",
    re.IGNORECASE,
)


def is_supply_rail_name(name: str) -> bool:
    s = name.strip()
    if not s:
        return False
    # Strip hierarchical sheet prefix if present
    if "/" in s:
        s = s.rsplit("/", 1)[-1].strip()
    if not s:
        return False
    up = s.upper()
    if up in EXPLICIT_SUPPLY_RAILS:
        return True
    return bool(SUPPLY_RAIL_RE.match(up))


def _qpt(x: float, y: float) -> tuple[int, int]:
    """Quantize 2D coordinates to 0.01 mm integer grid."""
    return (int(round(x * 100.0)), int(round(y * 100.0)))


def _is_hidden_property(prop_node: list[Any]) -> bool:
    """Detect hidden property in KiCad 6/7/8/9/10 S-expression formats."""
    hide_node = sexpr.find_child(prop_node, "hide")
    if hide_node is not None:
        if len(hide_node) == 1:
            return True
        if sexpr.atom_str(hide_node[1]).lower() in ("yes", "true", "1"):
            return True
    effects = sexpr.find_child(prop_node, "effects")
    if effects is not None:
        for item in effects[1:]:
            if isinstance(item, str) and item.lower() == "hide":
                return True
            if isinstance(item, list) and item and item[0] == "hide":
                if len(item) == 1 or sexpr.atom_str(item[1]).lower() in ("yes", "true", "1"):
                    return True
    return False


def _extract_font_and_justify(node: list[Any]) -> tuple[float, float, str, str]:
    """Return (font_h_mm, font_w_mm, h_justify, v_justify)."""
    font_h, font_w = 1.27, 1.27
    h_just, v_just = "center", "center"
    effects = sexpr.find_child(node, "effects")
    if effects is not None:
        font = sexpr.find_child(effects, "font")
        if font is not None:
            size = sexpr.find_child(font, "size")
            if size is not None and len(size) >= 3:
                font_h = max(0.2, sexpr.atom_float(size[1], 1.27))
                font_w = max(0.2, sexpr.atom_float(size[2], font_h))
        just = sexpr.find_child(effects, "justify")
        if just is not None:
            for tok in just[1:]:
                s = sexpr.atom_str(tok).lower()
                if s in ("left", "right"):
                    h_just = s
                elif s in ("top", "bottom"):
                    v_just = s
    return font_h, font_w, h_just, v_just


def _estimate_text_bbox(
    text: str,
    x: float,
    y: float,
    rot_deg: float,
    font_h: float,
    font_w: float,
    h_just: str,
    v_just: str,
    *,
    is_boxed_label: bool = False,
) -> tuple[float, float, float, float]:
    """Estimate axis-aligned bounding box (x1, y1, x2, y2) in mm on KiCad canvas (Y down)."""
    lines = [ln for ln in text.replace("\\n", "\n").splitlines()] or [text]
    max_chars = max((len(ln) for ln in lines), default=1)
    n_lines = max(1, len(lines))

    # KiCad stroke font average advance is ~0.60 * font_w per glyph
    w = max(font_w * 0.65, max_chars * font_w * 0.60)
    h = font_h * (1.0 + 1.35 * (n_lines - 1))
    if is_boxed_label:
        w += 0.6 * font_h
        h += 0.35 * font_h

    norm_rot = int(round(rot_deg)) % 360
    vertical = norm_rot in (90, 270)

    if not vertical:
        if h_just == "left":
            x1, x2 = x, x + w
        elif h_just == "right":
            x1, x2 = x - w, x
        else:
            x1, x2 = x - w * 0.5, x + w * 0.5

        if v_just == "top":
            y1, y2 = y, y + h
        elif v_just == "bottom":
            y1, y2 = y - h, y
        else:
            y1, y2 = y - h * 0.5, y + h * 0.5
    else:
        # Text rotated +/-90 degrees: width runs vertically, height runs horizontally
        if v_just == "bottom":
            x1, x2 = x - h, x
        elif v_just == "top":
            x1, x2 = x, x + h
        else:
            x1, x2 = x - h * 0.5, x + h * 0.5

        if norm_rot == 90:
            if h_just == "left":
                y1, y2 = y - w, y
            elif h_just == "right":
                y1, y2 = y, y + w
            else:
                y1, y2 = y - w * 0.5, y + w * 0.5
        else:  # 270
            if h_just == "left":
                y1, y2 = y, y + w
            elif h_just == "right":
                y1, y2 = y - w, y
            else:
                y1, y2 = y - w * 0.5, y + w * 0.5

    return (min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))


def _bbox_inter_area(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    dx = min(a[2], b[2]) - max(a[0], b[0])
    if dx <= 0.0:
        return 0.0
    dy = min(a[3], b[3]) - max(a[1], b[1])
    if dy <= 0.0:
        return 0.0
    return dx * dy


def _point_in_bbox(px: float, py: float, b: tuple[float, float, float, float], margin: float = 0.0) -> bool:
    return (b[0] - margin) <= px <= (b[2] + margin) and (b[1] - margin) <= py <= (b[3] + margin)


def _segment_intersects_bbox(
    x1: float, y1: float, x2: float, y2: float, b: tuple[float, float, float, float]
) -> bool:
    """Liang-Barsky segment vs AABB intersection test."""
    bx1, by1, bx2, by2 = b
    if bx1 >= bx2 or by1 >= by2:
        return False
    dx = x2 - x1
    dy = y2 - y1
    p = (-dx, dx, -dy, dy)
    q = (x1 - bx1, bx2 - x1, y1 - by1, by2 - y1)
    u1, u2 = 0.0, 1.0
    for pi, qi in zip(p, q):
        if abs(pi) < 1e-12:
            if qi < 0.0:
                return False
        else:
            t = qi / pi
            if pi < 0.0:
                if t > u2:
                    return False
                if t > u1:
                    u1 = t
            else:
                if t < u1:
                    return False
                if t < u2:
                    u2 = t
    return u1 <= u2


def _point_on_segment_dist(
    px: float, py: float, x1: float, y1: float, x2: float, y2: float
) -> tuple[float, float]:
    """Return (perpendicular_distance, t_param in [0, 1]) from point to segment."""
    dx = x2 - x1
    dy = y2 - y1
    l2 = dx * dx + dy * dy
    if l2 < 1e-12:
        return math.hypot(px - x1, py - y1), 0.0
    t = ((px - x1) * dx + (py - y1) * dy) / l2
    t_clamped = max(0.0, min(1.0, t))
    cx = x1 + t_clamped * dx
    cy = y1 + t_clamped * dy
    return math.hypot(px - cx, py - cy), t_clamped


class _UnionFind:
    def __init__(self) -> None:
        self.parent: dict[Any, Any] = {}

    def find(self, x: Any) -> Any:
        if x not in self.parent:
            self.parent[x] = x
            return x
        root = x
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[x] != root:
            nxt = self.parent[x]
            self.parent[x] = root
            x = nxt
        return root

    def union(self, a: Any, b: Any) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


@dataclass
class TextBox:
    sheet: str
    kind: str  # property, label, global_label, hierarchical_label, text, sheet_prop
    text: str
    owner: str
    x: float
    y: float
    bbox: tuple[float, float, float, float]


@dataclass
class SheetMetrics:
    sheet_name: str
    sheet_path: str
    paper_name: str
    paper_w_mm: float
    paper_h_mm: float
    occupied_bbox_mm: list[float] | None
    utilization: float
    title: str
    rev: str
    date: str
    symbol_count: int
    non_power_symbol_count: int
    power_symbol_count: int
    pwr_flag_count: int
    wire_count: int
    junction_count: int
    label_count: int
    wire_component_count: int
    direct_wire_component_count: int
    label_stub_component_count: int
    direct_abutment_count: int
    empty_sheets: list[dict[str, Any]] = field(default_factory=list)
    supply_rail_labels: set[str] = field(default_factory=set)
    text_collisions: list[dict[str, Any]] = field(default_factory=list)


def _parse_lib_symbols(tree: list[Any]) -> tuple[dict[str, dict[int, list[tuple[float, float, str]]]], set[str]]:
    """Return (lib_id -> {unit_num: [(px, py, pin_num), ...]}, power_lib_ids)."""
    lib_pins: dict[str, dict[int, list[tuple[float, float, str]]]] = {}
    power_libs: set[str] = set()
    extends_map: dict[str, str] = {}

    ls_node = sexpr.find_child(tree, "lib_symbols")
    if ls_node is None:
        return lib_pins, power_libs

    for sym in sexpr.find_children(ls_node, "symbol"):
        if len(sym) < 2:
            continue
        lid = sexpr.atom_str(sym[1])
        if sexpr.find_child(sym, "power") is not None:
            power_libs.add(lid)
        ext = sexpr.child_str(sym, "extends")
        if ext:
            extends_map[lid] = ext
        unit_pins: dict[int, list[tuple[float, float, str]]] = {}
        # Direct pins (rare) + sub-symbol pins (standard KiCad)
        for pin in sexpr.find_children(sym, "pin"):
            px, py, _ = sexpr.parse_at_node(sexpr.find_child(pin, "at"))
            pnum = sexpr.child_str(pin, "number")
            unit_pins.setdefault(0, []).append((px, py, pnum))
        for sub in sexpr.find_children(sym, "symbol"):
            sub_name = sexpr.atom_str(sub[1]) if len(sub) >= 2 else ""
            # Sub-symbol suffix: <name>_<unit>_<style>
            m = re.search(r"_(\d+)_(\d+)$", sub_name)
            unit_idx = int(m.group(1)) if m else 0
            style_idx = int(m.group(2)) if m else 1
            # Keep default DeMorgan style (0 or 1) to avoid double-counting alternate body styles
            if style_idx not in (0, 1):
                continue
            for pin in sexpr.find_children(sub, "pin"):
                px, py, _ = sexpr.parse_at_node(sexpr.find_child(pin, "at"))
                pnum = sexpr.child_str(pin, "number")
                unit_pins.setdefault(unit_idx, []).append((px, py, pnum))
        lib_pins[lid] = unit_pins

    # Resolve single-hop `extends`
    for lid, parent_name in extends_map.items():
        prefix = lid.split(":", 1)[0] + ":" if ":" in lid else ""
        parent_id = parent_name if ":" in parent_name else (prefix + parent_name)
        if parent_id in lib_pins and not any(lib_pins[lid].values()):
            lib_pins[lid] = lib_pins[parent_id]
        if parent_id in power_libs:
            power_libs.add(lid)

    return lib_pins, power_libs


def _parse_paper(tree: list[Any]) -> tuple[str, float, float]:
    pnode = sexpr.find_child(tree, "paper")
    if pnode is None or len(pnode) < 2:
        return "A4", 297.0, 210.0
    pname = sexpr.atom_str(pnode[1], "A4")
    if pname.lower() == "user" and len(pnode) >= 4:
        w = max(50.0, sexpr.atom_float(pnode[2], 297.0))
        h = max(50.0, sexpr.atom_float(pnode[3], 210.0))
        return f"User({w:.0f}x{h:.0f})", w, h
    w, h = PAPER_SIZES_MM.get(pname, (297.0, 210.0))
    if any(sexpr.atom_str(tok).lower() == "portrait" for tok in pnode[2:]):
        w, h = h, w
    return pname, w, h


def _load_sheets_recursive(root_sch: Path) -> tuple[list[tuple[Path, list[Any]]], list[str]]:
    """Recursively load root .kicad_sch and all referenced sub-sheets."""
    loaded: list[tuple[Path, list[Any]]] = []
    missing: list[str] = []
    visited: set[Path] = set()

    def _visit(path: Path) -> None:
        rp = path.resolve()
        if rp in visited:
            return
        if not rp.is_file():
            missing.append(str(path))
            return
        visited.add(rp)
        text = rp.read_text(encoding="utf-8", errors="replace")
        tree = sexpr.parse_sexpr(text, strict=False)
        loaded.append((rp, tree))
        for sh in sexpr.find_children(tree, "sheet"):
            sf = sexpr.find_property(sh, "Sheetfile")
            if sf:
                sub_path = (rp.parent / sf).resolve()
                _visit(sub_path)

    _visit(root_sch)
    return loaded, missing


def _analyze_sheet(sheet_path: Path, tree: list[Any]) -> SheetMetrics:
    sheet_name = sheet_path.name
    paper_name, paper_w, paper_h = _parse_paper(tree)

    tb = sexpr.find_child(tree, "title_block")
    title = sexpr.child_str(tb, "title").strip() if tb is not None else ""
    rev = sexpr.child_str(tb, "rev").strip() if tb is not None else ""
    date = sexpr.child_str(tb, "date").strip() if tb is not None else ""

    lib_pins, power_libs = _parse_lib_symbols(tree)

    all_coords: list[tuple[float, float]] = []
    text_boxes: list[TextBox] = []
    pin_points_by_qpt: dict[tuple[int, int], list[tuple[int, str, str]]] = {}
    pin_xy_list: list[tuple[float, float, str]] = []
    label_points_by_qpt: dict[tuple[int, int], list[str]] = {}
    sheet_pin_points_by_qpt: dict[tuple[int, int], list[str]] = {}

    symbol_count = 0
    non_power_symbol_count = 0
    power_symbol_count = 0
    pwr_flag_count = 0
    supply_rail_labels: set[str] = set()

    # 1. Symbols & transformed pins + visible properties
    for sym_idx, sym in enumerate(sexpr.find_children(tree, "symbol")):
        lid = sexpr.child_str(sym, "lib_id")
        if not lid:
            continue
        symbol_count += 1
        sx, sy, srot = sexpr.parse_at_node(sexpr.find_child(sym, "at"))
        all_coords.append((sx, sy))
        mirror = sexpr.child_str(sym, "mirror").lower()
        unit_num = sexpr.atom_int(sexpr.child_str(sym, "unit", default="1"), 1)
        ref = sexpr.find_property(sym, "Reference")
        val = sexpr.find_property(sym, "Value")

        is_pwr_flag = (
            lid.lower().endswith(":pwr_flag")
            or lid.upper() == "PWR_FLAG"
            or val.upper() == "PWR_FLAG"
            or ref.upper().startswith("#FLG")
        )
        is_power_sym = (
            not is_pwr_flag
            and (
                lid.lower().startswith("power:")
                or lid in power_libs
                or ref.upper().startswith("#PWR")
            )
        )
        if is_pwr_flag:
            pwr_flag_count += 1
        elif is_power_sym:
            power_symbol_count += 1
        else:
            non_power_symbol_count += 1

        # Transform pins to canvas coords
        unit_map = lib_pins.get(lid, {})
        pins_for_sym = list(unit_map.get(0, [])) + (list(unit_map.get(unit_num, [])) if unit_num != 0 else [])
        rad = math.radians(srot)
        cos_a, sin_a = math.cos(rad), math.sin(rad)
        for px, py, pnum in pins_for_sym:
            lx, ly = px, py
            if mirror == "x":
                ly = -ly
            elif mirror == "y":
                lx = -lx
            rx = lx * cos_a - ly * sin_a
            ry = lx * sin_a + ly * cos_a
            wx = sx + rx
            wy = sy - ry
            all_coords.append((wx, wy))
            pin_points_by_qpt.setdefault(_qpt(wx, wy), []).append((sym_idx, pnum, ref or lid))
            pin_xy_list.append((wx, wy, f"{ref or lid}.{pnum}"))

        # Visible symbol properties
        for prop in sexpr.find_children(sym, "property"):
            if len(prop) < 3:
                continue
            pname = sexpr.atom_str(prop[1])
            pval = sexpr.atom_str(prop[2]).strip()
            if not pval or _is_hidden_property(prop):
                continue
            # Power symbol internal references (#PWR01, #FLG01) are never rendered visibly
            if pname.lower() == "reference" and pval.startswith("#"):
                continue
            px, py, prot = sexpr.parse_at_node(sexpr.find_child(prop, "at"))
            fh, fw, hj, vj = _extract_font_and_justify(prop)
            bbox = _estimate_text_bbox(pval, px, py, prot, fh, fw, hj, vj)
            all_coords.append((px, py))
            text_boxes.append(
                TextBox(
                    sheet=sheet_name,
                    kind=f"property:{pname}",
                    text=pval,
                    owner=ref or f"sym_{sym_idx}",
                    x=px,
                    y=py,
                    bbox=bbox,
                )
            )

    # 2. Hierarchical sheet boxes
    empty_sheets: list[dict[str, Any]] = []
    for sh_idx, sh in enumerate(sexpr.find_children(tree, "sheet")):
        shx, shy, _ = sexpr.parse_at_node(sexpr.find_child(sh, "at"))
        sz = sexpr.find_child(sh, "size")
        shw = sexpr.atom_float(sz[1], 20.0) if (sz is not None and len(sz) >= 3) else 20.0
        shh = sexpr.atom_float(sz[2], 20.0) if (sz is not None and len(sz) >= 3) else 20.0
        all_coords.extend([(shx, shy), (shx + shw, shy + shh)])
        sh_name = sexpr.find_property(sh, "Sheetname") or f"Sheet_{sh_idx + 1}"
        sh_file = sexpr.find_property(sh, "Sheetfile") or ""
        pins = sexpr.find_children(sh, "pin")
        if len(pins) == 0:
            empty_sheets.append(
                {
                    "parent_sheet": sheet_name,
                    "sheet_name": sh_name,
                    "sheet_file": sh_file,
                    "at_mm": [round(shx, 2), round(shy, 2)],
                    "pin_count": 0,
                }
            )
        for pin in pins:
            pname = sexpr.atom_str(pin[1]) if len(pin) >= 2 else ""
            px, py, _ = sexpr.parse_at_node(sexpr.find_child(pin, "at"))
            sheet_pin_points_by_qpt.setdefault(_qpt(px, py), []).append(f"{sh_name}:{pname}")
            all_coords.append((px, py))
        for prop in sexpr.find_children(sh, "property"):
            if len(prop) < 3:
                continue
            pname = sexpr.atom_str(prop[1])
            pval = sexpr.atom_str(prop[2]).strip()
            if not pval or _is_hidden_property(prop):
                continue
            px, py, prot = sexpr.parse_at_node(sexpr.find_child(prop, "at"))
            fh, fw, hj, vj = _extract_font_and_justify(prop)
            bbox = _estimate_text_bbox(pval, px, py, prot, fh, fw, hj, vj)
            text_boxes.append(
                TextBox(
                    sheet=sheet_name,
                    kind=f"sheet:{pname}",
                    text=pval,
                    owner=sh_name,
                    x=px,
                    y=py,
                    bbox=bbox,
                )
            )

    # 3. Labels (label, global_label, hierarchical_label)
    label_count = 0
    for ltag in ("label", "global_label", "hierarchical_label"):
        for lnode in sexpr.find_children(tree, ltag):
            if len(lnode) < 2:
                continue
            ltext = sexpr.atom_str(lnode[1]).strip()
            if not ltext:
                continue
            label_count += 1
            lx, ly, lrot = sexpr.parse_at_node(sexpr.find_child(lnode, "at"))
            all_coords.append((lx, ly))
            label_points_by_qpt.setdefault(_qpt(lx, ly), []).append(ltext)
            if ltag in ("label", "global_label") and is_supply_rail_name(ltext):
                supply_rail_labels.add(ltext)
            if not _is_hidden_property(lnode):
                fh, fw, hj, vj = _extract_font_and_justify(lnode)
                bbox = _estimate_text_bbox(
                    ltext,
                    lx,
                    ly,
                    lrot,
                    fh,
                    fw,
                    hj,
                    vj,
                    is_boxed_label=(ltag != "label"),
                )
                text_boxes.append(
                    TextBox(
                        sheet=sheet_name,
                        kind=ltag,
                        text=ltext,
                        owner=f"{ltag}:{ltext}",
                        x=lx,
                        y=ly,
                        bbox=bbox,
                    )
                )

    # 4. Free-text notes / headers
    note_boxes: list[TextBox] = []
    for t_idx, tnode in enumerate(sexpr.find_children(tree, "text")):
        if len(tnode) < 2:
            continue
        ttext = sexpr.atom_str(tnode[1]).strip()
        if not ttext or _is_hidden_property(tnode):
            continue
        tx, ty, trot = sexpr.parse_at_node(sexpr.find_child(tnode, "at"))
        all_coords.append((tx, ty))
        fh, fw, hj, vj = _extract_font_and_justify(tnode)
        bbox = _estimate_text_bbox(ttext, tx, ty, trot, fh, fw, hj, vj)
        tb_item = TextBox(
            sheet=sheet_name,
            kind="text",
            text=ttext[:60],
            owner=f"text_{t_idx}",
            x=tx,
            y=ty,
            bbox=bbox,
        )
        text_boxes.append(tb_item)
        note_boxes.append(tb_item)

    # 5. Wires & Junctions -> exact 2D connectivity graph
    wire_segments: list[tuple[float, float, float, float]] = []
    for wnode in sexpr.find_children(tree, "wire"):
        pts_node = sexpr.find_child(wnode, "pts")
        if pts_node is None:
            continue
        xy_nodes = sexpr.find_children(pts_node, "xy")
        pts = [(sexpr.atom_float(xy[1]), sexpr.atom_float(xy[2])) for xy in xy_nodes if len(xy) >= 3]
        for x, y in pts:
            all_coords.append((x, y))
        for i in range(len(pts) - 1):
            wire_segments.append((pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1]))

    junction_pts: list[tuple[float, float]] = []
    for jnode in sexpr.find_children(tree, "junction"):
        jx, jy, _ = sexpr.parse_at_node(sexpr.find_child(jnode, "at"))
        junction_pts.append((jx, jy))
        all_coords.append((jx, jy))

    # Build wire graph: split segments at junctions, pins, labels, and wire endpoints lying on them
    # (KiCad connects wires at endpoints, at junctions, and when pins/labels land on a wire)
    candidate_split_pts: list[tuple[float, float, tuple[int, int]]] = []
    seen_split_q: set[tuple[int, int]] = set()

    def _add_split(px: float, py: float) -> None:
        q = _qpt(px, py)
        if q not in seen_split_q:
            seen_split_q.add(q)
            candidate_split_pts.append((px, py, q))

    for jx, jy in junction_pts:
        _add_split(jx, jy)
    for q in pin_points_by_qpt:
        _add_split(q[0] / 100.0, q[1] / 100.0)
    for q in label_points_by_qpt:
        _add_split(q[0] / 100.0, q[1] / 100.0)
    for q in sheet_pin_points_by_qpt:
        _add_split(q[0] / 100.0, q[1] / 100.0)
    for x1, y1, x2, y2 in wire_segments:
        _add_split(x1, y1)
        _add_split(x2, y2)

    uf = _UnionFind()
    vertex_degree: dict[tuple[int, int], int] = {}
    wire_vertices: set[tuple[int, int]] = set()
    junction_qset = {_qpt(jx, jy) for jx, jy in junction_pts}

    for x1, y1, x2, y2 in wire_segments:
        q1, q2 = _qpt(x1, y1), _qpt(x2, y2)
        min_x, max_x = min(x1, x2) - 0.06, max(x1, x2) + 0.06
        min_y, max_y = min(y1, y2) - 0.06, max(y1, y2) + 0.06
        interior: list[tuple[float, tuple[int, int]]] = [(0.0, q1), (1.0, q2)]
        for px, py, pq in candidate_split_pts:
            if pq == q1 or pq == q2:
                continue
            if px < min_x or px > max_x or py < min_y or py > max_y:
                continue
            # Interior split happens at junctions, pins, labels, or sheet pins touching the wire
            if (
                pq in junction_qset
                or pq in pin_points_by_qpt
                or pq in label_points_by_qpt
                or pq in sheet_pin_points_by_qpt
            ):
                dist, t = _point_on_segment_dist(px, py, x1, y1, x2, y2)
                if dist <= 0.05 and 0.001 < t < 0.999:
                    interior.append((t, pq))
        interior.sort(key=lambda item: item[0])
        for i in range(len(interior) - 1):
            va, vb = interior[i][1], interior[i + 1][1]
            if va == vb:
                continue
            uf.union(va, vb)
            wire_vertices.add(va)
            wire_vertices.add(vb)
            vertex_degree[va] = vertex_degree.get(va, 0) + 1
            vertex_degree[vb] = vertex_degree.get(vb, 0) + 1

    # Group vertices by connected component
    comp_verts: dict[tuple[int, int], list[tuple[int, int]]] = {}
    for v in wire_vertices:
        comp_verts.setdefault(uf.find(v), []).append(v)

    direct_wire_comps = 0
    label_stub_comps = 0
    for root_v, verts in comp_verts.items():
        pins_touched: set[tuple[int, str]] = set()
        labels_touched: set[str] = set()
        sheet_pins_touched: set[str] = set()
        non_label_deg1 = 0
        for v in verts:
            for sym_idx, pnum, _ in pin_points_by_qpt.get(v, []):
                pins_touched.add((sym_idx, pnum))
            for lbl in label_points_by_qpt.get(v, []):
                labels_touched.add(lbl)
            for sp in sheet_pin_points_by_qpt.get(v, []):
                sheet_pins_touched.add(sp)
            if vertex_degree.get(v, 0) == 1 and v not in label_points_by_qpt:
                non_label_deg1 += 1

        terminal_count = len(pins_touched) + len(sheet_pins_touched)
        if terminal_count >= 2:
            direct_wire_comps += 1
        elif terminal_count == 0 and len(labels_touched) == 0 and non_label_deg1 >= 2:
            # Fallback when lib_symbol definition wasn't embedded
            direct_wire_comps += 1
        elif len(labels_touched) >= 1 and terminal_count <= 1:
            label_stub_comps += 1

    # Count direct pin-to-pin abutments (e.g. power symbol placed directly on IC pin without wire)
    direct_abutment_count = 0
    for qpt, plist in pin_points_by_qpt.items():
        if qpt not in wire_vertices:
            distinct_syms = {sym_idx for sym_idx, _, _ in plist}
            if len(distinct_syms) >= 2:
                direct_abutment_count += 1

    # 6. Pairwise Text / Property / Label / Note / Wire Collisions
    collisions: list[dict[str, Any]] = []
    n_tb = len(text_boxes)
    for i in range(n_tb):
        a = text_boxes[i]
        for j in range(i + 1, n_tb):
            b = text_boxes[j]
            # Fast AABB reject
            if a.bbox[2] <= b.bbox[0] or b.bbox[2] <= a.bbox[0]:
                continue
            if a.bbox[3] <= b.bbox[1] or b.bbox[3] <= a.bbox[1]:
                continue
            area = _bbox_inter_area(a.bbox, b.bbox)
            if area > 0.25:
                collisions.append(
                    {
                        "sheet": sheet_name,
                        "kind": "text_overlap",
                        "item_a": f"{a.kind}({a.owner}): '{a.text}'",
                        "item_b": f"{b.kind}({b.owner}): '{b.text}'",
                        "overlap_mm2": round(area, 3),
                        "at_mm": [round((a.x + b.x) * 0.5, 2), round((a.y + b.y) * 0.5, 2)],
                    }
                )

    # Check (text ...) notes intersecting wires or symbol pins
    for nb in note_boxes:
        # Slight inset so a border/adjacent wire barely grazing the text margin isn't a false positive
        inset_box = (nb.bbox[0] + 0.15, nb.bbox[1] + 0.15, nb.bbox[2] - 0.15, nb.bbox[3] - 0.15)
        if inset_box[0] >= inset_box[2] or inset_box[1] >= inset_box[3]:
            continue
        hit_wire = False
        for wx1, wy1, wx2, wy2 in wire_segments:
            if _segment_intersects_bbox(wx1, wy1, wx2, wy2, inset_box):
                collisions.append(
                    {
                        "sheet": sheet_name,
                        "kind": "note_wire_collision",
                        "item_a": f"text({nb.owner}): '{nb.text}'",
                        "item_b": f"wire(({wx1:.2f},{wy1:.2f})->({wx2:.2f},{wy2:.2f}))",
                        "overlap_mm2": 0.5,
                        "at_mm": [round(nb.x, 2), round(nb.y, 2)],
                    }
                )
                hit_wire = True
                break
        if not hit_wire:
            for px, py, plabel in pin_xy_list:
                if _point_in_bbox(px, py, inset_box):
                    collisions.append(
                        {
                            "sheet": sheet_name,
                            "kind": "note_pin_collision",
                            "item_a": f"text({nb.owner}): '{nb.text}'",
                            "item_b": f"pin({plabel})",
                            "overlap_mm2": 0.5,
                            "at_mm": [round(px, 2), round(py, 2)],
                        }
                    )
                    break

    # 7. Canvas Utilization
    occupied_bbox: list[float] | None = None
    utilization = 0.0
    if all_coords:
        xs = [c[0] for c in all_coords]
        ys = [c[1] for c in all_coords]
        min_x, max_x = min(xs), max(xs)
        min_y, max_y = min(ys), max(ys)
        occupied_bbox = [round(min_x, 2), round(min_y, 2), round(max_x, 2), round(max_y, 2)]
        occ_area = max(0.0, max_x - min_x) * max(0.0, max_y - min_y)
        sheet_area = max(1.0, paper_w * paper_h)
        utilization = min(1.0, occ_area / sheet_area)

    return SheetMetrics(
        sheet_name=sheet_name,
        sheet_path=str(sheet_path),
        paper_name=paper_name,
        paper_w_mm=paper_w,
        paper_h_mm=paper_h,
        occupied_bbox_mm=occupied_bbox,
        utilization=round(utilization, 4),
        title=title,
        rev=rev,
        date=date,
        symbol_count=symbol_count,
        non_power_symbol_count=non_power_symbol_count,
        power_symbol_count=power_symbol_count,
        pwr_flag_count=pwr_flag_count,
        wire_count=len(wire_segments),
        junction_count=len(junction_pts),
        label_count=label_count,
        wire_component_count=len(comp_verts),
        direct_wire_component_count=direct_wire_comps,
        label_stub_component_count=label_stub_comps,
        direct_abutment_count=direct_abutment_count,
        empty_sheets=empty_sheets,
        supply_rail_labels=supply_rail_labels,
        text_collisions=collisions,
    )


# ---------------------------------------------------------------------------
# Optional exact SVG text-bbox collision check via kicad-cli
# ---------------------------------------------------------------------------


def _resolve_kicad_cli() -> str | None:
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


_SVG_NUM_PAIR_RE = re.compile(r"([+-]?\d+(?:\.\d+)?)[,\s]+([+-]?\d+(?:\.\d+)?)")


def _parse_svg_dim_mm(raw: str | None) -> float | None:
    if not raw:
        return None
    s = raw.strip().lower()
    m = re.match(r"^([+-]?\d+(?:\.\d+)?)(mm|cm|in|px)?$", s)
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2) or "mm"
    if unit == "cm":
        return val * 10.0
    if unit == "in":
        return val * 25.4
    return val


def _collect_symbol_pin_regions(tree: list[Any]) -> list[tuple[tuple[float, float, float, float], set[str]]]:
    """Collect (pin_perimeter_bbox, pin_texts) for each symbol on a sheet to filter internal pin labels in SVG."""
    ls_node = sexpr.find_child(tree, "lib_symbols")
    if ls_node is None:
        return []

    lib_pin_meta: dict[str, dict[int, list[tuple[float, float, str, str]]]] = {}
    extends_map: dict[str, str] = {}
    for sym in sexpr.find_children(ls_node, "symbol"):
        if len(sym) < 2:
            continue
        lid = sexpr.atom_str(sym[1])
        ext = sexpr.child_str(sym, "extends")
        if ext:
            extends_map[lid] = ext
        unit_pins: dict[int, list[tuple[float, float, str, str]]] = {}
        for pin in sexpr.find_children(sym, "pin"):
            px, py, _ = sexpr.parse_at_node(sexpr.find_child(pin, "at"))
            pnum = sexpr.child_str(pin, "number").strip()
            pname = sexpr.child_str(pin, "name").strip()
            unit_pins.setdefault(0, []).append((px, py, pnum, pname))
        for sub in sexpr.find_children(sym, "symbol"):
            sub_name = sexpr.atom_str(sub[1]) if len(sub) >= 2 else ""
            m = re.search(r"_(\d+)_(\d+)$", sub_name)
            unit_idx = int(m.group(1)) if m else 0
            style_idx = int(m.group(2)) if m else 1
            if style_idx not in (0, 1):
                continue
            for pin in sexpr.find_children(sub, "pin"):
                px, py, _ = sexpr.parse_at_node(sexpr.find_child(pin, "at"))
                pnum = sexpr.child_str(pin, "number").strip()
                pname = sexpr.child_str(pin, "name").strip()
                unit_pins.setdefault(unit_idx, []).append((px, py, pnum, pname))
        lib_pin_meta[lid] = unit_pins

    for lid, parent_name in extends_map.items():
        prefix = lid.split(":", 1)[0] + ":" if ":" in lid else ""
        parent_id = parent_name if ":" in parent_name else (prefix + parent_name)
        if parent_id in lib_pin_meta and not any(lib_pin_meta[lid].values()):
            lib_pin_meta[lid] = lib_pin_meta[parent_id]

    regions: list[tuple[tuple[float, float, float, float], set[str]]] = []
    for sym in sexpr.find_children(tree, "symbol"):
        lid = sexpr.child_str(sym, "lib_id")
        if not lid:
            continue
        sx, sy, srot = sexpr.parse_at_node(sexpr.find_child(sym, "at"))
        mirror = sexpr.child_str(sym, "mirror").lower()
        unit_num = sexpr.atom_int(sexpr.child_str(sym, "unit", default="1"), 1)
        unit_map = lib_pin_meta.get(lid, {})
        pins_for_sym = list(unit_map.get(0, [])) + (list(unit_map.get(unit_num, [])) if unit_num != 0 else [])
        if not pins_for_sym:
            continue
        rad = math.radians(srot)
        cos_a, sin_a = math.cos(rad), math.sin(rad)
        xs: list[float] = [sx]
        ys: list[float] = [sy]
        pin_texts: set[str] = set()
        for px, py, pnum, pname in pins_for_sym:
            lx, ly = px, py
            if mirror == "x":
                ly = -ly
            elif mirror == "y":
                lx = -lx
            rx = lx * cos_a - ly * sin_a
            ry = lx * sin_a + ly * cos_a
            xs.append(sx + rx)
            ys.append(sy - ry)
            if pnum and pnum != "~":
                pin_texts.add(pnum)
            if pname and pname != "~":
                pin_texts.add(pname)
                # KiCad overbar syntax ~{NAME} is rendered without ~{...}
                cleaned = re.sub(r"~\{([^}]*)\}", r"\1", pname).strip()
                if cleaned:
                    pin_texts.add(cleaned)
        if pin_texts:
            pad = 2.5
            regions.append(((min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad), pin_texts))
    return regions


def _check_svg_collisions(
    root_sch: Path,
    loaded_sheets: list[tuple[Path, list[Any]]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Export schematic to SVG via kicad-cli and detect exact stroked-text / <text> collisions."""
    kicad_cli = _resolve_kicad_cli()
    if not kicad_cli:
        return [], {"ran": False, "reason": "kicad-cli not found"}

    sheet_pin_regions: dict[str, list[tuple[tuple[float, float, float, float], set[str]]]] = {}
    if loaded_sheets is None:
        loaded_sheets, _ = _load_sheets_recursive(root_sch)
    for spath, stree in loaded_sheets or []:
        sheet_pin_regions[spath.stem.lower()] = _collect_symbol_pin_regions(stree)
    all_regions_fallback = [r for regs in sheet_pin_regions.values() for r in regs]

    svg_collisions: list[dict[str, Any]] = []
    svg_files_checked = 0
    with tempfile.TemporaryDirectory(prefix="sch_svg_check_") as td:
        out_dir = Path(td)
        proc = subprocess.run(
            [kicad_cli, "sch", "export", "svg", "--output", str(out_dir), str(root_sch)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        if proc.returncode != 0:
            return [], {
                "ran": False,
                "reason": f"kicad-cli sch export svg failed (rc={proc.returncode})",
                "stderr": (proc.stderr or "").strip()[:300],
            }

        for svg_path in sorted(out_dir.glob("*.svg")):
            svg_files_checked += 1
            try:
                root = ET.parse(svg_path).getroot()
            except Exception:
                continue

            # Determine coordinate scale to mm
            w_mm = _parse_svg_dim_mm(root.attrib.get("width")) or 297.0
            h_mm = _parse_svg_dim_mm(root.attrib.get("height")) or 210.0
            vb = (root.attrib.get("viewBox") or "").split()
            scale_x = 1.0
            scale_y = 1.0
            if len(vb) == 4:
                try:
                    vb_w = float(vb[2])
                    vb_h = float(vb[3])
                    if vb_w > 0 and vb_h > 0:
                        scale_x = w_mm / vb_w
                        scale_y = h_mm / vb_h
                except ValueError:
                    pass

            # Match SVG file to its sheet's symbol pin-perimeter regions
            stem_low = svg_path.stem.lower()
            pin_regions = sheet_pin_regions.get(stem_low)
            if pin_regions is None:
                # Hierarchical SVGs may be named "<root>-<sheetname>.svg"
                for k, regs in sheet_pin_regions.items():
                    if stem_low.endswith("-" + k) or stem_low == k:
                        pin_regions = regs
                        break
            if pin_regions is None:
                pin_regions = all_regions_fallback

            boxes: list[tuple[str, tuple[float, float, float, float]]] = []
            seen_boxes: set[tuple[str, float, float, float, float]] = set()

            def _is_symbol_pin_label(label_txt: str, bx: tuple[float, float, float, float]) -> bool:
                s = label_txt.strip()
                if len(s) <= 1:
                    return True
                cx = 0.5 * (bx[0] + bx[2])
                cy = 0.5 * (bx[1] + bx[3])
                for pbox, ptexts in pin_regions:
                    if _point_in_bbox(cx, cy, pbox) and s in ptexts:
                        return True
                return False

            def _maybe_add_box(label_txt: str, bx: tuple[float, float, float, float]) -> None:
                # Exclude outer drawing-sheet border & title-block region
                if bx[0] < 10.0 or bx[1] < 10.0 or bx[2] > (w_mm - 10.0) or bx[3] > (h_mm - 10.0):
                    return
                if bx[0] > (w_mm - 125.0) and bx[1] > (h_mm - 45.0):
                    return
                bw = bx[2] - bx[0]
                bh = bx[3] - bx[1]
                if bw <= 0.0 or bh <= 0.0 or (bw * bh) < 0.8:
                    return
                if _is_symbol_pin_label(label_txt, bx):
                    return
                dedup_key = (
                    label_txt,
                    round(bx[0], 1),
                    round(bx[1], 1),
                    round(bx[2], 1),
                    round(bx[3], 1),
                )
                if dedup_key in seen_boxes:
                    return
                seen_boxes.add(dedup_key)
                boxes.append((label_txt[:60] or "stroked-text", bx))

            def _walk_svg(elem: ET.Element) -> None:
                tag = elem.tag.rsplit("}", 1)[-1]
                cls = elem.attrib.get("class", "")
                if tag == "g" and "stroked-text" in cls:
                    xs: list[float] = []
                    ys: list[float] = []
                    desc_text = ""
                    for sub in elem.iter():
                        stag = sub.tag.rsplit("}", 1)[-1]
                        if stag == "desc" and sub.text and not desc_text:
                            desc_text = sub.text.strip()
                        elif stag == "path" and sub.attrib.get("d"):
                            for mx, my in _SVG_NUM_PAIR_RE.findall(sub.attrib["d"]):
                                xs.append(float(mx) * scale_x)
                                ys.append(float(my) * scale_y)
                    if xs and ys:
                        bx = (min(xs), min(ys), max(xs), max(ys))
                        _maybe_add_box(desc_text[:60] or "stroked-text", bx)
                    # Aggregate only top-level stroked-text groups; do NOT descend into nested glyphs or hidden <text opacity="0">
                    return
                if tag == "text":
                    opacity = elem.attrib.get("opacity", "1").strip()
                    if opacity in ("0", "0.0") or "opacity:0" in elem.attrib.get("style", "").replace(" ", ""):
                        return
                    txt = "".join(elem.itertext()).strip()
                    if not txt:
                        return
                    try:
                        tx = float(elem.attrib.get("x", "0")) * scale_x
                        ty = float(elem.attrib.get("y", "0")) * scale_y
                    except ValueError:
                        return
                    fs = _parse_svg_dim_mm(elem.attrib.get("font-size")) or 1.27
                    bx = _estimate_text_bbox(txt, tx, ty, 0.0, fs, fs, "left", "bottom")
                    _maybe_add_box(txt[:60], bx)
                    return
                for child in list(elem):
                    _walk_svg(child)

            _walk_svg(root)

            nb = len(boxes)
            for i in range(nb):
                na, ba = boxes[i]
                area_a = (ba[2] - ba[0]) * (ba[3] - ba[1])
                for j in range(i + 1, nb):
                    nb_txt, bb = boxes[j]
                    if ba[2] <= bb[0] or bb[2] <= ba[0] or ba[3] <= bb[1] or bb[3] <= ba[1]:
                        continue
                    area = _bbox_inter_area(ba, bb)
                    if area < 0.8:
                        continue
                    area_b = (bb[2] - bb[0]) * (bb[3] - bb[1])
                    min_area = min(area_a, area_b)
                    overlap_ratio = (area / min_area) if min_area > 1e-9 else 0.0
                    if overlap_ratio < 0.35:
                        continue
                    svg_collisions.append(
                        {
                            "sheet": svg_path.name,
                            "kind": "svg_text_overlap",
                            "item_a": na,
                            "item_b": nb_txt,
                            "overlap_mm2": round(area, 3),
                            "overlap_ratio": round(overlap_ratio, 3),
                            "at_mm": [round((ba[0] + ba[2]) * 0.5, 2), round((ba[1] + ba[3]) * 0.5, 2)],
                        }
                    )

    return svg_collisions, {"ran": True, "svg_files_checked": svg_files_checked, "collisions": len(svg_collisions)}


# ---------------------------------------------------------------------------
# Gate Runner
# ---------------------------------------------------------------------------


def discover_root_sch(project_dir: Path) -> Path | None:
    """Auto-discover the root .kicad_sch in a project directory."""
    if not project_dir.is_dir():
        return None
    schs = sorted(
        p for p in project_dir.glob("*.kicad_sch")
        if p.is_file() and not report.is_ignored_kicad_filename(p.name)
    )
    if not schs:
        return None
    if len(schs) == 1:
        return schs[0]
    pros = sorted(
        p for p in project_dir.glob("*.kicad_pro")
        if p.is_file() and not report.is_ignored_kicad_filename(p.name)
    )
    if len(pros) == 1:
        cand = project_dir / f"{pros[0].stem}.kicad_sch"
        if cand in schs:
            return cand
    # Exclude sub-sheets referenced by another schematic in the same dir
    referenced: set[Path] = set()
    for p in schs:
        try:
            tree = sexpr.parse_sexpr(p.read_text(encoding="utf-8", errors="replace"), strict=False)
            for sh in sexpr.find_children(tree, "sheet"):
                sf = sexpr.find_property(sh, "Sheetfile")
                if sf:
                    referenced.add((p.parent / sf).resolve())
        except Exception:
            continue
    roots = [p for p in schs if p.resolve() not in referenced]
    return roots[0] if roots else schs[0]


def run_gate(
    root_sch: Path,
    *,
    min_direct_wire_ratio: float = 0.35,
    check_svg: bool = False,
    strict: bool = False,
) -> dict[str, Any]:
    root_sch = root_sch.resolve()
    if not root_sch.is_file():
        return report.build_report(
            verb="check sch-visual",
            exit_code=report.EXIT_VALIDATION_INCOMPLETE,
            hashes=report.collect_hashes(tool=Path(__file__)),
            findings=[
                report.make_finding(
                    "VALIDATION_INCOMPLETE",
                    severity="error",
                    scope="board",
                    message=f"Schematic file not found: {root_sch}",
                    repair="Pass a valid root `.kicad_sch` via `--sch <file.kicad_sch>`.",
                )
            ],
            extra={"schema_version": SCHEMA_VERSION, "tool": TOOL_NAME},
        )

    loaded_sheets, missing_subsheets = _load_sheets_recursive(root_sch)
    if not loaded_sheets:
        return report.build_report(
            verb="check sch-visual",
            exit_code=report.EXIT_VALIDATION_INCOMPLETE,
            hashes=report.collect_hashes(project_dir=root_sch.parent, sch=root_sch, tool=Path(__file__)),
            findings=[
                report.make_finding(
                    "VALIDATION_INCOMPLETE",
                    severity="error",
                    scope="board",
                    message=f"Failed to parse root schematic: {root_sch}",
                )
            ],
            extra={"schema_version": SCHEMA_VERSION, "tool": TOOL_NAME},
        )

    sheet_metrics = [_analyze_sheet(p, tree) for p, tree in loaded_sheets]
    all_sch_paths = [p for p, _ in loaded_sheets]

    findings: list[dict[str, Any]] = []
    next_actions: list[str] = []

    if missing_subsheets:
        findings.append(
            report.make_finding(
                "VALIDATION_INCOMPLETE",
                severity="error",
                scope="board",
                witness={"missing_subsheets": missing_subsheets},
                message=f"Referenced hierarchical sub-sheet file(s) missing: {', '.join(missing_subsheets)}",
                repair="Create or fix the `(property \"Sheetfile\" ...)` path for every hierarchical sheet.",
            )
        )

    # Aggregate metrics across all sheets
    total_syms = sum(m.symbol_count for m in sheet_metrics)
    total_non_pwr = sum(m.non_power_symbol_count for m in sheet_metrics)
    total_pwr_syms = sum(m.power_symbol_count for m in sheet_metrics)
    total_pwr_flags = sum(m.pwr_flag_count for m in sheet_metrics)
    total_wires = sum(m.wire_count for m in sheet_metrics)
    total_junctions = sum(m.junction_count for m in sheet_metrics)
    total_labels = sum(m.label_count for m in sheet_metrics)
    total_wire_comps = sum(m.wire_component_count for m in sheet_metrics)
    total_direct_wire_comps = sum(m.direct_wire_component_count for m in sheet_metrics)
    total_stub_comps = sum(m.label_stub_component_count for m in sheet_metrics)
    total_abutments = sum(m.direct_abutment_count for m in sheet_metrics)

    total_conns = total_wire_comps + total_abutments
    direct_conns = total_direct_wire_comps + total_abutments
    direct_wire_ratio = (direct_conns / total_conns) if total_conns > 0 else 0.0
    wire_to_label_ratio = total_wires / max(1, total_labels)
    label_stub_fraction = (total_stub_comps / total_wire_comps) if total_wire_comps > 0 else 0.0
    stub_grid_signature = (
        total_wires >= 12
        and total_junctions == 0
        and abs(total_wires - total_labels) <= max(2, int(0.05 * total_wires))
        and direct_wire_ratio < min_direct_wire_ratio
    )

    # Check 2: Anti-label-soup direct-wire connectivity
    if total_non_pwr >= 6 and (direct_wire_ratio < min_direct_wire_ratio or stub_grid_signature):
        findings.append(
            report.make_finding(
                "SCH_LABEL_SOUP_RATIO",
                severity="error",
                scope="board",
                witness={
                    "direct_wire_ratio": round(direct_wire_ratio, 4),
                    "min_direct_wire_ratio": min_direct_wire_ratio,
                    "label_stub_fraction": round(label_stub_fraction, 4),
                    "wire_to_label_ratio": round(wire_to_label_ratio, 4),
                    "wire_count": total_wires,
                    "label_count": total_labels,
                    "junction_count": total_junctions,
                    "wire_components": total_wire_comps,
                    "direct_wire_components": total_direct_wire_comps,
                    "label_stub_components": total_stub_comps,
                    "non_power_symbol_count": total_non_pwr,
                    "stub_grid_signature": stub_grid_signature,
                },
                message=(
                    f"Schematic is label-soup: direct_wire_ratio={direct_wire_ratio:.2f} "
                    f"(< {min_direct_wire_ratio:.2f}), label_stub_fraction={label_stub_fraction:.2f}, "
                    f"wires={total_wires}, labels={total_labels}, junctions={total_junctions}."
                ),
                repair=(
                    "Wire local subcircuits (passives, decoupling caps, feedback dividers, gate drivers, "
                    "connectors) with direct pin-to-pin wires and junctions instead of 1-pin label stubs; "
                    "reserve net labels for inter-block buses and cross-sheet signals."
                ),
            )
        )
        next_actions.append(
            "Replace 1-pin label stubs with direct orthogonal pin-to-pin wires and junctions so direct_wire_ratio >= 0.35."
        )

    # Check 3: Power symbol enforcement
    all_supply_labels = sorted({lbl for m in sheet_metrics for lbl in m.supply_rail_labels})
    if len(all_supply_labels) >= 3 and total_pwr_syms == 0:
        findings.append(
            report.make_finding(
                "SCH_POWER_RAIL_TEXT_ONLY",
                severity="error",
                scope="board",
                nets=all_supply_labels[:20],
                witness={
                    "power_symbol_count": total_pwr_syms,
                    "pwr_flag_count": total_pwr_flags,
                    "supply_rail_label_count": len(all_supply_labels),
                    "supply_rail_labels": all_supply_labels[:25],
                },
                message=(
                    f"{len(all_supply_labels)} supply rails ({', '.join(all_supply_labels[:8])}) are drawn "
                    f"only as plain text labels with 0 KiCad `power:*` supply symbols "
                    f"(excluding {total_pwr_flags} PWR_FLAG)."
                ),
                repair=(
                    "Place canonical KiCad `power:GND`, `power:+3V3`, `power:+5V`, etc. symbols directly on "
                    "supply pins (pointing up for positive rails, down for ground) instead of plain text labels."
                ),
            )
        )
        next_actions.append(
            "Add KiCad `power:*` supply symbols (GND, +3V3, +5V, etc.) instead of plain text labels on power rails."
        )

    # Check 4: Empty hierarchical sheet boxes
    all_empty_sheets = [es for m in sheet_metrics for es in m.empty_sheets]
    if all_empty_sheets:
        findings.append(
            report.make_finding(
                "SCH_EMPTY_HIERARCHICAL_SHEET",
                severity="error",
                scope="board",
                witness={
                    "empty_sheet_count": len(all_empty_sheets),
                    "empty_sheets": all_empty_sheets,
                },
                message=(
                    f"{len(all_empty_sheets)} hierarchical sheet box(es) have 0 hierarchical pins: "
                    + ", ".join(es["sheet_name"] for es in all_empty_sheets[:8])
                ),
                repair=(
                    "Add matching `(pin ...)` entries to each hierarchical `(sheet ...)` box on the root sheet "
                    "and wire them into a top-level block diagram, matching `(hierarchical_label ...)` in each sub-sheet."
                ),
            )
        )
        next_actions.append(
            "Populate hierarchical `(pin ...)` entries on every root `(sheet ...)` box and interconnect them."
        )

    # Check 5: Text / Property / Label / Wire Collisions (+ optional SVG)
    all_collisions = [c for m in sheet_metrics for c in m.text_collisions]
    svg_info: dict[str, Any] = {"ran": False}
    if check_svg:
        svg_cols, svg_info = _check_svg_collisions(root_sch, loaded_sheets=loaded_sheets)
        all_collisions.extend(svg_cols)

    all_collisions.sort(key=lambda c: float(c.get("overlap_mm2", 0.0)), reverse=True)
    if all_collisions:
        findings.append(
            report.make_finding(
                "SCH_TEXT_COLLISION",
                severity="error",
                scope="board",
                witness={
                    "collision_count": len(all_collisions),
                    "top_collisions": all_collisions[:15],
                    "svg_check": svg_info,
                },
                message=(
                    f"Detected {len(all_collisions)} schematic text/label/note collision(s) "
                    f"(worst overlap {all_collisions[0]['overlap_mm2']:.2f} mm^2 on {all_collisions[0]['sheet']})."
                ),
                repair=(
                    "Reposition colliding RefDes/Value properties, net labels, or annotation notes "
                    "with >= 1.27 mm clearance from neighboring text, pins, and wires."
                ),
            )
        )
        next_actions.append(
            "Resolve overlapping schematic properties, labels, and notes listed in `SCH_TEXT_COLLISION` witness."
        )

    # Check 6a: Title block completeness (root sheet)
    root_m = sheet_metrics[0]
    missing_tb_fields: list[str] = []
    if not root_m.title:
        missing_tb_fields.append("title")
    if not root_m.rev:
        missing_tb_fields.append("rev")
    if not root_m.date:
        missing_tb_fields.append("date")

    if missing_tb_fields:
        if not root_m.title or (strict and not root_m.rev):
            tb_sev = "error"
        else:
            tb_sev = "warning"
        findings.append(
            report.make_finding(
                "SCH_TITLE_BLOCK_INCOMPLETE",
                severity=tb_sev,
                scope="board",
                witness={
                    "sheet": root_m.sheet_name,
                    "title": root_m.title,
                    "rev": root_m.rev,
                    "date": root_m.date,
                    "missing_fields": missing_tb_fields,
                },
                message=(
                    f"Root schematic title block is missing: {', '.join(missing_tb_fields)}."
                ),
                repair="Populate `(title_block (title \"...\") (date \"YYYY-MM-DD\") (rev \"1.0\"))` in the root schematic.",
            )
        )

    # Check 6b: Canvas utilization
    underutilized: list[dict[str, Any]] = []
    for m in sheet_metrics:
        is_huge_paper = m.paper_name in ("A0", "A1") or (m.paper_w_mm * m.paper_h_mm >= 480000.0)
        if is_huge_paper and m.utilization < 0.25:
            underutilized.append(
                {
                    "sheet": m.sheet_name,
                    "paper": m.paper_name,
                    "paper_mm": [m.paper_w_mm, m.paper_h_mm],
                    "occupied_bbox_mm": m.occupied_bbox_mm,
                    "utilization": m.utilization,
                }
            )
    if underutilized:
        findings.append(
            report.make_finding(
                "SCH_CANVAS_UNDERUTILIZED",
                severity=("error" if strict else "warning"),
                scope="board",
                witness={"underutilized_sheets": underutilized, "min_utilization": 0.25},
                message=(
                    f"{len(underutilized)} oversized sheet(s) ({underutilized[0]['paper']}) have "
                    f"canvas utilization {underutilized[0]['utilization'] * 100:.1f}% (< 25%)."
                ),
                repair="Use a right-sized sheet (A3 or A2) or split into clean hierarchical sheets so schematic text stays legible.",
            )
        )

    # Determine exit code
    has_validation_incomplete = any(
        f["code"] == "VALIDATION_INCOMPLETE" and f["severity"] in ("error", "critical") for f in findings
    )
    has_error = any(f["severity"] in ("error", "critical") for f in findings)
    if has_validation_incomplete:
        rc = report.EXIT_VALIDATION_INCOMPLETE
    elif has_error:
        rc = report.EXIT_DESIGN_VIOLATION
    else:
        rc = report.EXIT_PASS

    return report.build_report(
        verb="check sch-visual",
        exit_code=rc,
        hashes=report.collect_hashes(project_dir=root_sch.parent, sch=all_sch_paths, tool=Path(__file__)),
        findings=findings,
        next_actions=next_actions,
        summary={
            "root_sch": str(root_sch),
            "sheet_count": len(sheet_metrics),
            "symbol_count": total_syms,
            "non_power_symbol_count": total_non_pwr,
            "power_symbol_count": total_pwr_syms,
            "pwr_flag_count": total_pwr_flags,
            "wire_count": total_wires,
            "junction_count": total_junctions,
            "label_count": total_labels,
            "wire_components": total_wire_comps,
            "direct_wire_components": total_direct_wire_comps,
            "label_stub_components": total_stub_comps,
            "direct_abutment_count": total_abutments,
            "direct_wire_ratio": round(direct_wire_ratio, 4),
            "wire_to_label_ratio": round(wire_to_label_ratio, 4),
            "label_stub_fraction": round(label_stub_fraction, 4),
            "empty_hierarchical_sheets": len(all_empty_sheets),
            "text_collisions": len(all_collisions),
            "svg_check": svg_info,
            "sheets": [
                {
                    "sheet": m.sheet_name,
                    "paper": m.paper_name,
                    "utilization": m.utilization,
                    "symbols": m.symbol_count,
                    "non_power_symbols": m.non_power_symbol_count,
                    "power_symbols": m.power_symbol_count,
                    "wires": m.wire_count,
                    "labels": m.label_count,
                    "junctions": m.junction_count,
                }
                for m in sheet_metrics
            ],
        },
        extra={"schema_version": SCHEMA_VERSION, "tool": TOOL_NAME},
    )


# ---------------------------------------------------------------------------
# Built-in Self-Test
# ---------------------------------------------------------------------------


def _run_self_test() -> int:
    with tempfile.TemporaryDirectory(prefix="sch_visual_gate_test_") as td:
        tmp = Path(td)

        # 1. Bad schematic: label-soup + text-only power rails + empty sheet + text collision + A0 underutilized + no rev
        bad_sub = tmp / "sub_empty.kicad_sch"
        bad_sub.write_text('(kicad_sch (version 20241229) (paper "A4"))\n', encoding="utf-8")

        bad_lines = [
            '(kicad_sch (version 20241229) (paper "A0")',
            '  (title_block (title "Bad Board"))',
            '  (lib_symbols',
            '    (symbol "Device:R"',
            '      (symbol "R_1_1"',
            '        (pin passive line (at 0 3.81 270) (length 1.27) (name "~") (number "1"))',
            '        (pin passive line (at 0 -3.81 90) (length 1.27) (name "~") (number "2"))',
            '      )',
            '    )',
            '    (symbol "power:PWR_FLAG" (power)',
            '      (symbol "PWR_FLAG_1_1"',
            '        (pin power_out line (at 0 0 90) (length 0) (name "pwr") (number "1"))',
            '      )',
            '    )',
            '  )',
            '  (sheet (at 20 20) (size 30 20)',
            '    (property "Sheetname" "Power" (at 20 19 0) (effects (font (size 1.27 1.27))))',
            '    (property "Sheetfile" "sub_empty.kicad_sch" (at 20 41 0) (effects (font (size 1.27 1.27))))',
            '  )',
        ]
        rail_names = ["GND", "+3V3", "+5V", "+12V", "VIN", "VBUS", "AGND", "SIG1"]
        for i in range(8):
            x = 60.0 + i * 20.0
            y = 60.0
            bad_lines.append(
                f'  (symbol (lib_id "Device:R") (at {x} {y} 0) (unit 1)'
                f'    (property "Reference" "R{i+1}" (at {x+2} {y} 0) (effects (font (size 1.27 1.27))))'
                f'    (property "Value" "10k" (at {x+2} {y} 0) (effects (font (size 1.27 1.27))))'
                f'  )'
            )
            # Pin 1 is at (x, y - 3.81), Pin 2 is at (x, y + 3.81)
            bad_lines.append(f'  (wire (pts (xy {x} {y-3.81}) (xy {x} {y-8.89})))')
            bad_lines.append(f'  (label "{rail_names[i]}" (at {x} {y-8.89} 0) (effects (font (size 1.27 1.27))))')
            bad_lines.append(f'  (wire (pts (xy {x} {y+3.81}) (xy {x} {y+8.89})))')
            bad_lines.append(f'  (label "NET_{i}" (at {x} {y+8.89} 0) (effects (font (size 1.27 1.27))))')
        bad_lines.append('  (symbol (lib_id "power:PWR_FLAG") (at 60 100 0) (unit 1) (property "Reference" "#FLG01" (at 60 100 0) (hide yes)) (property "Value" "PWR_FLAG" (at 60 102 0) (effects (font (size 1.27 1.27)))))')
        bad_lines.append(")")
        bad_sch = tmp / "bad.kicad_sch"
        bad_sch.write_text("\n".join(bad_lines) + "\n", encoding="utf-8")

        rep_bad = run_gate(bad_sch, strict=True)
        bad_codes = {f["code"] for f in rep_bad["findings"]}
        expected_bad = {
            "SCH_LABEL_SOUP_RATIO",
            "SCH_POWER_RAIL_TEXT_ONLY",
            "SCH_EMPTY_HIERARCHICAL_SHEET",
            "SCH_TEXT_COLLISION",
            "SCH_TITLE_BLOCK_INCOMPLETE",
            "SCH_CANVAS_UNDERUTILIZED",
        }
        assert rep_bad["exit_code"] == report.EXIT_DESIGN_VIOLATION, f"Expected rc=3, got {rep_bad['exit_code']}"
        assert expected_bad.issubset(bad_codes), f"Missing expected codes: {expected_bad - bad_codes}"

        # 2. Clean schematic: direct wires + power symbols + clean spacing + complete title block + A4
        good_lines = [
            '(kicad_sch (version 20241229) (paper "A4")',
            '  (title_block (title "Clean Board") (date "2026-01-01") (rev "1.0"))',
            '  (lib_symbols',
            '    (symbol "Device:R"',
            '      (symbol "R_1_1"',
            '        (pin passive line (at 0 3.81 270) (length 1.27) (name "~") (number "1"))',
            '        (pin passive line (at 0 -3.81 90) (length 1.27) (name "~") (number "2"))',
            '      )',
            '    )',
            '    (symbol "power:GND" (power)',
            '      (symbol "GND_1_1"',
            '        (pin power_in line (at 0 0 90) (length 0) (name "GND") (number "1"))',
            '      )',
            '    )',
            '    (symbol "power:+3V3" (power)',
            '      (symbol "+3V3_1_1"',
            '        (pin power_in line (at 0 0 270) (length 0) (name "+3V3") (number "1"))',
            '      )',
            '    )',
            '  )',
        ]
        for i in range(6):
            x = 40.0 + i * 25.0
            y = 80.0
            good_lines.append(
                f'  (symbol (lib_id "Device:R") (at {x} {y} 0) (unit 1)'
                f'    (property "Reference" "R{i+1}" (at {x+3.5} {y-2.5} 0) (effects (font (size 1.27 1.27)) (justify left)))'
                f'    (property "Value" "10k" (at {x+3.5} {y+2.5} 0) (effects (font (size 1.27 1.27)) (justify left)))'
                f'  )'
            )
            good_lines.append(
                f'  (symbol (lib_id "power:+3V3") (at {x} {y-10.16} 0) (unit 1)'
                f'    (property "Reference" "#PWR{i*2+1:02d}" (at {x} {y-10.16} 0) (hide yes))'
                f'    (property "Value" "+3V3" (at {x} {y-13.0} 0) (effects (font (size 1.27 1.27))))'
                f'  )'
            )
            good_lines.append(
                f'  (symbol (lib_id "power:GND") (at {x} {y+10.16} 0) (unit 1)'
                f'    (property "Reference" "#PWR{i*2+2:02d}" (at {x} {y+10.16} 0) (hide yes))'
                f'    (property "Value" "GND" (at {x} {y+13.5} 0) (effects (font (size 1.27 1.27))))'
                f'  )'
            )
            good_lines.append(f'  (wire (pts (xy {x} {y-3.81}) (xy {x} {y-10.16})))')
            good_lines.append(f'  (wire (pts (xy {x} {y+3.81}) (xy {x} {y+10.16})))')
        good_lines.append(")")
        good_sch = tmp / "good.kicad_sch"
        good_sch.write_text("\n".join(good_lines) + "\n", encoding="utf-8")

        rep_good = run_gate(good_sch, strict=True)
        assert rep_good["exit_code"] == report.EXIT_PASS, f"Clean sch failed: {rep_good['findings']}"
        assert rep_good["summary"]["direct_wire_ratio"] == 1.0

    print(
        json.dumps(
            {
                "tool": TOOL_NAME,
                "schema_version": SCHEMA_VERSION,
                "self_test": "PASS",
                "checks": [
                    "bad_schematic_detects_all_6_codes",
                    "clean_direct_wired_schematic_passes",
                ],
            },
            indent=2,
        )
    )
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Deterministic KiCad 9/10 schematic readability & visual DRC gate."
    )
    ap.add_argument("--sch", type=Path, default=None, help="Path to root .kicad_sch file")
    ap.add_argument("--project-dir", type=Path, default=None, help="Project directory to auto-discover root .kicad_sch")
    ap.add_argument("--out", "--output-json", dest="out", type=Path, default=None, help="Output JSON report path")
    ap.add_argument(
        "--min-direct-wire-ratio",
        type=float,
        default=0.35,
        help="Minimum fraction of direct pin-to-pin wire connections (default: 0.35)",
    )
    ap.add_argument(
        "--check-svg",
        action="store_true",
        help="Also export SVG via kicad-cli and verify exact stroked-text bounding-box collisions",
    )
    ap.add_argument(
        "--strict",
        action="store_true",
        help="Promote title-block missing rev and A0/A1 canvas underutilization warnings to errors",
    )
    ap.add_argument("--brief", action="store_true", help="Print concise summary to stdout")
    ap.add_argument("--self-test", action="store_true", help="Run built-in unit self-test and exit")
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.self_test:
        return _run_self_test()

    sch_path = args.sch
    if sch_path is None:
        pdir = args.project_dir.resolve() if args.project_dir else Path.cwd().resolve()
        sch_path = discover_root_sch(pdir)
        if sch_path is None:
            rep = report.build_report(
                verb="check sch-visual",
                exit_code=report.EXIT_VALIDATION_INCOMPLETE,
                hashes=report.collect_hashes(project_dir=pdir, tool=Path(__file__)),
                findings=[
                    report.make_finding(
                        "VALIDATION_INCOMPLETE",
                        severity="error",
                        scope="board",
                        message=f"No .kicad_sch found in {pdir}. Pass --sch <root.kicad_sch>.",
                        repair="Pass `--sch <path/to/root.kicad_sch>` or `--project-dir <dir>`.",
                    )
                ],
                extra={"schema_version": SCHEMA_VERSION, "tool": TOOL_NAME},
            )
            return report.emit_report(rep, out_path=args.out, brief=args.brief)

    rep = run_gate(
        sch_path,
        min_direct_wire_ratio=float(args.min_direct_wire_ratio),
        check_svg=bool(args.check_svg),
        strict=bool(args.strict),
    )
    return report.emit_report(rep, out_path=args.out, brief=args.brief)


if __name__ == "__main__":
    sys.exit(main())

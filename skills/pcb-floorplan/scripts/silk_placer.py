#!/usr/bin/env python3
"""Deterministic 'Zero Silkscreen-on-Pad / Body / Keepout' auditor & CP-SAT global placer (v7.1.0).

Enforces clean, readable, manufacturable silkscreen typography & Silkscreen Association v2:
  - Zero overlap between visible silkscreen text and solder-mask openings / holes (+0.20 mm buffer).
  - Zero overlap with OTHER component bodies (`F.Fab`/`B.Fab` + `F.CrtYd`/`B.CrtYd`), large
    module/connector housings (>= 6 mm), 3D connector/tall-body overhangs (+0.40 mm margin),
    or board keepout zones (e.g. RF antenna corridors).
  - Hard tether radius cap (passives <= 2.5 mm + half_diag; ICs/connectors <= 4.0 mm + half_diag)
    with full RefDes distance summary (median/p95/max/worst offenders).
  - Galvanic / isolation domain lock preventing RefDes placement across isolation moats.
  - Colinear connector RefDes order preservation & board-level functional legend collision/proximity audit.
  - Minimum 0.30 mm edge-to-edge clearance between any two visible silkscreen labels.
  - Minimum 0.50 mm inset from Edge.Cuts board outline.
  - Minimum character height >= 1.00 mm and stroke thickness >= 0.15 mm (auto-normalizable to
    >= 1.00 mm / >= 0.15 mm via `--normalize-font` and `--fix-graphic-stroke`).
  - Readable orthogonal orientation only (0° or 90°; never upside-down 180°/270°).
  - Multi-ring (0.15, 0.45, 0.85, 1.35 mm) × 8-direction × {0°, 90°} candidate generation with
    Carbon's Neighbor-Ambiguity Cost and deterministic OR-Tools CP-SAT global independent-set solve.
  - Partial feasible commit (`--commit-feasible` / `--best-effort`) with proven-unplaceable
    certificate and optional `--allow-proven-partial` exception (<= 10% non-IC/non-polarized).
  - Anti-cheat guard: deleting all visible silkscreen on a populated board exits 3 (`SILK_MISSING_ALL_LABELS`).
  - Atomic `--apply`: writes to a temp file and swaps only after verification.

Semantic exit codes:
    0 = PASS (zero silkscreen collisions, fab-min compliant, readable; or eligible proven partial)
    3 = DESIGN_VIOLATION (silk on pad/body/keepout/overhang, label collision, tether/moat/order/legend violation, near edge, below fab min, or unresolved)
    4 = VALIDATION_INCOMPLETE (missing/unparseable PCB or missing Edge.Cuts outline)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    from ortools.sat.python import cp_model  # type: ignore

    _HAS_ORTOOLS = True
except Exception:
    cp_model = None  # type: ignore
    _HAS_ORTOOLS = False


EXIT_PASS = 0
EXIT_DESIGN_VIOLATION = 3
EXIT_VALIDATION_INCOMPLETE = 4

MASK_BUFFER_MM = 0.20
TEXT_GAP_MM = 0.30
SILK_GFX_GAP_MM = 0.16
EDGE_INSET_MM = 0.50
MIN_FONT_HEIGHT_MM = 1.00
MIN_FONT_STROKE_MM = 0.15
DEFAULT_NORM_HEIGHT_MM = 1.00
DEFAULT_NORM_STROKE_MM = 0.15
DEFAULT_MAX_PASSIVE_TETHER_MM = 2.5
DEFAULT_MAX_IC_TETHER_MM = 4.0
DEFAULT_BODY_OVERHANG_MARGIN_MM = 0.4
CONNECTOR_LEGEND_MAX_DIST_MM = 8.0
GRID_MM = 0.10

CANDIDATE_RINGS_MM: tuple[float, ...] = (0.15, 0.45, 0.85, 1.35)
DIAGNOSTIC_RINGS_MM: tuple[float, ...] = (1.80, 2.50, 3.50, 5.00, 7.00, 9.50, 12.00)
AMBIGUITY_WEIGHT = 3.0
AMBIGUITY_OTHER_FACTOR = 0.75
ROTATION_PENALTY = 0.15
PARTIAL_EXCEPTION_MAX_RATIO = 0.10
DEFAULT_MIN_REFDES_COVERAGE_RATIO = 0.95
REVERSE_SILK_WAIVER_MAX_RATIO = 0.05
BOARD_LEGEND_NUDGE_RADIUS_MM = 1.5
DEFAULT_LEGEND_FONT_SIZE_MM = 1.2
COST_SCALE = 1000

SILK_LAYERS: set[str] = {"F.SilkS", "B.SilkS", "F.Silkscreen", "B.Silkscreen"}
NON_ASSEMBLED_REF_RE = re.compile(r"^(?:H|MH|FID|TP|LOGO|MECH)(?:\d*$|[_-].*$)", re.IGNORECASE)
POLARIZED_OR_IC_REF_RE = re.compile(r"^(?:IC|LED|PS|U|J|D|Q|T|Y)(?:\d|$|_)", re.IGNORECASE)
PASSIVE_REF_RE = re.compile(r"^(?:R|C|L|FB|D)(?:\d|$|_)", re.IGNORECASE)
CONNECTOR_REF_RE = re.compile(r"^(?:J|CN|P)(?:\d|$|_)", re.IGNORECASE)
ELECTROLYTIC_CAP_RE = re.compile(
    r"(?:ELEC|CP_|RADIAL|POLYMER|ALUMINUM|TANTALUM|SUPERCAP|CAN_|CASE_|EIA-)",
    re.IGNORECASE,
)
POWER_INDUCTOR_RE = re.compile(
    r"(?:INDUCTOR|POWER|SHIELD|CHOKE|SRN|SRP|XAL|XEL|IHLP|CDRH|MSS|DRQ|744|BOURNS|WURTH|COILCRAFT)",
    re.IGNORECASE,
)
ISO_EXPLICIT_NET_RE = re.compile(
    r"(?:^|[^A-Z0-9])(?:ISO\d*|ISOGND|PRI_?GND|SEC_?GND|GND_?PRI\d*|GND_?SEC\d*|GND_?ISO\d*|"
    r"HV_?GND|CH\d+_?GND|CAN\d+_?GND|EARTH|CHASSIS|PE_?GND|GND_?[1-9]\d*)(?:$|[^A-Z0-9])",
    re.IGNORECASE,
)
GND_NET_RE = re.compile(
    r"^(?:A|D|P|S)?GND(?:A|D|_REF|_MAIN|_SYS|_DIGITAL|_ANALOG)?$",
    re.IGNORECASE,
)
FUNCTIONAL_LEGEND_RE = re.compile(
    r"(?:^|[^A-Z0-9])(SPI\d*|SWD|USB(?:[-_ ]?C)?|CAN\d*|RS[-_ ]?485|24\s*V|48\s*V|12\s*V|"
    r"PV|BAT|UART\d*|I2C\d*|JTAG|ETH|PWR)(?:$|[^A-Z0-9])",
    re.IGNORECASE,
)
CONNECTOR_CLASS_LEGEND_RE = re.compile(
    r"(?:^|[^A-Z0-9])(SPI\d*|SWD|USB(?:[-_ ]?C)?|RS[-_ ]?485|JTAG|CAN[1-9]\d*)(?:$|[^A-Z0-9])",
    re.IGNORECASE,
)


def _tokenize_with_spans(text: str) -> list[tuple[str, int, int]]:
    tokens: list[tuple[str, int, int]] = []
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c in " \t\r\n":
            i += 1
        elif c in "()":
            tokens.append((c, i, i + 1))
            i += 1
        elif c == '"':
            j = i + 1
            while j < n:
                if text[j] == "\\" and j + 1 < n:
                    j += 2
                elif text[j] == '"':
                    j += 1
                    break
                else:
                    j += 1
            tokens.append((text[i:j], i, j))
            i = j
        else:
            j = i
            while j < n and text[j] not in " \t\r\n()":
                j += 1
            tokens.append((text[i:j], i, j))
            i = j
    return tokens


@dataclass
class SNode:
    items: list[Any]
    start: int
    end: int

    @property
    def tag(self) -> str:
        return str(self.items[0]) if self.items and isinstance(self.items[0], str) else ""


def parse_sexpr_spans(text: str) -> list[SNode]:
    toks = _tokenize_with_spans(text)
    root = SNode(items=[], start=0, end=len(text))
    stack: list[SNode] = [root]
    for raw, s, e in toks:
        if raw == "(":
            node = SNode(items=[], start=s, end=e)
            stack[-1].items.append(node)
            stack.append(node)
        elif raw == ")":
            if len(stack) > 1:
                done = stack.pop()
                done.end = e
        else:
            val = raw[1:-1] if (raw.startswith('"') and raw.endswith('"') and len(raw) >= 2) else raw
            stack[-1].items.append(val)
    return [x for x in root.items if isinstance(x, SNode)]


def _child(node: SNode, tag: str) -> SNode | None:
    for c in node.items[1:]:
        if isinstance(c, SNode) and c.tag == tag:
            return c
    return None


def _children(node: SNode, tag: str) -> list[SNode]:
    return [c for c in node.items[1:] if isinstance(c, SNode) and c.tag == tag]


def _try_float(val: Any) -> float | None:
    if not isinstance(val, (str, int, float)):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _fmt_mm(val: float) -> str:
    r2 = round(val, 2)
    if abs(val - r2) < 1e-6:
        return f"{r2:.2f}"
    return f"{val:.4f}".rstrip("0").rstrip(".")


def _at_of(node: SNode) -> tuple[float, float, float]:
    c = _child(node, "at")
    if not c or len(c.items) < 3:
        return 0.0, 0.0, 0.0
    nums = [v for v in (_try_float(tok) for tok in c.items[1:]) if v is not None]
    if len(nums) < 2:
        return 0.0, 0.0, 0.0
    x = nums[0]
    y = nums[1]
    a = nums[2] if len(nums) >= 3 else 0.0
    return x, y, a


def _rot_pt(lx: float, ly: float, deg: float) -> tuple[float, float]:
    rad = math.radians(-deg)
    ca, sa = math.cos(rad), math.sin(rad)
    return lx * ca - ly * sa, lx * sa + ly * ca


def _inv_rot_pt(dx: float, dy: float, deg: float) -> tuple[float, float]:
    return _rot_pt(dx, dy, -deg)


def _rect_overlaps(a: tuple[float, float, float, float], b: tuple[float, float, float, float], pad: float = 0.0) -> bool:
    tol = 1e-4
    return not (
        a[2] + pad <= b[0] + tol
        or b[2] + pad <= a[0] + tol
        or a[3] + pad <= b[1] + tol
        or b[3] + pad <= a[1] + tol
    )


def _point_to_rect_dist(px: float, py: float, rect: tuple[float, float, float, float]) -> float:
    dx = max(rect[0] - px, 0.0, px - rect[2])
    dy = max(rect[1] - py, 0.0, py - rect[3])
    return math.hypot(dx, dy)


def _text_bbox(cx: float, cy: float, text: str, font_w: float, font_h: float, stroke: float, angle: float) -> tuple[float, float, float, float]:
    n_chars = max(1, len(text))
    total_w = n_chars * font_w * 0.92 + stroke
    total_h = font_h + stroke
    ang = angle % 180.0
    if 45.0 < ang < 135.0:
        total_w, total_h = total_h, total_w
    return (cx - total_w / 2.0, cy - total_h / 2.0, cx + total_w / 2.0, cy + total_h / 2.0)


def _text_bbox_silk_gfx(cx: float, cy: float, text: str, font_w: float, font_h: float, stroke: float, angle: float) -> tuple[float, float, float, float]:
    """Conservative KiCad Newstroke glyph envelope for SilkS graphic-to-text clearance checks."""
    n_chars = max(1, len(text))
    total_w = n_chars * font_w * 1.06 + stroke
    total_h = font_h * 1.12 + stroke
    ang = angle % 180.0
    if 45.0 < ang < 135.0:
        total_w, total_h = total_h, total_w
    return (cx - total_w / 2.0, cy - total_h / 2.0, cx + total_w / 2.0, cy + total_h / 2.0)


def _is_hidden(node: SNode) -> bool:
    if any(isinstance(x, str) and x == "hide" for x in node.items[1:]):
        return True
    hc = _child(node, "hide")
    if hc and len(hc.items) >= 2 and str(hc.items[1]).lower() == "yes":
        return True
    eff = _child(node, "effects")
    if eff:
        if any(isinstance(x, str) and x == "hide" for x in eff.items[1:]):
            return True
        eh = _child(eff, "hide")
        if eh and len(eh.items) >= 2 and str(eh.items[1]).lower() == "yes":
            return True
    return False


def _font_metrics(node: SNode) -> tuple[float, float, float]:
    fw, fh, th = 1.0, 1.0, 0.15
    eff = _child(node, "effects")
    font = _child(eff, "font") if eff else None
    if font:
        sz = _child(font, "size")
        if sz and len(sz.items) >= 3:
            # KiCad S-expression syntax is (size <height> <width>)
            fh, fw = float(sz.items[1]), float(sz.items[2])
        elif sz and len(sz.items) == 2:
            fh = fw = float(sz.items[1])
        tc = _child(font, "thickness")
        if tc and len(tc.items) >= 2:
            th = float(tc.items[1])
    return fw, fh, th


def _extract_outline(pcb_node: SNode) -> tuple[float, float, float, float] | None:
    xs: list[float] = []
    ys: list[float] = []
    for c in pcb_node.items[1:]:
        if not isinstance(c, SNode) or c.tag not in ("gr_line", "gr_rect", "gr_poly", "gr_arc"):
            continue
        lay = _child(c, "layer")
        if not lay or len(lay.items) < 2 or str(lay.items[1]) != "Edge.Cuts":
            continue
        for ptag in ("start", "end", "mid"):
            pt = _child(c, ptag)
            if pt and len(pt.items) >= 3:
                xs.append(float(pt.items[1]))
                ys.append(float(pt.items[2]))
        pts = _child(c, "pts")
        if pts:
            for xy in _children(pts, "xy"):
                if len(xy.items) >= 3:
                    xs.append(float(xy.items[1]))
                    ys.append(float(xy.items[2]))
    if not xs or not ys:
        return None
    return (min(xs), min(ys), max(xs), max(ys))


def _priority_of(label_text: str, is_ref: bool, fp_ref: str) -> int:
    up = label_text.upper()
    if any(k in up for k in ("+", "-", "GND", "VIN", "VOUT", "VCC", "HIGH", "HV", "PIN1", "5V", "12V", "24V", "3V3", "3.3V")):
        return 1
    if not is_ref or re.match(r"^(?:J|P|CON|SW|BTN|TP)\d*", fp_ref.upper()):
        return 2
    return 3


@dataclass
class ObstacleBox:
    ref: str
    side: str
    bbox: tuple[float, float, float, float]
    kind: str  # "mask", "pad", "hole", "keepout"


@dataclass
class BodyObstacle:
    ref: str
    side: str
    bbox: tuple[float, float, float, float]
    blocks_own_label: bool
    fp_idx: int = -1


@dataclass
class FootprintInfo:
    fp_idx: int
    ref: str
    side: str
    bbox: tuple[float, float, float, float]
    elec_pad_count: int
    is_polarized_or_ic: bool
    is_non_assembled: bool = False
    fp_name: str = ""
    value: str = ""
    description: str = ""
    pad_nets: tuple[str, ...] = ()
    pad_points: tuple[tuple[float, float], ...] = ()
    is_connector: bool = False
    is_tall_overhang: bool = False
    body_box: tuple[float, float, float, float] | None = None


@dataclass
class CopperZonePoly:
    net_key: str
    layer: str
    pts: tuple[tuple[float, float], ...]
    bbox: tuple[float, float, float, float]
    area: float
    is_explicit_iso: bool


@dataclass
class SilkItem:
    node: SNode
    at_node: SNode | None
    kind: str
    side: str
    text: str
    fp_ref: str
    fp_x: float
    fp_y: float
    fp_angle: float
    wx: float
    wy: float
    world_angle: float
    fw: float
    fh: float
    stroke: float
    priority: int
    is_ref: bool
    fp_bbox: tuple[float, float, float, float]
    fp_idx: int = -1
    is_polarized_or_ic: bool = False
    is_non_assembled: bool = False
    fp_side: str = ""


@dataclass
class Candidate:
    cx: float
    cy: float
    ang: float
    bbox: tuple[float, float, float, float]
    cost: float
    ring: float
    is_original: bool = False


@dataclass
class BoardScene:
    outline: tuple[float, float, float, float] | None
    mask_keepouts: dict[str, list[ObstacleBox]]
    hole_keepouts: dict[str, list[ObstacleBox]]
    body_obstacles: dict[str, list[BodyObstacle]]
    zone_keepouts: dict[str, list[ObstacleBox]]
    silk_gfx_keepouts: dict[str, list[ObstacleBox]]
    footprints: dict[str, list[FootprintInfo]]
    silk_items: list[SilkItem]
    overhang_obstacles: dict[str, list[BodyObstacle]] | None = None
    isolation_zones: list[CopperZonePoly] | None = None
    moat_keepouts: list[tuple[float, float, float, float]] | None = None
    has_isolation_domains: bool = False
    body_overhang_margin_mm: float = DEFAULT_BODY_OVERHANG_MARGIN_MM


def _parse_tenting_node(tnode: SNode | None, default_f: bool, default_b: bool) -> tuple[bool, bool]:
    if tnode is None:
        return default_f, default_b
    tf, tb = default_f, default_b
    front_c = _child(tnode, "front")
    back_c = _child(tnode, "back")
    if front_c is not None or back_c is not None:
        if front_c is not None and len(front_c.items) >= 2:
            tf = str(front_c.items[1]).lower() in ("yes", "true", "1")
        if back_c is not None and len(back_c.items) >= 2:
            tb = str(back_c.items[1]).lower() in ("yes", "true", "1")
        return tf, tb
    toks = {str(x).lower() for x in tnode.items[1:] if isinstance(x, str)}
    if not toks:
        return default_f, default_b
    if "none" in toks:
        return False, False
    return ("front" in toks), ("back" in toks)


def _parse_board_via_tenting(pcb_node: SNode) -> tuple[bool, bool]:
    setup = _child(pcb_node, "setup")
    if setup is None:
        return False, False
    tnode = _child(setup, "tenting")
    return _parse_tenting_node(tnode, False, False)


def _seg_boxes(
    p1: tuple[float, float],
    p2: tuple[float, float],
    pad: float,
) -> list[tuple[float, float, float, float]]:
    x1, y1 = p1
    x2, y2 = p2
    dx = x2 - x1
    dy = y2 - y1
    length = math.hypot(dx, dy)
    if abs(dx) < 1e-4 or abs(dy) < 1e-4 or length <= 0.8:
        return [(min(x1, x2) - pad, min(y1, y2) - pad, max(x1, x2) + pad, max(y1, y2) + pad)]
    steps = max(2, min(16, int(math.ceil(length / 0.5))))
    boxes: list[tuple[float, float, float, float]] = []
    for k in range(steps):
        t0 = k / steps
        t1 = (k + 1) / steps
        ax, ay = x1 + dx * t0, y1 + dy * t0
        bx, by = x1 + dx * t1, y1 + dy * t1
        boxes.append((min(ax, bx) - pad, min(ay, by) - pad, max(ax, bx) + pad, max(ay, by) + pad))
    return boxes


def _arc_sample_points(
    ws: tuple[float, float],
    wm: tuple[float, float],
    we: tuple[float, float],
) -> list[tuple[float, float]]:
    x1, y1 = ws
    x2, y2 = wm
    x3, y3 = we
    d = 2.0 * (x1 * (y2 - y3) + x2 * (y3 - y1) + x3 * (y1 - y2))
    if abs(d) < 1e-8:
        return [ws, wm, we]
    ux = ((x1 * x1 + y1 * y1) * (y2 - y3) + (x2 * x2 + y2 * y2) * (y3 - y1) + (x3 * x3 + y3 * y3) * (y1 - y2)) / d
    uy = ((x1 * x1 + y1 * y1) * (x3 - x2) + (x2 * x2 + y2 * y2) * (x1 - x3) + (x3 * x3 + y3 * y3) * (x2 - x1)) / d
    r = math.hypot(x1 - ux, y1 - uy)
    if r <= 1e-6 or r > 1e5:
        return [ws, wm, we]
    a1 = math.atan2(y1 - uy, x1 - ux)
    a2 = math.atan2(y2 - uy, x2 - ux)
    a3 = math.atan2(y3 - uy, x3 - ux)

    def _norm(ang: float) -> float:
        return ang % (2.0 * math.pi)

    ccw_m = _norm(a2 - a1)
    ccw_e = _norm(a3 - a1)
    if ccw_m <= ccw_e:
        sweep = ccw_e
    else:
        sweep = ccw_e - 2.0 * math.pi
    arc_len = abs(sweep) * r
    steps = max(4, min(16, int(math.ceil(arc_len / 0.5))))
    return [
        (ux + r * math.cos(a1 + sweep * (k / steps)), uy + r * math.sin(a1 + sweep * (k / steps)))
        for k in range(steps + 1)
    ]


def _poly_area(pts: list[tuple[float, float]]) -> float:
    n = len(pts)
    if n < 3:
        return 0.0
    acc = 0.0
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        acc += x1 * y2 - x2 * y1
    return 0.5 * abs(acc)


def _extract_silk_gfx_boxes(
    gnode: SNode,
    fx: float,
    fy: float,
    fang: float,
    *,
    is_fp: bool,
    min_stroke_floor: float = 0.0,
) -> tuple[str | None, list[tuple[float, float, float, float]]]:
    gl = _child(gnode, "layer")
    gl_s = str(gl.items[1]) if gl and len(gl.items) >= 2 else ""
    if gl_s not in SILK_LAYERS:
        return None, []
    side = "B" if gl_s.startswith("B.") else "F"

    fill_node = _child(gnode, "fill")
    is_filled = (
        fill_node is not None
        and len(fill_node.items) >= 2
        and str(fill_node.items[1]).lower() in ("solid", "yes")
    )
    stroke_node = _child(gnode, "stroke")
    width_node = _child(stroke_node, "width") if stroke_node else _child(gnode, "width")
    raw_w = _try_float(width_node.items[1]) if (width_node and len(width_node.items) >= 2) else None
    cur_w = raw_w if raw_w is not None else (0.0 if is_filled else 0.15)
    if min_stroke_floor > 0.0 and not (is_filled and cur_w <= 1e-6):
        eff_w = max(cur_w, min_stroke_floor)
    else:
        eff_w = cur_w
    pad = 0.5 * eff_w + SILK_GFX_GAP_MM

    def _to_world(lx: float, ly: float) -> tuple[float, float]:
        if not is_fp:
            return lx, ly
        rx, ry = _rot_pt(lx, ly, fang)
        return fx + rx, fy + ry

    tag = gnode.tag
    if tag in ("fp_line", "gr_line"):
        st = _child(gnode, "start")
        en = _child(gnode, "end")
        if st and en and len(st.items) >= 3 and len(en.items) >= 3:
            sx, sy = _try_float(st.items[1]), _try_float(st.items[2])
            ex, ey = _try_float(en.items[1]), _try_float(en.items[2])
            if sx is not None and sy is not None and ex is not None and ey is not None:
                return side, _seg_boxes(_to_world(sx, sy), _to_world(ex, ey), pad)
        return side, []

    if tag in ("fp_rect", "gr_rect"):
        st = _child(gnode, "start")
        en = _child(gnode, "end")
        if st and en and len(st.items) >= 3 and len(en.items) >= 3:
            x1, y1 = _try_float(st.items[1]), _try_float(st.items[2])
            x2, y2 = _try_float(en.items[1]), _try_float(en.items[2])
            if x1 is not None and y1 is not None and x2 is not None and y2 is not None:
                c0 = _to_world(x1, y1)
                c1 = _to_world(x2, y1)
                c2 = _to_world(x2, y2)
                c3 = _to_world(x1, y2)
                if is_filled:
                    xs = [c0[0], c1[0], c2[0], c3[0]]
                    ys = [c0[1], c1[1], c2[1], c3[1]]
                    return side, [(min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad)]
                return side, (
                    _seg_boxes(c0, c1, pad)
                    + _seg_boxes(c1, c2, pad)
                    + _seg_boxes(c2, c3, pad)
                    + _seg_boxes(c3, c0, pad)
                )
        return side, []

    if tag in ("fp_circle", "gr_circle"):
        ct = _child(gnode, "center")
        en = _child(gnode, "end")
        if ct and en and len(ct.items) >= 3 and len(en.items) >= 3:
            cx0, cy0 = _try_float(ct.items[1]), _try_float(ct.items[2])
            ex0, ey0 = _try_float(en.items[1]), _try_float(en.items[2])
            if cx0 is not None and cy0 is not None and ex0 is not None and ey0 is not None:
                rad = math.hypot(ex0 - cx0, ey0 - cy0)
                wcx, wcy = _to_world(cx0, cy0)
                if is_filled or rad <= 2.0:
                    return side, [(wcx - rad - pad, wcy - rad - pad, wcx + rad + pad, wcy + rad + pad)]
                steps = 16
                pts = [
                    (wcx + rad * math.cos(2.0 * math.pi * k / steps), wcy + rad * math.sin(2.0 * math.pi * k / steps))
                    for k in range(steps)
                ]
                boxes: list[tuple[float, float, float, float]] = []
                for k in range(steps):
                    boxes.extend(_seg_boxes(pts[k], pts[(k + 1) % steps], pad))
                return side, boxes
        return side, []

    if tag in ("fp_arc", "gr_arc"):
        st = _child(gnode, "start")
        md = _child(gnode, "mid")
        en = _child(gnode, "end")
        if st and md and en and len(st.items) >= 3 and len(md.items) >= 3 and len(en.items) >= 3:
            sx, sy = _try_float(st.items[1]), _try_float(st.items[2])
            mx, my = _try_float(md.items[1]), _try_float(md.items[2])
            ex, ey = _try_float(en.items[1]), _try_float(en.items[2])
            if None not in (sx, sy, mx, my, ex, ey):
                assert sx is not None and sy is not None and mx is not None and my is not None and ex is not None and ey is not None
                pts = _arc_sample_points(_to_world(sx, sy), _to_world(mx, my), _to_world(ex, ey))
                boxes = []
                for k in range(len(pts) - 1):
                    boxes.extend(_seg_boxes(pts[k], pts[k + 1], pad))
                return side, boxes
        return side, []

    if tag in ("fp_poly", "gr_poly"):
        pts_node = _child(gnode, "pts")
        if pts_node:
            wpts: list[tuple[float, float]] = []
            for xy in _children(pts_node, "xy"):
                if len(xy.items) >= 3:
                    px, py = _try_float(xy.items[1]), _try_float(xy.items[2])
                    if px is not None and py is not None:
                        wpts.append(_to_world(px, py))
            if not wpts:
                return side, []
            if len(wpts) == 1:
                x0, y0 = wpts[0]
                return side, [(x0 - pad, y0 - pad, x0 + pad, y0 + pad)]
            xs = [p[0] for p in wpts]
            ys = [p[1] for p in wpts]
            xmin, xmax = min(xs), max(xs)
            ymin, ymax = min(ys), max(ys)
            bw, bh = xmax - xmin, ymax - ymin
            bbox_area = bw * bh
            poly_a = _poly_area(wpts)
            if is_filled and (min(bw, bh) <= 1.5 or (bbox_area > 1e-6 and poly_a >= 0.45 * bbox_area)):
                return side, [(xmin - pad, ymin - pad, xmax + pad, ymax + pad)]
            boxes = []
            for k in range(len(wpts)):
                boxes.extend(_seg_boxes(wpts[k], wpts[(k + 1) % len(wpts)], pad))
            return side, boxes
        return side, []

    return side, []


def _point_in_poly(px: float, py: float, pts: tuple[tuple[float, float], ...]) -> bool:
    n = len(pts)
    if n < 3:
        return False
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = pts[i]
        xj, yj = pts[j]
        if ((yi > py) != (yj > py)) and (px < (xj - xi) * (py - yi) / ((yj - yi) or 1e-12) + xi):
            inside = not inside
        j = i
    return inside


def _seg_intersects_rect(
    p1: tuple[float, float],
    p2: tuple[float, float],
    rect: tuple[float, float, float, float],
) -> bool:
    x1, y1 = p1
    x2, y2 = p2
    rx0, ry0, rx1, ry1 = rect
    dx = x2 - x1
    dy = y2 - y1
    t0, t1 = 0.0, 1.0
    for p, q in ((-dx, x1 - rx0), (dx, rx1 - x1), (-dy, y1 - ry0), (dy, ry1 - y1)):
        if abs(p) < 1e-12:
            if q < 0.0:
                return False
        else:
            r = q / p
            if p < 0.0:
                if r > t1:
                    return False
                if r > t0:
                    t0 = r
            else:
                if r < t0:
                    return False
                if r < t1:
                    t1 = r
    return t0 <= t1


def _zone_net_name(znode: SNode, net_id_map: dict[str, str]) -> str:
    nn = _child(znode, "net_name")
    if nn and len(nn.items) >= 2 and str(nn.items[1]).strip():
        return str(nn.items[1]).strip()
    nc = _child(znode, "net")
    if nc and len(nc.items) >= 2:
        raw = str(nc.items[1]).strip()
        if raw:
            if raw in net_id_map:
                return net_id_map[raw]
            if not raw.isdigit():
                return raw
    return ""


def _is_connector_footprint(ref: str, fp_name: str) -> bool:
    if CONNECTOR_REF_RE.match(ref.strip()):
        return True
    up = fp_name.upper()
    if ref.strip().upper().startswith("D") and "DIODE" in up:
        return False
    return any(
        k in up
        for k in (
            "CONNECTOR", "TERMINALBLOCK", "PHOENIX", "MOLEX", "JST_", "RJ45",
            "USB_C", "USB-", "USB4", "PINHEADER", "BARRELJACK", "JACK", "BNC",
        )
    )


def _is_tall_overhang_component(
    ref: str,
    fp_name: str,
    body_box: tuple[float, float, float, float],
    is_connector: bool,
) -> bool:
    if is_connector:
        return True
    ref_s = ref.strip().upper()
    bw = body_box[2] - body_box[0]
    bh = body_box[3] - body_box[1]
    span = max(bw, bh)
    if re.match(r"^C(?:\d|$|_)", ref_s):
        return bool(ELECTROLYTIC_CAP_RE.search(fp_name)) or span >= 5.5
    if re.match(r"^L(?:\d|$|_)", ref_s):
        return (span >= 4.0) or (span >= 3.0 and bool(POWER_INDUCTOR_RE.search(fp_name)))
    if re.match(r"^(?:T|K|PS)(?:\d|$|_)", ref_s) and span >= 5.0:
        return True
    return False


def _extract_board_scene(
    pcb_node: SNode,
    *,
    min_gfx_stroke_mm: float = 0.0,
    body_overhang_margin_mm: float = DEFAULT_BODY_OVERHANG_MARGIN_MM,
) -> BoardScene:
    outline = _extract_outline(pcb_node)
    mask_keepouts: dict[str, list[ObstacleBox]] = {"F": [], "B": []}
    hole_keepouts: dict[str, list[ObstacleBox]] = {"F": [], "B": []}
    body_obstacles: dict[str, list[BodyObstacle]] = {"F": [], "B": []}
    overhang_obstacles: dict[str, list[BodyObstacle]] = {"F": [], "B": []}
    zone_keepouts: dict[str, list[ObstacleBox]] = {"F": [], "B": []}
    silk_gfx_keepouts: dict[str, list[ObstacleBox]] = {"F": [], "B": []}
    footprints: dict[str, list[FootprintInfo]] = {"F": [], "B": []}
    silk_items: list[SilkItem] = []
    raw_domain_zones: list[CopperZonePoly] = []
    moat_keepouts: list[tuple[float, float, float, float]] = []

    net_id_map: dict[str, str] = {}
    for c in pcb_node.items[1:]:
        if isinstance(c, SNode) and c.tag == "net" and len(c.items) >= 3:
            net_id_map[str(c.items[1]).strip()] = str(c.items[2]).strip()

    board_tent_f, board_tent_b = _parse_board_via_tenting(pcb_node)
    fp_counter = 0
    zone_counter = 0
    via_counter = 0
    gr_gfx_counter = 0

    for c in pcb_node.items[1:]:
        if not isinstance(c, SNode):
            continue

        # Top-level routing vias -> drill/untented-pad keepouts on outer layers
        if c.tag == "via":
            via_counter += 1
            vx, vy, _ = _at_of(c)
            sz_c = _child(c, "size")
            dr_c = _child(c, "drill")
            v_size = _try_float(sz_c.items[1]) if (sz_c and len(sz_c.items) >= 2) else None
            v_drill = _try_float(dr_c.items[1]) if (dr_c and len(dr_c.items) >= 2) else None
            size_mm = v_size if (v_size is not None and v_size > 0.0) else 0.60
            drill_mm = v_drill if (v_drill is not None and v_drill > 0.0) else 0.30
            vt_f, vt_b = _parse_tenting_node(_child(c, "tenting"), board_tent_f, board_tent_b)

            vlay_c = _child(c, "layers")
            vlayers = {str(x) for x in vlay_c.items[1:]} if vlay_c else set()
            is_blind_or_micro = any(isinstance(tok, str) and tok.lower() in ("blind", "micro") for tok in c.items[1:])
            if is_blind_or_micro and vlayers:
                touches_f = any(l in ("F.Cu", "*.Cu", "F&B.Cu") for l in vlayers)
                touches_b = any(l in ("B.Cu", "*.Cu", "F&B.Cu") for l in vlayers)
            else:
                touches_f = True
                touches_b = True

            vref = f"via{via_counter}"
            if touches_f:
                eff_f = max(drill_mm, size_mm) if not vt_f else drill_mm
                rf = 0.5 * eff_f + MASK_BUFFER_MM
                hole_keepouts["F"].append(ObstacleBox(vref, "F", (vx - rf, vy - rf, vx + rf, vy + rf), "via"))
            if touches_b:
                eff_b = max(drill_mm, size_mm) if not vt_b else drill_mm
                rb = 0.5 * eff_b + MASK_BUFFER_MM
                hole_keepouts["B"].append(ObstacleBox(vref, "B", (vx - rb, vy - rb, vx + rb, vy + rb), "via"))
            continue

        # Top-level silkscreen graphic primitives (gr_line/gr_arc/gr_rect/gr_circle/gr_poly)
        if c.tag in ("gr_line", "gr_arc", "gr_rect", "gr_circle", "gr_poly"):
            gside, gboxes = _extract_silk_gfx_boxes(
                c, 0.0, 0.0, 0.0, is_fp=False, min_stroke_floor=min_gfx_stroke_mm
            )
            if gside and gboxes:
                gr_gfx_counter += 1
                gref = f"BOARD_GFX{gr_gfx_counter}"
                for gb in gboxes:
                    silk_gfx_keepouts[gside].append(ObstacleBox(gref, gside, gb, "silk_gfx"))
            continue

        # Board zones: keepout corridors OR copper isolation/ground domain polygons
        if c.tag == "zone":
            ko_node = _child(c, "keepout")
            poly = _child(c, "polygon")
            pts = _child(poly, "pts") if poly else None
            if ko_node is not None:
                if pts:
                    xs = [float(xy.items[1]) for xy in _children(pts, "xy") if len(xy.items) >= 3]
                    ys = [float(xy.items[2]) for xy in _children(pts, "xy") if len(xy.items) >= 3]
                    if xs and ys:
                        zone_counter += 1
                        zref = f"zone{zone_counter}"
                        zbox = (min(xs), min(ys), max(xs), max(ys))
                        lay_c = _child(c, "layer")
                        lays_c = _child(c, "layers")
                        zlayers = set()
                        if lay_c and len(lay_c.items) >= 2:
                            zlayers.add(str(lay_c.items[1]))
                        if lays_c:
                            zlayers |= {str(x) for x in lays_c.items[1:]}
                        if not zlayers or any(l.startswith("F.") or l.startswith("*") or l.upper() == "F&B.CU" for l in zlayers):
                            zone_keepouts["F"].append(ObstacleBox(zref, "F", zbox, "keepout"))
                        if not zlayers or any(l.startswith("B.") or l.startswith("*") or l.upper() == "F&B.CU" for l in zlayers):
                            zone_keepouts["B"].append(ObstacleBox(zref, "B", zbox, "keepout"))
                        cu_layers = [l for l in zlayers if l.endswith(".Cu") or l.startswith("*")]
                        zw, zh = zbox[2] - zbox[0], zbox[3] - zbox[1]
                        if (len(cu_layers) >= 2 or any(l.startswith("*") for l in cu_layers)) and max(zw, zh) >= 8.0:
                            moat_keepouts.append(zbox)
                continue

            # Non-keepout copper zone -> candidate isolation/ground domain polygon
            znet = _zone_net_name(c, net_id_map).lstrip("/").strip()
            if znet and pts:
                is_iso = bool(ISO_EXPLICIT_NET_RE.search(znet))
                is_gnd = bool(GND_NET_RE.match(znet))
                if is_iso or is_gnd:
                    lay_c = _child(c, "layer")
                    lays_c = _child(c, "layers")
                    zlay_list: list[str] = []
                    if lay_c and len(lay_c.items) >= 2:
                        zlay_list.append(str(lay_c.items[1]))
                    if lays_c:
                        zlay_list.extend(str(x) for x in lays_c.items[1:])
                    if not zlay_list:
                        zlay_list = ["F.Cu"]
                    zpts = tuple(
                        (float(xy.items[1]), float(xy.items[2]))
                        for xy in _children(pts, "xy")
                        if len(xy.items) >= 3
                    )
                    if len(zpts) >= 3:
                        xs = [p[0] for p in zpts]
                        ys = [p[1] for p in zpts]
                        zbox = (min(xs), min(ys), max(xs), max(ys))
                        zarea = _poly_area(list(zpts))
                        if zarea >= 4.0:
                            for zl in zlay_list:
                                if zl.endswith(".Cu") or zl == "*.Cu":
                                    raw_domain_zones.append(
                                        CopperZonePoly(
                                            net_key=znet.upper(),
                                            layer=zl,
                                            pts=zpts,
                                            bbox=zbox,
                                            area=zarea,
                                            is_explicit_iso=is_iso,
                                        )
                                    )
            continue

        if c.tag in ("footprint", "module"):
            fp_idx = fp_counter
            fp_counter += 1
            fp_name = str(c.items[1]) if len(c.items) >= 2 else ""
            fx, fy, fang = _at_of(c)
            flay_c = _child(c, "layer")
            fside = "B" if (flay_c and len(flay_c.items) >= 2 and str(flay_c.items[1]).startswith("B.")) else "F"
            fp_ref = ""
            fp_val = ""
            fp_desc = ""
            for prop in _children(c, "property"):
                if len(prop.items) >= 3:
                    pk = str(prop.items[1])
                    pv = str(prop.items[2])
                    if pk == "Reference" and not fp_ref:
                        fp_ref = pv
                    elif pk == "Value" and not fp_val:
                        fp_val = pv
                    elif pk.lower() in ("description", "ki_description") and not fp_desc:
                        fp_desc = pv
            if not fp_ref or not fp_val:
                for ft in _children(c, "fp_text"):
                    if len(ft.items) >= 3:
                        fk = str(ft.items[1]).lower()
                        fv = str(ft.items[2])
                        if fk == "reference" and not fp_ref:
                            fp_ref = fv
                        elif fk == "value" and not fp_val:
                            fp_val = fv
            obs_ref = fp_ref.strip() or f"FP{fp_idx}"

            pxs: list[float] = []
            pys: list[float] = []
            fxs: list[float] = []
            fys: list[float] = []
            pad_nets: list[str] = []
            pad_points: list[tuple[float, float]] = []
            elec_pad_count = 0

            for p in _children(c, "pad"):
                ptype = str(p.items[2]).lower() if len(p.items) >= 3 else ""
                plx, ply, pang = _at_of(p)
                sz = _child(p, "size")
                pw = float(sz.items[1]) if sz and len(sz.items) >= 2 else 0.5
                ph = float(sz.items[2]) if sz and len(sz.items) >= 3 else pw

                dr = _child(p, "drill")
                dw = 0.0
                dh = 0.0
                if dr:
                    d_nums = [v for v in (_try_float(x) for x in dr.items[1:]) if v is not None]
                    if d_nums:
                        dw = d_nums[0]
                        dh = d_nums[1] if len(d_nums) >= 2 else dw

                lay_c = _child(p, "layers")
                layers = {str(x) for x in lay_c.items[1:]} if lay_c else set()
                if ptype != "np_thru_hole" and (
                    not layers or any(l.endswith(".Cu") or l == "*.Cu" or l.upper() == "F&B.CU" for l in layers)
                ):
                    elec_pad_count += 1

                pnet = _child(p, "net")
                if pnet:
                    if len(pnet.items) >= 3 and str(pnet.items[2]).strip():
                        pad_nets.append(str(pnet.items[2]).strip())
                    elif len(pnet.items) == 2 and str(pnet.items[1]).strip():
                        raw_pn = str(pnet.items[1]).strip()
                        pad_nets.append(net_id_map.get(raw_pn, raw_pn))

                rx, ry = _rot_pt(plx, ply, fang)
                wx, wy = fx + rx, fy + ry
                if ptype != "np_thru_hole":
                    pad_points.append((wx, wy))
                tot_ang = (pang if pang else fang) % 180.0
                base_w = max(pw, dw)
                base_h = max(ph, dh)
                ew, eh = (base_h, base_w) if (45.0 < tot_ang < 135.0) else (base_w, base_h)
                pxs.extend([wx - ew / 2.0, wx + ew / 2.0])
                pys.extend([wy - eh / 2.0, wy + eh / 2.0])

                kbox = (
                    wx - ew / 2.0 - MASK_BUFFER_MM,
                    wy - eh / 2.0 - MASK_BUFFER_MM,
                    wx + ew / 2.0 + MASK_BUFFER_MM,
                    wy + eh / 2.0 + MASK_BUFFER_MM,
                )
                has_f_mask = ("F.Mask" in layers or "*.Mask" in layers)
                has_b_mask = ("B.Mask" in layers or "*.Mask" in layers)
                if has_f_mask:
                    mask_keepouts["F"].append(ObstacleBox(obs_ref, "F", kbox, "mask"))
                if has_b_mask:
                    mask_keepouts["B"].append(ObstacleBox(obs_ref, "B", kbox, "mask"))

                if ptype in ("np_thru_hole", "thru_hole") or dw > 0.0:
                    hole_keepouts["F"].append(ObstacleBox(obs_ref, "F", kbox, "hole"))
                    hole_keepouts["B"].append(ObstacleBox(obs_ref, "B", kbox, "hole"))
                elif not has_f_mask and not has_b_mask:
                    # Pad with no explicit mask layer still blocks copper/pad region
                    pad_side = "B" if any(l.startswith("B.") for l in layers) else fside
                    mask_keepouts[pad_side].append(ObstacleBox(obs_ref, pad_side, kbox, "pad"))

            # Extract Fab / Courtyard body geometry as obstacle AND SilkS graphic primitives as silk_gfx_keepouts
            for gtag in ("fp_line", "fp_rect", "fp_poly", "fp_circle", "fp_arc"):
                for gnode in _children(c, gtag):
                    gl = _child(gnode, "layer")
                    gl_s = str(gl.items[1]) if gl and len(gl.items) >= 2 else ""
                    if gl_s in SILK_LAYERS:
                        gside, gboxes = _extract_silk_gfx_boxes(
                            gnode, fx, fy, fang, is_fp=True, min_stroke_floor=min_gfx_stroke_mm
                        )
                        if gside and gboxes:
                            for gb in gboxes:
                                silk_gfx_keepouts[gside].append(ObstacleBox(obs_ref, gside, gb, "silk_gfx"))
                        continue
                    if gtag == "fp_arc" or not gl_s.endswith((".Fab", ".CrtYd")):
                        continue
                    if gtag == "fp_circle":
                        ct = _child(gnode, "center")
                        en = _child(gnode, "end")
                        if ct and en and len(ct.items) >= 3 and len(en.items) >= 3:
                            cx0, cy0 = float(ct.items[1]), float(ct.items[2])
                            ex0, ey0 = float(en.items[1]), float(en.items[2])
                            rad = math.hypot(ex0 - cx0, ey0 - cy0)
                            rcx, rcy = _rot_pt(cx0, cy0, fang)
                            fxs.extend([fx + rcx - rad, fx + rcx + rad])
                            fys.extend([fy + rcy - rad, fy + rcy + rad])
                    else:
                        for ptag in ("start", "end"):
                            pt = _child(gnode, ptag)
                            if pt and len(pt.items) >= 3:
                                rx, ry = _rot_pt(float(pt.items[1]), float(pt.items[2]), fang)
                                fxs.append(fx + rx)
                                fys.append(fy + ry)
                        pts = _child(gnode, "pts")
                        if pts:
                            for xy in _children(pts, "xy"):
                                if len(xy.items) >= 3:
                                    rx, ry = _rot_pt(float(xy.items[1]), float(xy.items[2]), fang)
                                    fxs.append(fx + rx)
                                    fys.append(fy + ry)

            all_xs = pxs + fxs
            all_ys = pys + fys
            fp_bbox = (min(all_xs), min(all_ys), max(all_xs), max(all_ys)) if all_xs else (fx - 0.5, fy - 0.5, fx + 0.5, fy + 0.5)
            body_box: tuple[float, float, float, float] | None = (min(fxs), min(fys), max(fxs), max(fys)) if (fxs and fys) else None
            is_non_assembled = (elec_pad_count == 0) or (bool(fp_ref.strip()) and bool(NON_ASSEMBLED_REF_RE.match(fp_ref.strip())))
            is_pol_or_ic = (not is_non_assembled) and (
                (bool(fp_ref) and bool(POLARIZED_OR_IC_REF_RE.match(fp_ref))) or elec_pad_count >= 4
            )
            is_conn = (not is_non_assembled) and _is_connector_footprint(obs_ref, fp_name)
            eff_body_for_tall = body_box if body_box is not None else fp_bbox
            is_tall = (not is_non_assembled) and _is_tall_overhang_component(obs_ref, fp_name, eff_body_for_tall, is_conn)

            footprints[fside].append(
                FootprintInfo(
                    fp_idx=fp_idx,
                    ref=obs_ref,
                    side=fside,
                    bbox=fp_bbox,
                    elec_pad_count=elec_pad_count,
                    is_polarized_or_ic=is_pol_or_ic,
                    is_non_assembled=is_non_assembled,
                    fp_name=fp_name,
                    value=fp_val,
                    description=fp_desc,
                    pad_nets=tuple(pad_nets),
                    pad_points=tuple(pad_points),
                    is_connector=is_conn,
                    is_tall_overhang=is_tall,
                    body_box=body_box,
                )
            )

            # Exclude non-assembled mechanical footprints (NPTH mounting holes H1..H4, MH*, FID*) from opaque body_obstacles
            # (their drill holes remain enforced in hole_keepouts!)
            if body_box is not None and not is_non_assembled:
                bw_b = body_box[2] - body_box[0]
                bh_b = body_box[3] - body_box[1]
                # Large housings (>= 6 mm on either axis: modules, connectors, shields) block even their OWN labels
                body_obstacles[fside].append(
                    BodyObstacle(
                        ref=obs_ref,
                        side=fside,
                        bbox=body_box,
                        blocks_own_label=(max(bw_b, bh_b) >= 6.0),
                        fp_idx=fp_idx,
                    )
                )
                if is_tall and body_overhang_margin_mm > 0.0:
                    m = body_overhang_margin_mm
                    overhang_obstacles[fside].append(
                        BodyObstacle(
                            ref=obs_ref,
                            side=fside,
                            bbox=(body_box[0] - m, body_box[1] - m, body_box[2] + m, body_box[3] + m),
                            blocks_own_label=True,
                            fp_idx=fp_idx,
                        )
                    )

            for tag_kind in ("property", "fp_text"):
                for tnode in _children(c, tag_kind):
                    if len(tnode.items) < 3 or _is_hidden(tnode):
                        continue
                    lay = _child(tnode, "layer")
                    lstr = str(lay.items[1]) if lay and len(lay.items) >= 2 else ""
                    if lstr not in SILK_LAYERS:
                        continue
                    side = "B" if lstr.startswith("B.") else "F"
                    key = str(tnode.items[1])
                    val = str(tnode.items[2])
                    if not val.strip():
                        continue
                    lx, ly, tang = _at_of(tnode)
                    rx, ry = _rot_pt(lx, ly, fang)
                    wx, wy = fx + rx, fy + ry
                    fw, fh, th = _font_metrics(tnode)
                    is_ref = key.lower() == "reference"
                    silk_items.append(
                        SilkItem(
                            node=tnode,
                            at_node=_child(tnode, "at"),
                            kind="fp_property" if tag_kind == "property" else "fp_text",
                            side=side,
                            text=val,
                            fp_ref=fp_ref,
                            fp_x=fx,
                            fp_y=fy,
                            fp_angle=fang,
                            wx=wx,
                            wy=wy,
                            world_angle=tang % 360.0,
                            fw=fw,
                            fh=fh,
                            stroke=th,
                            priority=_priority_of(val, is_ref, fp_ref),
                            is_ref=is_ref,
                            fp_bbox=fp_bbox,
                            fp_idx=fp_idx,
                            is_polarized_or_ic=is_pol_or_ic,
                            is_non_assembled=is_non_assembled,
                            fp_side=fside,
                        )
                    )

        elif c.tag == "gr_text":
            if len(c.items) < 2 or _is_hidden(c):
                continue
            lay = _child(c, "layer")
            lstr = str(lay.items[1]) if lay and len(lay.items) >= 2 else ""
            if lstr not in SILK_LAYERS:
                continue
            side = "B" if lstr.startswith("B.") else "F"
            val = str(c.items[1])
            wx, wy, tang = _at_of(c)
            fw, fh, th = _font_metrics(c)
            silk_items.append(
                SilkItem(
                    node=c,
                    at_node=_child(c, "at"),
                    kind="gr_text",
                    side=side,
                    text=val,
                    fp_ref="BOARD",
                    fp_x=wx,
                    fp_y=wy,
                    fp_angle=0.0,
                    wx=wx,
                    wy=wy,
                    world_angle=tang % 360.0,
                    fw=fw,
                    fh=fh,
                    stroke=th,
                    priority=_priority_of(val, False, "BOARD"),
                    is_ref=False,
                    fp_bbox=(wx, wy, wx, wy),
                    fp_idx=-1,
                    is_polarized_or_ic=False,
                )
            )

    # Determine whether the board has distinct galvanic / isolation ground domains
    has_iso = any(z.is_explicit_iso for z in raw_domain_zones)
    if not has_iso and raw_domain_zones:
        by_layer: dict[str, list[CopperZonePoly]] = {}
        for z in raw_domain_zones:
            by_layer.setdefault(z.layer, []).append(z)
        for zlist in by_layer.values():
            for i in range(len(zlist)):
                for j in range(i + 1, len(zlist)):
                    if zlist[i].net_key != zlist[j].net_key and not _rect_overlaps(zlist[i].bbox, zlist[j].bbox, pad=0.4):
                        has_iso = True
                        break
                if has_iso:
                    break
            if has_iso:
                break

    iso_zones: list[CopperZonePoly] = []
    if has_iso:
        # Deduplicate identical (net_key, bbox) polygons across layers so point-in-poly is fast
        seen_z: set[tuple[str, tuple[float, float, float, float]]] = set()
        for z in raw_domain_zones:
            zk = (z.net_key, tuple(round(v, 2) for v in z.bbox))  # type: ignore[arg-type]
            if zk not in seen_z:
                seen_z.add(zk)
                iso_zones.append(z)
        iso_zones.sort(key=lambda z: (0 if z.is_explicit_iso else 1, z.area))

    return BoardScene(
        outline=outline,
        mask_keepouts=mask_keepouts,
        hole_keepouts=hole_keepouts,
        body_obstacles=body_obstacles,
        zone_keepouts=zone_keepouts,
        silk_gfx_keepouts=silk_gfx_keepouts,
        footprints=footprints,
        silk_items=silk_items,
        overhang_obstacles=overhang_obstacles,
        isolation_zones=iso_zones,
        moat_keepouts=moat_keepouts,
        has_isolation_domains=has_iso,
        body_overhang_margin_mm=body_overhang_margin_mm,
    )


def _parse_allow_reverse_silk_refs(
    raw: str | set[str] | list[str] | tuple[str, ...] | None,
) -> set[str]:
    if raw is None:
        return set()
    if isinstance(raw, str):
        return {tok.strip().upper() for tok in raw.split(",") if tok.strip()}
    return {str(tok).strip().upper() for tok in raw if str(tok).strip()}


def _reverse_silk_waiver_cap(assembled_footprint_count: int) -> int:
    if assembled_footprint_count <= 0:
        return 0
    return max(1, int(REVERSE_SILK_WAIVER_MAX_RATIO * assembled_footprint_count))


def _evaluate_opposite_mount_side(
    opposite_records: list[tuple[str, str, str, str, str]],
    assembled_footprint_count: int,
    allow_reverse_silk_refs: str | set[str] | list[str] | tuple[str, ...] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str], int]:
    """Evaluate opposite-side RefDes records `(fp_ref, fp_side, silk_side, silk_layer, text)`.

    Returns `(violations, relaxations, waived_refs, waiver_cap)`.
    Only refs explicitly listed in `allow_reverse_silk_refs` AND within
    `cap = max(1, int(0.05 * assembled_footprint_count))` are waived.
    """
    allow_set = _parse_allow_reverse_silk_refs(allow_reverse_silk_refs)
    waiver_cap = _reverse_silk_waiver_cap(assembled_footprint_count)
    ordered = sorted(opposite_records, key=lambda r: (r[0], r[4], r[3]))

    violations: list[dict[str, Any]] = []
    relaxations: list[dict[str, Any]] = []
    waived_refs: list[str] = []
    seen_waived: set[str] = set()

    for fp_ref, fp_side, silk_side, silk_layer, ref_text in ordered:
        ref_key = fp_ref.strip().upper()
        mount_side_lbl = "top" if fp_side == "F" else "bottom"
        mount_layer = "F.Cu" if fp_side == "F" else "B.Cu"
        expected_silk_layer = "F.SilkS" if fp_side == "F" else "B.SilkS"

        if ref_key in allow_set and (ref_key in seen_waived or len(waived_refs) < waiver_cap):
            if ref_key not in seen_waived:
                seen_waived.add(ref_key)
                waived_refs.append(fp_ref)
                relaxations.append(
                    {
                        "code": "SILK_OPPOSITE_MOUNT_SIDE_WAIVED",
                        "ref": fp_ref,
                        "text": ref_text,
                        "mount_side": mount_side_lbl,
                        "mount_layer": mount_layer,
                        "silk_side": silk_side,
                        "silk_layer": silk_layer,
                        "waiver_cap": waiver_cap,
                        "detail": (
                            f"Opposite-side RefDes '{ref_text}' on {fp_ref} ({mount_layer} -> {silk_layer}) "
                            f"waived via --allow-reverse-silk-refs (within cap {waiver_cap})."
                        ),
                    }
                )
            continue

        cap_note = (
            f" (listed in --allow-reverse-silk-refs but exceeds cap {waiver_cap} <= 5% of {assembled_footprint_count})"
            if ref_key in allow_set
            else ""
        )
        violations.append(
            {
                "code": "SILK_OPPOSITE_MOUNT_SIDE",
                "severity": "error",
                "ref": fp_ref,
                "text": ref_text,
                "mount_side": mount_side_lbl,
                "mount_layer": mount_layer,
                "side": silk_side,
                "silk_layer": silk_layer,
                "expected_silk_layer": expected_silk_layer,
                "waiver_cap": waiver_cap,
                "detail": (
                    f"Assembled {mount_side_lbl}-mounted footprint {fp_ref} ({mount_layer}) has visible RefDes "
                    f"'{ref_text}' on opposite silkscreen layer {silk_layer} instead of {expected_silk_layer}{cap_note}."
                ),
            }
        )

    return violations, relaxations, waived_refs, waiver_cap


def _compute_silk_coverage(
    pcb_node: SNode,
    assembly_drawing_only: bool = False,
    *,
    allow_reverse_silk_refs: str | set[str] | list[str] | tuple[str, ...] | None = None,
    min_coverage_ratio: float = DEFAULT_MIN_REFDES_COVERAGE_RATIO,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    assembled_footprint_count = 0
    same_side_visible_refdes_count = 0
    polarized_or_ic_count = 0
    polarized_with_silk_count = 0
    opposite_records: list[tuple[str, str, str, str, str]] = []

    for c in pcb_node.items[1:]:
        if not isinstance(c, SNode) or c.tag not in ("footprint", "module"):
            continue
        flay_c = _child(c, "layer")
        fside = "B" if (flay_c and len(flay_c.items) >= 2 and str(flay_c.items[1]).startswith("B.")) else "F"
        fp_ref = ""
        for prop in _children(c, "property"):
            if len(prop.items) >= 3 and str(prop.items[1]) == "Reference":
                fp_ref = str(prop.items[2]).strip()
                break
        if not fp_ref:
            for ft in _children(c, "fp_text"):
                if len(ft.items) >= 3 and str(ft.items[1]) == "reference":
                    fp_ref = str(ft.items[2]).strip()
                    break

        elec_pad_count = 0
        for p in _children(c, "pad"):
            ptype = str(p.items[2]).lower() if len(p.items) >= 3 else ""
            if ptype == "np_thru_hole":
                continue
            lay_c = _child(p, "layers")
            layers = {str(x) for x in lay_c.items[1:]} if lay_c else set()
            if not layers or any(l.endswith(".Cu") or l == "*.Cu" or l.upper() == "F&B.CU" for l in layers):
                elec_pad_count += 1

        if elec_pad_count == 0 or (fp_ref and NON_ASSEMBLED_REF_RE.match(fp_ref)):
            continue

        assembled_footprint_count += 1

        has_same_side_ref = False
        opp_found: tuple[str, str, str] | None = None
        for tag_kind, match_key in (("property", "Reference"), ("fp_text", "reference")):
            for tnode in _children(c, tag_kind):
                if len(tnode.items) < 3 or str(tnode.items[1]) != match_key:
                    continue
                val = str(tnode.items[2]).strip()
                if _is_hidden(tnode) or not val:
                    continue
                lay = _child(tnode, "layer")
                lstr = str(lay.items[1]) if lay and len(lay.items) >= 2 else ""
                if lstr in SILK_LAYERS:
                    lside = "B" if lstr.startswith("B.") else "F"
                    if lside == fside:
                        has_same_side_ref = True
                    elif opp_found is None:
                        opp_found = (lside, lstr, val)
        if has_same_side_ref:
            same_side_visible_refdes_count += 1
        elif opp_found is not None:
            opposite_records.append((fp_ref or f"FP{assembled_footprint_count}", fside, opp_found[0], opp_found[1], opp_found[2]))

        is_pol_or_ic = (bool(fp_ref) and bool(POLARIZED_OR_IC_REF_RE.match(fp_ref))) or elec_pad_count >= 4
        if is_pol_or_ic:
            polarized_or_ic_count += 1
            has_silk_gfx = False
            for gtag in ("fp_line", "fp_arc", "fp_circle", "fp_poly", "fp_rect"):
                for gnode in _children(c, gtag):
                    gl = _child(gnode, "layer")
                    gl_s = str(gl.items[1]) if gl and len(gl.items) >= 2 else ""
                    if gl_s in SILK_LAYERS:
                        has_silk_gfx = True
                        break
                if has_silk_gfx:
                    break
            if has_silk_gfx:
                polarized_with_silk_count += 1

    opp_violations, relaxations, waived_reverse_refs, waiver_cap = _evaluate_opposite_mount_side(
        opposite_records,
        assembled_footprint_count,
        allow_reverse_silk_refs=allow_reverse_silk_refs,
    )
    unwaived_opp_refs = sorted({v["ref"] for v in opp_violations})

    # Unwaived opposite-side RefDes are NOT counted as properly placed on their mount side
    visible_refdes_count = same_side_visible_refdes_count
    effective_covered_count = same_side_visible_refdes_count + len(waived_reverse_refs)
    same_side_coverage_ratio = round(same_side_visible_refdes_count / max(1, assembled_footprint_count), 4)
    refdes_coverage_ratio = round(effective_covered_count / max(1, assembled_footprint_count), 4)
    coverage = {
        "assembled_footprint_count": assembled_footprint_count,
        "visible_refdes_count": visible_refdes_count,
        "same_side_visible_refdes_count": same_side_visible_refdes_count,
        "opposite_side_refdes_count": len(opp_violations),
        "opposite_side_refdes_refs": unwaived_opp_refs,
        "waived_reverse_silk_refs": waived_reverse_refs,
        "reverse_silk_waiver_cap": waiver_cap,
        "min_refdes_coverage_ratio": round(min_coverage_ratio, 4),
        "same_side_coverage_ratio": same_side_coverage_ratio,
        "refdes_coverage_ratio": refdes_coverage_ratio,
        "polarized_or_ic_count": polarized_or_ic_count,
        "polarized_with_silk_count": polarized_with_silk_count,
        "assembly_drawing_only": bool(assembly_drawing_only),
        "relaxations": relaxations,
    }

    cov_violations: list[dict[str, Any]] = []
    cov_warnings: list[dict[str, Any]] = []
    if not assembly_drawing_only:
        cov_violations.extend(opp_violations)

    if assembled_footprint_count >= 5 and refdes_coverage_ratio < min_coverage_ratio - 1e-9:
        if not assembly_drawing_only:
            cov_violations.append(
                {
                    "code": "SILK_REFDES_STRIPPED",
                    "assembled_footprint_count": assembled_footprint_count,
                    "visible_refdes_count": visible_refdes_count,
                    "refdes_coverage_ratio": refdes_coverage_ratio,
                    "min_refdes_coverage_ratio": round(min_coverage_ratio, 4),
                    "detail": (
                        f"Only {visible_refdes_count}/{assembled_footprint_count} ({refdes_coverage_ratio:.1%}) "
                        f"assembled footprints have visible same-side Reference designators on F.SilkS/B.SilkS "
                        f"(< {min_coverage_ratio:.0%}). Restore component Reference designators on the same side "
                        "as their copper mount layer and resize text/stroke to meet min height/stroke instead of "
                        "moving silk to F.Fab or opposite SilkS, or explicitly pass --assembly-drawing-only if intentional."
                    ),
                }
            )
        else:
            cov_warnings.append(
                {
                    "code": "SILK_ASSEMBLY_DRAWING_ONLY",
                    "assembled_footprint_count": assembled_footprint_count,
                    "visible_refdes_count": visible_refdes_count,
                    "refdes_coverage_ratio": refdes_coverage_ratio,
                    "detail": (
                        f"Assembly-drawing-only mode enabled: {visible_refdes_count}/{assembled_footprint_count} "
                        f"({refdes_coverage_ratio:.1%}) assembled footprints have visible same-side Reference designators on SilkS."
                    ),
                }
            )

    if polarized_or_ic_count >= 2 and polarized_with_silk_count == 0 and not assembly_drawing_only:
        pin1_entry = {
            "code": "SILK_PIN1_MARKER_MISSING",
            "polarized_or_ic_count": polarized_or_ic_count,
            "polarized_with_silk_count": 0,
            "refdes_coverage_ratio": refdes_coverage_ratio,
            "detail": (
                f"0/{polarized_or_ic_count} IC/connector/diode/polarized footprints have silkscreen outlines or "
                "Pin-1 polarity graphics on F.SilkS/B.SilkS. Restore Pin-1/polarity markings on SilkS instead of "
                "stripping silkscreen graphics."
            ),
        }
        if refdes_coverage_ratio < 0.50:
            cov_violations.append(pin1_entry)
        else:
            cov_warnings.append(pin1_entry)

    return coverage, cov_violations, cov_warnings


def _tether_limit_mm(
    fp_ref: str,
    fp_bbox: tuple[float, float, float, float],
    max_passive_tether_mm: float = DEFAULT_MAX_PASSIVE_TETHER_MM,
    max_ic_tether_mm: float = DEFAULT_MAX_IC_TETHER_MM,
) -> float:
    bw = max(0.0, fp_bbox[2] - fp_bbox[0])
    bh = max(0.0, fp_bbox[3] - fp_bbox[1])
    half_diag = 0.5 * math.hypot(bw, bh)
    is_small_passive = bool(PASSIVE_REF_RE.match(fp_ref.strip())) and bw <= 4.0 + 1e-4 and bh <= 4.0 + 1e-4
    base = max_passive_tether_mm if is_small_passive else max_ic_tether_mm
    return base + half_diag


def _resolve_isolation_domain(scene: BoardScene, px: float, py: float) -> str | None:
    if not scene.has_isolation_domains or not scene.isolation_zones:
        return None
    for z in scene.isolation_zones:
        bx0, by0, bx1, by1 = z.bbox
        if bx0 - 1e-6 <= px <= bx1 + 1e-6 and by0 - 1e-6 <= py <= by1 + 1e-6:
            if _point_in_poly(px, py, z.pts):
                return z.net_key
    return None


def _is_barrier_straddler(scene: BoardScene, fp: FootprintInfo | None) -> bool:
    if not scene.has_isolation_domains or fp is None:
        return False
    domains: set[str] = set()
    sample_pts: list[tuple[float, float]] = list(fp.pad_points)
    bx0, by0, bx1, by1 = fp.bbox
    sample_pts.extend([(bx0, by0), (bx1, by0), (bx1, by1), (bx0, by1)])
    for sx, sy in sample_pts:
        d = _resolve_isolation_domain(scene, sx, sy)
        if d is not None:
            domains.add(d)
            if len(domains) >= 2:
                return True
    return False


def _check_cross_moat(
    scene: BoardScene,
    fp: FootprintInfo | None,
    fp_bbox: tuple[float, float, float, float],
    wx: float,
    wy: float,
) -> tuple[bool, str | None, str | None]:
    """Return (violated, fp_domain, label_domain) for galvanic/isolation domain lock."""
    if not scene.has_isolation_domains or not scene.isolation_zones:
        return False, None, None
    if _is_barrier_straddler(scene, fp):
        return False, None, None
    fcx = 0.5 * (fp_bbox[0] + fp_bbox[2])
    fcy = 0.5 * (fp_bbox[1] + fp_bbox[3])
    dom_fp = _resolve_isolation_domain(scene, fcx, fcy)
    if dom_fp is None:
        return False, None, None
    dom_lbl = _resolve_isolation_domain(scene, wx, wy)
    if dom_lbl is not None and dom_lbl != dom_fp:
        return True, dom_fp, dom_lbl
    if dom_lbl is None and scene.moat_keepouts:
        for mk in scene.moat_keepouts:
            if _seg_intersects_rect((fcx, fcy), (wx, wy), mk):
                return True, dom_fp, "MOAT_GAP"
    if dom_lbl is None and len({z.net_key for z in scene.isolation_zones}) >= 2:
        # Check whether label sits inside the gap between two non-overlapping domains (not outer board edge pullback)
        best_own = float("inf")
        best_other = float("inf")
        for z in scene.isolation_zones:
            d = _point_to_rect_dist(wx, wy, z.bbox)
            if z.net_key == dom_fp:
                best_own = min(best_own, d)
            else:
                best_other = min(best_other, d)
        if best_own > 0.6 and best_other <= best_own + 1.5:
            return True, dom_fp, "MOAT_GAP"
    return False, dom_fp, dom_lbl


def _normalize_iface_token(tok: str) -> str:
    s = re.sub(r"[\s_\-]+", "", tok.upper())
    if s.startswith("USB"):
        return "USB"
    if s.startswith("RS485"):
        return "RS485"
    if re.match(r"^SPI\d*$", s):
        return "SPI"
    if re.match(r"^CAN\d+$", s):
        return s
    return s


def _connector_interface_tags(fp: FootprintInfo) -> set[str]:
    blob = " ".join([fp.value, fp.fp_name, fp.description, *fp.pad_nets]).upper()
    tags: set[str] = set()
    if re.search(r"(?:^|[^A-Z0-9])USB(?:$|[^A-Z0-9]|C|_C|2|3|4)", blob):
        tags.add("USB")
    if re.search(r"(?:^|[^A-Z0-9])SWD(?:IO|CLK)?(?:$|[^A-Z0-9])", blob):
        tags.add("SWD")
    if re.search(r"(?:^|[^A-Z0-9])JTAG(?:$|[^A-Z0-9])", blob) or re.search(r"(?:^|[^A-Z0-9])(?:TCK|TMS|TDI|TDO)(?:$|[^A-Z0-9])", blob):
        tags.add("JTAG")
    if re.search(r"(?:^|[^A-Z0-9])SPI\d*(?:_?(?:MOSI|MISO|SCK|CLK|CS|SS))?(?:$|[^A-Z0-9])", blob) or any(
        k in blob for k in ("MOSI", "MISO", "SCLK")
    ):
        tags.add("SPI")
    if re.search(r"(?:^|[^A-Z0-9])RS[-_ ]?485", blob) or re.search(r"(?:^|[^A-Z0-9])485[_-]?[AB](?:$|[^A-Z0-9])", blob):
        tags.add("RS485")
    for m in re.finditer(r"(?:^|[^A-Z0-9])(CAN[1-9]\d*)(?:$|[^A-Z0-9])", blob):
        tags.add(m.group(1))
    if re.search(r"(?:^|[^A-Z0-9])CAN(?:_?[HLNP]|FD)?(?:$|[^A-Z0-9])", blob):
        tags.add("CAN")
    return tags


def audit_silk_association(
    pcb_path: Path,
    *,
    max_passive_tether_mm: float = DEFAULT_MAX_PASSIVE_TETHER_MM,
    max_ic_tether_mm: float = DEFAULT_MAX_IC_TETHER_MM,
    body_overhang_margin_mm: float = DEFAULT_BODY_OVERHANG_MARGIN_MM,
    allow_reverse_silk_refs: str | set[str] | list[str] | tuple[str, ...] | None = None,
    _pcb_node: SNode | None = None,
    _scene: BoardScene | None = None,
) -> dict[str, Any]:
    """Audit Silkscreen Association v3: opposite-mount-side RefDes check, tether radius, galvanic domain lock,
    3D overhang occlusion, colinear connector RefDes order, and board-level functional legend collision / proximity."""
    if _scene is None:
        if _pcb_node is None:
            if not pcb_path.is_file():
                return {
                    "status": "VALIDATION_INCOMPLETE",
                    "pcb": str(pcb_path),
                    "error": f"PCB not found: {pcb_path}",
                }
            text = pcb_path.read_text(encoding="utf-8", errors="replace")
            roots = parse_sexpr_spans(text)
            _pcb_node = next((r for r in roots if r.tag == "kicad_pcb"), None)
            if _pcb_node is None:
                return {
                    "status": "VALIDATION_INCOMPLETE",
                    "pcb": str(pcb_path),
                    "error": "Missing (kicad_pcb ...) root",
                }
        _scene = _extract_board_scene(_pcb_node, body_overhang_margin_mm=body_overhang_margin_mm)

    scene = _scene
    violations: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    relaxations: list[dict[str, Any]] = []

    fp_by_idx: dict[int, FootprintInfo] = {}
    all_connectors: list[FootprintInfo] = []
    assembled_count = 0
    for side_fps in scene.footprints.values():
        for fp in side_fps:
            fp_by_idx[fp.fp_idx] = fp
            if not fp.is_non_assembled:
                assembled_count += 1
            if fp.is_connector and not fp.is_non_assembled:
                all_connectors.append(fp)

    ref_items: list[SilkItem] = [
        it for it in scene.silk_items if it.is_ref and not it.is_non_assembled and it.kind != "gr_text"
    ]
    gr_items: list[SilkItem] = [it for it in scene.silk_items if it.kind == "gr_text"]

    # 0. Opposite-mount-side RefDes check (F.Cu -> B.SilkS / B.Cu -> F.SilkS loophole)
    same_side_fp_indices = {
        it.fp_idx
        for it in ref_items
        if (fp_by_idx.get(it.fp_idx) is not None and fp_by_idx[it.fp_idx].side == it.side)
    }
    opp_assoc_records: list[tuple[str, str, str, str, str]] = []
    seen_opp_fp_idx: set[int] = set()
    for it in ref_items:
        fp = fp_by_idx.get(it.fp_idx)
        mount_side = fp.side if fp is not None else (it.fp_side or it.side)
        if mount_side != it.side and it.fp_idx not in same_side_fp_indices and it.fp_idx not in seen_opp_fp_idx:
            seen_opp_fp_idx.add(it.fp_idx)
            lay_n = _child(it.node, "layer")
            lstr = str(lay_n.items[1]) if (lay_n and len(lay_n.items) >= 2) else ("B.SilkS" if it.side == "B" else "F.SilkS")
            opp_assoc_records.append((it.fp_ref or it.text, mount_side, it.side, lstr, it.text))
    opp_viols, opp_relax, _, _ = _evaluate_opposite_mount_side(
        opp_assoc_records,
        assembled_count,
        allow_reverse_silk_refs=allow_reverse_silk_refs,
    )
    violations.extend(opp_viols)
    relaxations.extend(opp_relax)

    # 1. Tether radius cap & distance distribution summary
    dist_records: list[tuple[float, float, SilkItem]] = []
    for it in ref_items:
        fcx = 0.5 * (it.fp_bbox[0] + it.fp_bbox[2])
        fcy = 0.5 * (it.fp_bbox[1] + it.fp_bbox[3])
        dist = math.hypot(it.wx - fcx, it.wy - fcy)
        limit = _tether_limit_mm(it.fp_ref, it.fp_bbox, max_passive_tether_mm, max_ic_tether_mm)
        dist_records.append((dist, limit, it))
        if dist > limit + 1e-4:
            violations.append(
                {
                    "code": "SILK_TETHER_EXCEEDED",
                    "ref": it.fp_ref,
                    "text": it.text,
                    "side": it.side,
                    "dist_mm": round(dist, 3),
                    "limit_mm": round(limit, 3),
                    "detail": (
                        f"RefDes '{it.text}' sits {dist:.2f} mm from {it.fp_ref} center "
                        f"(exceeds tether cap {limit:.2f} mm)."
                    ),
                }
            )

    sorted_dists = sorted(r[0] for r in dist_records)
    n_ref = len(sorted_dists)
    if n_ref > 0:
        mid = n_ref // 2
        median_mm = sorted_dists[mid] if (n_ref % 2 == 1) else 0.5 * (sorted_dists[mid - 1] + sorted_dists[mid])
        p95_idx = min(n_ref - 1, max(0, int(math.ceil(0.95 * n_ref)) - 1))
        p95_mm = sorted_dists[p95_idx]
        max_mm = sorted_dists[-1]
        worst = sorted(dist_records, key=lambda r: (-r[0], r[2].fp_ref))[:5]
        worst_offenders = [
            {"ref": r[2].fp_ref, "dist_mm": round(r[0], 3), "limit_mm": round(r[1], 3)}
            for r in worst
        ]
    else:
        median_mm = 0.0
        p95_mm = 0.0
        max_mm = 0.0
        worst_offenders = []

    refdes_distance_summary = {
        "count": n_ref,
        "median_mm": round(median_mm, 3),
        "p95_mm": round(p95_mm, 3),
        "max_mm": round(max_mm, 3),
        "worst_offenders": worst_offenders,
    }

    # 2. Galvanic / isolation domain lock (SILK_CROSS_MOAT_VIOLATION)
    if scene.has_isolation_domains:
        for it in ref_items:
            fp = fp_by_idx.get(it.fp_idx)
            violated, dom_fp, dom_lbl = _check_cross_moat(scene, fp, it.fp_bbox, it.wx, it.wy)
            if violated:
                violations.append(
                    {
                        "code": "SILK_CROSS_MOAT_VIOLATION",
                        "ref": it.fp_ref,
                        "text": it.text,
                        "side": it.side,
                        "footprint_domain": dom_fp,
                        "label_domain": dom_lbl,
                        "detail": (
                            f"RefDes '{it.text}' placed in isolation domain '{dom_lbl}' across moat from "
                            f"{it.fp_ref} domain '{dom_fp}'."
                        ),
                    }
                )

    # 3. 3D Body Overhang Occlusion Avoidance (SILK_OCCLUDED_BY_3D_BODY)
    overhang_map = scene.overhang_obstacles or {"F": [], "B": []}
    for it in ref_items:
        tb = _text_bbox(it.wx, it.wy, it.text, it.fw, it.fh, it.stroke, it.world_angle)
        for oobs in overhang_map.get(it.side, []):
            if _rect_overlaps(tb, oobs.bbox):
                violations.append(
                    {
                        "code": "SILK_OCCLUDED_BY_3D_BODY",
                        "ref": it.fp_ref,
                        "text": it.text,
                        "occluded_by": oobs.ref,
                        "side": it.side,
                        "margin_mm": round(body_overhang_margin_mm, 3),
                        "detail": (
                            f"RefDes '{it.text}' falls inside 3D body overhang margin (+{body_overhang_margin_mm:.2f} mm) "
                            f"of connector/tall component {oobs.ref}."
                        ),
                    }
                )
                break

    # 4. Colinear Neighbor Order (SILK_NEIGHBOR_ORDER_SWAPPED)
    conn_refs_by_side: dict[str, list[SilkItem]] = {"F": [], "B": []}
    for it in ref_items:
        fp = fp_by_idx.get(it.fp_idx)
        if CONNECTOR_REF_RE.match(it.fp_ref.strip()) or (fp is not None and fp.is_connector):
            conn_refs_by_side[it.side].append(it)

    for side, clist in conn_refs_by_side.items():
        for i in range(len(clist)):
            a = clist[i]
            cx_a = 0.5 * (a.fp_bbox[0] + a.fp_bbox[2])
            cy_a = 0.5 * (a.fp_bbox[1] + a.fp_bbox[3])
            for j in range(i + 1, len(clist)):
                b = clist[j]
                cx_b = 0.5 * (b.fp_bbox[0] + b.fp_bbox[2])
                cy_b = 0.5 * (b.fp_bbox[1] + b.fp_bbox[3])
                dx = abs(cx_a - cx_b)
                dy = abs(cy_a - cy_b)
                dist = math.hypot(dx, dy)
                if dist <= 1e-3 or dist >= 25.0:
                    continue
                if dx < 3.0 and dy >= 3.0 and abs(a.wy - b.wy) > 0.2:
                    if (cy_a < cy_b) != (a.wy < b.wy):
                        violations.append(
                            {
                                "code": "SILK_NEIGHBOR_ORDER_SWAPPED",
                                "side": side,
                                "axis": "vertical",
                                "ref_a": a.fp_ref,
                                "ref_b": b.fp_ref,
                                "detail": (
                                    f"Colinear connectors {a.fp_ref} (y={cy_a:.1f}) and {b.fp_ref} (y={cy_b:.1f}) "
                                    f"have crossed RefDes order (labels at y={a.wy:.1f} vs y={b.wy:.1f})."
                                ),
                            }
                        )
                elif dy < 3.0 and dx >= 3.0 and abs(a.wx - b.wx) > 0.2:
                    if (cx_a < cx_b) != (a.wx < b.wx):
                        violations.append(
                            {
                                "code": "SILK_NEIGHBOR_ORDER_SWAPPED",
                                "side": side,
                                "axis": "horizontal",
                                "ref_a": a.fp_ref,
                                "ref_b": b.fp_ref,
                                "detail": (
                                    f"Colinear connectors {a.fp_ref} (x={cx_a:.1f}) and {b.fp_ref} (x={cx_b:.1f}) "
                                    f"have crossed RefDes order (labels at x={a.wx:.1f} vs x={b.wx:.1f})."
                                ),
                            }
                        )

    # 5. Functional Legend Association (SILK_FUNCTIONAL_LEGEND_COLLISION & SILK_FUNCTIONAL_LEGEND_MISPLACED)
    ref_boxes_by_side: dict[str, list[tuple[SilkItem, tuple[float, float, float, float]]]] = {"F": [], "B": []}
    for it in ref_items:
        ref_boxes_by_side[it.side].append((it, _text_bbox(it.wx, it.wy, it.text, it.fw, it.fh, it.stroke, it.world_angle)))

    j_connectors = [
        fp for fp in all_connectors if CONNECTOR_REF_RE.match(fp.ref.strip()) or fp.is_connector
    ]
    conn_tags_cache: dict[int, set[str]] = {fp.fp_idx: _connector_interface_tags(fp) for fp in j_connectors}

    for git in gr_items:
        txt_clean = git.text.strip()
        if not FUNCTIONAL_LEGEND_RE.search(txt_clean):
            continue
        gbox = _text_bbox(git.wx, git.wy, git.text, git.fw, git.fh, git.stroke, git.world_angle)
        for rit, rbox in ref_boxes_by_side[git.side]:
            if _rect_overlaps(gbox, rbox, pad=0.0):
                violations.append(
                    {
                        "code": "SILK_FUNCTIONAL_LEGEND_COLLISION",
                        "side": git.side,
                        "legend": txt_clean,
                        "ref": rit.fp_ref,
                        "detail": (
                            f"Functional legend '{txt_clean}' collides with RefDes '{rit.text}' on {git.side}.SilkS."
                        ),
                    }
                )

        # Skip multi-clause revision/title banners (e.g. "REV A / USB 5 V") for single-connector proximity check
        is_banner = ("/" in txt_clean) or bool(re.search(r"\bREV\b", txt_clean, re.IGNORECASE)) or len(txt_clean) > 16
        cm = CONNECTOR_CLASS_LEGEND_RE.search(txt_clean)
        if cm and not is_banner and j_connectors:
            legend_tag = _normalize_iface_token(cm.group(1))
            ranked_conns = sorted(
                ((_point_to_rect_dist(git.wx, git.wy, fp.bbox), fp) for fp in j_connectors),
                key=lambda x: (x[0], x[1].ref),
            )
            d_near, fp_near = ranked_conns[0]
            if d_near > CONNECTOR_LEGEND_MAX_DIST_MM + 1e-4:
                violations.append(
                    {
                        "code": "SILK_FUNCTIONAL_LEGEND_MISPLACED",
                        "side": git.side,
                        "legend": txt_clean,
                        "legend_interface": legend_tag,
                        "nearest_connector": fp_near.ref,
                        "distance_mm": round(d_near, 3),
                        "max_distance_mm": CONNECTOR_LEGEND_MAX_DIST_MM,
                        "detail": (
                            f"Connector-class legend '{txt_clean}' sits {d_near:.2f} mm from nearest connector "
                            f"{fp_near.ref} (> {CONNECTOR_LEGEND_MAX_DIST_MM:.1f} mm limit)."
                        ),
                    }
                )
            else:
                near_tags = conn_tags_cache.get(fp_near.fp_idx, set())
                mismatch = False
                if near_tags and legend_tag not in near_tags:
                    # Distinguish specific CAN channel mismatch (CAN1 vs CAN2) vs generic CAN
                    if legend_tag.startswith("CAN") and any(t.startswith("CAN") and t != "CAN" for t in near_tags):
                        mismatch = True
                    elif not (legend_tag.startswith("CAN") and "CAN" in near_tags and not any(t.startswith("CAN") and t != "CAN" for t in near_tags)):
                        mismatch = True
                if mismatch:
                    matching_other = next(
                        (
                            (d_o, fp_o)
                            for d_o, fp_o in ranked_conns[1:]
                            if legend_tag in conn_tags_cache.get(fp_o.fp_idx, set())
                        ),
                        None,
                    )
                    extra = (
                        f" (matching connector {matching_other[1].ref} is farther at {matching_other[0]:.2f} mm)"
                        if matching_other
                        else ""
                    )
                    violations.append(
                        {
                            "code": "SILK_FUNCTIONAL_LEGEND_MISPLACED",
                            "side": git.side,
                            "legend": txt_clean,
                            "legend_interface": legend_tag,
                            "nearest_connector": fp_near.ref,
                            "nearest_connector_interfaces": sorted(near_tags),
                            "distance_mm": round(d_near, 3),
                            "detail": (
                                f"Connector-class legend '{txt_clean}' ({legend_tag}) is closest to {fp_near.ref} "
                                f"({sorted(near_tags)}) at {d_near:.2f} mm{extra}."
                            ),
                        }
                    )

    iso_domains = sorted({z.net_key for z in (scene.isolation_zones or [])})
    findings = [
        {**entry, "severity": severity, "message": entry.get("detail", entry["code"])}
        for key, severity in (("violations", "error"), ("warnings", "warning"))
        for entry in (violations if key == "violations" else warnings)
    ]
    return {
        "status": "DESIGN_VIOLATION" if violations else "PASS",
        "pcb": str(pcb_path),
        "max_passive_tether_mm": max_passive_tether_mm,
        "max_ic_tether_mm": max_ic_tether_mm,
        "body_overhang_margin_mm": body_overhang_margin_mm,
        "refdes_distance_summary": refdes_distance_summary,
        "isolation_domains_detected": iso_domains,
        "violation_count": len(violations),
        "warning_count": len(warnings),
        "violations": violations,
        "warnings": warnings,
        "relaxations": relaxations,
        "findings": findings,
    }


def audit_silkscreen(
    pcb_path: Path,
    assembly_drawing_only: bool = False,
    *,
    max_passive_tether_mm: float = DEFAULT_MAX_PASSIVE_TETHER_MM,
    max_ic_tether_mm: float = DEFAULT_MAX_IC_TETHER_MM,
    body_overhang_margin_mm: float = DEFAULT_BODY_OVERHANG_MARGIN_MM,
    allow_reverse_silk_refs: str | set[str] | list[str] | tuple[str, ...] | None = None,
    min_coverage_ratio: float = DEFAULT_MIN_REFDES_COVERAGE_RATIO,
) -> tuple[int, dict[str, Any]]:
    if not pcb_path.is_file():
        return EXIT_VALIDATION_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": f"PCB not found: {pcb_path}"}
    text = pcb_path.read_text(encoding="utf-8", errors="replace")
    roots = parse_sexpr_spans(text)
    pcb_node = next((r for r in roots if r.tag == "kicad_pcb"), None)
    if pcb_node is None:
        return EXIT_VALIDATION_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": "Missing (kicad_pcb ...) root"}

    scene = _extract_board_scene(pcb_node, body_overhang_margin_mm=body_overhang_margin_mm)
    if scene.outline is None:
        return EXIT_VALIDATION_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": "Missing Edge.Cuts outline"}
    bx0, by0, bx1, by1 = scene.outline
    items = scene.silk_items

    silk_coverage, cov_violations, cov_warnings = _compute_silk_coverage(
        pcb_node,
        assembly_drawing_only=assembly_drawing_only,
        allow_reverse_silk_refs=allow_reverse_silk_refs,
        min_coverage_ratio=min_coverage_ratio,
    )

    fp_count = sum(1 for c in pcb_node.items[1:] if isinstance(c, SNode) and c.tag in ("footprint", "module"))
    violations: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    if fp_count > 0 and len(items) == 0:
        if assembly_drawing_only:
            if not any(w["code"] == "SILK_ASSEMBLY_DRAWING_ONLY" for w in cov_warnings):
                warnings.append(
                    {
                        "code": "SILK_ASSEMBLY_DRAWING_ONLY",
                        "footprint_count": fp_count,
                        "detail": "Assembly-drawing-only mode enabled: board has 0 visible silkscreen labels.",
                    }
                )
        else:
            violations.append(
                {
                    "code": "SILK_MISSING_ALL_LABELS",
                    "footprint_count": fp_count,
                    "detail": "Board has footprints but ZERO visible silkscreen labels (deleting all silkscreen to score 0 collisions is forbidden).",
                }
            )
    violations.extend(cov_violations)
    warnings.extend(cov_warnings)

    boxes_by_side: dict[str, list[tuple[SilkItem, tuple[float, float, float, float]]]] = {"F": [], "B": []}

    for it in items:
        tb = _text_bbox(it.wx, it.wy, it.text, it.fw, it.fh, it.stroke, it.world_angle)
        boxes_by_side[it.side].append((it, tb))

        if it.fh < MIN_FONT_HEIGHT_MM - 1e-4 or it.stroke < MIN_FONT_STROKE_MM - 1e-4:
            violations.append(
                {
                    "code": "SILK_BELOW_FAB_MIN",
                    "text": it.text,
                    "ref": it.fp_ref,
                    "side": it.side,
                    "font_height_mm": it.fh,
                    "stroke_mm": it.stroke,
                    "detail": f"Silk text '{it.text}' ({it.fh}mm / {it.stroke}mm) below fab min ({MIN_FONT_HEIGHT_MM}mm / {MIN_FONT_STROKE_MM}mm).",
                }
            )

        norm_ang = round(it.world_angle % 360.0, 1)
        if norm_ang not in (0.0, 90.0):
            warnings.append(
                {
                    "code": "SILK_ORIENTATION_NON_STANDARD",
                    "text": it.text,
                    "ref": it.fp_ref,
                    "angle_deg": norm_ang,
                    "detail": f"Silk text '{it.text}' has angle {norm_ang}°; standardize to 0° or 90° for readability.",
                }
            )

        if (
            tb[0] < bx0 + EDGE_INSET_MM - 1e-4
            or tb[2] > bx1 - EDGE_INSET_MM + 1e-4
            or tb[1] < by0 + EDGE_INSET_MM - 1e-4
            or tb[3] > by1 - EDGE_INSET_MM + 1e-4
        ):
            violations.append(
                {
                    "code": "SILK_NEAR_EDGE",
                    "text": it.text,
                    "ref": it.fp_ref,
                    "side": it.side,
                    "detail": f"Silk text '{it.text}' intrudes within {EDGE_INSET_MM} mm of Edge.Cuts.",
                }
            )

        hit_mask = False
        for kobs in scene.mask_keepouts[it.side]:
            if _rect_overlaps(tb, kobs.bbox):
                violations.append(
                    {
                        "code": "SILK_ON_PAD_OR_MASK",
                        "text": it.text,
                        "ref": it.fp_ref,
                        "side": it.side,
                        "detail": f"Silk text '{it.text}' overlaps solder-mask opening (+{MASK_BUFFER_MM} mm buffer).",
                    }
                )
                hit_mask = True
                break
        if not hit_mask:
            for hobs in scene.hole_keepouts[it.side]:
                if _rect_overlaps(tb, hobs.bbox):
                    kind_desc = "routing via drill keepout" if hobs.kind == "via" else "through-hole / NPTH drill keepout"
                    violations.append(
                        {
                            "code": "SILK_ON_PAD_OR_MASK",
                            "text": it.text,
                            "ref": it.fp_ref,
                            "side": it.side,
                            "blocker": f"{hobs.kind}:{hobs.ref}",
                            "detail": f"Silk text '{it.text}' overlaps {kind_desc} (+{MASK_BUFFER_MM} mm buffer).",
                        }
                    )
                    break

        tb_gfx = _text_bbox_silk_gfx(it.wx, it.wy, it.text, it.fw, it.fh, it.stroke, it.world_angle)
        for gobs in scene.silk_gfx_keepouts[it.side]:
            if _rect_overlaps(tb_gfx, gobs.bbox):
                violations.append(
                    {
                        "code": "SILK_OVER_SILK_GRAPHIC",
                        "text": it.text,
                        "ref": it.fp_ref,
                        "occluded_by": gobs.ref,
                        "side": it.side,
                        "detail": f"Silk text '{it.text}' overlaps {it.side}.SilkS graphic primitive of {gobs.ref} (+{SILK_GFX_GAP_MM} mm clearance).",
                    }
                )
                break

        for obs in scene.body_obstacles[it.side]:
            is_own = (obs.fp_idx == it.fp_idx) if (obs.fp_idx >= 0 and it.fp_idx >= 0) else (obs.ref == it.fp_ref)
            if is_own and not obs.blocks_own_label:
                continue
            if _rect_overlaps(tb, obs.bbox):
                violations.append(
                    {
                        "code": "SILK_OVER_COMPONENT_BODY",
                        "text": it.text,
                        "ref": it.fp_ref,
                        "occluded_by": obs.ref,
                        "side": it.side,
                        "detail": f"Silk text '{it.text}' lies inside component body/housing of {obs.ref} (hidden after assembly).",
                    }
                )
                break

        for zobs in scene.zone_keepouts[it.side]:
            if _rect_overlaps(tb, zobs.bbox):
                violations.append(
                    {
                        "code": "SILK_IN_KEEPOUT_ZONE",
                        "text": it.text,
                        "ref": it.fp_ref,
                        "side": it.side,
                        "detail": f"Silk text '{it.text}' intrudes into a board keepout zone (e.g. RF antenna corridor).",
                    }
                )
                break

    for side, side_boxes in boxes_by_side.items():
        for i in range(len(side_boxes)):
            it_a, box_a = side_boxes[i]
            for j in range(i + 1, len(side_boxes)):
                it_b, box_b = side_boxes[j]
                if _rect_overlaps(box_a, box_b, pad=TEXT_GAP_MM):
                    violations.append(
                        {
                            "code": "SILK_TEXT_OVERLAP",
                            "side": side,
                            "text_a": it_a.text,
                            "text_b": it_b.text,
                            "ref_a": it_a.fp_ref,
                            "ref_b": it_b.fp_ref,
                            "min_gap_mm": TEXT_GAP_MM,
                            "detail": f"Silk texts '{it_a.text}' and '{it_b.text}' violate {TEXT_GAP_MM:.2f} mm min spacing on {side}.SilkS.",
                        }
                    )

    assoc_res = audit_silk_association(
        pcb_path,
        max_passive_tether_mm=max_passive_tether_mm,
        max_ic_tether_mm=max_ic_tether_mm,
        body_overhang_margin_mm=body_overhang_margin_mm,
        allow_reverse_silk_refs=allow_reverse_silk_refs,
        _pcb_node=pcb_node,
        _scene=scene,
    )
    seen_opp_refs = {
        v.get("ref") for v in violations if v.get("code") == "SILK_OPPOSITE_MOUNT_SIDE"
    }
    for av in assoc_res.get("violations", []):
        if av.get("code") == "SILK_OPPOSITE_MOUNT_SIDE":
            if assembly_drawing_only or av.get("ref") in seen_opp_refs:
                continue
            seen_opp_refs.add(av.get("ref"))
        violations.append(av)
    warnings.extend(assoc_res.get("warnings", []))
    relaxations = list(silk_coverage.get("relaxations", []))

    rc = EXIT_DESIGN_VIOLATION if violations else EXIT_PASS
    return rc, {
        "status": "DESIGN_VIOLATION" if violations else "PASS",
        "pcb": str(pcb_path),
        "silk_items_checked": len(items),
        "silk_coverage": silk_coverage,
        "refdes_distance_summary": assoc_res.get("refdes_distance_summary"),
        "silk_association": assoc_res,
        "relaxations": relaxations,
        "violation_count": len(violations),
        "warning_count": len(warnings),
        "violations": violations,
        "warnings": warnings,
    }


def _snap(val: float) -> float:
    return round(round(val / GRID_MM) * GRID_MM, 2)


def _check_font_face(font_face: str | None) -> dict[str, Any]:
    fc_bin = shutil.which("fc-match")
    if not font_face:
        return {"requested": None, "resolved": None, "fc_match_available": bool(fc_bin), "using_kicad_vector_font": True}
    resolved: str | None = None
    if fc_bin:
        try:
            proc = subprocess.run(
                [fc_bin, "--format=%{family}", font_face],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                resolved = proc.stdout.strip().splitlines()[0].strip()
        except Exception:
            resolved = None
    return {
        "requested": font_face,
        "resolved": resolved,
        "fc_match_available": bool(fc_bin),
        "using_kicad_vector_font": False,
    }


def _build_font_replacement(
    text: str,
    item: SilkItem,
    min_height_mm: float,
    min_stroke_mm: float,
    font_face: str | None,
) -> tuple[int, int, str] | None:
    new_fw = max(item.fw, min_height_mm)
    new_fh = max(item.fh, min_height_mm)
    new_th = max(item.stroke, min_stroke_mm)

    eff = _child(item.node, "effects")
    font = _child(eff, "font") if eff else None
    cur_face_node = _child(font, "face") if font else None
    cur_face = str(cur_face_node.items[1]) if (cur_face_node and len(cur_face_node.items) >= 2) else None

    needs_size = (item.fw < min_height_mm - 1e-6) or (item.fh < min_height_mm - 1e-6)
    needs_th = item.stroke < min_stroke_mm - 1e-6
    needs_face = (font_face is not None) and (cur_face != font_face)

    if not (needs_size or needs_th or needs_face):
        return None

    parts: list[str] = ["font"]
    if font_face is not None:
        safe_face = font_face.replace('"', '\\"')
        parts.append(f'(face "{safe_face}")')
    elif cur_face_node is not None:
        parts.append(text[cur_face_node.start : cur_face_node.end])

    parts.append(f"(size {_fmt_mm(new_fh)} {_fmt_mm(new_fw)})")
    parts.append(f"(thickness {_fmt_mm(new_th)})")

    if font is not None:
        for ch in font.items[1:]:
            if isinstance(ch, SNode):
                if ch.tag not in ("size", "thickness", "face"):
                    parts.append(text[ch.start : ch.end])
            elif isinstance(ch, str) and ch.strip():
                parts.append(ch)

    font_str = "(" + " ".join(parts) + ")"
    if font is not None:
        return (font.start, font.end, font_str)
    if eff is not None:
        return (eff.end - 1, eff.end - 1, " " + font_str)
    return (item.node.end - 1, item.node.end - 1, f" (effects {font_str})")


def _is_pin1_silk_marker(gnode: SNode) -> bool:
    fill_node = _child(gnode, "fill")
    is_filled = fill_node is not None and len(fill_node.items) >= 2 and str(fill_node.items[1]).lower() in ("solid", "yes")
    if gnode.tag == "fp_circle":
        if is_filled:
            return True
        ct = _child(gnode, "center")
        en = _child(gnode, "end")
        if ct and en and len(ct.items) >= 3 and len(en.items) >= 3:
            rad = math.hypot(float(en.items[1]) - float(ct.items[1]), float(en.items[2]) - float(ct.items[2]))
            if rad <= 0.65:
                return True
    if gnode.tag == "fp_poly" and is_filled:
        return True
    return False


def _collect_graphic_stroke_fixes(
    pcb_node: SNode,
    min_stroke_mm: float,
) -> tuple[list[tuple[int, int, str]], int, int]:
    replacements: list[tuple[int, int, str]] = []
    widened_count = 0
    pin1_preserved = 0
    gfx_tags = ("fp_line", "fp_arc", "fp_rect", "fp_circle", "fp_poly")
    gr_tags = ("gr_line", "gr_arc", "gr_rect", "gr_circle", "gr_poly")

    def _inspect_gfx(gnode: SNode, check_pin1: bool) -> None:
        nonlocal widened_count, pin1_preserved
        gl = _child(gnode, "layer")
        gl_s = str(gl.items[1]) if gl and len(gl.items) >= 2 else ""
        if gl_s not in SILK_LAYERS:
            return
        fill_node = _child(gnode, "fill")
        is_filled = fill_node is not None and len(fill_node.items) >= 2 and str(fill_node.items[1]).lower() in ("solid", "yes")
        if check_pin1 and _is_pin1_silk_marker(gnode):
            pin1_preserved += 1
        stroke_node = _child(gnode, "stroke")
        width_node = _child(stroke_node, "width") if stroke_node else _child(gnode, "width")
        if width_node is None or len(width_node.items) < 2:
            return
        cur_w = _try_float(width_node.items[1])
        if cur_w is None:
            return
        # Filled Pin-1 dots/triangles legitimately use width 0 — preserve them completely untouched!
        if is_filled and cur_w <= 1e-6:
            return
        if cur_w < min_stroke_mm - 1e-6:
            replacements.append((width_node.start, width_node.end, f"(width {_fmt_mm(min_stroke_mm)})"))
            widened_count += 1

    for c in pcb_node.items[1:]:
        if not isinstance(c, SNode):
            continue
        if c.tag in ("footprint", "module"):
            for gtag in gfx_tags:
                for gnode in _children(c, gtag):
                    _inspect_gfx(gnode, check_pin1=True)
        elif c.tag in gr_tags:
            _inspect_gfx(c, check_pin1=False)

    return replacements, widened_count, pin1_preserved


def _apply_replacements(text: str, replacements: list[tuple[int, int, str]]) -> str:
    if not replacements:
        return text
    ordered = sorted(replacements, key=lambda r: (r[0], r[1]), reverse=True)
    # Guard against accidental span overlaps
    prev_start = len(text) + 1
    out = text
    for s, e, rep in ordered:
        if e > prev_start:
            raise ValueError(f"Overlapping S-expression edit spans detected: ({s}, {e}) vs next start {prev_start}")
        out = out[:s] + rep + out[e:]
        prev_start = s
    return out


def _compass_points(
    fp_bbox: tuple[float, float, float, float],
    tw: float,
    th_box: float,
    ring: float,
) -> list[tuple[float, float]]:
    fbx0, fby0, fbx1, fby1 = fp_bbox
    fcx = 0.5 * (fbx0 + fbx1)
    fcy = 0.5 * (fby0 + fby1)
    bw = fbx1 - fbx0
    bh = fby1 - fby0
    dr = ring * 0.7071067811865476
    pts: list[tuple[float, float]] = [
        (fcx, fby0 - th_box - ring),               # N
        (fcx, fby1 + th_box + ring),               # S
        (fbx1 + tw + ring, fcy),                   # E
        (fbx0 - tw - ring, fcy),                   # W
        (fbx1 + tw + dr, fby0 - th_box - dr),      # NE
        (fbx0 - tw - dr, fby0 - th_box - dr),      # NW
        (fbx1 + tw + dr, fby1 + th_box + dr),      # SE
        (fbx0 - tw - dr, fby1 + th_box + dr),      # SW
    ]
    # For wider/taller footprints (connectors, MOSFETs, inductors), also sample quarter-points along
    # the long edges so a single routing via at the edge midpoint doesn't block the entire side.
    if bw >= 3.5:
        off_x = 0.30 * bw
        pts.extend([
            (fcx - off_x, fby0 - th_box - ring),
            (fcx + off_x, fby0 - th_box - ring),
            (fcx - off_x, fby1 + th_box + ring),
            (fcx + off_x, fby1 + th_box + ring),
        ])
    if bh >= 3.5:
        off_y = 0.30 * bh
        pts.extend([
            (fbx1 + tw + ring, fcy - off_y),
            (fbx1 + tw + ring, fcy + off_y),
            (fbx0 - tw - ring, fcy - off_y),
            (fbx0 - tw - ring, fcy + off_y),
        ])
    return pts


def _retire_to_fab_replacement(item: SilkItem) -> tuple[int, int, str] | None:
    lay = _child(item.node, "layer")
    if lay is None:
        return None
    target_layer = "B.Fab" if item.side == "B" else "F.Fab"
    return (lay.start, lay.end, f'(layer "{target_layer}")')


def _carbon_ambiguity_cost(
    cx: float,
    cy: float,
    ang: float,
    item: SilkItem,
    footprints_same_side: list[FootprintInfo],
) -> tuple[float, float]:
    """Carbon's Neighbor-Ambiguity Cost:
        J(p) = d_own(p) + 3.0 * max(0, d_own(p) - 0.75 * d_nearest_other(p)) + 0.15 * I[rotated]
    Returns (total_cost, ambiguity_excess).
    """
    d_own = _point_to_rect_dist(cx, cy, item.fp_bbox)
    d_other = float("inf")
    for fp in footprints_same_side:
        if fp.is_non_assembled:
            continue
        if item.fp_idx >= 0 and fp.fp_idx == item.fp_idx:
            continue
        if item.fp_idx < 0 and fp.ref == item.fp_ref:
            continue
        d = _point_to_rect_dist(cx, cy, fp.bbox)
        if d < d_other:
            d_other = d
    ambig_excess = 0.0 if math.isinf(d_other) else max(0.0, d_own - AMBIGUITY_OTHER_FACTOR * d_other)
    rot_pen = ROTATION_PENALTY if round(ang % 180.0, 1) == 90.0 else 0.0
    return d_own + AMBIGUITY_WEIGHT * ambig_excess + rot_pen, ambig_excess


def _solve_cpsat(
    movable: list[SilkItem],
    candidates: list[list[Candidate]],
    orig_boxes: list[tuple[float, float, float, float]],
    orig_static_valid: list[bool],
    timeout_s: float = 15.0,
) -> tuple[list[Candidate | None], bool, str]:
    assert cp_model is not None
    n = len(movable)
    if n == 0:
        return [], True, "OPTIMAL"

    model = cp_model.CpModel()
    x_vars: list[list[Any]] = []
    u_vars: list[Any] = []
    max_cand_cost = 1000

    for i in range(n):
        u_i = model.NewBoolVar(f"u_{i}")
        u_vars.append(u_i)
        xi_list: list[Any] = []
        for k, cand in enumerate(candidates[i]):
            xi_list.append(model.NewBoolVar(f"x_{i}_{k}"))
            ic = max(1, int(round(cand.cost * COST_SCALE)))
            if ic > max_cand_cost:
                max_cand_cost = ic
        x_vars.append(xi_list)
        if xi_list:
            model.Add(sum(xi_list) + u_i == 1)
        else:
            model.Add(u_i == 1)

    # Compute candidate bounding-box envelopes for fast spatial pruning of pairwise edges
    envelopes: list[tuple[float, float, float, float] | None] = []
    for i in range(n):
        if not candidates[i]:
            envelopes.append(None)
        else:
            envelopes.append(
                (
                    min(c.bbox[0] for c in candidates[i]),
                    min(c.bbox[1] for c in candidates[i]),
                    max(c.bbox[2] for c in candidates[i]),
                    max(c.bbox[3] for c in candidates[i]),
                )
            )

    # Pairwise candidate-overlap conflict edges (same side)
    for i in range(n):
        ei = envelopes[i]
        if ei is None:
            continue
        side_i = movable[i].side
        for j in range(i + 1, n):
            if movable[j].side != side_i:
                continue
            ej = envelopes[j]
            if ej is None or not _rect_overlaps(ei, ej, pad=TEXT_GAP_MM):
                continue
            ci_list = candidates[i]
            cj_list = candidates[j]
            for k, ck in enumerate(ci_list):
                for l, cl in enumerate(cj_list):
                    if _rect_overlaps(ck.bbox, cl.bbox, pad=TEXT_GAP_MM):
                        model.Add(x_vars[i][k] + x_vars[j][l] <= 1)

    # Colinear connector RefDes order preservation: forbid candidate pairs that cross over on same edge
    for i in range(n):
        mi = movable[i]
        if not mi.is_ref or mi.is_non_assembled or not CONNECTOR_REF_RE.match(mi.fp_ref.strip()):
            continue
        cx_i = 0.5 * (mi.fp_bbox[0] + mi.fp_bbox[2])
        cy_i = 0.5 * (mi.fp_bbox[1] + mi.fp_bbox[3])
        for j in range(i + 1, n):
            mj = movable[j]
            if mj.side != mi.side or not mj.is_ref or mj.is_non_assembled or not CONNECTOR_REF_RE.match(mj.fp_ref.strip()):
                continue
            cx_j = 0.5 * (mj.fp_bbox[0] + mj.fp_bbox[2])
            cy_j = 0.5 * (mj.fp_bbox[1] + mj.fp_bbox[3])
            dx = abs(cx_i - cx_j)
            dy = abs(cy_i - cy_j)
            dist = math.hypot(dx, dy)
            if dist <= 1e-3 or dist >= 25.0:
                continue
            if dx < 3.0 and dy >= 3.0:
                want_lt = cy_i < cy_j
                for k, ck in enumerate(candidates[i]):
                    for l, cl in enumerate(candidates[j]):
                        if abs(ck.cy - cl.cy) > 0.2 and ((ck.cy < cl.cy) != want_lt):
                            model.Add(x_vars[i][k] + x_vars[j][l] <= 1)
            elif dy < 3.0 and dx >= 3.0:
                want_lt = cx_i < cx_j
                for k, ck in enumerate(candidates[i]):
                    for l, cl in enumerate(candidates[j]):
                        if abs(ck.cx - cl.cx) > 0.2 and ((ck.cx < cl.cx) != want_lt):
                            model.Add(x_vars[i][k] + x_vars[j][l] <= 1)

    # Prevent any placed label j from colliding with untouched original bbox of unplaced item i,
    # ONLY when item i has candidates AND (item i is gr_text OR (orig bbox is statically valid AND item i is assembled)).
    # Skipping zero-candidate / statically-violating / non-assembled items eliminates pairwise mutual poisoning
    # while still protecting any unmoved gr_text from RefDes overlap!
    for i in range(n):
        if movable[i].kind != "gr_text":
            if not candidates[i] or not orig_static_valid[i] or movable[i].is_non_assembled:
                continue
        side_i = movable[i].side
        obox_i = orig_boxes[i]
        for j in range(n):
            if i == j or movable[j].side != side_i:
                continue
            ej = envelopes[j]
            if ej is None or not _rect_overlaps(obox_i, ej, pad=TEXT_GAP_MM):
                continue
            for l, cl in enumerate(candidates[j]):
                if _rect_overlaps(obox_i, cl.bbox, pad=TEXT_GAP_MM):
                    model.Add(u_vars[i] + x_vars[j][l] <= 1)

    # Strict lexicographic weight: maximizing placed assembled RefDes dominates all cost & priority tie-breaks;
    # polarized/IC/MOSFET/connector RefDes strictly outrank passive RefDes on 1-for-1 ties;
    # non-assembled mechanical RefDes (H1..H4, MH*, FID*) and nudged gr_text receive a soft weight so they never displace assembled parts.
    non_asm_pen = max(20_000, max_cand_cost + 10_000)
    m_base = max(1_000_000, (n + 1) * (non_asm_pen + 100_000))
    obj_terms: list[Any] = []
    for i in range(n):
        if movable[i].is_non_assembled or movable[i].kind == "gr_text":
            obj_terms.append(non_asm_pen * u_vars[i])
        else:
            pol_bonus = 50_000 if movable[i].is_polarized_or_ic else 0
            prio_bonus = (4 - min(3, movable[i].priority)) * 10_000 + pol_bonus
            obj_terms.append((m_base + prio_bonus) * u_vars[i])
        for k, cand in enumerate(candidates[i]):
            ic = max(1, int(round(cand.cost * COST_SCALE)))
            obj_terms.append(ic * x_vars[i][k])
    model.Minimize(sum(obj_terms))

    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.random_seed = 42
    solver.parameters.max_time_in_seconds = max(1.0, float(timeout_s))
    status = solver.Solve(model)
    status_name = solver.StatusName(status)

    chosen: list[Candidate | None] = [None] * n
    if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        for i in range(n):
            for k, xv in enumerate(x_vars[i]):
                if solver.Value(xv) == 1:
                    chosen[i] = candidates[i][k]
                    break
    return chosen, (status == cp_model.OPTIMAL), status_name


def _solve_greedy(
    movable: list[SilkItem],
    candidates: list[list[Candidate]],
    orig_boxes: list[tuple[float, float, float, float]],
    orig_static_valid: list[bool],
) -> tuple[list[Candidate | None], bool, str]:
    n = len(movable)
    order = sorted(
        range(n),
        key=lambda i: (1 if movable[i].is_non_assembled else 0, movable[i].priority, movable[i].side, movable[i].fp_ref, movable[i].text),
    )
    chosen: list[Candidate | None] = [None] * n
    placed_boxes: dict[str, list[tuple[float, float, float, float]]] = {"F": [], "B": []}

    for i in order:
        side = movable[i].side
        ranked = sorted(candidates[i], key=lambda c: (c.cost, c.ring, c.ang, c.cx, c.cy))
        pick: Candidate | None = None
        for cand in ranked:
            if not any(_rect_overlaps(cand.bbox, pb, pad=TEXT_GAP_MM) for pb in placed_boxes[side]):
                pick = cand
                break
        if pick is not None:
            chosen[i] = pick
            placed_boxes[side].append(pick.bbox)
        elif candidates[i] and orig_static_valid[i] and not movable[i].is_non_assembled:
            placed_boxes[side].append(orig_boxes[i])

    # Greedy only proves optimality if every unplaced assembled item had zero statically-valid candidates
    proven = all(
        (chosen[i] is not None) or movable[i].is_non_assembled or (len(candidates[i]) == 0)
        for i in range(n)
    )
    return chosen, proven, "GREEDY"


def place_silkscreen(
    pcb_path: Path,
    out_path: Path,
    assembly_drawing_only: bool = False,
    *,
    normalize_font: bool = False,
    min_height_mm: float = DEFAULT_NORM_HEIGHT_MM,
    min_stroke_mm: float = DEFAULT_NORM_STROKE_MM,
    font_face: str | None = None,
    fix_graphic_stroke: bool = False,
    solver: str = "cpsat",
    commit_feasible: bool = False,
    allow_proven_partial: bool = False,
    timeout_s: float = 15.0,
    max_passive_tether_mm: float = DEFAULT_MAX_PASSIVE_TETHER_MM,
    max_ic_tether_mm: float = DEFAULT_MAX_IC_TETHER_MM,
    body_overhang_margin_mm: float = DEFAULT_BODY_OVERHANG_MARGIN_MM,
    allow_reverse_silk_refs: str | set[str] | list[str] | tuple[str, ...] | None = None,
    nudge_board_legends: bool = False,
) -> tuple[int, dict[str, Any]]:
    if not pcb_path.is_file():
        return EXIT_VALIDATION_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": f"PCB not found: {pcb_path}"}

    before_bytes = pcb_path.read_bytes()
    before_sha256 = hashlib.sha256(before_bytes).hexdigest()
    text = before_bytes.decode("utf-8", errors="replace")
    roots = parse_sexpr_spans(text)
    pcb_node = next((r for r in roots if r.tag == "kicad_pcb"), None)
    if pcb_node is None:
        return EXIT_VALIDATION_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": "Missing (kicad_pcb ...) root"}

    norm_min_h = max(min_height_mm, MIN_FONT_HEIGHT_MM)
    norm_min_th = max(min_stroke_mm, MIN_FONT_STROKE_MM)

    scene = _extract_board_scene(
        pcb_node,
        min_gfx_stroke_mm=(norm_min_th if fix_graphic_stroke else 0.0),
        body_overhang_margin_mm=body_overhang_margin_mm,
    )
    if scene.outline is None:
        return EXIT_VALIDATION_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": "Missing Edge.Cuts outline"}
    bx0, by0, bx1, by1 = scene.outline
    items = scene.silk_items

    fp_by_idx: dict[int, FootprintInfo] = {
        fp.fp_idx: fp for side_fps in scene.footprints.values() for fp in side_fps
    }
    overhang_map = scene.overhang_obstacles or {"F": [], "B": []}

    font_face_info = _check_font_face(font_face)

    # Effective per-item font metrics (reflecting --normalize-font when requested, including gr_text)
    def _eff_metrics(it: SilkItem) -> tuple[float, float, float]:
        if normalize_font:
            return max(it.fw, norm_min_h), max(it.fh, norm_min_h), max(it.stroke, norm_min_th)
        return max(it.fw, MIN_FONT_HEIGHT_MM), max(it.fh, MIN_FONT_HEIGHT_MM), max(it.stroke, MIN_FONT_STROKE_MM)

    def _nudge_grid_offsets(max_rad: float, step: float, *, include_fine_rays: bool = False) -> list[tuple[float, float, float]]:
        lim = int(math.ceil(max_rad / step))
        offs: list[tuple[float, float, float]] = []
        seen_off: set[tuple[float, float]] = set()
        if include_fine_rays:
            ray_dirs = (
                (0.0, -1.0), (0.0, 1.0), (1.0, 0.0), (-1.0, 0.0),
                (0.70710678, -0.70710678), (-0.70710678, -0.70710678),
                (0.70710678, 0.70710678), (-0.70710678, 0.70710678),
            )
            for rad in (0.4, 0.8, 1.2, 1.6, 2.2, 3.0):
                for rdx, rdy in ray_dirs:
                    dx, dy = round(rdx * rad, 2), round(rdy * rad, 2)
                    if (dx, dy) not in seen_off:
                        seen_off.add((dx, dy))
                        offs.append((math.hypot(dx, dy), dx, dy))
        for ix in range(-lim, lim + 1):
            dx = round(ix * step, 2)
            for iy in range(-lim, lim + 1):
                dy = round(iy * step, 2)
                rad = math.hypot(dx, dy)
                if 0.25 <= rad <= max_rad + 1e-6 and (dx, dy) not in seen_off:
                    seen_off.add((dx, dy))
                    offs.append((rad, dx, dy))
        offs.sort()
        return offs

    legend_nudge_offsets = _nudge_grid_offsets(max_rad=6.5, step=0.5, include_fine_rays=True)
    board_legend_nudge_offsets = _nudge_grid_offsets(max_rad=BOARD_LEGEND_NUDGE_RADIUS_MM, step=0.15, include_fine_rays=False)

    # Treat board-level (gr_text ...) on F.SilkS/B.SilkS as hard obstacles by default;
    # when --nudge-board-legends is passed, allow colliding gr_text legends to nudge <= 1.5 mm.
    fixed_items: list[SilkItem] = []
    movable: list[SilkItem] = []
    all_gr_texts: set[str] = set()
    for it in items:
        if it.kind == "gr_text":
            all_gr_texts.add(it.text)
            if nudge_board_legends and it.at_node is not None:
                movable.append(it)
            else:
                fixed_items.append(it)
        elif it.at_node is None:
            fixed_items.append(it)
        else:
            movable.append(it)
    movable.sort(
        key=lambda x: (
            1 if (x.is_non_assembled or x.kind == "gr_text") else 0,
            x.priority,
            x.side,
            x.fp_ref,
            x.text,
            x.fp_idx,
        )
    )

    fixed_gr_texts: set[str] = {it.text for it in fixed_items if it.kind == "gr_text"}
    fixed_text_boxes: dict[str, list[tuple[str, tuple[float, float, float, float]]]] = {"F": [], "B": []}
    for fit in fixed_items:
        ffw, ffh, fth = _eff_metrics(fit)
        fbox = _text_bbox(fit.wx, fit.wy, fit.text, ffw, ffh, fth, fit.world_angle)
        fixed_text_boxes[fit.side].append((fit.fp_ref or fit.text, fbox))

    def _static_blockers(
        it: SilkItem,
        box: tuple[float, float, float, float],
        gfx_box: tuple[float, float, float, float] | None = None,
    ) -> list[str]:
        gb = gfx_box if gfx_box is not None else box
        cx_lbl = 0.5 * (box[0] + box[2])
        cy_lbl = 0.5 * (box[1] + box[3])
        blockers: list[str] = []
        if (
            box[0] < bx0 + EDGE_INSET_MM
            or box[2] > bx1 - EDGE_INSET_MM
            or box[1] < by0 + EDGE_INSET_MM
            or box[3] > by1 - EDGE_INSET_MM
        ):
            blockers.append("edge:Edge.Cuts")
        if it.is_ref and not it.is_non_assembled:
            fcx = 0.5 * (it.fp_bbox[0] + it.fp_bbox[2])
            fcy = 0.5 * (it.fp_bbox[1] + it.fp_bbox[3])
            tlim = _tether_limit_mm(it.fp_ref, it.fp_bbox, max_passive_tether_mm, max_ic_tether_mm)
            if math.hypot(cx_lbl - fcx, cy_lbl - fcy) > tlim + 1e-4:
                blockers.append(f"tether:{tlim:.2f}mm")
            if scene.has_isolation_domains:
                viol_moat, _, dom_lbl = _check_cross_moat(scene, fp_by_idx.get(it.fp_idx), it.fp_bbox, cx_lbl, cy_lbl)
                if viol_moat:
                    blockers.append(f"moat:{dom_lbl or 'GAP'}")
        for kb in scene.mask_keepouts[it.side]:
            if _rect_overlaps(box, kb.bbox):
                blockers.append(f"{kb.kind}:{kb.ref}")
        for hb in scene.hole_keepouts[it.side]:
            if _rect_overlaps(box, hb.bbox):
                blockers.append(f"{hb.kind}:{hb.ref}")
        for gobs in scene.silk_gfx_keepouts[it.side]:
            if _rect_overlaps(gb, gobs.bbox):
                blockers.append(f"silk_gfx:{gobs.ref}")
        for obs in scene.body_obstacles[it.side]:
            is_own = (obs.fp_idx == it.fp_idx) if (obs.fp_idx >= 0 and it.fp_idx >= 0) else (obs.ref == it.fp_ref)
            if is_own and not obs.blocks_own_label:
                continue
            if _rect_overlaps(box, obs.bbox):
                blockers.append(f"body:{obs.ref}")
        if it.is_ref and not it.is_non_assembled:
            for oobs in overhang_map.get(it.side, []):
                if _rect_overlaps(box, oobs.bbox):
                    blockers.append(f"overhang:{oobs.ref}")
        for zobs in scene.zone_keepouts[it.side]:
            if _rect_overlaps(box, zobs.bbox):
                blockers.append(f"keepout:{zobs.ref}")
        for fref, fbox in fixed_text_boxes[it.side]:
            if _rect_overlaps(box, fbox, pad=TEXT_GAP_MM):
                blockers.append(f"silk:{fref}")
        return blockers

    def _is_valid_static(
        it: SilkItem,
        box: tuple[float, float, float, float],
        gfx_box: tuple[float, float, float, float] | None = None,
    ) -> bool:
        gb = gfx_box if gfx_box is not None else box
        cx_lbl = 0.5 * (box[0] + box[2])
        cy_lbl = 0.5 * (box[1] + box[3])
        if (
            box[0] < bx0 + EDGE_INSET_MM
            or box[2] > bx1 - EDGE_INSET_MM
            or box[1] < by0 + EDGE_INSET_MM
            or box[3] > by1 - EDGE_INSET_MM
        ):
            return False
        if it.is_ref and not it.is_non_assembled:
            fcx = 0.5 * (it.fp_bbox[0] + it.fp_bbox[2])
            fcy = 0.5 * (it.fp_bbox[1] + it.fp_bbox[3])
            tlim = _tether_limit_mm(it.fp_ref, it.fp_bbox, max_passive_tether_mm, max_ic_tether_mm)
            if math.hypot(cx_lbl - fcx, cy_lbl - fcy) > tlim + 1e-4:
                return False
            if scene.has_isolation_domains:
                viol_moat, _, _ = _check_cross_moat(scene, fp_by_idx.get(it.fp_idx), it.fp_bbox, cx_lbl, cy_lbl)
                if viol_moat:
                    return False
        for kb in scene.mask_keepouts[it.side]:
            if _rect_overlaps(box, kb.bbox):
                return False
        for hb in scene.hole_keepouts[it.side]:
            if _rect_overlaps(box, hb.bbox):
                return False
        for gobs in scene.silk_gfx_keepouts[it.side]:
            if _rect_overlaps(gb, gobs.bbox):
                return False
        for obs in scene.body_obstacles[it.side]:
            is_own = (obs.fp_idx == it.fp_idx) if (obs.fp_idx >= 0 and it.fp_idx >= 0) else (obs.ref == it.fp_ref)
            if is_own and not obs.blocks_own_label:
                continue
            if _rect_overlaps(box, obs.bbox):
                return False
        if it.is_ref and not it.is_non_assembled:
            for oobs in overhang_map.get(it.side, []):
                if _rect_overlaps(box, oobs.bbox):
                    return False
        for zobs in scene.zone_keepouts[it.side]:
            if _rect_overlaps(box, zobs.bbox):
                return False
        for _, fbox in fixed_text_boxes[it.side]:
            if _rect_overlaps(box, fbox, pad=TEXT_GAP_MM):
                return False
        return True

    # Generate multi-ring × 8-direction × {0°, 90°} candidates for each movable item
    all_candidates: list[list[Candidate]] = []
    orig_boxes: list[tuple[float, float, float, float]] = []
    orig_static_valid: list[bool] = []
    for it in movable:
        fw, fh, th = _eff_metrics(it)
        norm_orig_ang = round(it.world_angle % 360.0, 1)
        orig_box = _text_bbox(it.wx, it.wy, it.text, fw, fh, th, it.world_angle)
        orig_gfx_box = _text_bbox_silk_gfx(it.wx, it.wy, it.text, fw, fh, th, it.world_angle)
        orig_boxes.append(orig_box)
        is_orig_valid = _is_valid_static(it, orig_box, orig_gfx_box)
        orig_static_valid.append(is_orig_valid)

        cands: list[Candidate] = []
        seen: set[tuple[float, float, float]] = set()
        fps_side = scene.footprints[it.side]

        # Board-level gr_text legend nudging (--nudge-board-legends): search within <= 1.5 mm radius
        if it.kind == "gr_text":
            pref_ang = norm_orig_ang if norm_orig_ang in (0.0, 90.0) else 0.0
            if norm_orig_ang in (0.0, 90.0) and is_orig_valid:
                key0 = (round(it.wx, 2), round(it.wy, 2), norm_orig_ang)
                seen.add(key0)
                cands.append(Candidate(it.wx, it.wy, norm_orig_ang, orig_box, 0.001, ring=0.0, is_original=True))
            cand_angs = (pref_ang, 90.0 if pref_ang == 0.0 else 0.0)
            nudge_cands: list[Candidate] = []
            for rad, dx, dy in board_legend_nudge_offsets:
                sx, sy = _snap(it.wx + dx), _snap(it.wy + dy)
                shift = math.hypot(sx - it.wx, sy - it.wy)
                if shift > BOARD_LEGEND_NUDGE_RADIUS_MM + 1e-6:
                    continue
                for ang in cand_angs:
                    key = (sx, sy, ang)
                    if key in seen:
                        continue
                    seen.add(key)
                    cbox = _text_bbox(sx, sy, it.text, fw, fh, th, ang)
                    cgbox = _text_bbox_silk_gfx(sx, sy, it.text, fw, fh, th, ang)
                    if not _is_valid_static(it, cbox, cgbox):
                        continue
                    ang_pen = ROTATION_PENALTY if ang != pref_ang else 0.0
                    nudge_cands.append(
                        Candidate(sx, sy, ang, cbox, 0.5 + shift + ang_pen, ring=round(shift, 2), is_original=False)
                    )
                if len(nudge_cands) >= 48:
                    break
            nudge_cands.sort(key=lambda c: (c.cost, c.ring, c.ang, c.cx, c.cy))
            cands.extend(nudge_cands[:32])
            all_candidates.append(cands)
            continue

        # Include current position as a candidate if it is already readable (0°/90°) and statically valid
        if norm_orig_ang in (0.0, 90.0) and is_orig_valid:
            cost0, ambig0 = _carbon_ambiguity_cost(it.wx, it.wy, norm_orig_ang, it, fps_side)
            # Tiny stickiness preference only when unambiguous so already-clean labels stay stable
            adj_cost = max(0.001, cost0 - (0.005 if ambig0 <= 1e-6 else 0.0))
            key0 = (round(it.wx, 2), round(it.wy, 2), norm_orig_ang)
            seen.add(key0)
            cands.append(Candidate(it.wx, it.wy, norm_orig_ang, orig_box, adj_cost, ring=0.0, is_original=True))

        tether_cap = (
            _tether_limit_mm(it.fp_ref, it.fp_bbox, max_passive_tether_mm, max_ic_tether_mm)
            if (it.is_ref and not it.is_non_assembled)
            else float("inf")
        )
        fcx_it = 0.5 * (it.fp_bbox[0] + it.fp_bbox[2])
        fcy_it = 0.5 * (it.fp_bbox[1] + it.fp_bbox[3])

        for ring in CANDIDATE_RINGS_MM:
            for ang in (0.0, 90.0):
                tb0 = _text_bbox(0.0, 0.0, it.text, fw, fh, th, ang)
                tw = 0.5 * (tb0[2] - tb0[0])
                th_box = 0.5 * (tb0[3] - tb0[1])
                for cx, cy in _compass_points(it.fp_bbox, tw, th_box, ring):
                    sx, sy = _snap(cx), _snap(cy)
                    if math.hypot(sx - fcx_it, sy - fcy_it) > tether_cap + 1e-4:
                        continue
                    key = (sx, sy, ang)
                    if key in seen:
                        continue
                    seen.add(key)
                    cbox = _text_bbox(sx, sy, it.text, fw, fh, th, ang)
                    cgbox = _text_bbox_silk_gfx(sx, sy, it.text, fw, fh, th, ang)
                    if not _is_valid_static(it, cbox, cgbox):
                        continue
                    cost, _ = _carbon_ambiguity_cost(sx, sy, ang, it, fps_side)
                    cands.append(Candidate(sx, sy, ang, cbox, cost, ring=ring, is_original=False))

        # External-legend local nudge & extended-perimeter fallback (strictly bounded by tether_cap):
        if (not is_orig_valid) and len(cands) < 3 and _point_to_rect_dist(it.wx, it.wy, it.fp_bbox) > 0.5:
            extra_cands: list[Candidate] = []
            pref_angs = (norm_orig_ang, 90.0 if norm_orig_ang == 0.0 else 0.0) if norm_orig_ang in (0.0, 90.0) else (0.0, 90.0)
            for ring in (1.8, 2.5, 3.5):
                for ang in pref_angs:
                    tb0 = _text_bbox(0.0, 0.0, it.text, fw, fh, th, ang)
                    tw = 0.5 * (tb0[2] - tb0[0])
                    th_box = 0.5 * (tb0[3] - tb0[1])
                    for cx, cy in _compass_points(it.fp_bbox, tw, th_box, ring):
                        sx, sy = _snap(cx), _snap(cy)
                        if math.hypot(sx - fcx_it, sy - fcy_it) > tether_cap + 1e-4:
                            continue
                        key = (sx, sy, ang)
                        if key in seen:
                            continue
                        seen.add(key)
                        cbox = _text_bbox(sx, sy, it.text, fw, fh, th, ang)
                        cgbox = _text_bbox_silk_gfx(sx, sy, it.text, fw, fh, th, ang)
                        if not _is_valid_static(it, cbox, cgbox):
                            continue
                        cost, _ = _carbon_ambiguity_cost(sx, sy, ang, it, fps_side)
                        extra_cands.append(Candidate(sx, sy, ang, cbox, cost + 2.0 + 0.5 * ring, ring=ring, is_original=False))
            for rad, dx, dy in legend_nudge_offsets:
                sx, sy = _snap(it.wx + dx), _snap(it.wy + dy)
                if math.hypot(sx - fcx_it, sy - fcy_it) > tether_cap + 1e-4:
                    continue
                for ang in pref_angs:
                    key = (sx, sy, ang)
                    if key in seen:
                        continue
                    seen.add(key)
                    cbox = _text_bbox(sx, sy, it.text, fw, fh, th, ang)
                    cgbox = _text_bbox_silk_gfx(sx, sy, it.text, fw, fh, th, ang)
                    if not _is_valid_static(it, cbox, cgbox):
                        continue
                    cost, _ = _carbon_ambiguity_cost(sx, sy, ang, it, fps_side)
                    extra_cands.append(Candidate(sx, sy, ang, cbox, cost + 2.0 + 0.6 * rad, ring=round(rad, 2), is_original=False))
                if len(extra_cands) >= 48:
                    break
            extra_cands.sort(key=lambda c: (c.cost, c.ring, c.ang, c.cx, c.cy))
            cands.extend(extra_cands[:24])

        all_candidates.append(cands)

    # Solve global assignment
    solver_used = solver
    solver_fallback: str | None = None
    if solver == "cpsat" and _HAS_ORTOOLS:
        chosen, solver_proven_optimal, solver_status = _solve_cpsat(
            movable, all_candidates, orig_boxes, orig_static_valid, timeout_s=timeout_s
        )
    else:
        if solver == "cpsat" and not _HAS_ORTOOLS:
            solver_used = "greedy"
            solver_fallback = "ortools not available; fell back to greedy solver"
        chosen, solver_proven_optimal, solver_status = _solve_greedy(
            movable, all_candidates, orig_boxes, orig_static_valid
        )

    # Collect span replacements for positions, fonts, and silkscreen graphics
    replacements: list[tuple[int, int, str]] = []
    moved = 0
    committed_refs: list[str] = []
    unresolved_indices: list[int] = []
    non_assembled_retired_refs: list[str] = []
    nudged_board_legends: list[dict[str, Any]] = []
    retired_nodes: set[int] = set()
    committed_boxes_by_side: dict[str, list[tuple[str, tuple[float, float, float, float]]]] = {"F": [], "B": []}

    for i, it in enumerate(movable):
        pick = chosen[i]
        ref_label = it.fp_ref or it.text
        if pick is None:
            if it.kind == "gr_text":
                # Pre-existing gr_text that couldn't be nudged cleanly stays untouched as an advisory
                fixed_gr_texts.add(it.text)
                continue
            if it.is_non_assembled:
                # Non-assembled mechanical footprints (H1..H4, MH*, FID*) are never mandatory SilkS RefDes:
                # retire unplaceable mechanical RefDes cleanly to F.Fab/B.Fab so they cause zero collisions.
                ret_rep = _retire_to_fab_replacement(it)
                if ret_rep is not None:
                    replacements.append(ret_rep)
                    retired_nodes.add(id(it.node))
                non_assembled_retired_refs.append(ref_label)
                continue
            unresolved_indices.append(i)
            continue
        if it.kind != "gr_text":
            committed_refs.append(ref_label)
        committed_boxes_by_side[it.side].append((ref_label, pick.bbox))
        if not pick.is_original and it.at_node is not None:
            if it.kind == "gr_text":
                new_at = f"(at {pick.cx:.2f} {pick.cy:.2f} {int(pick.ang)})"
                nudged_board_legends.append(
                    {
                        "text": it.text,
                        "side": it.side,
                        "from_xy_mm": [round(it.wx, 2), round(it.wy, 2)],
                        "to_xy_mm": [round(pick.cx, 2), round(pick.cy, 2)],
                        "angle_deg": int(pick.ang),
                        "shift_mm": round(math.hypot(pick.cx - it.wx, pick.cy - it.wy), 3),
                    }
                )
            else:
                lx, ly = _inv_rot_pt(pick.cx - it.fp_x, pick.cy - it.fp_y, it.fp_angle)
                new_at = f"(at {lx:.2f} {ly:.2f} {int(pick.ang)})"
            replacements.append((it.at_node.start, it.at_node.end, new_at))
            moved += 1

    # Auto font normalization for BOTH footprint RefDes/text AND board-level (gr_text ...) (skip nodes retired to Fab)
    fonts_normalized_count = 0
    gr_text_fonts_normalized_count = 0
    if normalize_font:
        for it in items:
            if id(it.node) in retired_nodes:
                continue
            frep = _build_font_replacement(text, it, norm_min_h, norm_min_th, font_face)
            if frep is not None:
                replacements.append(frep)
                fonts_normalized_count += 1
                if it.kind == "gr_text":
                    gr_text_fonts_normalized_count += 1

    # Library graphic stroke widening (preserving Pin-1 markers)
    graphic_strokes_widened = 0
    pin1_markers_preserved = 0
    if fix_graphic_stroke:
        gfx_reps, graphic_strokes_widened, pin1_markers_preserved = _collect_graphic_stroke_fixes(pcb_node, min_stroke_mm)
        replacements.extend(gfx_reps)

    # Build rich unplaceable_details for unresolved assembled RefDes items
    unplaceable: list[dict[str, Any]] = []
    unplaceable_details: list[dict[str, Any]] = []
    unresolved_refs: list[str] = []
    unresolved_texts: set[str] = set()
    contains_polarized_or_ic = False

    for idx in unresolved_indices:
        it = movable[idx]
        ref_label = it.fp_ref or it.text
        unresolved_refs.append(ref_label)
        unresolved_texts.add(it.text)
        if it.is_polarized_or_ic:
            contains_polarized_or_ic = True

        fw, fh, th = _eff_metrics(it)
        blockers: set[str] = set()
        for ring in CANDIDATE_RINGS_MM:
            for ang in (0.0, 90.0):
                tb0 = _text_bbox(0.0, 0.0, it.text, fw, fh, th, ang)
                tw = 0.5 * (tb0[2] - tb0[0])
                th_box = 0.5 * (tb0[3] - tb0[1])
                for cx, cy in _compass_points(it.fp_bbox, tw, th_box, ring):
                    sx, sy = _snap(cx), _snap(cy)
                    cbox = _text_bbox(sx, sy, it.text, fw, fh, th, ang)
                    b_list = _static_blockers(it, cbox)
                    if b_list:
                        blockers.update(b_list)
                    else:
                        for cref, crbox in committed_boxes_by_side[it.side]:
                            if _rect_overlaps(cbox, crbox, pad=TEXT_GAP_MM):
                                blockers.add(f"silk:{cref}")
                        for other_idx in unresolved_indices:
                            if other_idx != idx and movable[other_idx].side == it.side:
                                if _rect_overlaps(cbox, orig_boxes[other_idx], pad=TEXT_GAP_MM):
                                    blockers.add(f"silk:{movable[other_idx].fp_ref or movable[other_idx].text}")

        # Diagnostic search for nearest valid point outside primary rings
        nearest_xy: list[float] | None = None
        best_dist = float("inf")
        other_unres_boxes = [
            orig_boxes[oi] for oi in unresolved_indices if oi != idx and movable[oi].side == it.side
        ]
        for ring in DIAGNOSTIC_RINGS_MM:
            for ang in (0.0, 90.0):
                tb0 = _text_bbox(0.0, 0.0, it.text, fw, fh, th, ang)
                tw = 0.5 * (tb0[2] - tb0[0])
                th_box = 0.5 * (tb0[3] - tb0[1])
                for cx, cy in _compass_points(it.fp_bbox, tw, th_box, ring):
                    sx, sy = _snap(cx), _snap(cy)
                    cbox = _text_bbox(sx, sy, it.text, fw, fh, th, ang)
                    if not _is_valid_static(it, cbox):
                        continue
                    if any(_rect_overlaps(cbox, crbox, pad=TEXT_GAP_MM) for _, crbox in committed_boxes_by_side[it.side]):
                        continue
                    if any(_rect_overlaps(cbox, ob, pad=TEXT_GAP_MM) for ob in other_unres_boxes):
                        continue
                    d = _point_to_rect_dist(sx, sy, it.fp_bbox)
                    if d < best_dist:
                        best_dist = d
                        nearest_xy = [round(sx, 2), round(sy, 2)]
            if nearest_xy is not None:
                break

        unplaceable.append({"ref": ref_label, "text": it.text, "side": it.side})
        unplaceable_details.append(
            {
                "ref": ref_label,
                "text": it.text,
                "side": it.side,
                "blocking_items": sorted(blockers),
                "nearest_valid_xy_mm": nearest_xy,
                "search_radius_mm": max(CANDIDATE_RINGS_MM),
            }
        )

    committed_refs_sorted = sorted(committed_refs)
    unresolved_refs_sorted = sorted(unresolved_refs)
    non_assembled_retired_sorted = sorted(non_assembled_retired_refs)
    unresolved_set = set(unresolved_refs_sorted)
    committed_set = set(committed_refs_sorted)
    total_mandatory_movable = sum(1 for it in movable if (not it.is_non_assembled and it.kind != "gr_text"))
    total_movable = total_mandatory_movable if total_mandatory_movable > 0 else len(movable)
    unresolved_ratio = round(len(unresolved_refs_sorted) / max(1, total_movable), 4)

    new_text = _apply_replacements(text, replacements)

    # Atomic write via temporary file in destination directory
    out_path.parent.mkdir(parents=True, exist_ok=True)
    had_existing = out_path.exists()
    orig_mode = out_path.stat().st_mode if had_existing else None
    fd, tmp_name = tempfile.mkstemp(prefix=".silk_tmp_", suffix=".kicad_pcb", dir=str(out_path.parent))
    committed = False
    rolled_back = False
    partial_exception_granted = False
    gr_text_advisory_pass = False
    retired_proven_partial_refs: list[str] = []
    gr_text_advisories: list[dict[str, Any]] = []
    committed_static_violations: list[dict[str, Any]] = []
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(new_text)
        rc_audit, audit_res = audit_silkscreen(
            Path(tmp_name),
            assembly_drawing_only=assembly_drawing_only,
            max_passive_tether_mm=max_passive_tether_mm,
            max_ic_tether_mm=max_ic_tether_mm,
            body_overhang_margin_mm=body_overhang_margin_mm,
            allow_reverse_silk_refs=allow_reverse_silk_refs,
        )

        # Classify remaining violations into:
        #   1. pre-existing immovable gr_text advisories (ref == "BOARD")
        #   2. unresolved RefDes collisions
        #   3. non-unresolved RefDes/coverage/fab-min/association violations
        #   4. committed_refs static collisions (guard for --commit-feasible safety)
        non_unresolved_violations: list[dict[str, Any]] = []
        for v in audit_res.get("violations", []):
            code = v.get("code", "")
            if code in (
                "SILK_BELOW_FAB_MIN",
                "SILK_REFDES_STRIPPED",
                "SILK_MISSING_ALL_LABELS",
                "SILK_PIN1_MARKER_MISSING",
                "SILK_OPPOSITE_MOUNT_SIDE",
                "SILK_FUNCTIONAL_LEGEND_MISPLACED",
                "SILK_NEIGHBOR_ORDER_SWAPPED",
            ):
                non_unresolved_violations.append(v)
                continue
            if code == "SILK_TEXT_OVERLAP":
                ra = v.get("ref_a", "")
                rb = v.get("ref_b", "")
                ta = v.get("text_a", "")
                tb = v.get("text_b", "")
                if ra == "BOARD" and rb == "BOARD" and ta in fixed_gr_texts and tb in fixed_gr_texts:
                    gr_text_advisories.append(v)
                    continue
                if (ra in committed_set and rb in committed_set) or (
                    (ra in committed_set and rb == "BOARD") or (rb in committed_set and ra == "BOARD")
                ):
                    committed_static_violations.append(v)
                if (ra not in unresolved_set and ta not in unresolved_texts) and (
                    rb not in unresolved_set and tb not in unresolved_texts
                ):
                    non_unresolved_violations.append(v)
            else:
                v_ref = v.get("ref", "")
                v_txt = v.get("text", "")
                if v_ref == "BOARD" and v_txt in fixed_gr_texts:
                    gr_text_advisories.append(v)
                    continue
                if v_ref in committed_set:
                    committed_static_violations.append(v)
                if v_ref not in unresolved_set and v_txt not in unresolved_texts:
                    non_unresolved_violations.append(v)

        eligible_for_partial_exception = bool(
            len(unresolved_refs_sorted) > 0
            and unresolved_ratio <= PARTIAL_EXCEPTION_MAX_RATIO + 1e-9
            and not contains_polarized_or_ic
            and solver_proven_optimal
            and len(non_unresolved_violations) == 0
        )

        # When 100% of RefDes are cleanly placed and only pre-existing immovable gr_text advisories remain
        only_gr_text_advisories = bool(
            len(unresolved_refs_sorted) == 0
            and len(non_unresolved_violations) == 0
            and len(gr_text_advisories) > 0
        )

        should_commit = False
        if rc_audit == EXIT_PASS:
            should_commit = True
        elif allow_proven_partial and eligible_for_partial_exception:
            # Retire proven-unplaceable non-IC/non-polarized passive RefDes (<= 10%) cleanly to F.Fab/B.Fab
            # so the committed SilkS layer has zero via overlaps and zero KiCad silk_overlap DRC violations!
            partial_reps = list(replacements)
            for idx in unresolved_indices:
                it = movable[idx]
                ret_rep = _retire_to_fab_replacement(it)
                if ret_rep is not None:
                    partial_reps.append(ret_rep)
                    retired_proven_partial_refs.append(it.fp_ref or it.text)
            retired_proven_partial_refs.sort()
            if retired_proven_partial_refs:
                retired_text = _apply_replacements(text, partial_reps)
                Path(tmp_name).write_text(retired_text, encoding="utf-8")
                rc_ret_audit, ret_audit_res = audit_silkscreen(
                    Path(tmp_name),
                    assembly_drawing_only=assembly_drawing_only,
                    max_passive_tether_mm=max_passive_tether_mm,
                    max_ic_tether_mm=max_ic_tether_mm,
                    body_overhang_margin_mm=body_overhang_margin_mm,
                    allow_reverse_silk_refs=allow_reverse_silk_refs,
                    min_coverage_ratio=max(0.0, 1.0 - PARTIAL_EXCEPTION_MAX_RATIO - 1e-6),
                )
                # Verify retirement introduced zero RefDes/coverage violations
                ret_non_gr_violations = [
                    v
                    for v in ret_audit_res.get("violations", [])
                    if not (
                        v.get("code") not in (
                            "SILK_BELOW_FAB_MIN",
                            "SILK_REFDES_STRIPPED",
                            "SILK_MISSING_ALL_LABELS",
                            "SILK_PIN1_MARKER_MISSING",
                            "SILK_OPPOSITE_MOUNT_SIDE",
                        )
                        and (
                            (v.get("code") != "SILK_TEXT_OVERLAP" and v.get("ref") == "BOARD" and v.get("text") in fixed_gr_texts)
                            or (
                                v.get("code") == "SILK_TEXT_OVERLAP"
                                and v.get("ref_a") == "BOARD"
                                and v.get("ref_b") == "BOARD"
                                and v.get("text_a") in fixed_gr_texts
                                and v.get("text_b") in fixed_gr_texts
                            )
                        )
                    )
                ]
                if len(ret_non_gr_violations) == 0:
                    audit_res = ret_audit_res
                    rc_audit = rc_ret_audit
                    should_commit = True
                    partial_exception_granted = True
                else:
                    # Fallback if retirement violated coverage (should never happen at <= 10%)
                    Path(tmp_name).write_text(new_text, encoding="utf-8")
                    retired_proven_partial_refs.clear()
            else:
                should_commit = True
                partial_exception_granted = True
        elif allow_proven_partial and only_gr_text_advisories:
            should_commit = True
            gr_text_advisory_pass = True
        elif (
            commit_feasible
            and len(committed_static_violations) == 0
            and (
                len(committed_refs_sorted) > 0
                or fonts_normalized_count > 0
                or graphic_strokes_widened > 0
                or len(non_assembled_retired_sorted) > 0
                or len(nudged_board_legends) > 0
            )
        ):
            # Partial feasible commit: verified zero new static collisions on committed_refs
            should_commit = True

        if should_commit:
            if orig_mode is not None:
                os.chmod(tmp_name, orig_mode)
            os.replace(tmp_name, out_path)
            committed = True
        else:
            # P0-9: Never overwrite existing PCB when strict post-placement audit fails — roll back cleanly!
            rolled_back = True
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)

    after_sha256 = hashlib.sha256(out_path.read_bytes()).hexdigest() if out_path.is_file() else before_sha256

    if partial_exception_granted:
        warn_entry = {
            "code": "SILK_PARTIAL_PROVEN_UNPLACEABLE",
            "unresolved_refs": unresolved_refs_sorted,
            "retired_to_fab_refs": retired_proven_partial_refs,
            "unresolved_ratio": unresolved_ratio,
            "detail": (
                f"Partial silkscreen exception granted: {len(unresolved_refs_sorted)}/{total_movable} "
                f"({unresolved_ratio:.1%} <= 10.0%) non-polarized passive RefDes proven unplaceable within "
                f"{max(CANDIDATE_RINGS_MM):.2f} mm search radius (retired to Fab layer); "
                f"{len(committed_refs_sorted)}/{total_movable} committed cleanly."
            ),
        }
        audit_res.setdefault("warnings", []).append(warn_entry)
        if gr_text_advisories:
            audit_res["warnings"].append(
                {
                    "code": "SILK_GR_TEXT_PREEXISTING_ADVISORY",
                    "count": len(gr_text_advisories),
                    "detail": f"{len(gr_text_advisories)} pre-existing immovable gr_text advisory(ies) separated from RefDes certificate.",
                }
            )
        audit_res["warning_count"] = len(audit_res["warnings"])
        rc_final = EXIT_PASS
        final_status = "PASS"
    elif gr_text_advisory_pass:
        audit_res.setdefault("warnings", []).append(
            {
                "code": "SILK_GR_TEXT_PREEXISTING_ADVISORY",
                "count": len(gr_text_advisories),
                "detail": (
                    f"100% of RefDes committed cleanly; {len(gr_text_advisories)} pre-existing immovable gr_text "
                    "advisory(ies) separated from RefDes certificate."
                ),
            }
        )
        audit_res["warning_count"] = len(audit_res["warnings"])
        rc_final = EXIT_PASS
        final_status = "PASS"
    else:
        rc_final = rc_audit
        final_status = audit_res["status"]

    proven_unplaceable_certificate = {
        "pcb_sha256": after_sha256,
        "unresolved_count": len(unresolved_refs_sorted),
        "total_refdes_count": total_movable,
        "unresolved_ratio": unresolved_ratio,
        "contains_polarized_or_ic": contains_polarized_or_ic,
        "solver_proven_optimal": solver_proven_optimal,
        "eligible_for_partial_exception": eligible_for_partial_exception,
        "gr_text_advisory_count": len(gr_text_advisories),
    }

    audit_res["pcb"] = str(out_path)
    result: dict[str, Any] = {
        "status": final_status,
        "output_pcb": str(out_path),
        "committed": committed,
        "rolled_back": rolled_back,
        "solver": solver_used,
        "solver_status": solver_status,
        "moved_count": moved,
        "committed_refs": committed_refs_sorted,
        "unresolved_refs": unresolved_refs_sorted,
        "non_assembled_retired_refs": non_assembled_retired_sorted,
        "retired_to_fab_refs": retired_proven_partial_refs,
        "gr_text_advisories": gr_text_advisories,
        "committed_static_violation_count": len(committed_static_violations),
        "unplaceable": unplaceable,
        "unplaceable_details": unplaceable_details,
        "before_sha256": before_sha256,
        "after_sha256": after_sha256,
        "fonts_normalized_count": fonts_normalized_count,
        "gr_text_fonts_normalized_count": gr_text_fonts_normalized_count,
        "nudged_board_legends_count": len(nudged_board_legends),
        "nudged_board_legends": nudged_board_legends,
        "graphic_strokes_widened": graphic_strokes_widened,
        "pin1_markers_preserved": pin1_markers_preserved,
        "font_face": font_face_info,
        "proven_unplaceable_certificate": proven_unplaceable_certificate,
        "silk_coverage": audit_res.get("silk_coverage"),
        "refdes_distance_summary": audit_res.get("refdes_distance_summary"),
        "silk_association": audit_res.get("silk_association"),
        "relaxations": audit_res.get("relaxations", []),
        "post_place_audit": audit_res,
    }
    if solver_fallback:
        result["solver_fallback"] = solver_fallback
    return rc_final, result


def _load_board_transaction_cls():
    """Lazily load shared `BoardTransaction` from `core/pcbkit/transaction.py`."""
    try:
        from pcbkit.transaction import BoardTransaction  # type: ignore

        return BoardTransaction
    except ImportError:
        xdg = os.environ.get("XDG_DATA_HOME", "").strip()
        xdg_home = Path(xdg).expanduser() if xdg else (Path.home() / ".local" / "share")
        candidates = [
            Path(os.environ["PCBX_CORE_DIR"]).expanduser() if os.environ.get("PCBX_CORE_DIR") else None,
            Path(__file__).resolve().parents[3] / "core",
            xdg_home / "pcb-agent-skills" / "core",
        ]
        for core_dir in candidates:
            if core_dir and (core_dir / "pcbkit" / "transaction.py").is_file():
                s_core = str(core_dir.resolve())
                if s_core not in sys.path:
                    sys.path.insert(0, s_core)
                break
        try:
            from pcbkit.transaction import BoardTransaction  # type: ignore

            return BoardTransaction
        except ImportError:
            return None


def _escape_sexpr_str(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"')


def _classify_relative_side(
    cx: float,
    cy: float,
    fp_bbox: tuple[float, float, float, float],
) -> str:
    fbx0, fby0, fbx1, fby1 = fp_bbox
    fcx = 0.5 * (fbx0 + fbx1)
    fcy = 0.5 * (fby0 + fby1)
    if cy < fby0 - 1e-4:
        if cx < fbx0 - 1e-4 and (fbx0 - cx) > (fby0 - cy):
            return "left"
        if cx > fbx1 + 1e-4 and (cx - fbx1) > (fby0 - cy):
            return "right"
        return "top"
    if cy > fby1 + 1e-4:
        if cx < fbx0 - 1e-4 and (fbx0 - cx) > (cy - fby1):
            return "left"
        if cx > fbx1 + 1e-4 and (cx - fbx1) > (cy - fby1):
            return "right"
        return "bottom"
    if cx < fbx0 - 1e-4:
        return "left"
    if cx > fbx1 + 1e-4:
        return "right"
    dx = cx - fcx
    dy = cy - fcy
    if abs(dx) >= abs(dy):
        return "right" if dx >= 0 else "left"
    return "bottom" if dy >= 0 else "top"


def place_board_legend(
    pcb_path: Path,
    anchor: str,
    legend_text: str,
    *,
    side: str = "outboard",
    font_size_mm: float = DEFAULT_LEGEND_FONT_SIZE_MM,
    min_stroke_mm: float = DEFAULT_NORM_STROKE_MM,
    out_path: Path | None = None,
    dry_run: bool = False,
    body_overhang_margin_mm: float = DEFAULT_BODY_OVERHANG_MARGIN_MM,
) -> tuple[int, dict[str, Any]]:
    """Deterministically find the closest collision-free position near `anchor` footprint using the
    exact same pad/via/courtyard/body/overhang/RefDes obstacle map, and insert/update `(gr_text ...)`
    atomically inside `BoardTransaction`."""
    if not pcb_path.is_file():
        return EXIT_VALIDATION_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": f"PCB not found: {pcb_path}"}
    anchor_clean = (anchor or "").strip()
    text_clean = (legend_text or "").strip()
    if not anchor_clean:
        return EXIT_VALIDATION_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": "--anchor is required with --place-legend"}
    if not text_clean:
        return EXIT_VALIDATION_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": "--text is required with --place-legend"}

    side_req = (side or "outboard").strip().lower()
    if side_req not in ("outboard", "top", "bottom", "left", "right", "auto"):
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "error": f"Unsupported --side '{side}'; expected outboard|top|bottom|left|right|auto.",
        }

    eff_font = max(float(font_size_mm), MIN_FONT_HEIGHT_MM)
    eff_stroke = max(float(min_stroke_mm), MIN_FONT_STROKE_MM, round(eff_font * 0.15, 2))
    target_out = out_path or pcb_path
    in_place = target_out.resolve() == pcb_path.resolve()

    before_bytes = pcb_path.read_bytes()
    before_sha256 = hashlib.sha256(before_bytes).hexdigest()
    raw_text = before_bytes.decode("utf-8", errors="replace")
    roots = parse_sexpr_spans(raw_text)
    pcb_node = next((r for r in roots if r.tag == "kicad_pcb"), None)
    if pcb_node is None:
        return EXIT_VALIDATION_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": "Missing (kicad_pcb ...) root"}

    scene = _extract_board_scene(pcb_node, body_overhang_margin_mm=body_overhang_margin_mm)
    if scene.outline is None:
        return EXIT_VALIDATION_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": "Missing Edge.Cuts outline"}
    bx0, by0, bx1, by1 = scene.outline

    all_fps = [fp for fl in scene.footprints.values() for fp in fl]
    anchor_fp = next((fp for fp in all_fps if fp.ref == anchor_clean), None)
    if anchor_fp is None:
        anchor_fp = next((fp for fp in all_fps if fp.ref.upper() == anchor_clean.upper()), None)
    if anchor_fp is None:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "code": "SILK_ANCHOR_NOT_FOUND",
            "error": f"Anchor footprint '{anchor_clean}' not found in {pcb_path}.",
        }

    silk_side = anchor_fp.side
    silk_layer = "F.SilkS" if silk_side == "F" else "B.SilkS"
    anchor_box = anchor_fp.body_box if anchor_fp.body_box is not None else anchor_fp.bbox
    overhang_map = scene.overhang_obstacles or {"F": [], "B": []}

    # Locate an existing matching gr_text on the same silk layer near the anchor (if updating in-place)
    matching_gr = [
        it
        for it in scene.silk_items
        if it.kind == "gr_text" and it.side == silk_side and it.text.strip() == text_clean
    ]
    existing_gr: SilkItem | None = None
    if len(matching_gr) == 1:
        existing_gr = matching_gr[0]
    elif len(matching_gr) > 1:
        matching_gr.sort(key=lambda it: (_point_to_rect_dist(it.wx, it.wy, anchor_box), it.node.start))
        if _point_to_rect_dist(matching_gr[0].wx, matching_gr[0].wy, anchor_box) <= 15.0:
            existing_gr = matching_gr[0]

    # Collect all existing visible silkscreen boxes on the same side EXCEPT the gr_text being updated
    existing_silk_boxes: list[tuple[float, float, float, float]] = []
    for it in scene.silk_items:
        if it.side != silk_side:
            continue
        if existing_gr is not None and it.node is existing_gr.node:
            continue
        existing_silk_boxes.append(_text_bbox(it.wx, it.wy, it.text, it.fw, it.fh, it.stroke, it.world_angle))

    # Determine preferred direction for 'outboard'
    d_edges = {
        "top": anchor_box[1] - by0,
        "bottom": by1 - anchor_box[3],
        "left": anchor_box[0] - bx0,
        "right": bx1 - anchor_box[2],
    }
    outboard_dir = min(d_edges.items(), key=lambda kv: (kv[1], kv[0]))[0]
    pref_dir = outboard_dir if side_req == "outboard" else (None if side_req == "auto" else side_req)
    opposite_dir_map = {"top": "bottom", "bottom": "top", "left": "right", "right": "left"}

    def _side_penalty(rel_side: str) -> float:
        if pref_dir is None:
            return 0.0
        if rel_side == pref_dir:
            return 0.0
        if rel_side == opposite_dir_map.get(pref_dir):
            return 3.0
        return 1.2

    def _is_legend_valid(
        box: tuple[float, float, float, float],
        gfx_box: tuple[float, float, float, float],
    ) -> bool:
        if (
            box[0] < bx0 + EDGE_INSET_MM
            or box[2] > bx1 - EDGE_INSET_MM
            or box[1] < by0 + EDGE_INSET_MM
            or box[3] > by1 - EDGE_INSET_MM
        ):
            return False
        for kb in scene.mask_keepouts[silk_side]:
            if _rect_overlaps(box, kb.bbox):
                return False
        for hb in scene.hole_keepouts[silk_side]:
            if _rect_overlaps(box, hb.bbox):
                return False
        for gobs in scene.silk_gfx_keepouts[silk_side]:
            if _rect_overlaps(gfx_box, gobs.bbox):
                return False
        for obs in scene.body_obstacles[silk_side]:
            if _rect_overlaps(box, obs.bbox):
                return False
        for oobs in overhang_map.get(silk_side, []):
            if _rect_overlaps(box, oobs.bbox):
                return False
        for zobs in scene.zone_keepouts[silk_side]:
            if _rect_overlaps(box, zobs.bbox):
                return False
        for sbox in existing_silk_boxes:
            if _rect_overlaps(box, sbox, pad=TEXT_GAP_MM):
                return False
        return True

    # Generate deterministic collision-free candidates around anchor footprint
    search_box = (
        anchor_box[0] - (body_overhang_margin_mm if anchor_fp.is_tall_overhang else 0.0),
        anchor_box[1] - (body_overhang_margin_mm if anchor_fp.is_tall_overhang else 0.0),
        anchor_box[2] + (body_overhang_margin_mm if anchor_fp.is_tall_overhang else 0.0),
        anchor_box[3] + (body_overhang_margin_mm if anchor_fp.is_tall_overhang else 0.0),
    )
    rings = (0.25, 0.50, 0.85, 1.25, 1.75, 2.35, 3.00, 3.80, 4.70, 5.80, 7.00)
    seen_keys: set[tuple[float, float, float]] = set()
    best_pick: tuple[float, float, float, float, float, str] | None = None

    for ring in rings:
        for ang in (0.0, 90.0):
            tb0 = _text_bbox(0.0, 0.0, text_clean, eff_font, eff_font, eff_stroke, ang)
            tw = 0.5 * (tb0[2] - tb0[0])
            th_box = 0.5 * (tb0[3] - tb0[1])
            pts = list(_compass_points(search_box, tw, th_box, ring))
            # Extra fine perimeter samples along long sides
            fcx = 0.5 * (search_box[0] + search_box[2])
            fcy = 0.5 * (search_box[1] + search_box[3])
            for frac in (-0.45, -0.15, 0.15, 0.45):
                pts.append((fcx + frac * (search_box[2] - search_box[0]), search_box[1] - th_box - ring))
                pts.append((fcx + frac * (search_box[2] - search_box[0]), search_box[3] + th_box + ring))
                pts.append((search_box[0] - tw - ring, fcy + frac * (search_box[3] - search_box[1])))
                pts.append((search_box[2] + tw + ring, fcy + frac * (search_box[3] - search_box[1])))

            for cx, cy in pts:
                sx, sy = _snap(cx), _snap(cy)
                key = (sx, sy, ang)
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                dist = _point_to_rect_dist(sx, sy, anchor_fp.bbox)
                if dist > CONNECTOR_LEGEND_MAX_DIST_MM + 1e-4:
                    continue
                cbox = _text_bbox(sx, sy, text_clean, eff_font, eff_font, eff_stroke, ang)
                cgbox = _text_bbox_silk_gfx(sx, sy, text_clean, eff_font, eff_font, eff_stroke, ang)
                if not _is_legend_valid(cbox, cgbox):
                    continue
                rel_side = _classify_relative_side(sx, sy, anchor_box)
                score = dist + _side_penalty(rel_side) + (ROTATION_PENALTY if ang == 90.0 else 0.0)
                cand_tuple = (score, dist, ang, sx, sy, rel_side)
                if best_pick is None or cand_tuple < best_pick:
                    best_pick = cand_tuple

    if best_pick is None:
        return EXIT_DESIGN_VIOLATION, {
            "status": "DESIGN_VIOLATION",
            "code": "SILK_LEGEND_UNPLACEABLE",
            "pcb": str(pcb_path),
            "anchor": anchor_fp.ref,
            "text": text_clean,
            "layer": silk_layer,
            "side_requested": side_req,
            "committed": False,
            "before_sha256": before_sha256,
            "after_sha256": before_sha256,
            "violations": [
                {
                    "code": "SILK_LEGEND_UNPLACEABLE",
                    "severity": "error",
                    "ref": anchor_fp.ref,
                    "text": text_clean,
                    "side": silk_side,
                    "detail": (
                        f"No collision-free position found for legend '{text_clean}' near {anchor_fp.ref} "
                        f"on {silk_layer} within {CONNECTOR_LEGEND_MAX_DIST_MM:.1f} mm."
                    ),
                }
            ],
            "warnings": [],
        }

    _, dist_mm, best_ang, best_x, best_y, placed_side = best_pick

    # Preserve UUID when updating an existing gr_text; otherwise derive deterministic UUIDv5
    existing_uuid = ""
    if existing_gr is not None:
        u_node = _child(existing_gr.node, "uuid") or _child(existing_gr.node, "tstamp")
        if u_node and len(u_node.items) >= 2:
            existing_uuid = str(u_node.items[1]).strip()
    legend_uuid = existing_uuid or str(
        uuid.uuid5(uuid.NAMESPACE_URL, f"pcbx:silk_legend:{anchor_fp.ref}:{text_clean}:{silk_layer}")
    )
    escaped_text = _escape_sexpr_str(text_clean)
    gr_block = (
        f'  (gr_text "{escaped_text}"\n'
        f'    (at {best_x:.2f} {best_y:.2f} {int(best_ang)})\n'
        f'    (layer "{silk_layer}")\n'
        f'    (uuid "{legend_uuid}")\n'
        f'    (effects\n'
        f'      (font\n'
        f'        (size {_fmt_mm(eff_font)} {_fmt_mm(eff_font)})\n'
        f'        (thickness {_fmt_mm(eff_stroke)})\n'
        f'      )\n'
        f'    )\n'
        f'  )'
    )

    if existing_gr is not None:
        new_text = _apply_replacements(raw_text, [(existing_gr.node.start, existing_gr.node.end, gr_block.lstrip())])
        action_name = "updated"
    else:
        insert_pos = pcb_node.end - 1
        prefix = "" if (insert_pos > 0 and raw_text[insert_pos - 1] == "\n") else "\n"
        new_text = raw_text[:insert_pos] + prefix + gr_block + "\n" + raw_text[insert_pos:]
        action_name = "inserted"

    committed = False
    tx_mode = "dry_run" if dry_run else "atomic_replace"
    if not dry_run:
        if in_place:
            BoardTransaction = _load_board_transaction_cls()
            if BoardTransaction is not None:
                tx_mode = "BoardTransaction"
                with BoardTransaction(pcb_path.parent, pcb_path, mirror_prefix="silk_legend_tx_") as tx:
                    assert tx.mirror_pcb_path is not None
                    tx.mirror_pcb_path.write_text(new_text, encoding="utf-8")
                    prom = tx.promote(
                        tx.mirror_pcb_path,
                        require_pro_dru_unchanged=True,
                        require_sch_unchanged=True,
                    )
                    if not prom.get("promoted"):
                        p_rc = int(prom.get("exit_code") or EXIT_VALIDATION_INCOMPLETE)
                        return p_rc, {
                            "status": str(prom.get("status") or "VALIDATION_INCOMPLETE"),
                            "code": str(prom.get("code") or "BOARD_TX_PROMOTION_FAILED"),
                            "pcb": str(pcb_path),
                            "output_pcb": str(target_out),
                            "anchor": anchor_fp.ref,
                            "text": text_clean,
                            "committed": False,
                            "transaction_mode": tx_mode,
                            "error": str(prom.get("error") or "BoardTransaction promotion failed"),
                            "before_sha256": before_sha256,
                            "after_sha256": before_sha256,
                            "violations": [],
                            "warnings": [],
                        }
                    committed = True
            else:
                target_out.parent.mkdir(parents=True, exist_ok=True)
                orig_mode = target_out.stat().st_mode if target_out.exists() else None
                fd, tmp_name = tempfile.mkstemp(prefix=".silk_leg_", suffix=".kicad_pcb", dir=str(target_out.parent))
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        fh.write(new_text)
                    if orig_mode is not None:
                        os.chmod(tmp_name, orig_mode)
                    os.replace(tmp_name, target_out)
                    committed = True
                finally:
                    if os.path.exists(tmp_name):
                        os.unlink(tmp_name)
        else:
            target_out.parent.mkdir(parents=True, exist_ok=True)
            orig_mode = target_out.stat().st_mode if target_out.exists() else None
            fd, tmp_name = tempfile.mkstemp(prefix=".silk_leg_", suffix=".kicad_pcb", dir=str(target_out.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(new_text)
                if orig_mode is not None:
                    os.chmod(tmp_name, orig_mode)
                os.replace(tmp_name, target_out)
                committed = True
            finally:
                if os.path.exists(tmp_name):
                    os.unlink(tmp_name)

    after_sha256 = (
        hashlib.sha256(target_out.read_bytes()).hexdigest()
        if (committed and target_out.is_file())
        else before_sha256
    )

    return EXIT_PASS, {
        "status": "PASS",
        "action": "dry_run" if dry_run else action_name,
        "pcb": str(pcb_path),
        "output_pcb": str(target_out),
        "anchor": anchor_fp.ref,
        "text": text_clean,
        "layer": silk_layer,
        "side_requested": side_req,
        "side_placed": placed_side,
        "position_mm": [round(best_x, 2), round(best_y, 2)],
        "angle_deg": int(best_ang),
        "font_size_mm": round(eff_font, 3),
        "stroke_mm": round(eff_stroke, 3),
        "distance_to_anchor_mm": round(dist_mm, 3),
        "committed": committed,
        "transaction_mode": tx_mode,
        "before_sha256": before_sha256,
        "after_sha256": after_sha256,
        "violations": [],
        "warnings": [],
    }


def _emit_report(report: dict[str, Any], out: Path | None) -> None:
    report["tool_sha256"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    audit = report.get("post_place_audit", report)
    findings = [
        {**entry, "severity": severity, "message": entry.get("detail", entry["code"])}
        for key, severity in (("violations", "error"), ("warnings", "warning"))
        for entry in audit.get(key, [])
    ]
    if "error" in audit:
        findings.append({"code": audit.get("reason", audit["status"]), "severity": "error", "message": audit["error"]})
    report["findings"] = findings
    data = json.dumps(report, indent=2)
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(data + "\n", encoding="utf-8")
    print(data)


def run_self_test(out: Path | None = None) -> int:
    with tempfile.TemporaryDirectory(prefix="silk_placer_v7_test_") as td:
        root = Path(td)

        # --- Existing v4/v6 tests (preserved for 100% backwards compatibility) ---
        bad_pcb = root / "bad_silk.kicad_pcb"
        fixed_pcb = root / "fixed_silk.kicad_pcb"
        bad_pcb.write_text(
            '(kicad_pcb (version 20240108)\n'
            '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
            '  (zone (net 0) (net_name "") (layer "F.Cu") (keepout (tracks not_allowed) (vias not_allowed) (copperpour not_allowed))\n'
            '    (polygon (pts (xy 15 0) (xy 25 0) (xy 25 6) (xy 15 6)))\n'
            '  )\n'
            '  (footprint "Module:RF_MOD_10x10" (layer "F.Cu") (at 20 12)\n'
            '    (property "Reference" "U1" (at 0 0 0) (layer "F.SilkS")\n'
            '      (effects (font (size 1.0 1.0) (thickness 0.15)))\n'
            '    )\n'
            '    (fp_rect (start -5 -5) (end 5 5) (layer "F.Fab"))\n'
            '    (pad "1" smd rect (at -5 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
            '  )\n'
            '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 8 12)\n'
            '    (property "Reference" "R1" (at 0 0 180) (layer "F.SilkS")\n'
            '      (effects (font (size 1.0 1.0) (thickness 0.15)))\n'
            '    )\n'
            '    (pad "1" smd rect (at -0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
            '    (pad "2" smd rect (at 0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
            '  )\n'
            ')\n',
            encoding="utf-8",
        )

        rc_before, out_before = audit_silkscreen(bad_pcb)
        rc_after, out_after = place_silkscreen(bad_pcb, fixed_pcb)

        blank_silk_pcb = root / "blank_silk.kicad_pcb"
        blank_silk_pcb.write_text(
            '(kicad_pcb (version 20240108)\n'
            '  (gr_rect (start 0 0) (end 30 20) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
            '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 10 10)\n'
            '    (pad "1" smd rect (at -0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
            '  )\n'
            ')\n',
            encoding="utf-8",
        )
        rc_blank, out_blank = audit_silkscreen(blank_silk_pcb)

        # Anti-cheat v2: 6 assembled footprints with only 1 RefDes on F.SilkS & 0 IC silk outlines
        stripped_pcb = root / "stripped_silk.kicad_pcb"
        stripped_fps = [
            '  (footprint "Pkg:QFN16" (layer "F.Cu") (at 8 10)\n'
            '    (property "Reference" "U1" (at 0 -4 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
            '    (pad "1" smd rect (at -1 0) (size 0.5 0.5) (layers "F.Cu" "F.Mask"))\n'
            '    (pad "2" smd rect (at 1 0) (size 0.5 0.5) (layers "F.Cu" "F.Mask"))\n'
            '  )\n',
            '  (footprint "Pkg:SOIC8" (layer "F.Cu") (at 16 10)\n'
            '    (property "Reference" "U2" (at 0 -4 0) (layer "F.Fab") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
            '    (pad "1" smd rect (at -1 0) (size 0.5 0.5) (layers "F.Cu" "F.Mask"))\n'
            '    (pad "2" smd rect (at 1 0) (size 0.5 0.5) (layers "F.Cu" "F.Mask"))\n'
            '  )\n',
        ]
        for idx_r in range(1, 5):
            stripped_fps.append(
                f'  (footprint "R:0603" (layer "F.Cu") (at {6 + idx_r * 5} 20)\n'
                f'    (property "Reference" "R{idx_r}" (at 0 -2 0) (layer "F.Fab") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
                f'    (pad "1" smd rect (at -0.8 0) (size 0.6 0.6) (layers "F.Cu" "F.Mask"))\n'
                f'    (pad "2" smd rect (at 0.8 0) (size 0.6 0.6) (layers "F.Cu" "F.Mask"))\n'
                f'  )\n'
            )
        stripped_pcb.write_text(
            '(kicad_pcb (version 20240108)\n'
            '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
            + "".join(stripped_fps)
            + ')\n',
            encoding="utf-8",
        )
        rc_strip, out_strip = audit_silkscreen(stripped_pcb, assembly_drawing_only=False)
        rc_ado, out_ado = audit_silkscreen(stripped_pcb, assembly_drawing_only=True)
        strip_codes = {v["code"] for v in out_strip["violations"]}
        ado_warn_codes = {w["code"] for w in out_ado["warnings"]}

        # --- v7 Test (a): CP-SAT global assignment on tightly clustered 4-part layout where greedy collides ---
        # Four parts R1..R4 in a tight cluster where R1 (solved first by greedy) has a cheaper N slot right
        # between R2 and R3, plus a valid S slot through a narrow gap. Greedy grabs N for R1, blocking BOTH
        # R2 and R3; CP-SAT globally assigns R1 to S so all 4/4 labels fit with zero collisions!
        cluster_pcb = root / "cluster4.kicad_pcb"
        cluster_coords = [("R1", 16.0), ("R2", 14.3), ("R3", 17.5), ("R4", 20.0)]
        cluster_fps = []
        for ref_c, rx_c in cluster_coords:
            cluster_fps.append(
                f'  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at {rx_c:.1f} 15.0 90)\n'
                f'    (property "Reference" "{ref_c}" (at 0 0 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
                f'    (pad "1" smd rect (at -0.7 0) (size 0.7 0.7) (layers "F.Cu" "F.Mask"))\n'
                f'    (pad "2" smd rect (at 0.7 0) (size 0.7 0.7) (layers "F.Cu" "F.Mask"))\n'
                f'  )\n'
            )
        cluster_pcb.write_text(
            '(kicad_pcb (version 20240108)\n'
            '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
            '  (zone (net 0) (net_name "") (layer "F.Cu") (keepout (tracks not_allowed))\n'
            '    (polygon (pts (xy 0 0) (xy 40 0) (xy 40 12.1) (xy 0 12.1)))\n'
            '  )\n'
            '  (zone (net 0) (net_name "") (layer "F.Cu") (keepout (tracks not_allowed))\n'
            '    (polygon (pts (xy 0 12.1) (xy 13.1 12.1) (xy 13.1 30) (xy 0 30)))\n'
            '  )\n'
            '  (zone (net 0) (net_name "") (layer "F.Cu") (keepout (tracks not_allowed))\n'
            '    (polygon (pts (xy 21.2 12.1) (xy 40 12.1) (xy 40 30) (xy 21.2 30)))\n'
            '  )\n'
            '  (zone (net 0) (net_name "") (layer "F.Cu") (keepout (tracks not_allowed))\n'
            '    (polygon (pts (xy 13.1 16.5) (xy 15.3 16.5) (xy 15.3 30) (xy 13.1 30)))\n'
            '  )\n'
            '  (zone (net 0) (net_name "") (layer "F.Cu") (keepout (tracks not_allowed))\n'
            '    (polygon (pts (xy 16.7 16.5) (xy 21.2 16.5) (xy 21.2 30) (xy 16.7 30)))\n'
            '  )\n'
            '  (zone (net 0) (net_name "") (layer "F.Cu") (keepout (tracks not_allowed))\n'
            '    (polygon (pts (xy 15.3 16.5) (xy 16.7 16.5) (xy 16.7 16.8) (xy 15.3 16.8)))\n'
            '  )\n'
            + "".join(cluster_fps)
            + ')\n',
            encoding="utf-8",
        )
        rc_cluster_greedy, out_cluster_greedy = place_silkscreen(cluster_pcb, root / "cluster4_greedy.kicad_pcb", solver="greedy")
        rc_cluster_cpsat, out_cluster_cpsat = place_silkscreen(cluster_pcb, root / "cluster4_cpsat.kicad_pcb", solver="cpsat")
        v7_cpsat_vs_greedy_ok = (
            _HAS_ORTOOLS
            and rc_cluster_greedy == EXIT_DESIGN_VIOLATION
            and len(out_cluster_greedy.get("unresolved_refs", [])) >= 1
            and rc_cluster_cpsat == EXIT_PASS
            and len(out_cluster_cpsat.get("committed_refs", [])) == 4
            and len(out_cluster_cpsat.get("unresolved_refs", [])) == 0
        )

        # --- v7 Test (b): Carbon's Neighbor-Ambiguity Cost keeps label closer to own part ---
        ambig_pcb = root / "ambig.kicad_pcb"
        ambig_out = root / "ambig_fixed.kicad_pcb"
        # R1 at (12, 15) and R2 at (16.5, 15). Top and bottom corridors around R1 are blocked by keepouts,
        # leaving both E (toward R2) and W (away from R2) equidistant from R1. Ambiguity penalty must pick W!
        ambig_pcb.write_text(
            '(kicad_pcb (version 20240108)\n'
            '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
            '  (zone (net 0) (net_name "") (layer "F.Cu") (keepout (tracks not_allowed))\n'
            '    (polygon (pts (xy 0 0) (xy 40 0) (xy 40 14.0) (xy 0 14.0)))\n'
            '  )\n'
            '  (zone (net 0) (net_name "") (layer "F.Cu") (keepout (tracks not_allowed))\n'
            '    (polygon (pts (xy 0 16.0) (xy 40 16.0) (xy 40 30) (xy 0 30)))\n'
            '  )\n'
            '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 12 15)\n'
            '    (property "Reference" "R1" (at 0 0 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
            '    (pad "1" smd rect (at -0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
            '    (pad "2" smd rect (at 0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
            '  )\n'
            '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 17.5 15)\n'
            '    (property "Reference" "R2" (at 0 0 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
            '    (pad "1" smd rect (at -0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
            '    (pad "2" smd rect (at 0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
            '  )\n'
            ')\n',
            encoding="utf-8",
        )
        rc_ambig, _ = place_silkscreen(ambig_pcb, ambig_out, solver="cpsat")
        ambig_ok = False
        r1_wx = None
        r2_wx = None
        if rc_ambig == EXIT_PASS and ambig_out.is_file():
            amb_roots = parse_sexpr_spans(ambig_out.read_text(encoding="utf-8"))
            amb_pcb_node = next((r for r in amb_roots if r.tag == "kicad_pcb"), None)
            if amb_pcb_node is not None:
                amb_scene = _extract_board_scene(amb_pcb_node)
                by_ref = {it.fp_ref: it for it in amb_scene.silk_items}
                if "R1" in by_ref and "R2" in by_ref:
                    r1_wx = by_ref["R1"].wx
                    r2_wx = by_ref["R2"].wx
                    # R1 label must be placed West of R1 (< 12.0) and R2 label East of R2 (> 17.5)!
                    ambig_ok = (r1_wx < 12.0) and (r2_wx > 17.5)

        # --- v7 Test (c): --normalize-font + --fix-graphic-stroke (preserving Pin-1 markers) ---
        norm_pcb = root / "norm.kicad_pcb"
        norm_out = root / "norm_fixed.kicad_pcb"
        norm_pcb.write_text(
            '(kicad_pcb (version 20240108)\n'
            '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
            '  (footprint "Pkg:SOIC8" (layer "F.Cu") (at 20 15)\n'
            '    (property "Reference" "U1" (at 0 0 0) (layer "F.SilkS") (effects (font (size 0.6 0.6) (thickness 0.08))))\n'
            '    (fp_line (start -2 -2) (end 2 -2) (layer "F.SilkS") (stroke (width 0.10) (type solid)))\n'
            '    (fp_circle (center -2.5 -2.0) (end -2.2 -2.0) (layer "F.SilkS") (stroke (width 0)) (fill solid))\n'
            '    (pad "1" smd rect (at -2 -1) (size 0.6 0.6) (layers "F.Cu" "F.Mask"))\n'
            '    (pad "2" smd rect (at 2 1) (size 0.6 0.6) (layers "F.Cu" "F.Mask"))\n'
            '  )\n'
            ')\n',
            encoding="utf-8",
        )
        rc_norm, out_norm = place_silkscreen(
            norm_pcb,
            norm_out,
            normalize_font=True,
            min_height_mm=1.05,
            min_stroke_mm=0.16,
            fix_graphic_stroke=True,
        )
        norm_ok = False
        if rc_norm == EXIT_PASS and norm_out.is_file():
            ntxt = norm_out.read_text(encoding="utf-8")
            nroots = parse_sexpr_spans(ntxt)
            npcb = next((r for r in nroots if r.tag == "kicad_pcb"), None)
            if npcb is not None:
                nscene = _extract_board_scene(npcb)
                u1_it = next((it for it in nscene.silk_items if it.fp_ref == "U1"), None)
                fp_u1 = next((c for c in npcb.items[1:] if isinstance(c, SNode) and c.tag == "footprint"), None)
                line_w = None
                has_pin1_circle = False
                if fp_u1 is not None:
                    fl = _child(fp_u1, "fp_line")
                    st = _child(fl, "stroke") if fl else None
                    wn = _child(st, "width") if st else None
                    line_w = _try_float(wn.items[1]) if (wn and len(wn.items) >= 2) else None
                    fc = _child(fp_u1, "fp_circle")
                    has_pin1_circle = fc is not None and "(fill solid)" in ntxt[fc.start : fc.end]
                norm_ok = (
                    u1_it is not None
                    and u1_it.fh >= 1.05 - 1e-6
                    and u1_it.stroke >= 0.16 - 1e-6
                    and "(face " not in ntxt
                    and line_w is not None
                    and abs(line_w - 0.16) < 1e-4
                    and has_pin1_circle
                    and out_norm.get("fonts_normalized_count", 0) == 1
                    and out_norm.get("graphic_strokes_widened", 0) == 1
                    and out_norm.get("pin1_markers_preserved", 0) == 1
                )

        # --- v7 Test (d): --commit-feasible commits 9/10 valid labels & reports blocking_items on 1 blocked part ---
        partial_pcb = root / "partial10.kicad_pcb"
        partial_out = root / "partial10_committed.kicad_pcb"
        partial_exc_out = root / "partial10_exc.kicad_pcb"
        part_fps = []
        # R1..R9 well-spaced across board (initially on pads so all 9 must move & commit)
        for idx_p in range(1, 10):
            px = 6.0 + ((idx_p - 1) % 3) * 12.0
            py = 6.0 + ((idx_p - 1) // 3) * 8.0
            part_fps.append(
                f'  (footprint "Resistor_SMD:R_0402" (layer "F.Cu") (at {px:.1f} {py:.1f})\n'
                f'    (property "Reference" "R{idx_p}" (at 0 0 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
                f'    (pad "1" smd rect (at -0.5 0) (size 0.5 0.5) (layers "F.Cu" "F.Mask"))\n'
                f'    (pad "2" smd rect (at 0.5 0) (size 0.5 0.5) (layers "F.Cu" "F.Mask"))\n'
                f'  )\n'
            )
        # R10 completely surrounded by a keepout zone (50..60 x 20..30) -> zero valid 4-ring candidates!
        part_fps.append(
            '  (footprint "Resistor_SMD:R_0402" (layer "F.Cu") (at 55.0 25.0)\n'
            '    (property "Reference" "R10" (at 0 0 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
            '    (pad "1" smd rect (at -0.5 0) (size 0.5 0.5) (layers "F.Cu" "F.Mask"))\n'
            '    (pad "2" smd rect (at 0.5 0) (size 0.5 0.5) (layers "F.Cu" "F.Mask"))\n'
            '  )\n'
        )
        partial_pcb.write_text(
            '(kicad_pcb (version 20240108)\n'
            '  (gr_rect (start 0 0) (end 65 35) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
            '  (zone (net 0) (net_name "") (layer "F.Cu") (keepout (tracks not_allowed))\n'
            '    (polygon (pts (xy 48 18) (xy 63 18) (xy 63 33) (xy 48 33)))\n'
            '  )\n'
            + "".join(part_fps)
            + ')\n',
            encoding="utf-8",
        )
        rc_partial, out_partial = place_silkscreen(partial_pcb, partial_out, commit_feasible=True)
        rc_partial_exc, out_partial_exc = place_silkscreen(
            partial_pcb, partial_exc_out, commit_feasible=True, allow_proven_partial=True
        )
        p_details = out_partial.get("unplaceable_details", [])
        p_cert = out_partial.get("proven_unplaceable_certificate", {})
        exc_warns = {w["code"] for w in out_partial_exc.get("post_place_audit", {}).get("warnings", [])}
        partial_ok = (
            rc_partial == EXIT_DESIGN_VIOLATION
            and out_partial.get("committed") is True
            and out_partial.get("rolled_back") is False
            and len(out_partial.get("committed_refs", [])) == 9
            and out_partial.get("unresolved_refs") == ["R10"]
            and out_partial.get("before_sha256") != out_partial.get("after_sha256")
            and len(p_details) == 1
            and p_details[0].get("ref") == "R10"
            and any(b.startswith("keepout:") for b in p_details[0].get("blocking_items", []))
            and p_cert.get("unresolved_ratio") == 0.1
            and p_cert.get("contains_polarized_or_ic") is False
            and p_cert.get("eligible_for_partial_exception") is True
            and rc_partial_exc == EXIT_PASS
            and "SILK_PARTIAL_PROVEN_UNPLACEABLE" in exc_warns
        )

        # --- v7 Test (e): (at x y unlocked) & (at x y 90 unlocked) safe parsing (P1-2) ---
        unlocked_pcb = root / "unlocked.kicad_pcb"
        unlocked_out = root / "unlocked_fixed.kicad_pcb"
        unlocked_pcb.write_text(
            '(kicad_pcb (version 20240108)\n'
            '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
            '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 12 15 unlocked)\n'
            '    (property "Reference" "R1" (at 0 -1.43 unlocked) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
            '    (pad "1" smd rect (at -0.7 0 unlocked) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
            '    (pad "2" smd rect (at 0.7 0 unlocked) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
            '  )\n'
            '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 24 15 90 unlocked)\n'
            '    (property "Reference" "R2" (at 0 0 90 unlocked) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
            '    (pad "1" smd rect (at -0.7 0 90 unlocked) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
            '    (pad "2" smd rect (at 0.7 0 90 unlocked) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
            '  )\n'
            ')\n',
            encoding="utf-8",
        )
        rc_unlk_aud, _ = audit_silkscreen(unlocked_pcb)
        rc_unlk_plc, out_unlk_plc = place_silkscreen(unlocked_pcb, unlocked_out)
        unlocked_ok = (
            rc_unlk_aud == EXIT_DESIGN_VIOLATION
            and rc_unlk_plc == EXIT_PASS
            and len(out_unlk_plc.get("committed_refs", [])) == 2
        )

        # --- v7 Test (f): Top-level routing (via ...) avoidance (P0-6) ---
        via_pcb = root / "via_avoid.kicad_pcb"
        via_out = root / "via_avoid_fixed.kicad_pcb"
        via_pcb.write_text(
            '(kicad_pcb (version 20240108)\n'
            '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
            '  (via (at 15.0 13.4) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1))\n'
            '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 15 15)\n'
            '    (property "Reference" "R1" (at 0 -1.6 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
            '    (pad "1" smd rect (at -0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
            '    (pad "2" smd rect (at 0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
            '  )\n'
            ')\n',
            encoding="utf-8",
        )
        rc_via_aud, out_via_aud = audit_silkscreen(via_pcb)
        rc_via_plc, out_via_plc = place_silkscreen(via_pcb, via_out)
        via_ok = (
            rc_via_aud == EXIT_DESIGN_VIOLATION
            and any(
                v.get("code") == "SILK_ON_PAD_OR_MASK" and str(v.get("blocker", "")).startswith("via:")
                for v in out_via_aud.get("violations", [])
            )
            and rc_via_plc == EXIT_PASS
            and out_via_plc.get("moved_count", 0) == 1
            and out_via_plc.get("post_place_audit", {}).get("violation_count") == 0
        )

        # --- v7 Test (g): F.SilkS graphic-line avoidance (P0-6) ---
        gfx_pcb = root / "silk_gfx_avoid.kicad_pcb"
        gfx_out = root / "silk_gfx_avoid_fixed.kicad_pcb"
        gfx_pcb.write_text(
            '(kicad_pcb (version 20240108)\n'
            '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
            '  (footprint "Diode_SMD:D_SOD-123" (layer "F.Cu") (at 18 15)\n'
            '    (property "Reference" "D1" (at 0 -1.4 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
            '    (fp_line (start -1.2 -1.2) (end 1.2 -1.2) (layer "F.SilkS") (stroke (width 0.15) (type solid)))\n'
            '    (pad "1" smd rect (at -1.0 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
            '    (pad "2" smd rect (at 1.0 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
            '  )\n'
            ')\n',
            encoding="utf-8",
        )
        rc_gfx_aud, out_gfx_aud = audit_silkscreen(gfx_pcb)
        rc_gfx_plc, out_gfx_plc = place_silkscreen(gfx_pcb, gfx_out)
        gfx_ok = (
            rc_gfx_aud == EXIT_DESIGN_VIOLATION
            and any(v.get("code") == "SILK_OVER_SILK_GRAPHIC" for v in out_gfx_aud.get("violations", []))
            and rc_gfx_plc == EXIT_PASS
            and out_gfx_plc.get("moved_count", 0) == 1
            and out_gfx_plc.get("post_place_audit", {}).get("violation_count") == 0
        )

        # --- v7 Test (h): Non-poisoning of colliding original pairs (P1-1) ---
        # Two dense passives R1 & R2 sit in a narrow vertical corridor with ONLY ONE shared legal slot at S.
        # Both start at colliding pad positions whose orig_boxes overlap that shared slot!
        # Without P1-1 fix, u_R1 + x_R2 <= 1 and u_R2 + x_R1 <= 1 poison each other -> 0/2 placed.
        # With P1-1 fix, CP-SAT places 1/2 cleanly!
        pair_pcb = root / "mutual_poison.kicad_pcb"
        pair_out = root / "mutual_poison_out.kicad_pcb"
        pair_pcb.write_text(
            '(kicad_pcb (version 20240108)\n'
            '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
            '  (zone (net 0) (net_name "") (layer "F.Cu") (keepout (tracks not_allowed))\n'
            '    (polygon (pts (xy 0 0) (xy 40 0) (xy 40 14.3) (xy 0 14.3)))\n'
            '  )\n'
            '  (zone (net 0) (net_name "") (layer "F.Cu") (keepout (tracks not_allowed))\n'
            '    (polygon (pts (xy 0 14.3) (xy 13.5 14.3) (xy 13.5 30) (xy 0 30)))\n'
            '  )\n'
            '  (zone (net 0) (net_name "") (layer "F.Cu") (keepout (tracks not_allowed))\n'
            '    (polygon (pts (xy 16.5 14.3) (xy 40 14.3) (xy 40 30) (xy 16.5 30)))\n'
            '  )\n'
            '  (zone (net 0) (net_name "") (layer "F.Cu") (keepout (tracks not_allowed))\n'
            '    (polygon (pts (xy 13.5 18.0) (xy 16.5 18.0) (xy 16.5 30) (xy 13.5 30)))\n'
            '  )\n'
            '  (footprint "Resistor_SMD:R_0402" (layer "F.Cu") (at 14.5 15.0)\n'
            '    (property "Reference" "R1" (at 0.5 0.6 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
            '    (pad "1" smd rect (at -0.4 0) (size 0.5 0.5) (layers "F.Cu" "F.Mask"))\n'
            '    (pad "2" smd rect (at 0.4 0) (size 0.5 0.5) (layers "F.Cu" "F.Mask"))\n'
            '  )\n'
            '  (footprint "Resistor_SMD:R_0402" (layer "F.Cu") (at 15.5 15.0)\n'
            '    (property "Reference" "R2" (at -0.5 0.6 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
            '    (pad "1" smd rect (at -0.4 0) (size 0.5 0.5) (layers "F.Cu" "F.Mask"))\n'
            '    (pad "2" smd rect (at 0.4 0) (size 0.5 0.5) (layers "F.Cu" "F.Mask"))\n'
            '  )\n'
            ')\n',
            encoding="utf-8",
        )
        _, out_pair = place_silkscreen(pair_pcb, pair_out, commit_feasible=True)
        non_poison_ok = (
            len(out_pair.get("committed_refs", [])) == 1
            and len(out_pair.get("unresolved_refs", [])) == 1
            and out_pair.get("committed") is True
        )

        # --- v7.1 Test (i): Silkscreen Association v2 (tether, cross-moat, 3D overhang, order swap, legend collision/misplaced) ---
        assoc_pcb = root / "assoc_v2.kicad_pcb"
        assoc_pcb.write_text(
            '(kicad_pcb (version 20240108)\n'
            '  (gr_rect (start 0 0) (end 80 50) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
            '  (zone (net 1) (net_name "PRI_GND") (layer "B.Cu")\n'
            '    (polygon (pts (xy 0.5 0.5) (xy 22.0 0.5) (xy 22.0 49.5) (xy 0.5 49.5)))\n'
            '  )\n'
            '  (zone (net 2) (net_name "GND") (layer "B.Cu")\n'
            '    (polygon (pts (xy 26.0 0.5) (xy 79.5 0.5) (xy 79.5 49.5) (xy 26.0 49.5)))\n'
            '  )\n'
            '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 12 10)\n'
            '    (property "Reference" "R1" (at 38 0 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
            '    (pad "1" smd rect (at -0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
            '    (pad "2" smd rect (at 0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
            '  )\n'
            '  (footprint "Connector_Generic:Conn_01x02_Horizontal" (layer "F.Cu") (at 6 20)\n'
            '    (property "Reference" "J1" (at 6 9 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
            '    (property "Value" "SPI_HDR")\n'
            '    (fp_rect (start -4 -4) (end 4 4) (layer "F.Fab"))\n'
            '    (pad "1" thru_hole circle (at 0 -1) (size 1.6 1.6) (drill 0.9) (layers "*.Cu" "*.Mask"))\n'
            '  )\n'
            '  (footprint "Connector_Generic:Conn_01x02_Horizontal" (layer "F.Cu") (at 6 35)\n'
            '    (property "Reference" "J2" (at 6 -9 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
            '    (property "Value" "SWD_HDR")\n'
            '    (fp_rect (start -4 -4) (end 4 4) (layer "F.Fab"))\n'
            '    (pad "1" thru_hole circle (at 0 -1) (size 1.6 1.6) (drill 0.9) (layers "*.Cu" "*.Mask"))\n'
            '  )\n'
            '  (footprint "Connector_Generic:Conn_01x02_Horizontal" (layer "F.Cu") (at 70 20)\n'
            '    (property "Reference" "J3" (at 0 4.6 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
            '    (property "Value" "USB_PORT")\n'
            '    (fp_rect (start -4 -4) (end 4 4) (layer "F.Fab"))\n'
            '    (pad "1" thru_hole circle (at 0 0) (size 1.6 1.6) (drill 0.9) (layers "*.Cu" "*.Mask"))\n'
            '  )\n'
            '  (footprint "Package_TO_SOT_SMD:SOT-23" (layer "F.Cu") (at 55 15)\n'
            '    (property "Reference" "Q1" (at 0 2 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
            '    (pad "1" smd rect (at -1 0) (size 0.6 0.6) (layers "F.Cu" "F.Mask"))\n'
            '    (pad "2" smd rect (at 1 0) (size 0.6 0.6) (layers "F.Cu" "F.Mask"))\n'
            '  )\n'
            '  (gr_text "USB" (at 55 17 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
            '  (gr_text "SPI" (at 13 35 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
            '  (gr_text "SWD" (at 45 45 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
            ')\n',
            encoding="utf-8",
        )
        assoc_rep = audit_silk_association(assoc_pcb)
        assoc_codes = {v["code"] for v in assoc_rep.get("violations", [])}
        assoc_dist = assoc_rep.get("refdes_distance_summary", {})
        v71_assoc_ok = (
            {
                "SILK_TETHER_EXCEEDED",
                "SILK_CROSS_MOAT_VIOLATION",
                "SILK_OCCLUDED_BY_3D_BODY",
                "SILK_NEIGHBOR_ORDER_SWAPPED",
                "SILK_FUNCTIONAL_LEGEND_COLLISION",
                "SILK_FUNCTIONAL_LEGEND_MISPLACED",
            }.issubset(assoc_codes)
            and assoc_dist.get("count") == 5
            and assoc_dist.get("max_mm", 0.0) > 35.0
        )

        # --- v7.2 Test (j): SILK_OPPOSITE_MOUNT_SIDE (F.Cu -> B.SilkS loophole) + capped waiver ---
        opp_pcb = root / "opp_side.kicad_pcb"
        opp_fps = [
            '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 10 10)\n'
            '    (property "Reference" "R1" (at 0 -1.8 0) (layer "B.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
            '    (pad "1" smd rect (at -0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
            '    (pad "2" smd rect (at 0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
            '  )\n',
            '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 20 10)\n'
            '    (property "Reference" "R2" (at 0 -1.8 0) (layer "B.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
            '    (pad "1" smd rect (at -0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
            '    (pad "2" smd rect (at 0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
            '  )\n',
        ]
        for idx_o in range(3, 7):
            opp_fps.append(
                f'  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at {10 + (idx_o - 3) * 8} 20)\n'
                f'    (property "Reference" "R{idx_o}" (at 0 -1.8 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
                f'    (pad "1" smd rect (at -0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
                f'    (pad "2" smd rect (at 0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
                f'  )\n'
            )
        opp_pcb.write_text(
            '(kicad_pcb (version 20240108)\n'
            '  (gr_rect (start 0 0) (end 50 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
            + "".join(opp_fps)
            + ')\n',
            encoding="utf-8",
        )
        rc_opp, out_opp = audit_silkscreen(opp_pcb)
        opp_viols = [v for v in out_opp.get("violations", []) if v.get("code") == "SILK_OPPOSITE_MOUNT_SIDE"]
        # Over-cap waiver (2 refs requested when cap = max(1, int(0.05*6)) = 1): 2nd ref MUST still fail!
        rc_opp_over, out_opp_over = audit_silkscreen(opp_pcb, allow_reverse_silk_refs="R1,R2")
        opp_over_viols = [v for v in out_opp_over.get("violations", []) if v.get("code") == "SILK_OPPOSITE_MOUNT_SIDE"]

        # Single opposite-side ref waived within cap=1 -> PASS with relaxations[] populated!
        opp_one_pcb = root / "opp_one.kicad_pcb"
        opp_one_pcb.write_text(
            '(kicad_pcb (version 20240108)\n'
            '  (gr_rect (start 0 0) (end 50 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
            '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 10 10)\n'
            '    (property "Reference" "R1" (at 0 -1.8 0) (layer "B.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
            '    (pad "1" smd rect (at -0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
            '    (pad "2" smd rect (at 0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
            '  )\n'
            + "".join(opp_fps[2:])
            + ')\n',
            encoding="utf-8",
        )
        rc_opp_waived, out_opp_waived = audit_silkscreen(opp_one_pcb, allow_reverse_silk_refs="R1")
        v72_opp_side_ok = (
            rc_opp == EXIT_DESIGN_VIOLATION
            and len(opp_viols) == 2
            and out_opp.get("silk_coverage", {}).get("visible_refdes_count") == 4
            and rc_opp_over == EXIT_DESIGN_VIOLATION
            and len(opp_over_viols) == 1
            and rc_opp_waived == EXIT_PASS
            and len(out_opp_waived.get("relaxations", [])) == 1
            and out_opp_waived["relaxations"][0].get("ref") == "R1"
        )

        # --- v7.2 Test (k): --normalize-font on board-level (gr_text ...) + --nudge-board-legends ---
        gr_norm_pcb = root / "gr_norm.kicad_pcb"
        gr_norm_out = root / "gr_norm_fixed.kicad_pcb"
        gr_norm_pcb.write_text(
            '(kicad_pcb (version 20240108)\n'
            '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
            '  (via (at 20.0 10.0) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1))\n'
            '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 10 20)\n'
            '    (property "Reference" "R1" (at 0 -1.8 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
            '    (pad "1" smd rect (at -0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
            '    (pad "2" smd rect (at 0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
            '  )\n'
            '  (gr_text "24V IN" (at 20.0 10.0 0) (layer "F.SilkS") (effects (font (size 0.7 0.7) (thickness 0.10))))\n'
            ')\n',
            encoding="utf-8",
        )
        rc_gr_norm, out_gr_norm = place_silkscreen(
            gr_norm_pcb,
            gr_norm_out,
            normalize_font=True,
            nudge_board_legends=True,
        )
        v72_gr_norm_nudge_ok = (
            rc_gr_norm == EXIT_PASS
            and out_gr_norm.get("gr_text_fonts_normalized_count") == 1
            and out_gr_norm.get("nudged_board_legends_count") == 1
            and out_gr_norm.get("post_place_audit", {}).get("violation_count") == 0
        )

        # --- v7.2 Test (l): --place-legend anchored to J1 (insert + idempotent update via BoardTransaction) ---
        leg_pcb = root / "legend_anchor.kicad_pcb"
        leg_pcb.write_text(
            '(kicad_pcb (version 20240108)\n'
            '  (gr_rect (start 0 0) (end 50 40) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
            '  (footprint "Connector_Generic:Conn_01x02_Horizontal" (layer "F.Cu") (at 15 10)\n'
            '    (property "Reference" "J1" (at 0 5.5 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
            '    (fp_rect (start -3 -3) (end 3 3) (layer "F.Fab"))\n'
            '    (pad "1" thru_hole circle (at -1 0) (size 1.6 1.6) (drill 0.9) (layers "*.Cu" "*.Mask"))\n'
            '    (pad "2" thru_hole circle (at 1 0) (size 1.6 1.6) (drill 0.9) (layers "*.Cu" "*.Mask"))\n'
            '  )\n'
            ')\n',
            encoding="utf-8",
        )
        rc_leg1, out_leg1 = place_board_legend(leg_pcb, "J1", "24V IN", side="outboard", font_size_mm=1.2)
        rc_leg2, out_leg2 = place_board_legend(leg_pcb, "J1", "24V IN", side="outboard", font_size_mm=1.2)
        rc_leg_aud, out_leg_aud = audit_silkscreen(leg_pcb)
        leg_txt = leg_pcb.read_text(encoding="utf-8")
        v72_place_legend_ok = (
            rc_leg1 == EXIT_PASS
            and out_leg1.get("action") == "inserted"
            and out_leg1.get("committed") is True
            and rc_leg2 == EXIT_PASS
            and out_leg2.get("action") == "updated"
            and leg_txt.count('(gr_text "24V IN"') == 1
            and rc_leg_aud == EXIT_PASS
            and out_leg_aud.get("violation_count") == 0
        )

        before_codes = {v["code"] for v in out_before["violations"]}
        ok = (
            rc_before == EXIT_DESIGN_VIOLATION
            and {"SILK_ON_PAD_OR_MASK", "SILK_OVER_COMPONENT_BODY"}.issubset(before_codes)
            and rc_after == EXIT_PASS
            and out_after["moved_count"] == 2
            and out_after["post_place_audit"]["violation_count"] == 0
            and rc_blank == EXIT_DESIGN_VIOLATION
            and any(v["code"] == "SILK_MISSING_ALL_LABELS" for v in out_blank["violations"])
            and rc_strip == EXIT_DESIGN_VIOLATION
            and {"SILK_REFDES_STRIPPED", "SILK_PIN1_MARKER_MISSING"}.issubset(strip_codes)
            and out_strip["silk_coverage"]["assembled_footprint_count"] == 6
            and out_strip["silk_coverage"]["visible_refdes_count"] == 1
            and rc_ado == EXIT_PASS
            and "SILK_ASSEMBLY_DRAWING_ONLY" in ado_warn_codes
            and v7_cpsat_vs_greedy_ok
            and ambig_ok
            and norm_ok
            and partial_ok
            and unlocked_ok
            and via_ok
            and gfx_ok
            and non_poison_ok
            and v71_assoc_ok
            and v72_opp_side_ok
            and v72_gr_norm_nudge_ok
            and v72_place_legend_ok
        )
        _emit_report(
            {
                "self_test": "PASS" if ok else "FAIL",
                "before_rc": rc_before,
                "before_codes": sorted(before_codes),
                "after_rc": rc_after,
                "moved_count": out_after["moved_count"],
                "after_violations": out_after["post_place_audit"]["violation_count"],
                "zero_silk_cheat_rc": rc_blank,
                "stripped_refdes_rc": rc_strip,
                "stripped_refdes_codes": sorted(strip_codes),
                "assembly_drawing_only_rc": rc_ado,
                "assembly_drawing_only_warnings": sorted(ado_warn_codes),
                "v7_tests": {
                    "cpsat_beats_greedy_cluster4": {
                        "pass": v7_cpsat_vs_greedy_ok,
                        "greedy_rc": rc_cluster_greedy,
                        "greedy_unresolved": out_cluster_greedy.get("unresolved_refs", []),
                        "cpsat_rc": rc_cluster_cpsat,
                        "cpsat_committed": out_cluster_cpsat.get("committed_refs", []),
                    },
                    "carbon_ambiguity_penalty": {
                        "pass": ambig_ok,
                        "rc": rc_ambig,
                        "r1_wx": r1_wx,
                        "r2_wx": r2_wx,
                    },
                    "normalize_font_and_fix_graphic_stroke": {
                        "pass": norm_ok,
                        "rc": rc_norm,
                        "fonts_normalized_count": out_norm.get("fonts_normalized_count"),
                        "graphic_strokes_widened": out_norm.get("graphic_strokes_widened"),
                        "pin1_markers_preserved": out_norm.get("pin1_markers_preserved"),
                    },
                    "partial_feasible_commit_and_certificate": {
                        "pass": partial_ok,
                        "strict_partial_rc": rc_partial,
                        "committed_count": len(out_partial.get("committed_refs", [])),
                        "unresolved_refs": out_partial.get("unresolved_refs", []),
                        "blocking_items": p_details[0].get("blocking_items", []) if p_details else [],
                        "certificate": p_cert,
                        "allow_proven_partial_rc": rc_partial_exc,
                        "allow_proven_partial_warnings": sorted(exc_warns),
                    },
                    "at_unlocked_parsing": {
                        "pass": unlocked_ok,
                        "audit_rc": rc_unlk_aud,
                        "place_rc": rc_unlk_plc,
                    },
                    "top_level_via_avoidance": {
                        "pass": via_ok,
                        "audit_rc": rc_via_aud,
                        "place_rc": rc_via_plc,
                    },
                    "silk_graphic_line_avoidance": {
                        "pass": gfx_ok,
                        "audit_rc": rc_gfx_aud,
                        "place_rc": rc_gfx_plc,
                    },
                    "non_poisoning_colliding_pair": {
                        "pass": non_poison_ok,
                        "committed_refs": out_pair.get("committed_refs", []),
                        "unresolved_refs": out_pair.get("unresolved_refs", []),
                    },
                    "v71_silk_association_v2": {
                        "pass": v71_assoc_ok,
                        "codes": sorted(assoc_codes),
                        "refdes_distance_summary": assoc_dist,
                    },
                    "v72_opposite_mount_side_and_waiver": {
                        "pass": v72_opp_side_ok,
                        "opp_rc": rc_opp,
                        "opp_violation_count": len(opp_viols),
                        "over_cap_rc": rc_opp_over,
                        "over_cap_remaining": len(opp_over_viols),
                        "waived_rc": rc_opp_waived,
                        "relaxations": out_opp_waived.get("relaxations", []),
                    },
                    "v72_gr_text_normalize_and_nudge": {
                        "pass": v72_gr_norm_nudge_ok,
                        "rc": rc_gr_norm,
                        "gr_text_fonts_normalized_count": out_gr_norm.get("gr_text_fonts_normalized_count"),
                        "nudged_board_legends_count": out_gr_norm.get("nudged_board_legends_count"),
                    },
                    "v72_place_board_legend": {
                        "pass": v72_place_legend_ok,
                        "insert_rc": rc_leg1,
                        "update_rc": rc_leg2,
                        "audit_rc": rc_leg_aud,
                        "position_mm": out_leg1.get("position_mm"),
                        "transaction_mode": out_leg1.get("transaction_mode"),
                    },
                },
            },
            out,
        )
        return 0 if ok else 1


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Zero Silkscreen-on-Pad/Body/Keepout auditor & CP-SAT global placer (v7.2.0)."
    )
    parser.add_argument("--pcb", type=Path, help="Path to .kicad_pcb file")
    parser.add_argument("--apply", action="store_true", help="Reposition colliding silkscreen labels onto 0.1 mm grid")
    parser.add_argument("--dry-run", action="store_true", help="Audit only without modifying the PCB (overrides --apply)")
    parser.add_argument(
        "--audit-only",
        action="store_true",
        help="Run full silkscreen & Silkscreen Association v3 audit without modifying the PCB (overrides --apply)",
    )
    parser.add_argument(
        "--allow-reverse-silk-refs",
        type=str,
        default="",
        help="Comma-separated RefDes list explicitly allowed on opposite SilkS side (strictly capped at <= max(1, 5%% of assembled footprints))",
    )
    parser.add_argument(
        "--nudge-board-legends",
        action="store_true",
        help="When board-level (gr_text ...) functional legends collide with pads/vias/RefDes, nudge within <= 1.5 mm radius to nearest clear spot",
    )
    parser.add_argument(
        "--place-legend",
        action="store_true",
        help="Insert or update a collision-free board-level (gr_text ...) legend anchored near --anchor inside BoardTransaction",
    )
    parser.add_argument(
        "--anchor",
        type=str,
        default=None,
        help="Anchor footprint RefDes (e.g. J1) for --place-legend",
    )
    parser.add_argument(
        "--text",
        type=str,
        default=None,
        help="Legend text string (e.g. '24V IN') for --place-legend",
    )
    parser.add_argument(
        "--side",
        choices=["outboard", "top", "bottom", "left", "right", "auto"],
        default="outboard",
        help="Preferred placement side relative to --anchor for --place-legend (default: outboard)",
    )
    parser.add_argument(
        "--font-size-mm",
        type=float,
        default=DEFAULT_LEGEND_FONT_SIZE_MM,
        help=f"Legend character height/width in mm for --place-legend (default: {DEFAULT_LEGEND_FONT_SIZE_MM})",
    )
    parser.add_argument(
        "--max-passive-tether-mm",
        type=float,
        default=DEFAULT_MAX_PASSIVE_TETHER_MM,
        help=f"Maximum tether radius in mm (plus half-diagonal) for small passives (default: {DEFAULT_MAX_PASSIVE_TETHER_MM})",
    )
    parser.add_argument(
        "--max-ic-tether-mm",
        type=float,
        default=DEFAULT_MAX_IC_TETHER_MM,
        help=f"Maximum tether radius in mm (plus half-diagonal) for ICs/connectors/large parts (default: {DEFAULT_MAX_IC_TETHER_MM})",
    )
    parser.add_argument(
        "--body-overhang-margin-mm",
        type=float,
        default=DEFAULT_BODY_OVERHANG_MARGIN_MM,
        help=f"3D body overhang expansion margin in mm around connectors and tall components (default: {DEFAULT_BODY_OVERHANG_MARGIN_MM})",
    )
    parser.add_argument(
        "--solver",
        choices=["cpsat", "greedy"],
        default="cpsat",
        help="Placement solver backend (default: cpsat when OR-Tools is available, else greedy)",
    )
    parser.add_argument(
        "--normalize-font",
        action="store_true",
        help="Auto-upsize undersized visible SilkS text to >= --min-height-mm / >= --min-stroke-mm",
    )
    parser.add_argument(
        "--min-height-mm",
        type=float,
        default=DEFAULT_NORM_HEIGHT_MM,
        help=f"Minimum SilkS character height in mm for --normalize-font (default: {DEFAULT_NORM_HEIGHT_MM})",
    )
    parser.add_argument(
        "--min-stroke-mm",
        type=float,
        default=DEFAULT_NORM_STROKE_MM,
        help=f"Minimum SilkS stroke thickness in mm for --normalize-font and --fix-graphic-stroke (default: {DEFAULT_NORM_STROKE_MM})",
    )
    parser.add_argument(
        "--font-face",
        type=str,
        default=None,
        help="Optional explicit font face for --normalize-font (default preserves KiCad vector stroke font)",
    )
    parser.add_argument(
        "--fix-graphic-stroke",
        action="store_true",
        help="Widen thin SilkS graphic strokes (fp_line/fp_arc/fp_rect/fp_circle/fp_poly) to >= --min-stroke-mm while preserving Pin-1 markers",
    )
    parser.add_argument(
        "--commit-feasible",
        "--best-effort",
        dest="commit_feasible",
        action="store_true",
        help="Atomically commit all legally placed labels even when some dense passives remain unresolved (still exits 3 unless --allow-proven-partial applies)",
    )
    parser.add_argument(
        "--allow-proven-partial",
        action="store_true",
        help="Exit 0 with SILK_PARTIAL_PROVEN_UNPLACEABLE warning if unresolved_ratio <= 10%% and zero unresolved ICs/polarized parts",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=15.0,
        help="CP-SAT solver timeout in seconds (default: 15.0)",
    )
    parser.add_argument(
        "--assembly-drawing-only",
        action="store_true",
        help="Explicitly allow boards without SilkS reference designators (emits SILK_ASSEMBLY_DRAWING_ONLY warning instead of failing SILK_REFDES_STRIPPED)",
    )
    parser.add_argument("--out", type=Path, help="Audit JSON output, or output .kicad_pcb with --apply (default in-place)")
    parser.add_argument("--self-test", action="store_true", help="Run built-in silkscreen CP-SAT, ambiguity, association v2, font/stroke, partial-commit & anti-cheat self-tests")
    parser.add_argument("--report-out", type=Path, help="Write a JSON report, including with --apply")
    return parser.parse_args()


def _main_inner(args: argparse.Namespace, report_path: Path | None) -> int:
    if args.self_test:
        return run_self_test(report_path)

    if not args.pcb:
        raise ValueError("--pcb is required")

    if args.place_legend:
        rc, res = place_board_legend(
            args.pcb,
            args.anchor or "",
            args.text or "",
            side=args.side,
            font_size_mm=args.font_size_mm,
            min_stroke_mm=args.min_stroke_mm,
            out_path=args.out,
            dry_run=bool(args.dry_run or args.audit_only),
            body_overhang_margin_mm=args.body_overhang_margin_mm,
        )
    elif args.apply and not args.dry_run and not args.audit_only:
        rc, res = place_silkscreen(
            args.pcb,
            args.out or args.pcb,
            assembly_drawing_only=args.assembly_drawing_only,
            normalize_font=args.normalize_font,
            min_height_mm=args.min_height_mm,
            min_stroke_mm=args.min_stroke_mm,
            font_face=args.font_face,
            fix_graphic_stroke=args.fix_graphic_stroke,
            solver=args.solver,
            commit_feasible=args.commit_feasible,
            allow_proven_partial=args.allow_proven_partial,
            timeout_s=args.timeout,
            max_passive_tether_mm=args.max_passive_tether_mm,
            max_ic_tether_mm=args.max_ic_tether_mm,
            body_overhang_margin_mm=args.body_overhang_margin_mm,
            allow_reverse_silk_refs=args.allow_reverse_silk_refs,
            nudge_board_legends=args.nudge_board_legends,
        )
    else:
        rc, res = audit_silkscreen(
            args.pcb,
            assembly_drawing_only=args.assembly_drawing_only,
            max_passive_tether_mm=args.max_passive_tether_mm,
            max_ic_tether_mm=args.max_ic_tether_mm,
            body_overhang_margin_mm=args.body_overhang_margin_mm,
            allow_reverse_silk_refs=args.allow_reverse_silk_refs,
        )
    _emit_report(res, report_path)
    return rc


def main() -> int:
    args = _parse_args()
    do_apply = bool((args.apply or args.place_legend) and not args.dry_run and not args.audit_only)
    report_path = args.report_out or (None if do_apply else args.out)
    try:
        if report_path is not None and any(
            p and p.resolve() == report_path.resolve() for p in (args.pcb, args.out if do_apply else None)
        ):
            report_path = None
            raise ValueError("JSON report and PCB paths must be distinct.")
        return _main_inner(args, report_path)
    except Exception as exc:
        report = {"status": "ERROR", "exit_code": EXIT_VALIDATION_INCOMPLETE, "error": f"{type(exc).__name__}: {exc}"}
        try:
            _emit_report(report, report_path)
        except OSError:
            _emit_report(report, None)
        return EXIT_VALIDATION_INCOMPLETE


if __name__ == "__main__":
    sys.exit(main())

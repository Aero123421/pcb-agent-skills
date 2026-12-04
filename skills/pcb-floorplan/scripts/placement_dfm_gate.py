#!/usr/bin/env python3
"""Physical & DFM/DFA placement verification gate for KiCad .kicad_pcb boards (v7.1.0).

Directly parses `.kicad_pcb` S-expressions (zero GUI dependency) and checks:
  1. Single-sided vs double-sided assembly enforcement (`--sides single|double` / `--max-assembly-sides 1|2`)
     and single-side assembly discipline (`UNNECESSARY_DOUBLE_SIDED_ASSEMBLY`).
  2. Official JLCPCB 2026-09-09 package-pair spacing matrix (0402/0603/0805/1206/SOT/SOP/QFP/QFN/BGA).
  3. MLCC board-edge flex-crack clearance (<1.5 mm violation; <5.0 mm warning) & general edge margin
     with explicit `--allowed-overhang-refs` support (e.g. intentional RF antenna overhangs).
  4. 0402 thermal symmetry / tombstone risk screening (asymmetric pad areas, trace width imbalance,
     and one-sided direct via thermal sink proximity).
  5. Mounting-hole screw-head pad collision & geometric symmetry check.
  6. Real-disk + tolerance Via-in-Pad (VIPPO) & pad-edge encroachment detection on exposed SMD pads:
       - Inspects BOTH standalone board `(via ...)` objects AND footprint-internal plated `(pad ... thru_hole ...)`.
       - Excludes true unplated `np_thru_hole` (NPTH) mechanical drills from PTH VIPPO candidates.
       - Detects BOTH center-inside-pad hits AND edge-grazing drill-disk encroachment (drill_r + tol).
       - Supports per-pad `--allow-vippo-pads U1.25,U2.9` or whole-board `--allow-vippo`.
  7. THT finished-hole tolerance stack (`-0.08 mm`) & minimum annular ring audit (2L >= 0.18 mm, 4L+ >= 0.13 mm).
  8. Large exposed thermal pad (EP > 4.0 mm^2) solder-paste coverage (>75% window-pane warning)
     and 3D model completeness / placeholder screening (`MISSING_3D_MODEL`, `PLACEHOLDER_3D_MODEL`).
  9. Heavy-copper outer fine-pitch escape screening (`FINE_PITCH_HEAVY_COPPER_ESCAPE_RISK`).
 10. Edge-entry connector mating-vector outward orientation (`CONNECTOR_FACING_INWARD`),
     wire-entry corridor clearance (`CONNECTOR_ENTRY_BLOCKED`), and un-declared pin protrusion
     (`CONNECTOR_EDGE_PROTRUSION`).

Semantic exit codes:
    0 = PASS (zero physical/DFM placement violations)
    3 = DESIGN_VIOLATION (one or more placement/DFM/VIPPO/annular/connector/3D-model violations found)
    4 = VALIDATION_INCOMPLETE (missing/unparseable PCB, missing Edge.Cuts outline, or internal error)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


EXIT_PASS = 0
EXIT_DESIGN_VIOLATION = 3
EXIT_VALIDATION_INCOMPLETE = 4

EDGE_ENTRY_CONN_REF_RE = re.compile(r"^(?:J|CN|P|CON|TB|USB|X)(?:\d|$|_)", re.IGNORECASE)
EDGE_ENTRY_CONN_KW_RE = re.compile(
    r"(?:TERMINALBLOCK|PHOENIX|MOLEX|JST|USB|RJ45|HORIZONTAL|ANGLED|RIGHTANGLE|RIGHT_ANGLE|"
    r"HEADER_.*HORIZONTAL|BARRELJACK|BARREL_JACK|COAXIAL.*SMA|BNC|PTSM|EDGE_?CONN|_EDGE(?:$|[_-]))",
    re.IGNORECASE,
)
PROTRUSION_EXEMPT_CONN_RE = re.compile(r"(?:USB|RJ45|COAXIAL|SMA_JACK|SMA_EDGE|CONN_COAX|_SMA(?:$|[_-]))", re.IGNORECASE)
NON_3D_MODEL_REF_RE = re.compile(r"^(?:FID|H|MH|TP|NT)(?:\d*$|[_-].*$)", re.IGNORECASE)
NON_3D_MODEL_FP_RE = re.compile(r"(?:MOUNTINGHOLE|FIDUCIAL|TESTPOINT|NETTIE|NET_TIE|LOGO|GRAPHIC|MECH)", re.IGNORECASE)
PLACEHOLDER_3D_MODEL_RE = re.compile(r"(?:^|[/\\_\-])(?:XXX|TBD|PLACEHOLDER|DUMMY)(?:$|[./\\_\-])", re.IGNORECASE)
HEAVY_POWER_PKG_RE = re.compile(
    r"(?:TO[-_]?252|DPAK|D2PAK|TO[-_]?263|SMC|DO[-_]?214AB|POWERPAK|2512|LFPAK|SO[-_]?8FL|DIRECTFET)",
    re.IGNORECASE,
)

PACKAGE_PAIR_SPACING_MM: dict[tuple[str, str], float] = {
    ("0402", "0402"): 0.15,
    ("0402", "0603"): 0.18,
    ("0402", "0805"): 0.18,
    ("0402", "1206"): 0.25,
    ("0402", "SOT"): 0.20,
    ("0402", "SOP"): 0.40,
    ("0402", "QFP"): 0.50,
    ("0402", "QFN"): 1.00,
    ("0603", "0603"): 0.18,
    ("0603", "0805"): 0.18,
    ("0805", "0805"): 0.18,
    ("1206", "1206"): 0.35,
    ("SOP", "SOP"): 0.50,
    ("QFN", "QFN"): 1.00,
    ("QFP", "QFP"): 1.25,
    ("BGA", "BGA"): 2.00,
}


def _pair_min_spacing(cls_a: str, cls_b: str) -> float:
    if (cls_a, cls_b) in PACKAGE_PAIR_SPACING_MM:
        return PACKAGE_PAIR_SPACING_MM[(cls_a, cls_b)]
    if (cls_b, cls_a) in PACKAGE_PAIR_SPACING_MM:
        return PACKAGE_PAIR_SPACING_MM[(cls_b, cls_a)]
    if "BGA" in (cls_a, cls_b):
        return 1.50
    if "QFP" in (cls_a, cls_b) or "QFN" in (cls_a, cls_b):
        return 0.50
    return 0.15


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
            stack[-1].append(tok[1:-1] if (tok.startswith('"') and tok.endswith('"') and len(tok) >= 2) else tok)
    return root


def _find_child(node: list[Any], tag: str) -> list[Any] | None:
    for c in node[1:]:
        if isinstance(c, list) and c and c[0] == tag:
            return c
    return None


def _find_children(node: list[Any], tag: str) -> list[list[Any]]:
    return [c for c in node[1:] if isinstance(c, list) and c and c[0] == tag]


def _parse_at(node: list[Any]) -> tuple[float, float, float]:
    at = _find_child(node, "at")
    if not at or len(at) < 3:
        return 0.0, 0.0, 0.0
    x = float(at[1])
    y = float(at[2])
    ang = float(at[3]) if len(at) >= 4 else 0.0
    return x, y, ang


def _rot_pt(lx: float, ly: float, deg: float) -> tuple[float, float]:
    rad = math.radians(-deg)
    ca, sa = math.cos(rad), math.sin(rad)
    return lx * ca - ly * sa, lx * sa + ly * ca


def _classify_package(fp_name: str) -> str:
    txt = fp_name.upper()
    if any(k in txt for k in ("BGA", "WLCSP", "CSP", "FBGA")):
        return "BGA"
    if any(k in txt for k in ("QFP", "LQFP", "TQFP", "PQFP")):
        return "QFP"
    if any(k in txt for k in ("QFN", "DFN", "VQFN", "WQFN", "UFQFN", "MLF", "SON")):
        return "QFN"
    if any(k in txt for k in ("SOIC", "SOP", "SSOP", "TSSOP", "MSOP", "VSOP", "SOJ")):
        return "SOP"
    if any(k in txt for k in ("SOT-", "SOT23", "SOT223", "SOT89", "SOT323", "SC-70", "SC70", "TO-252", "TO-263")):
        return "SOT"
    for code in ("0402", "0603", "0805", "1206"):
        if re.search(rf"(?:^|[_\-\s]){code}(?:$|[_\-\s])", txt):
            return code
    return "OTHER"


def _is_non_assembly_footprint(fp_name: str, ref: str, attrs: set[str], pads: list[dict[str, Any]]) -> bool:
    txt = f"{fp_name} {ref}".upper()
    if "dnp" in attrs or "exclude_from_bom" in attrs or "exclude_from_pos_files" in attrs:
        return True
    if any(k in txt for k in ("MOUNTINGHOLE", "FIDUCIAL", "TESTPOINT", "LOGO", "GRAPHIC", "MECH")):
        return True
    if re.match(r"^(?:H|MH|FID|TP|G)\d*$", ref.upper()):
        return True
    if not pads or all(p["type"] == "np_thru_hole" for p in pads):
        return True
    return False


def _is_edge_connector(fp_name: str, ref: str) -> bool:
    txt = f"{fp_name} {ref}".upper()
    return any(
        k in txt
        for k in (
            "USB", "CONN", "JACK", "RJ45", "HDMI", "SMA", "BARREL", "HEADER",
            "SWITCH", "BUTTON", "SD_", "MICROSD", "CARD", "TERMINAL", "FPC", "FFC", "JST",
        )
    )


def _is_mounting_hole(fp_name: str, ref: str, pads: list[dict[str, Any]]) -> tuple[bool, float]:
    txt = f"{fp_name} {ref}".upper()
    max_drill = max((p["drill"] for p in pads if p["type"] in ("np_thru_hole", "thru_hole")), default=0.0)
    if "MOUNTINGHOLE" in txt or re.match(r"^(?:H|MH)\d+$", ref.upper()):
        return True, max(max_drill, 2.2)
    if pads and all(p["type"] == "np_thru_hole" for p in pads) and max_drill >= 2.0:
        return True, max_drill
    return False, 0.0


def _segment_distance_to_aabb(
    x1: float, y1: float, x2: float, y2: float, hx: float, hy: float
) -> float:
    """Exact minimum Euclidean distance between segment [(x1,y1),(x2,y2)] and axis-aligned box [-hx,hx]x[-hy,hy].
    Returns <= 0.0 if the segment intersects or lies inside the box.
    """
    def _pt_dist(px: float, py: float) -> float:
        qx = abs(px) - hx
        qy = abs(py) - hy
        if qx <= 0.0 and qy <= 0.0:
            return max(qx, qy)
        return math.hypot(max(qx, 0.0), max(qy, 0.0))

    dx = x2 - x1
    dy = y2 - y1
    seg_len_sq = dx * dx + dy * dy
    if seg_len_sq < 1e-12:
        return _pt_dist(x1, y1)

    # Liang-Barsky intersection check against [-hx, hx] x [-hy, hy]
    t0, t1 = 0.0, 1.0
    for p, q in ((-dx, x1 + hx), (dx, hx - x1), (-dy, y1 + hy), (dy, hy - y1)):
        if abs(p) < 1e-12:
            if q < 0.0:
                t0 = 2.0
                break
        else:
            r = q / p
            if p < 0.0:
                if r > t1:
                    t0 = 2.0
                    break
                if r > t0:
                    t0 = r
            else:
                if r < t0:
                    t0 = 2.0
                    break
                if r < t1:
                    t1 = r
    if t0 <= t1 and 0.0 <= t0 <= 1.0:
        # Intersects box: return negative depth at midpoint of clipped segment
        tm = 0.5 * (t0 + t1)
        return _pt_dist(x1 + tm * dx, y1 + tm * dy)

    # Disjoint: minimum occurs either at endpoints, or closest point on segment to one of the 4 corners,
    # or orthogonal projection onto one of the 4 box edges.
    best = min(_pt_dist(x1, y1), _pt_dist(x2, y2))
    # Closest point on segment to each box corner
    for cx in (-hx, hx):
        for cy in (-hy, hy):
            t = max(0.0, min(1.0, ((cx - x1) * dx + (cy - y1) * dy) / seg_len_sq))
            best = min(best, _pt_dist(x1 + t * dx, y1 + t * dy))
    # Intersections of segment with x = +/-hx and y = +/-hy lines
    if abs(dx) > 1e-12:
        for cx in (-hx, hx):
            t = (cx - x1) / dx
            if 0.0 < t < 1.0:
                best = min(best, _pt_dist(cx, y1 + t * dy))
    if abs(dy) > 1e-12:
        for cy in (-hy, hy):
            t = (cy - y1) / dy
            if 0.0 < t < 1.0:
                best = min(best, _pt_dist(x1 + t * dx, cy))
    return best


@dataclass
class PadInfo:
    number: str
    pad_type: str
    wx: float
    wy: float
    w: float
    h: float
    angle: float
    drill: float
    layers: set[str]
    paste_ratio: float | None = None
    net: str = ""
    pad_shape: str = "rect"
    drill_x: float = 0.0
    drill_y: float = 0.0
    drill_is_oval: bool = False
    drill_ox: float = 0.0
    drill_oy: float = 0.0

    @property
    def drill_wx(self) -> float:
        rx, _ = _rot_pt(self.drill_ox, self.drill_oy, self.angle)
        return self.wx + rx

    @property
    def drill_wy(self) -> float:
        _, ry = _rot_pt(self.drill_ox, self.drill_oy, self.angle)
        return self.wy + ry

    @property
    def min_annular_ring_mm(self) -> float:
        """Exact 2-axis annular ring along pad's local X and Y axes (supports round & slotted/oval PTH + offset)."""
        dx = self.drill_x if self.drill_x > 0.0 else self.drill
        dy = self.drill_y if self.drill_y > 0.0 else self.drill
        ring_x = (self.w - dx) / 2.0 - abs(self.drill_ox)
        ring_y = (self.h - dy) / 2.0 - abs(self.drill_oy)
        return min(ring_x, ring_y)

    def drill_capsule_endpoints_and_radius(self) -> tuple[tuple[float, float], tuple[float, float], float]:
        """Return ((ax, ay), (bx, by), radius) in world coords for a round disk or rotated oval/slotted capsule."""
        dx = self.drill_x if self.drill_x > 0.0 else self.drill
        dy = self.drill_y if self.drill_y > 0.0 else self.drill
        cx, cy = self.drill_wx, self.drill_wy
        if abs(dx - dy) < 1e-6:
            return (cx, cy), (cx, cy), dx / 2.0
        if dx > dy:
            half_span = (dx - dy) / 2.0
            r = dy / 2.0
            ux, uy = _rot_pt(half_span, 0.0, self.angle)
        else:
            half_span = (dy - dx) / 2.0
            r = dx / 2.0
            ux, uy = _rot_pt(0.0, half_span, self.angle)
        return (cx - ux, cy - uy), (cx + ux, cy + uy), r

    @property
    def bbox(self) -> tuple[float, float, float, float]:
        rad = math.radians(-self.angle)
        ca, sa = abs(math.cos(rad)), abs(math.sin(rad))
        ew = self.w * ca + self.h * sa
        eh = self.w * sa + self.h * ca
        return (self.wx - ew / 2.0, self.wy - eh / 2.0, self.wx + ew / 2.0, self.wy + eh / 2.0)

    @property
    def area(self) -> float:
        return self.w * self.h

    def point_distance_to_rect(self, x: float, y: float) -> float:
        """Exact Euclidean distance from (x, y) to this pad's oriented rectangle (<= 0 if inside)."""
        dx, dy = x - self.wx, y - self.wy
        rad = math.radians(self.angle)
        ca, sa = math.cos(rad), math.sin(rad)
        lx = dx * ca - dy * sa
        ly = dx * sa + dy * ca
        hx, hy = self.w / 2.0, self.h / 2.0
        qx = abs(lx) - hx
        qy = abs(ly) - hy
        if qx <= 0.0 and qy <= 0.0:
            return max(qx, qy)
        return math.hypot(max(qx, 0.0), max(qy, 0.0))

    def capsule_distance_to_rect(
        self, p1: tuple[float, float], p2: tuple[float, float]
    ) -> float:
        """Exact Euclidean distance from world centerline segment [p1, p2] to this pad's oriented rectangle."""
        rad = math.radians(self.angle)
        ca, sa = math.cos(rad), math.sin(rad)
        dx1, dy1 = p1[0] - self.wx, p1[1] - self.wy
        dx2, dy2 = p2[0] - self.wx, p2[1] - self.wy
        lx1, ly1 = dx1 * ca - dy1 * sa, dx1 * sa + dy1 * ca
        lx2, ly2 = dx2 * ca - dy2 * sa, dx2 * sa + dy2 * ca
        return _segment_distance_to_aabb(lx1, ly1, lx2, ly2, self.w / 2.0, self.h / 2.0)


@dataclass
class FootprintInfo:
    ref: str
    name: str
    side: str
    x: float
    y: float
    angle: float
    pkg_class: str
    attrs: set[str]
    pads: list[PadInfo] = field(default_factory=list)
    bbox: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    non_assembly: bool = False
    is_connector: bool = False
    is_mlcc: bool = False
    is_mounting_hole: bool = False
    mounting_drill: float = 0.0
    value: str = ""
    fab_bbox: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    crtyd_bbox: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    wire_entry_deg_prop: float | None = None
    local_entry_vec: tuple[float, float] | None = None
    is_edge_entry_connector: bool = False
    models: list[dict[str, Any]] = field(default_factory=list)


def _bbox_gap(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    dx = max(0.0, max(a[0] - b[2], b[0] - a[2]))
    dy = max(0.0, max(a[1] - b[3], b[1] - a[3]))
    if dx == 0.0 and dy == 0.0:
        ox = min(a[2], b[2]) - max(a[0], b[0])
        oy = min(a[3], b[3]) - max(a[1], b[1])
        return -min(ox, oy)
    return math.hypot(dx, dy)


def _extract_board_outline(top_nodes: list[Any]) -> tuple[float, float, float, float] | None:
    xs: list[float] = []
    ys: list[float] = []
    for node in top_nodes:
        if not isinstance(node, list) or not node:
            continue
        tag = node[0]
        if tag not in ("gr_line", "gr_rect", "gr_poly", "gr_arc", "gr_circle"):
            continue
        lay = _find_child(node, "layer")
        if not lay or len(lay) < 2 or str(lay[1]) != "Edge.Cuts":
            continue
        for pt_tag in ("start", "end", "mid", "center"):
            pt = _find_child(node, pt_tag)
            if pt and len(pt) >= 3:
                xs.append(float(pt[1]))
                ys.append(float(pt[2]))
        if tag == "gr_circle":
            c = _find_child(node, "center")
            e = _find_child(node, "end")
            if c and e:
                r = math.hypot(float(e[1]) - float(c[1]), float(e[2]) - float(c[2]))
                xs.extend([float(c[1]) - r, float(c[1]) + r])
                ys.extend([float(c[2]) - r, float(c[2]) + r])
        pts = _find_child(node, "pts")
        if pts:
            for xy in _find_children(pts, "xy"):
                if len(xy) >= 3:
                    xs.append(float(xy[1]))
                    ys.append(float(xy[2]))
    if not xs or not ys:
        return None
    return (min(xs), min(ys), max(xs), max(ys))


def _count_copper_layers(pcb_root: list[Any]) -> int:
    layers_node = _find_child(pcb_root, "layers")
    if not layers_node:
        return 4
    cnt = 0
    for item in layers_node[1:]:
        if isinstance(item, list) and len(item) >= 3 and str(item[1]).endswith(".Cu"):
            cnt += 1
    return cnt if cnt >= 2 else 4


def _load_parts_lock_meta(parts_lock_path: Path | None) -> dict[str, Any]:
    """Read optional connector/3D metadata from parts.lock.json."""
    out: dict[str, Any] = {
        "wire_entry_deg": {},
        "allow_edge_overhang": set(),
        "strict_3d_models": False,
    }
    if parts_lock_path is None or not parts_lock_path.is_file():
        return out
    try:
        data = json.loads(parts_lock_path.read_text(encoding="utf-8"))
    except Exception:
        return out
    if not isinstance(data, dict):
        return out
    if data.get("strict_3d_models") is True:
        out["strict_3d_models"] = True
    for entry in (data.get("parts") or []):
        if not isinstance(entry, dict):
            continue
        ref = str(entry.get("ref") or "").strip().upper()
        if not ref:
            continue
        for k in ("wire_entry_deg", "mating_angle_deg"):
            val = entry.get(k)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
                out["wire_entry_deg"][ref] = float(val)
                break
        if entry.get("allow_edge_overhang") is True:
            out["allow_edge_overhang"].add(ref)
    return out


def _is_edge_entry_connector_fp(
    fp_name: str,
    ref: str,
    value: str,
    has_explicit_entry_deg: bool,
) -> bool:
    if has_explicit_entry_deg:
        return True
    ref_s = ref.strip().upper()
    up_name = fp_name.upper()
    up_val = value.upper()
    # Never classify diodes (e.g. DO-214AC "SMA" package) as coaxial SMA connectors
    if re.match(r"^D(?:\d|$|_)", ref_s) or "DIODE" in up_name:
        return False
    # Exclude explicitly vertical top-entry headers/connectors
    if "VERTICAL" in up_name and not any(k in up_name for k in ("HORIZONTAL", "ANGLED", "RIGHTANGLE", "RIGHT_ANGLE")):
        return False
    if EDGE_ENTRY_CONN_REF_RE.match(ref_s):
        if EDGE_ENTRY_CONN_KW_RE.search(up_name) or EDGE_ENTRY_CONN_KW_RE.search(up_val):
            return True
        if re.search(r"(?:^|[_\-\s])SMA(?:$|[_\-\s])", up_name):
            return True
    elif any(k in up_name for k in ("TERMINALBLOCK", "PHOENIX", "USB_C", "USB4", "RJ45", "BARRELJACK")):
        return True
    return False


def _infer_local_entry_vector(
    node: list[Any],
    fp_name: str,
    local_elec_pads: list[tuple[float, float]],
    local_all_pads: list[tuple[float, float]],
) -> tuple[float, float] | None:
    """Infer connector wire/mating entry direction in footprint LOCAL coords from Fab/CrtYd/SilkS + pad asymmetry."""
    pads_use = local_elec_pads if local_elec_pads else local_all_pads
    if not pads_use:
        return None
    pcx = sum(p[0] for p in pads_use) / len(pads_use)
    pcy = sum(p[1] for p in pads_use) / len(pads_use)
    px_span = max(p[0] for p in pads_use) - min(p[0] for p in pads_use)
    py_span = max(p[1] for p in pads_use) - min(p[1] for p in pads_use)

    fab_xs: list[float] = []
    fab_ys: list[float] = []
    crt_xs: list[float] = []
    crt_ys: list[float] = []
    fab_lines: list[tuple[float, float, float, float]] = []
    silk_polys: list[tuple[float, float]] = []

    for gtag in ("fp_line", "fp_rect", "fp_poly"):
        for gnode in _find_children(node, gtag):
            gl = _find_child(gnode, "layer")
            gls = str(gl[1]) if gl and len(gl) >= 2 else ""
            pts_l: list[tuple[float, float]] = []
            if gtag in ("fp_line", "fp_rect"):
                st = _find_child(gnode, "start")
                en = _find_child(gnode, "end")
                if st and en and len(st) >= 3 and len(en) >= 3:
                    x1, y1 = float(st[1]), float(st[2])
                    x2, y2 = float(en[1]), float(en[2])
                    pts_l.extend([(x1, y1), (x2, y2)])
                    if gtag == "fp_line" and gls.endswith(".Fab"):
                        fab_lines.append((x1, y1, x2, y2))
            else:
                pts_n = _find_child(gnode, "pts")
                if pts_n:
                    for xy in _find_children(pts_n, "xy"):
                        if len(xy) >= 3:
                            pts_l.append((float(xy[1]), float(xy[2])))
                if pts_l and gls.endswith((".SilkS", ".Silkscreen")):
                    mx = sum(p[0] for p in pts_l) / len(pts_l)
                    my = sum(p[1] for p in pts_l) / len(pts_l)
                    silk_polys.append((mx, my))
            if gls.endswith(".Fab"):
                for lx, ly in pts_l:
                    fab_xs.append(lx)
                    fab_ys.append(ly)
            elif gls.endswith(".CrtYd"):
                for lx, ly in pts_l:
                    crt_xs.append(lx)
                    crt_ys.append(ly)

    bxs = fab_xs if fab_xs else crt_xs
    bys = fab_ys if fab_ys else crt_ys
    if not bxs or not bys:
        return None
    fx0, fx1 = min(bxs), max(bxs)
    fy0, fy1 = min(bys), max(bys)
    fcx = 0.5 * (fx0 + fx1)
    fcy = 0.5 * (fy0 + fy1)
    fw = max(fx1 - fx0, 1e-6)
    fh = max(fy1 - fy0, 1e-6)

    dx_c = fcx - pcx
    dy_c = fcy - pcy
    asym_len = math.hypot(dx_c, dy_c)

    # 1. Strong geometric offset between solder pads and body housing (USB-C, Phoenix MC, Molex, JST, RJ45, edge headers)
    if asym_len >= 0.80:
        if abs(dx_c) >= abs(dy_c):
            return (1.0 if dx_c > 0.0 else -1.0, 0.0)
        return (0.0, 1.0 if dy_c > 0.0 else -1.0)

    # 2. Corner chamfer/bevel on F.Fab (standard KiCad TerminalBlock_Phoenix MKDS/MPT, WAGO, PTSM wire-entry face)
    if abs(dx_c) < 0.10 and abs(dy_c) >= 0.15:
        pin_row_horiz = True
    elif abs(dy_c) < 0.10 and abs(dx_c) >= 0.15:
        pin_row_horiz = False
    else:
        pin_row_horiz = px_span >= py_span
    for x1, y1, x2, y2 in fab_lines:
        ldx = abs(x2 - x1)
        ldy = abs(y2 - y1)
        seg_len = math.hypot(ldx, ldy)
        if not (0.30 <= seg_len <= 3.5 and ldx > 0.15 and ldy > 0.15 and 0.5 <= (ldx / ldy) <= 2.0):
            continue
        mx = 0.5 * (x1 + x2)
        my = 0.5 * (y1 + y2)
        if pin_row_horiz:
            # Check proximity to +Y or -Y outer Fab wall
            if abs(my - fy1) < 0.35 * fh and abs(my - fy1) < abs(my - fy0):
                return (0.0, 1.0)
            if abs(my - fy0) < 0.35 * fh and abs(my - fy0) < abs(my - fy1):
                return (0.0, -1.0)
        else:
            if abs(mx - fx1) < 0.35 * fw and abs(mx - fx1) < abs(mx - fx0):
                return (1.0, 0.0)
            if abs(mx - fx0) < 0.35 * fw and abs(mx - fx0) < abs(mx - fx1):
                return (-1.0, 0.0)

    # 3. Moderate pad-vs-body centroid asymmetry (>= 0.25 mm)
    if asym_len >= 0.25:
        if abs(dx_c) >= abs(dy_c):
            return (1.0 if dx_c > 0.0 else -1.0, 0.0)
        return (0.0, 1.0 if dy_c > 0.0 else -1.0)

    # 4. Filled SilkS triangle/arrow outside outer housing wall
    for sx, sy in silk_polys:
        if pin_row_horiz:
            if sy >= fy1 - 0.2:
                return (0.0, 1.0)
            if sy <= fy0 + 0.2:
                return (0.0, -1.0)
        else:
            if sx >= fx1 - 0.2:
                return (1.0, 0.0)
            if sx <= fx0 + 0.2:
                return (-1.0, 0.0)

    # 5. KiCad library horizontal terminal-block / right-angle convention fallback when pads form a clear row
    if any(k in fp_name.upper() for k in ("TERMINALBLOCK", "PHOENIX", "HORIZONTAL", "ANGLED", "RIGHTANGLE")):
        if px_span > py_span + 0.5:
            return (0.0, 1.0)
        if py_span > px_span + 0.5:
            return (1.0, 0.0)

    return None


def _is_excluded_from_3d_check(fp: FootprintInfo) -> bool:
    if fp.non_assembly:
        return True
    if NON_3D_MODEL_REF_RE.match(fp.ref.strip()):
        return True
    if NON_3D_MODEL_FP_RE.search(fp.name):
        return True
    return False


_KICAD_3D_ENV_VARS: tuple[str, ...] = (
    "KICAD10_3DMODEL_DIR",
    "KICAD9_3DMODEL_DIR",
    "KICAD8_3DMODEL_DIR",
    "KICAD7_3DMODEL_DIR",
    "KICAD6_3DMODEL_DIR",
    "KICAD_3DMODEL_DIR",
    "KISYS3DMOD",
)
_STD_KICAD_3D_REL_RE = re.compile(
    r"^[^/\\]+\.3dshapes[/\\][^/\\]+\.(?:step|stp|wrl|wrz)$",
    re.IGNORECASE,
)


def _populated_host_kicad_3d_dirs() -> list[Path]:
    """Return populated standard host KiCad 3D model root directories that exist on disk."""
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    xdg_home = Path(xdg).expanduser() if xdg else (Path.home() / ".local" / "share")
    candidates = [
        Path("/usr/share/kicad/3dmodels"),
        Path("/usr/share/kicad10/3dmodels"),
        Path("/usr/local/share/kicad/3dmodels"),
        Path.home() / ".local" / "share" / "kicad" / "3dmodels",
        Path.home() / ".local" / "share" / "kicad" / "10.0" / "3dmodels",
        xdg_home / "pcb-agent-skills" / "kicad-share" / "3dmodels",
    ]
    roots: list[Path] = []
    seen: set[Path] = set()
    for d in candidates:
        if not d.is_dir():
            continue
        try:
            rd = d.resolve()
        except OSError:
            rd = d
        if rd in seen:
            continue
        seen.add(rd)
        # Only count as a populated KiCad 3D root if it actually contains files or .3dshapes dirs
        try:
            if any(rd.iterdir()):
                roots.append(rd)
        except OSError:
            continue
    return roots


def _resolve_model_path_status(mpath: str, pcb_dir: Path) -> tuple[str, Path | None]:
    """Resolve a footprint `(model ...)` path against project dir, env vars, and standard KiCad 3D dirs.

    Returns `(status, resolved_path)` where `status` is one of:
      - `"exists"`: resolved file exists on disk
      - `"missing"`: base directory resolved on disk and file does not exist (or path is empty)
      - `"unresolved_std_kicad"`: canonical `${KICAD*_3DMODEL_DIR}/<Lib>.3dshapes/<Model>.step|wrl`
        path when no KiCad 3D root is installed/set on this host
      - `"unresolved_env"`: env-var path that cannot be resolved on disk and is NOT a valid
        canonical KiCad `.3dshapes` library model path (or contains placeholder tokens)
    """
    s = mpath.strip()
    if not s:
        return "missing", None
    if "${KIPRJMOD}" in s:
        rel = s.replace("${KIPRJMOD}", "").lstrip("/\\")
        cand = pcb_dir / rel
        return ("exists", cand) if cand.is_file() else ("missing", cand)

    var_m = re.match(r"^\$\{([A-Za-z0-9_]+)\}[/\\](.*)$", s)
    if var_m:
        var_name = var_m.group(1)
        rel_tail = var_m.group(2).lstrip("/\\")
        env_dir = os.environ.get(var_name, "").strip()
        if env_dir and Path(env_dir).expanduser().is_dir():
            cand = Path(env_dir).expanduser() / rel_tail
            return ("exists", cand) if cand.is_file() else ("missing", cand)

        if var_name in _KICAD_3D_ENV_VARS:
            # Also check any other set KICAD*_3DMODEL_DIR env var or populated standard host dir
            search_roots: list[Path] = []
            for ev in _KICAD_3D_ENV_VARS:
                ev_val = os.environ.get(ev, "").strip()
                if ev_val and Path(ev_val).expanduser().is_dir():
                    search_roots.append(Path(ev_val).expanduser())
            search_roots.extend(_populated_host_kicad_3d_dirs())
            if search_roots:
                for root in search_roots:
                    cand = root / rel_tail
                    if cand.is_file():
                        return "exists", cand
                return "missing", (search_roots[0] / rel_tail)

            # No KiCad 3D root is installed or configured on this host:
            # distinguish canonical <Lib>.3dshapes/<Model>.step|wrl vs fake/malformed/placeholder paths.
            if _STD_KICAD_3D_REL_RE.match(rel_tail) and not PLACEHOLDER_3D_MODEL_RE.search(rel_tail):
                return "unresolved_std_kicad", None
            return "unresolved_env", None

        return "unresolved_env", None

    p = Path(s)
    if p.is_absolute():
        return ("exists", p) if p.is_file() else ("missing", p)
    cand = pcb_dir / p
    return ("exists", cand) if cand.is_file() else ("missing", cand)


def _resolve_model_local_exists(mpath: str, pcb_dir: Path) -> bool | None:
    """Return True/False if model path can be resolved on disk locally, or None if it points to an unset KiCad var."""
    status, _ = _resolve_model_path_status(mpath, pcb_dir)
    if status == "exists":
        return True
    if status == "missing":
        return False
    return None


def _load_parts_lock_mlcc_map(parts_lock_path: Path | None) -> dict[str, bool]:
    """Optional Ref -> is_mlcc map from parts.lock.json (distinguishes MLCC vs electrolytic/tantalum/film)."""
    if parts_lock_path is None or not parts_lock_path.is_file():
        return {}
    try:
        data = json.loads(parts_lock_path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    out: dict[str, bool] = {}
    for entry in (data.get("parts") or []) if isinstance(data, dict) else []:
        if not isinstance(entry, dict):
            continue
        ref = str(entry.get("ref") or "").strip().upper()
        if not ref:
            continue
        cat = str(entry.get("category") or "").strip().lower()
        diel = str(entry.get("dielectric") or "").strip().upper()
        pkg = str(entry.get("package") or "").strip().upper()
        mpn = str(entry.get("mpn") or "").strip().upper()
        non_cer = any(k in f"{cat} {diel} {pkg} {mpn}" for k in ("ELECTROLYTIC", "TANTALUM", "ALUMINUM", "POLYMER", "FILM", "SUPERCAP", "RADIAL", "AXIAL", "CASE_"))
        if non_cer:
            out[ref] = False
        elif diel in ("C0G", "NP0", "COG", "X7R", "X5R", "X6S", "X7S", "X8R", "MLCC") or "MLCC" in cat:
            out[ref] = True
    return out


def _extract_copper_design_rules(
    pcb_path: Path,
    pcb_root: list[Any],
    *,
    min_track_override: float | None = None,
    min_clearance_override: float | None = None,
    min_via_dia_override: float | None = None,
) -> dict[str, Any]:
    """Read outer copper thickness from .kicad_pcb stackup and min track/clearance/via rules from sibling .kicad_pro."""
    min_track: float | None = None
    min_clr: float | None = None
    min_via_dia: float | None = None
    outer_cu_mm: float | None = None
    source_parts: list[str] = []

    # 1. Inspect sibling .kicad_pro design rules & Default netclass
    pro_path = pcb_path.with_suffix(".kicad_pro")
    if pro_path.is_file():
        try:
            pro_data = json.loads(pro_path.read_text(encoding="utf-8"))
            if isinstance(pro_data, dict):
                rules = (
                    (pro_data.get("board") or {})
                    .get("design_settings", {})
                    .get("rules", {})
                )
                if isinstance(rules, dict):
                    for key, target in (
                        ("min_track_width", "track"),
                        ("min_clearance", "clr"),
                        ("min_via_diameter", "via"),
                    ):
                        val = rules.get(key)
                        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val) and val > 0.0:
                            if target == "track":
                                min_track = float(val)
                            elif target == "clr":
                                min_clr = float(val)
                            elif target == "via":
                                min_via_dia = float(val)
                # Fallback to Default netclass if rules omitted any value
                classes = (pro_data.get("net_settings") or {}).get("classes") or []
                if isinstance(classes, list):
                    for cls in classes:
                        if isinstance(cls, dict) and str(cls.get("name", "")).lower() == "default":
                            if min_track is None and isinstance(cls.get("track_width"), (int, float)) and float(cls["track_width"]) > 0.0:
                                min_track = float(cls["track_width"])
                            if min_clr is None and isinstance(cls.get("clearance"), (int, float)) and float(cls["clearance"]) > 0.0:
                                min_clr = float(cls["clearance"])
                            if min_via_dia is None and isinstance(cls.get("via_diameter"), (int, float)) and float(cls["via_diameter"]) > 0.0:
                                min_via_dia = float(cls["via_diameter"])
                            break
                if any(v is not None for v in (min_track, min_clr, min_via_dia)):
                    source_parts.append("kicad_pro")
        except Exception:
            pass

    # 2. Inspect .kicad_pcb (setup (stackup ...)) for outer copper thickness (e.g., 0.07 mm = 2oz)
    setup_node = _find_child(pcb_root, "setup")
    if setup_node:
        stackup_node = _find_child(setup_node, "stackup")
        if stackup_node:
            outer_thks: list[float] = []
            for lnode in _find_children(stackup_node, "layer"):
                if len(lnode) >= 2 and str(lnode[1]) in ("F.Cu", "B.Cu"):
                    tnode = _find_child(lnode, "thickness")
                    if tnode and len(tnode) >= 2:
                        try:
                            tval = float(tnode[1])
                            if math.isfinite(tval) and tval > 0.0:
                                outer_thks.append(tval)
                        except (ValueError, TypeError):
                            pass
            if outer_thks:
                outer_cu_mm = max(outer_thks)
                source_parts.append("pcb_stackup")

    if min_track_override is not None and min_track_override > 0.0:
        min_track = min_track_override
        source_parts.append("cli_override")
    if min_clearance_override is not None and min_clearance_override > 0.0:
        min_clr = min_clearance_override
        source_parts.append("cli_override")
    if min_via_dia_override is not None and min_via_dia_override > 0.0:
        min_via_dia = min_via_dia_override
        source_parts.append("cli_override")

    heavy_stackup = outer_cu_mm is not None and outer_cu_mm >= 0.065 - 1e-9
    if heavy_stackup:
        if min_track is None:
            min_track = 0.20
        if min_clr is None:
            min_clr = 0.20
    if min_track is None and min_clr is not None:
        min_track = min_clr
    if min_clr is None and min_track is not None:
        min_clr = min_track

    is_heavy = (
        (min_track is not None and min_track >= 0.18 - 1e-9)
        or (min_clr is not None and min_clr >= 0.18 - 1e-9)
        or heavy_stackup
    )
    return {
        "min_track_width_mm": round(min_track, 4) if min_track is not None else None,
        "min_clearance_mm": round(min_clr, 4) if min_clr is not None else None,
        "min_via_diameter_mm": round(min_via_dia, 4) if min_via_dia is not None else 0.50,
        "outer_copper_thickness_mm": round(outer_cu_mm, 4) if outer_cu_mm is not None else None,
        "heavy_copper_outer": is_heavy,
        "sources": sorted(set(source_parts)),
    }


def _estimate_footprint_fine_pitch(fp: FootprintInfo) -> tuple[float, float, int] | None:
    """Estimate (pitch_mm, pad_width_along_pitch_mm, signal_pad_count) for multi-pin fine-pitch SMD packages."""
    smd_pads = [p for p in fp.pads if p.pad_type == "smd" and p.w > 0.0 and p.h > 0.0]
    if len(smd_pads) < 8:
        return None
    areas = sorted(p.area for p in smd_pads)
    med_area = areas[len(areas) // 2]
    # Filter out large central thermal/exposed pads
    sig_pads = [
        p for p in smd_pads
        if p.area <= max(med_area * 2.5, 1e-6)
        and p.number.upper() not in ("EP", "EPAD", "PAD", "SHIELD")
    ]
    if len(sig_pads) < 8:
        return None
    fp_up = fp.name.upper()
    is_multipin_pkg = (
        fp.pkg_class in ("QFN", "QFP", "SOP", "BGA")
        or any(k in fp_up for k in ("QFN", "DFN", "LQFP", "TQFP", "QFP", "TSSOP", "SSOP", "MSOP", "VQFN", "WQFN", "SON"))
        or len(sig_pads) >= 12
    )
    if not is_multipin_pkg:
        return None

    nn_dists: list[float] = []
    nn_widths: list[float] = []
    for i, pi in enumerate(sig_pads):
        best_d = float("inf")
        best_dx = 0.0
        best_dy = 0.0
        for j, pj in enumerate(sig_pads):
            if i == j:
                continue
            dx = pj.wx - pi.wx
            dy = pj.wy - pi.wy
            d = math.hypot(dx, dy)
            if 1e-3 < d < best_d:
                best_d = d
                best_dx = dx
                best_dy = dy
        if not math.isfinite(best_d):
            continue
        nn_dists.append(best_d)
        # Project pad dimensions onto the pitch vector direction
        ux = abs(best_dx) / best_d
        uy = abs(best_dy) / best_d
        rad = math.radians(-pi.angle)
        ca, sa = math.cos(rad), math.sin(rad)
        # Local pad X axis in world coords is (ca, sa); local Y axis is (-sa, ca)
        proj_w = pi.w * abs(ca * ux + sa * uy) + pi.h * abs(-sa * ux + ca * uy)
        nn_widths.append(proj_w)

    if len(nn_dists) < 4:
        return None
    nn_dists.sort()
    nn_widths.sort()
    pitch_mm = nn_dists[len(nn_dists) // 2]
    pad_w_mm = nn_widths[len(nn_widths) // 2]
    if pitch_mm < 0.15 or pitch_mm > 0.55 + 1e-4:
        return None
    return pitch_mm, pad_w_mm, len(sig_pads)


def analyze_pcb_placement(
    pcb_path: Path,
    max_assembly_sides: int = 1,
    allow_vippo: bool = False,
    allow_vippo_pads: set[str] | None = None,
    allowed_overhang_refs: set[str] | None = None,
    drill_tolerance_mm: float = 0.05,
    parts_lock_path: Path | None = None,
    allow_empty: bool = False,
    min_track_width_mm: float | None = None,
    min_clearance_mm: float | None = None,
    min_via_diameter_mm: float | None = None,
    check_connector_orientation: bool = True,
    strict_connector_protrusion: bool = False,
    check_3d_models: bool = False,
    require_3d_models: bool = False,
    strict_visual: bool = False,
    verify_3d_paths: bool = False,
) -> tuple[int, dict[str, Any]]:
    # Initialize lists FIRST before any loop can append to them!
    violations: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    allowed_pads_set = {p.strip().upper() for p in (allow_vippo_pads or set()) if p.strip()}
    allowed_overhang_set = {r.strip().upper() for r in (allowed_overhang_refs or set()) if r.strip()}
    lock_mlcc_map = _load_parts_lock_mlcc_map(parts_lock_path)
    lock_meta = _load_parts_lock_meta(parts_lock_path)
    lock_wire_entry_deg: dict[str, float] = lock_meta["wire_entry_deg"]
    allowed_overhang_set |= lock_meta["allow_edge_overhang"]
    eff_require_3d = bool(require_3d_models or lock_meta["strict_3d_models"])
    eff_check_3d = bool(check_3d_models or strict_visual or parts_lock_path is not None or eff_require_3d)

    if not pcb_path.is_file():
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "error": f"PCB file not found: {pcb_path}",
        }
    try:
        tree = parse_sexpr(pcb_path.read_text(encoding="utf-8", errors="replace"))
    except Exception as exc:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "error": f"Failed to parse PCB S-expression: {exc}",
        }

    pcb_root = next((n for n in tree if isinstance(n, list) and n and n[0] == "kicad_pcb"), None)
    if pcb_root is None:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "error": "File does not contain a top-level (kicad_pcb ...) form.",
        }

    outline = _extract_board_outline(pcb_root[1:])
    if outline is None:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "error": "No Edge.Cuts outline geometry found in PCB.",
        }
    bx0, by0, bx1, by1 = outline
    copper_layers = _count_copper_layers(pcb_root)
    min_annular_ring = 0.18 if copper_layers <= 2 else 0.13
    design_rules_detected = _extract_copper_design_rules(
        pcb_path,
        pcb_root,
        min_track_override=min_track_width_mm,
        min_clearance_override=min_clearance_mm,
        min_via_dia_override=min_via_diameter_mm,
    )

    # Parse standalone vias
    vias: list[dict[str, Any]] = []
    for node in pcb_root[1:]:
        if isinstance(node, list) and node and node[0] == "via":
            vx, vy, _ = _parse_at(node)
            sz = _find_child(node, "size")
            dr = _find_child(node, "drill")
            net_c = _find_child(node, "net")
            vias.append(
                {
                    "x": vx,
                    "y": vy,
                    "size": float(sz[1]) if sz and len(sz) >= 2 else 0.6,
                    "drill": float(dr[1]) if dr and len(dr) >= 2 else 0.3,
                    "net": str(net_c[1]) if net_c and len(net_c) >= 2 else "",
                }
            )

    # Parse tracks for 0402 tombstone thermal symmetry screening
    segments: list[tuple[float, float, float, float, float]] = []
    for node in pcb_root[1:]:
        if isinstance(node, list) and node and node[0] == "segment":
            st = _find_child(node, "start")
            en = _find_child(node, "end")
            wd = _find_child(node, "width")
            if st and en and wd and len(st) >= 3 and len(en) >= 3:
                segments.append((float(st[1]), float(st[2]), float(en[1]), float(en[2]), float(wd[1])))

    # Parse footprints
    footprints: list[FootprintInfo] = []
    for node in pcb_root[1:]:
        if not isinstance(node, list) or not node or node[0] not in ("footprint", "module"):
            continue
        fp_name = str(node[1]) if len(node) >= 2 else ""
        lay = _find_child(node, "layer")
        layer_str = str(lay[1]) if lay and len(lay) >= 2 else "F.Cu"
        side = "B" if layer_str.startswith("B.") else "F"
        fx, fy, fang = _parse_at(node)

        ref = ""
        fp_val = ""
        wire_entry_prop: float | None = None
        for prop in _find_children(node, "property"):
            if len(prop) >= 3:
                pk = str(prop[1])
                pv = str(prop[2])
                if pk == "Reference" and not ref:
                    ref = pv
                elif pk == "Value" and not fp_val:
                    fp_val = pv
                elif pk.lower() in ("wire_entry_deg", "wireentrydeg", "mating_angle_deg"):
                    try:
                        val_deg = float(pv)
                        if math.isfinite(val_deg):
                            wire_entry_prop = val_deg
                    except (ValueError, TypeError):
                        pass
        if not ref or not fp_val:
            for fpt in _find_children(node, "fp_text"):
                if len(fpt) >= 3:
                    fk = str(fpt[1]).lower()
                    fv = str(fpt[2])
                    if fk == "reference" and not ref:
                        ref = fv
                    elif fk == "value" and not fp_val:
                        fp_val = fv

        attrs: set[str] = set()
        attr_node = _find_child(node, "attr")
        if attr_node:
            attrs = {str(a).lower() for a in attr_node[1:] if isinstance(a, str)}

        # Parse 3D models & flag placeholder paths safely (warnings already initialized!)
        fp_models: list[dict[str, Any]] = []
        for mnode in _find_children(node, "model"):
            if len(mnode) >= 2:
                mpath = str(mnode[1]).strip()
                hide_c = _find_child(mnode, "hide")
                is_hidden_model = (
                    any(isinstance(tok, str) and tok.lower() == "hide" for tok in mnode[2:])
                    or (hide_c is not None and len(hide_c) >= 2 and str(hide_c[1]).lower() in ("yes", "true", "1"))
                )
                is_placeholder = bool(PLACEHOLDER_3D_MODEL_RE.search(mpath))
                fp_models.append({"path": mpath, "hidden": is_hidden_model, "placeholder": is_placeholder})
                if is_placeholder:
                    warnings.append(
                        {
                            "code": "PLACEHOLDER_3D_MODEL",
                            "ref": ref or fp_name,
                            "model": mpath,
                            "detail": f"Footprint {ref or fp_name} references placeholder 3D model '{mpath}'.",
                        }
                    )

        raw_pad_dicts: list[dict[str, Any]] = []
        pads: list[PadInfo] = []
        p_xs: list[float] = []
        p_ys: list[float] = []
        local_elec_pads: list[tuple[float, float]] = []
        local_all_pads: list[tuple[float, float]] = []

        for pnode in _find_children(node, "pad"):
            pnum = str(pnode[1]) if len(pnode) >= 2 else ""
            ptype = str(pnode[2]) if len(pnode) >= 3 else "smd"
            pshape = str(pnode[3]) if len(pnode) >= 4 else "rect"
            plx, ply, pang = _parse_at(pnode)
            local_all_pads.append((plx, ply))
            if ptype != "np_thru_hole":
                local_elec_pads.append((plx, ply))
            sz = _find_child(pnode, "size")
            pw = float(sz[1]) if sz and len(sz) >= 2 else 0.5
            ph = float(sz[2]) if sz and len(sz) >= 3 else pw
            dr_node = _find_child(pnode, "drill")
            drill_x = 0.0
            drill_y = 0.0
            drill_is_oval = False
            drill_ox = 0.0
            drill_oy = 0.0
            if dr_node and len(dr_node) >= 2:
                dr_nums: list[float] = []
                for cand in dr_node[1:]:
                    if isinstance(cand, list):
                        if cand and cand[0] == "offset" and len(cand) >= 3:
                            try:
                                drill_ox = float(cand[1])
                                drill_oy = float(cand[2])
                            except (ValueError, TypeError):
                                pass
                        continue
                    s_cand = str(cand).strip().lower()
                    if s_cand == "oval":
                        drill_is_oval = True
                        continue
                    try:
                        dr_nums.append(float(s_cand))
                    except ValueError:
                        continue
                if len(dr_nums) >= 2:
                    drill_x, drill_y = dr_nums[0], dr_nums[1]
                    drill_is_oval = drill_is_oval or (abs(drill_x - drill_y) > 1e-6)
                elif len(dr_nums) == 1:
                    drill_x = drill_y = dr_nums[0]
            drill = max(drill_x, drill_y)
            lay_node = _find_child(pnode, "layers")
            layers = {str(x) for x in lay_node[1:]} if lay_node else set()
            pr_node = _find_child(pnode, "solder_paste_ratio")
            paste_ratio = float(pr_node[1]) if pr_node and len(pr_node) >= 2 else None
            net_node = _find_child(pnode, "net")
            net_name = ""
            if net_node:
                if len(net_node) >= 3:
                    net_name = str(net_node[2])
                elif len(net_node) == 2:
                    net_name = str(net_node[1])

            rx, ry = _rot_pt(plx, ply, fang)
            wx, wy = fx + rx, fy + ry
            eff_ang = pang if (len(_find_child(pnode, "at") or []) >= 4) else fang

            raw_pad_dicts.append({"type": ptype, "drill": drill})
            pinfo = PadInfo(
                number=pnum,
                pad_type=ptype,
                wx=wx,
                wy=wy,
                w=pw,
                h=ph,
                angle=eff_ang,
                drill=drill,
                layers=layers,
                paste_ratio=paste_ratio,
                net=net_name,
                pad_shape=pshape,
                drill_x=drill_x,
                drill_y=drill_y,
                drill_is_oval=drill_is_oval,
                drill_ox=drill_ox,
                drill_oy=drill_oy,
            )
            pads.append(pinfo)
            px0, py0, px1, py1 = pinfo.bbox
            p_xs.extend([px0, px1])
            p_ys.extend([py0, py1])

        fab_xs: list[float] = list(p_xs)
        fab_ys: list[float] = list(p_ys)
        crt_xs: list[float] = []
        crt_ys: list[float] = []
        for gtag in ("fp_line", "fp_rect", "fp_poly"):
            for gnode in _find_children(node, gtag):
                gl = _find_child(gnode, "layer")
                gls = str(gl[1]) if gl and len(gl) >= 2 else ""
                if not gls.endswith((".Fab", ".CrtYd")):
                    continue
                pts_w: list[tuple[float, float]] = []
                if gtag in ("fp_line", "fp_rect"):
                    for ptag in ("start", "end"):
                        pt = _find_child(gnode, ptag)
                        if pt and len(pt) >= 3:
                            rx, ry = _rot_pt(float(pt[1]), float(pt[2]), fang)
                            pts_w.append((fx + rx, fy + ry))
                else:
                    pts_n = _find_child(gnode, "pts")
                    if pts_n:
                        for xy in _find_children(pts_n, "xy"):
                            if len(xy) >= 3:
                                rx, ry = _rot_pt(float(xy[1]), float(xy[2]), fang)
                                pts_w.append((fx + rx, fy + ry))
                if gls.endswith(".Fab"):
                    for wx_f, wy_f in pts_w:
                        fab_xs.append(wx_f)
                        fab_ys.append(wy_f)
                        if gtag in ("fp_line", "fp_rect"):
                            p_xs.append(wx_f)
                            p_ys.append(wy_f)
                elif gls.endswith(".CrtYd"):
                    for wx_c, wy_c in pts_w:
                        crt_xs.append(wx_c)
                        crt_ys.append(wy_c)

        bbox = (min(p_xs), min(p_ys), max(p_xs), max(p_ys)) if p_xs else (fx - 0.5, fy - 0.5, fx + 0.5, fy + 0.5)
        fab_bbox = (min(fab_xs), min(fab_ys), max(fab_xs), max(fab_ys)) if fab_xs else bbox
        crtyd_bbox = (min(crt_xs), min(crt_ys), max(crt_xs), max(crt_ys)) if crt_xs else fab_bbox
        pkg_cls = _classify_package(fp_name)
        non_asm = _is_non_assembly_footprint(fp_name, ref, attrs, raw_pad_dicts)
        is_mh, mh_drill = _is_mounting_hole(fp_name, ref, raw_pad_dicts)
        is_conn = _is_edge_connector(fp_name, ref)
        ref_up = ref.upper()
        has_explicit_entry = (wire_entry_prop is not None) or (ref_up in lock_wire_entry_deg)
        is_edge_entry = (not non_asm) and _is_edge_entry_connector_fp(fp_name, ref, fp_val, has_explicit_entry)
        local_entry_vec = (
            _infer_local_entry_vector(node, fp_name, local_elec_pads, local_all_pads)
            if is_edge_entry
            else None
        )
        fp_up = fp_name.upper()
        non_ceramic_cap = any(
            k in fp_up
            for k in (
                "ELECTROLYTIC", "TANTALUM", "CP_", "C_ELEC", "C_RADIAL", "C_AXIAL",
                "FILM", "POLYMER", "SUPERCAP", "ALUMINUM", "PANASONIC_D", "CASE_", "EIA-",
            )
        )
        smd_2pad_ceramic = (
            len(pads) == 2
            and all(p.pad_type == "smd" for p in pads)
            and (
                pkg_cls in ("0402", "0603", "0805", "1206")
                or bool(re.search(r"(?:^|[_\-\s])(?:1210|1812|2220)(?:$|[_\-\s])", fp_up))
                or "MLCC" in fp_up
            )
        )
        if ref_up in lock_mlcc_map:
            is_mlcc = (not non_asm) and lock_mlcc_map[ref_up]
        else:
            is_mlcc = (
                not non_asm
                and not non_ceramic_cap
                and smd_2pad_ceramic
                and (bool(re.match(r"^C\d+", ref_up)) or "CAPACITOR_SMD" in fp_up or "MLCC" in fp_up)
            )

        footprints.append(
            FootprintInfo(
                ref=ref or f"UNNAMED_{len(footprints)}",
                name=fp_name,
                side=side,
                x=fx,
                y=fy,
                angle=fang,
                pkg_class=pkg_cls,
                attrs=attrs,
                pads=pads,
                bbox=bbox,
                non_assembly=non_asm,
                is_connector=is_conn,
                is_mlcc=is_mlcc,
                is_mounting_hole=is_mh,
                mounting_drill=mh_drill,
                value=fp_val,
                fab_bbox=fab_bbox,
                crtyd_bbox=crtyd_bbox,
                wire_entry_deg_prop=wire_entry_prop,
                local_entry_vec=local_entry_vec,
                is_edge_entry_connector=is_edge_entry,
                models=fp_models,
            )
        )

    assembled = [fp for fp in footprints if not fp.non_assembly]
    if not assembled and not allow_empty:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "reason": "EMPTY_BOARD_NO_ASSEMBLED_FOOTPRINTS",
            "pcb": str(pcb_path),
            "copper_layers": copper_layers,
            "board_mm": [round(bx1 - bx0, 2), round(by1 - by0, 2)],
            "populated_counts": {"front": 0, "back": 0, "total": 0},
            "error": (
                "PCB has 0 assembled footprints; refusing vacuous PASS on empty board "
                "(place footprints first or pass --allow-empty explicitly)."
            ),
        }
    front_asm = [fp for fp in assembled if fp.side == "F"]
    back_asm = [fp for fp in assembled if fp.side == "B"]
    populated_sides = (1 if front_asm else 0) + (1 if back_asm else 0)

    # 1. Single-sided vs double-sided assembly check & Single-Side Assembly Discipline
    board_area_mm2 = max(1.0, (bx1 - bx0) * (by1 - by0))
    front_area_mm2 = sum(
        max(0.0, (fp.crtyd_bbox[2] - fp.crtyd_bbox[0]) * (fp.crtyd_bbox[3] - fp.crtyd_bbox[1]))
        for fp in front_asm
    )
    front_util_ratio = front_area_mm2 / board_area_mm2
    if populated_sides > max_assembly_sides:
        offending = [fp.ref for fp in (back_asm if len(front_asm) >= len(back_asm) else front_asm)]
        violations.append(
            {
                "code": "DOUBLE_SIDED_PLACEMENT_FORBIDDEN",
                "max_assembly_sides": max_assembly_sides,
                "populated_sides": populated_sides,
                "offending_refs": offending[:25],
                "detail": f"Board has populated parts on {populated_sides} sides (max allowed: {max_assembly_sides}).",
            }
        )
    elif max_assembly_sides >= 2 and front_asm and back_asm and front_util_ratio < 0.65:
        heavy_back_refs = [
            fp.ref for fp in back_asm if HEAVY_POWER_PKG_RE.search(fp.name)
        ]
        if (1 <= len(back_asm) <= 15) or heavy_back_refs:
            warnings.append(
                {
                    "code": "UNNECESSARY_DOUBLE_SIDED_ASSEMBLY",
                    "back_component_count": len(back_asm),
                    "back_refs": [fp.ref for fp in back_asm[:20]],
                    "heavy_back_refs": heavy_back_refs,
                    "front_area_utilization_pct": round(front_util_ratio * 100.0, 1),
                    "detail": (
                        f"Board places {len(back_asm)} component(s) on B.Cu"
                        + (f" (including heavy power package(s): {', '.join(heavy_back_refs)})" if heavy_back_refs else "")
                        + f" while F.Cu courtyard utilization is only {front_util_ratio * 100.0:.1f}% (< 65%); "
                        "consolidate to single-sided assembly to eliminate second reflow/stencil cost and B.Cu drop-off risk."
                    ),
                }
            )

    # 2. JLCPCB 2026-09-09 package-pair spacing check (per side)
    for side_group in (front_asm, back_asm):
        n_fp = len(side_group)
        for i in range(n_fp):
            a = side_group[i]
            for j in range(i + 1, n_fp):
                b = side_group[j]
                req = _pair_min_spacing(a.pkg_class, b.pkg_class)
                gap = _bbox_gap(a.bbox, b.bbox)
                if gap < req - 1e-4:
                    violations.append(
                        {
                            "code": "PACKAGE_PAIR_SPACING_VIOLATION",
                            "ref_a": a.ref,
                            "pkg_a": a.pkg_class,
                            "ref_b": b.ref,
                            "pkg_b": b.pkg_class,
                            "side": a.side,
                            "gap_mm": round(gap, 3),
                            "required_min_mm": req,
                            "detail": (
                                f"{a.ref} ({a.pkg_class}) to {b.ref} ({b.pkg_class}) gap is {gap:.3f} mm "
                                f"< JLCPCB min {req:.2f} mm."
                            ),
                        }
                    )

    # 3. Board-edge clearance (MLCC flex-crack + general SMD edge margin, honoring --allowed-overhang-refs)
    for fp in assembled:
        d_edge = min(fp.bbox[0] - bx0, bx1 - fp.bbox[2], fp.bbox[1] - by0, by1 - fp.bbox[3])
        if fp.is_mlcc:
            if d_edge < 1.5 - 1e-4:
                violations.append(
                    {
                        "code": "MLCC_EDGE_FLEX_CRACK_RISK",
                        "ref": fp.ref,
                        "edge_clearance_mm": round(d_edge, 3),
                        "required_min_mm": 1.5,
                        "detail": f"MLCC {fp.ref} is {d_edge:.2f} mm from Edge.Cuts (<1.5 mm hard limit; flex-crack risk).",
                    }
                )
            elif d_edge < 5.0 - 1e-4:
                warnings.append(
                    {
                        "code": "MLCC_EDGE_REVIEW",
                        "ref": fp.ref,
                        "edge_clearance_mm": round(d_edge, 3),
                        "recommended_mm": 5.0,
                        "detail": f"MLCC {fp.ref} is {d_edge:.2f} mm from Edge.Cuts (<5.0 mm; orient parallel to edge if panelized).",
                    }
                )
        elif not fp.is_connector and fp.ref.upper() not in allowed_overhang_set and d_edge < 0.5 - 1e-4:
            violations.append(
                {
                    "code": "COMPONENT_TOO_CLOSE_TO_EDGE",
                    "ref": fp.ref,
                    "edge_clearance_mm": round(d_edge, 3),
                    "required_min_mm": 0.5,
                    "detail": (
                        f"Component {fp.ref} is {d_edge:.2f} mm from Edge.Cuts (<0.5 mm; "
                        "pass --allowed-overhang-refs if intentional antenna/edge overhang)."
                    ),
                }
            )

    # 4. 0402 thermal symmetry / tombstone risk screening (pads, tracks, AND one-sided direct vias)
    for fp in assembled:
        if fp.pkg_class == "0402" and len(fp.pads) == 2:
            p1, p2 = fp.pads[0], fp.pads[1]
            if abs(p1.area - p2.area) / max(p1.area, p2.area, 1e-6) > 0.15:
                warnings.append(
                    {
                        "code": "0402_ASYMMETRIC_PAD_TOMBSTONE_RISK",
                        "ref": fp.ref,
                        "detail": f"0402 part {fp.ref} has asymmetric pad areas ({p1.area:.3f} vs {p2.area:.3f} mm^2).",
                    }
                )
            w_list = []
            near_via = []
            for p in (p1, p2):
                widths = [
                    w for (x1, y1, x2, y2, w) in segments
                    if math.hypot(x1 - p.wx, y1 - p.wy) < 0.25 or math.hypot(x2 - p.wx, y2 - p.wy) < 0.25
                ]
                w_list.append(max(widths) if widths else 0.0)
                has_v = any(math.hypot(v["x"] - p.wx, v["y"] - p.wy) <= 0.65 for v in vias)
                near_via.append(has_v)
            if w_list[0] > 0 and w_list[1] > 0:
                ratio = max(w_list) / min(w_list)
                if ratio >= 2.5:
                    warnings.append(
                        {
                            "code": "0402_THERMAL_TRACE_IMBALANCE",
                            "ref": fp.ref,
                            "track_widths_mm": [round(w_list[0], 3), round(w_list[1], 3)],
                            "detail": f"0402 {fp.ref} trace width imbalance ({ratio:.1f}x); add thermal necking to prevent tombstoning.",
                        }
                    )
            if near_via[0] != near_via[1]:
                warnings.append(
                    {
                        "code": "0402_ONE_SIDED_VIA_TOMBSTONE_RISK",
                        "ref": fp.ref,
                        "detail": f"0402 {fp.ref} has a direct thermal-sink via within 0.65 mm of only one pad; balance thermal necking.",
                    }
                )

    # 5. Mounting-hole screw-head pad collision & symmetry check
    mounting_holes = [fp for fp in footprints if fp.is_mounting_hole]
    for mh in mounting_holes:
        keepout_r = mh.mounting_drill / 2.0 + 1.0
        for fp in assembled:
            if fp.ref == mh.ref:
                continue
            for p in fp.pads:
                dist = math.hypot(p.wx - mh.x, p.wy - mh.y) - max(p.w, p.h) / 2.0
                if dist < keepout_r:
                    violations.append(
                        {
                            "code": "MOUNTING_HOLE_PAD_COLLISION",
                            "mounting_hole": mh.ref,
                            "ref": fp.ref,
                            "pad": p.number,
                            "clearance_mm": round(dist, 3),
                            "required_keepout_r_mm": round(keepout_r, 3),
                            "detail": f"Pad {fp.ref}.{p.number} intrudes into mounting hole {mh.ref} keepout radius ({keepout_r:.2f} mm).",
                        }
                    )
                    break

    if len(mounting_holes) >= 2:
        cx_board = 0.5 * (bx0 + bx1)
        cy_board = 0.5 * (by0 + by1)
        cx_mh = sum(m.x for m in mounting_holes) / len(mounting_holes)
        cy_mh = sum(m.y for m in mounting_holes) / len(mounting_holes)
        bw = max(bx1 - bx0, 1.0)
        bh = max(by1 - by0, 1.0)
        if abs(cx_mh - cx_board) > 0.15 * bw or abs(cy_mh - cy_board) > 0.15 * bh:
            warnings.append(
                {
                    "code": "MOUNTING_HOLE_ASYMMETRY",
                    "hole_count": len(mounting_holes),
                    "centroid_offset_mm": [round(cx_mh - cx_board, 2), round(cy_mh - cy_board, 2)],
                    "detail": "Mounting hole centroid deviates >15% from board center; verify mechanical balance.",
                }
            )

    # 6. Real-disk + tolerance VIPPO & pad-edge encroachment + 7. THT annular ring / -0.08mm hole tolerance + 8. EP paste
    vippo_center_hits: list[dict[str, Any]] = []
    vippo_edge_hits: list[dict[str, Any]] = []

    for fp in footprints:
        smd_exposed = [
            p for p in fp.pads
            if p.pad_type == "smd" and ({"F.Mask", "B.Mask", "*.Mask"} & p.layers)
        ]
        # True plated thru_hole ONLY (exclude np_thru_hole mechanical drills!)
        internal_pth = [
            p for p in fp.pads
            if p.pad_type == "thru_hole" and p.drill > 0.0
        ]

        # 7. THT annular ring (exact 2-axis for round & slotted/oval PTH + offset!) & -0.08 mm hole tolerance
        for pth in internal_pth:
            annular = pth.min_annular_ring_mm
            if annular < min_annular_ring - 1e-4:
                violations.append(
                    {
                        "code": "THT_ANNULAR_RING_INSUFFICIENT",
                        "ref": fp.ref,
                        "pad": pth.number,
                        "drill_mm": [round(pth.drill_x, 3), round(pth.drill_y, 3)] if pth.drill_is_oval else round(pth.drill, 3),
                        "pad_size_mm": [round(pth.w, 3), round(pth.h, 3)],
                        "annular_ring_mm": round(annular, 3),
                        "required_min_mm": min_annular_ring,
                        "layers": copper_layers,
                        "detail": (
                            f"PTH pad {fp.ref}.{pth.number} annular ring {annular:.3f} mm < "
                            f"{min_annular_ring:.2f} mm minimum for {copper_layers}L fab."
                        ),
                    }
                )
            minor_drill = min(pth.drill_x, pth.drill_y) if (pth.drill_x > 0 and pth.drill_y > 0) else pth.drill
            min_finished_hole = minor_drill - 0.08
            if min_finished_hole < 0.25 and not fp.non_assembly:
                warnings.append(
                    {
                        "code": "THT_HOLE_TOLERANCE_TIGHT",
                        "ref": fp.ref,
                        "pad": pth.number,
                        "nominal_drill_mm": round(minor_drill, 3),
                        "min_finished_hole_mm": round(min_finished_hole, 3),
                        "detail": f"PTH {fp.ref}.{pth.number} nominal minor drill {minor_drill:.2f} mm yields {min_finished_hole:.2f} mm under -0.08 mm fab tolerance.",
                    }
                )

        for pad in smd_exposed:
            pad_key = f"{fp.ref}.{pad.number}".upper()
            pad_is_allowed = allow_vippo or (pad_key in allowed_pads_set)

            # 6a. Standalone board vias (real drill disk + tolerance)
            for v in vias:
                d_edge = pad.point_distance_to_rect(v["x"], v["y"])
                drill_r = v["drill"] / 2.0
                if d_edge <= 0.0:
                    entry = {
                        "source": "board_via",
                        "kind": "center_in_pad",
                        "ref": fp.ref,
                        "pad": pad.number,
                        "via_at": [round(v["x"], 3), round(v["y"], 3)],
                        "drill_mm": v["drill"],
                        "allowed": pad_is_allowed,
                    }
                    vippo_center_hits.append(entry)
                elif d_edge < drill_r + drill_tolerance_mm - 1e-4:
                    entry = {
                        "source": "board_via",
                        "kind": "drill_edge_encroachment",
                        "ref": fp.ref,
                        "pad": pad.number,
                        "via_at": [round(v["x"], 3), round(v["y"], 3)],
                        "drill_mm": v["drill"],
                        "edge_dist_mm": round(d_edge, 4),
                        "encroachment_mm": round((drill_r + drill_tolerance_mm) - d_edge, 4),
                        "allowed": pad_is_allowed,
                    }
                    vippo_edge_hits.append(entry)

            # 6b. Footprint-internal plated thru_hole (exact round disk OR rotated 2-axis capsule/slot!)
            for pth in internal_pth:
                p1, p2, cap_r = pth.drill_capsule_endpoints_and_radius()
                d_edge = pad.capsule_distance_to_rect(p1, p2)
                if d_edge <= 0.0:
                    vippo_center_hits.append(
                        {
                            "source": "footprint_internal_pth",
                            "kind": "center_in_pad",
                            "ref": fp.ref,
                            "pad": pad.number,
                            "internal_pad": pth.number,
                            "at": [round(pth.drill_wx, 3), round(pth.drill_wy, 3)],
                            "drill_mm": [round(pth.drill_x, 3), round(pth.drill_y, 3)] if pth.drill_is_oval else round(pth.drill, 3),
                            "allowed": pad_is_allowed,
                        }
                    )
                elif d_edge < cap_r + drill_tolerance_mm - 1e-4:
                    vippo_edge_hits.append(
                        {
                            "source": "footprint_internal_pth",
                            "kind": "drill_edge_encroachment",
                            "ref": fp.ref,
                            "pad": pad.number,
                            "internal_pad": pth.number,
                            "at": [round(pth.drill_wx, 3), round(pth.drill_wy, 3)],
                            "drill_mm": [round(pth.drill_x, 3), round(pth.drill_y, 3)] if pth.drill_is_oval else round(pth.drill, 3),
                            "edge_dist_mm": round(d_edge, 4),
                            "encroachment_mm": round((cap_r + drill_tolerance_mm) - d_edge, 4),
                            "allowed": pad_is_allowed,
                        }
                    )

            # 8. Large Exposed Thermal Pad (> 4.0 mm^2) paste coverage check
            if pad.area > 4.0 and ({"F.Paste", "B.Paste", "*.Paste"} & pad.layers):
                effective_coverage = (
                    1.0
                    if (pad.paste_ratio is None or pad.paste_ratio >= 0.0)
                    else max(0.0, (1.0 + 2.0 * pad.paste_ratio) ** 2)
                )
                if effective_coverage > 0.75:
                    warnings.append(
                        {
                            "code": "EP_WINDOW_PANE_PASTE_WARNING",
                            "ref": fp.ref,
                            "pad": pad.number,
                            "area_mm2": round(pad.area, 2),
                            "estimated_paste_coverage_pct": round(effective_coverage * 100.0, 1),
                            "detail": (
                                f"Large exposed pad {fp.ref}.{pad.number} ({pad.area:.1f} mm^2) has "
                                f"~{effective_coverage * 100:.0f}% paste coverage (>75%); use 50-70% window-pane apertures."
                            ),
                        }
                    )

    disallowed_vippo = [h for h in (vippo_center_hits + vippo_edge_hits) if not h["allowed"]]
    if disallowed_vippo:
        violations.append(
            {
                "code": "UNDECLARED_VIPPO_ON_SMD_PAD",
                "vippo_count": len(disallowed_vippo),
                "center_hit_count": sum(1 for h in disallowed_vippo if h["kind"] == "center_in_pad"),
                "edge_encroachment_count": sum(1 for h in disallowed_vippo if h["kind"] == "drill_edge_encroachment"),
                "sources": sorted({h["source"] for h in disallowed_vippo}),
                "hits_sample": disallowed_vippo[:12],
                "detail": (
                    f"Detected {len(disallowed_vippo)} undeclared via/PTH disk intersection(s) on exposed SMD pads "
                    f"(center={sum(1 for h in disallowed_vippo if h['kind']=='center_in_pad')}, "
                    f"edge_encroachment={sum(1 for h in disallowed_vippo if h['kind']=='drill_edge_encroachment')})."
                ),
            }
        )
    elif vippo_center_hits or vippo_edge_hits:
        warnings.append(
            {
                "code": "VIPPO_DECLARED_VERIFY_FAB_TIER",
                "vippo_count": len(vippo_center_hits) + len(vippo_edge_hits),
                "detail": "Declared VIPPO allowed; confirm 6L+ conditional POFV or 4L Standard manual quote in jlc_order_gate.py.",
            }
        )

    # 9. Heavy-copper outer (>= 0.18 mm track or clearance, e.g. 2oz 0.20/0.20 mm) + fine-pitch (<= 0.55 mm) escape warning
    if design_rules_detected["heavy_copper_outer"]:
        eff_tw = design_rules_detected["min_track_width_mm"] or 0.20
        eff_cl = design_rules_detected["min_clearance_mm"] or 0.20
        eff_vd = design_rules_detected["min_via_diameter_mm"] or 0.50
        pass_through_need = eff_tw + 2.0 * eff_cl
        via_row_pitch = eff_vd + eff_cl
        for fp in assembled:
            fp_pitch_info = _estimate_footprint_fine_pitch(fp)
            if fp_pitch_info is None:
                continue
            pitch_mm, pad_w_mm, sig_cnt = fp_pitch_info
            pad_gap_mm = pitch_mm - pad_w_mm
            if pad_gap_mm < pass_through_need - 1e-6:
                warnings.append(
                    {
                        "code": "FINE_PITCH_HEAVY_COPPER_ESCAPE_RISK",
                        "ref": fp.ref,
                        "package": fp.name,
                        "pkg_class": fp.pkg_class,
                        "signal_pad_count": sig_cnt,
                        "pitch_mm": round(pitch_mm, 3),
                        "pad_width_mm": round(pad_w_mm, 3),
                        "pad_gap_mm": round(pad_gap_mm, 3),
                        "min_track_width_mm": round(eff_tw, 3),
                        "min_clearance_mm": round(eff_cl, 3),
                        "pass_through_need_mm": round(pass_through_need, 3),
                        "via_row_pitch_mm": round(via_row_pitch, 3),
                        "detail": (
                            f"{fp.ref} ({fp.pkg_class}, {sig_cnt} pins, pitch {pitch_mm:.2f} mm, pad gap {pad_gap_mm:.3f} mm) "
                            f"under heavy-copper outer rules (track {eff_tw:.2f} mm, clearance {eff_cl:.2f} mm) requires "
                            f"{pass_through_need:.3f} mm pass-through width (via row pitch {via_row_pitch:.3f} mm) > pad gap. "
                            "Reserve unobstructed outward fanout corridors >= 2.5 mm on ALL 4 sides of fine-pitch packages "
                            "for staggered dogbone vias, or step down to 1oz outer if current permits."
                        ),
                    }
                )

    # 10. Edge-entry connector mating-vector orientation, entry corridor clearance & excessive protrusion
    connector_orientation_audit: list[dict[str, Any]] = []
    if check_connector_orientation:
        for fp in assembled:
            if not fp.is_edge_entry_connector:
                continue
            ref_up = fp.ref.upper()
            # Determine world wire_entry_vector
            v_entry: tuple[float, float] | None = None
            entry_src = ""
            if ref_up in lock_wire_entry_deg:
                v_entry = _rot_pt(1.0, 0.0, lock_wire_entry_deg[ref_up] + fp.angle)
                entry_src = "parts_lock"
            elif fp.wire_entry_deg_prop is not None:
                v_entry = _rot_pt(1.0, 0.0, fp.wire_entry_deg_prop + fp.angle)
                entry_src = "footprint_property"
            elif fp.local_entry_vec is not None:
                v_entry = _rot_pt(fp.local_entry_vec[0], fp.local_entry_vec[1], fp.angle)
                entry_src = "geometry"

            wcx = 0.5 * (fp.fab_bbox[0] + fp.fab_bbox[2])
            wcy = 0.5 * (fp.fab_bbox[1] + fp.fab_bbox[3])
            edge_candidates = (
                ("left", wcx - bx0, (-1.0, 0.0)),
                ("right", bx1 - wcx, (1.0, 0.0)),
                ("top", wcy - by0, (0.0, -1.0)),
                ("bottom", by1 - wcy, (0.0, 1.0)),
            )
            nearest_edge, nearest_dist, n_edge = min(edge_candidates, key=lambda e: e[1])

            if v_entry is not None:
                vlen = math.hypot(v_entry[0], v_entry[1])
                if vlen > 1e-6:
                    ux, uy = v_entry[0] / vlen, v_entry[1] / vlen
                    dot = ux * n_edge[0] + uy * n_edge[1]
                    connector_orientation_audit.append(
                        {
                            "ref": fp.ref,
                            "source": entry_src,
                            "entry_vector": [round(ux, 3), round(uy, 3)],
                            "nearest_edge": nearest_edge,
                            "nearest_edge_dist_mm": round(nearest_dist, 2),
                            "nearest_edge_normal": [n_edge[0], n_edge[1]],
                            "dot_product": round(dot, 3),
                        }
                    )
                    if nearest_dist <= 12.0 + 1e-4 and dot < 0.7 - 1e-6:
                        ang_v = math.degrees(math.atan2(-uy, ux))
                        ang_n = math.degrees(math.atan2(-n_edge[1], n_edge[0]))
                        delta_deg = (ang_n - ang_v + 180.0) % 360.0 - 180.0
                        if abs(delta_deg + 180.0) < 1e-4:
                            delta_deg = 180.0
                        violations.append(
                            {
                                "code": "CONNECTOR_FACING_INWARD",
                                "ref": fp.ref,
                                "package": fp.name,
                                "entry_vector": [round(ux, 3), round(uy, 3)],
                                "nearest_edge": nearest_edge,
                                "nearest_edge_normal": [n_edge[0], n_edge[1]],
                                "dot_product": round(dot, 3),
                                "suggested_rotation_delta_deg": round(delta_deg, 1),
                                "detail": (
                                    f"Edge-entry connector {fp.ref} mating vector ({ux:.2f}, {uy:.2f}) does not face "
                                    f"outward toward nearest {nearest_edge} board edge normal ({n_edge[0]:.0f}, {n_edge[1]:.0f}) "
                                    f"(dot={dot:.2f} < 0.70); rotate by {delta_deg:+.0f}°."
                                ),
                            }
                        )

                    # Wire-entry corridor (4.0 mm ahead of connector body along v_entry, clipped inside board)
                    cx0, cy0, cx1, cy1 = fp.fab_bbox
                    corridor_depth = 4.0
                    inset = 0.15
                    if abs(ux) >= abs(uy):
                        if ux > 0.0:
                            raw_corr = (cx1 + 0.05, cy0 + inset, cx1 + corridor_depth, cy1 - inset)
                        else:
                            raw_corr = (cx0 - corridor_depth, cy0 + inset, cx0 - 0.05, cy1 - inset)
                    else:
                        if uy > 0.0:
                            raw_corr = (cx0 + inset, cy1 + 0.05, cx1 - inset, cy1 + corridor_depth)
                        else:
                            raw_corr = (cx0 + inset, cy0 - corridor_depth, cx1 - inset, cy0 - 0.05)

                    clip_corr = (
                        max(bx0, raw_corr[0]),
                        max(by0, raw_corr[1]),
                        min(bx1, raw_corr[2]),
                        min(by1, raw_corr[3]),
                    )
                    if (clip_corr[2] - clip_corr[0]) >= 0.30 and (clip_corr[3] - clip_corr[1]) >= 0.30:
                        blockers_corr: list[str] = []
                        for other in assembled:
                            if other.ref == fp.ref or other.side != fp.side:
                                continue
                            if _bbox_gap(clip_corr, other.crtyd_bbox) < -0.05:
                                blockers_corr.append(other.ref)
                        if blockers_corr:
                            violations.append(
                                {
                                    "code": "CONNECTOR_ENTRY_BLOCKED",
                                    "ref": fp.ref,
                                    "blocked_by": sorted(blockers_corr),
                                    "entry_vector": [round(ux, 3), round(uy, 3)],
                                    "corridor_bbox_mm": [round(v, 2) for v in clip_corr],
                                    "detail": (
                                        f"Connector {fp.ref} wire-entry corridor (4.0 mm along ({ux:.2f}, {uy:.2f})) "
                                        f"is blocked inside the board by {', '.join(sorted(blockers_corr))}."
                                    ),
                                }
                            )

            # Excessive un-declared edge protrusion (> 2.5 mm past Edge.Cuts for non-USB/RJ45/SMA)
            protrusion_mm = max(
                bx0 - fp.fab_bbox[0],
                fp.fab_bbox[2] - bx1,
                by0 - fp.fab_bbox[1],
                fp.fab_bbox[3] - by1,
            )
            is_protrusion_exempt = (
                ref_up in allowed_overhang_set
                or bool(PROTRUSION_EXEMPT_CONN_RE.search(f"{fp.name} {fp.value}"))
            )
            if protrusion_mm > 2.5 + 1e-4 and not is_protrusion_exempt:
                prot_entry = {
                    "code": "CONNECTOR_EDGE_PROTRUSION",
                    "ref": fp.ref,
                    "package": fp.name,
                    "protrusion_mm": round(protrusion_mm, 3),
                    "limit_mm": 2.5,
                    "detail": (
                        f"Connector {fp.ref} protrudes {protrusion_mm:.2f} mm past Edge.Cuts (> 2.50 mm limit; "
                        "set allow_edge_overhang or pass --allowed-overhang-refs if intentional)."
                    ),
                }
                if strict_connector_protrusion:
                    violations.append(prot_entry)
                else:
                    warnings.append(prot_entry)

    # 11. 3D Model Completeness Gate (always emitted in model_3d_coverage summary!)
    pcb_dir = pcb_path.parent
    checked_3d_fps = [fp for fp in assembled if not _is_excluded_from_3d_check(fp)]
    missing_3d_refs: list[str] = []
    unresolved_3d_refs: list[str] = []
    placeholder_3d_refs: list[str] = []
    with_3d_count = 0
    for fp in checked_3d_fps:
        vis_models = [m for m in fp.models if (not m["hidden"]) and bool(m["path"])]
        if any(m["placeholder"] for m in vis_models):
            placeholder_3d_refs.append(fp.ref)
        statuses = [_resolve_model_path_status(m["path"], pcb_dir)[0] for m in vis_models]
        has_exists = any(st == "exists" for st in statuses)
        has_unres_std = any(st == "unresolved_std_kicad" for st in statuses)
        has_unres_env = any(st == "unresolved_env" for st in statuses)

        if not has_exists and (has_unres_std or has_unres_env):
            unresolved_3d_refs.append(fp.ref)

        if has_exists:
            with_3d_count += 1
        elif has_unres_std and not verify_3d_paths:
            with_3d_count += 1
        elif has_unres_env and not (eff_require_3d or verify_3d_paths):
            with_3d_count += 1
        else:
            missing_3d_refs.append(fp.ref)

    missing_3d_refs.sort()
    unresolved_3d_refs.sort()
    placeholder_3d_refs.sort()
    total_3d_asm = len(checked_3d_fps)
    model_3d_coverage = {
        "total_assembled": total_3d_asm,
        "with_3d_model": with_3d_count,
        "coverage_pct": round(100.0 * with_3d_count / max(1, total_3d_asm), 1) if total_3d_asm > 0 else 100.0,
        "missing_3d_models": missing_3d_refs,
        "unresolved_3d_models": unresolved_3d_refs,
        "placeholder_3d_models": placeholder_3d_refs,
        "verify_3d_paths": bool(verify_3d_paths),
    }
    if missing_3d_refs:
        miss_entry = {
            "code": "MISSING_3D_MODEL",
            "missing_count": len(missing_3d_refs),
            "total_assembled": total_3d_asm,
            "missing_refs": missing_3d_refs[:25],
            "unresolved_refs": [r for r in missing_3d_refs if r in set(unresolved_3d_refs)][:25],
            "detail": (
                f"{len(missing_3d_refs)}/{total_3d_asm} assembled footprint(s) lack a valid 3D model "
                f"({', '.join(missing_3d_refs[:10])}{'...' if len(missing_3d_refs) > 10 else ''})."
            ),
        }
        if eff_require_3d or verify_3d_paths:
            violations.append(miss_entry)
        elif eff_check_3d or (total_3d_asm >= 10 and with_3d_count > 0):
            warnings.append(miss_entry)

    rc = EXIT_DESIGN_VIOLATION if violations else EXIT_PASS
    return rc, {
        "status": "DESIGN_VIOLATION" if violations else "PASS",
        "pcb": str(pcb_path),
        "copper_layers": copper_layers,
        "board_mm": [round(bx1 - bx0, 2), round(by1 - by0, 2)],
        "populated_counts": {"front": len(front_asm), "back": len(back_asm), "total": len(assembled)},
        "front_area_utilization_pct": round(front_util_ratio * 100.0, 1),
        "design_rules_detected": design_rules_detected,
        "model_3d_coverage": model_3d_coverage,
        "connector_orientation_audit": connector_orientation_audit,
        "vippo_center_hits_count": len(vippo_center_hits),
        "vippo_edge_encroachment_count": len(vippo_edge_hits),
        "vippo_hits_count": len(vippo_center_hits) + len(vippo_edge_hits),
        "violation_count": len(violations),
        "warning_count": len(warnings),
        "violations": violations,
        "warnings": warnings,
    }


def _make_pcb(body: str, layers: int = 4) -> str:
    layer_block = (
        '  (layers\n'
        '    (0 "F.Cu" signal)\n'
        + ('    (1 "In1.Cu" power)\n    (2 "In2.Cu" signal)\n' if layers >= 4 else '')
        + '    (31 "B.Cu" signal)\n'
        '  )\n'
    )
    return (
        '(kicad_pcb (version 20240108)\n'
        + layer_block
        + '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
        + f'{body}\n'
        ')\n'
    )


def _emit_report(report: dict[str, Any], out: Path | None) -> None:
    report["tool_sha256"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    findings = [{**entry, "severity": severity, "message": entry.get("detail", entry["code"])}
                for key, severity in (("violations", "error"), ("warnings", "warning"))
                for entry in report.get(key, [])]
    if "error" in report:
        findings.append({"code": report.get("reason", report["status"]), "severity": "error", "message": report["error"]})
    report["findings"] = findings
    data = json.dumps(report, indent=2)
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(data + "\n", encoding="utf-8")
    print(data)


def run_self_test(out: Path | None = None) -> int:
    with tempfile.TemporaryDirectory(prefix="placement_dfm_v4_test_") as td:
        root = Path(td)

        # 1. Clean board WITH a placeholder 3D model path ("-XXX.step"), internal NPTH mechanical peg,
        #    a USB-C-style rotated slotted shell PTH pad (3.0x1.6mm pad, 2.0x0.8mm oval slot next to an SMD pad
        #    at 0.70mm X offset -> true capsule gap = 0.70 - 0.30 - 0.30 = 0.10mm > 0.05mm, true ring = 0.40mm!),
        #    AND an electrolytic capacitor near board edge (must NOT be falsely flagged as MLCC flex-crack!).
        clean_pcb = root / "clean.kicad_pcb"
        clean_pcb.write_text(
            _make_pcb(
                '  (footprint "Inductor_SMD:L_4020" (layer "F.Cu") (at 10 10)\n'
                '    (property "Reference" "L1")\n'
                '    (model "L_Generic_4020-XXX.step")\n'
                '    (pad "1" smd rect (at -1.2 0) (size 1.0 2.0) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
                '    (pad "2" smd rect (at 1.2 0) (size 1.0 2.0) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
                '    (pad "" np_thru_hole circle (at 0 0) (size 0.8 0.8) (drill 0.8) (layers "*.Cu" "*.Mask"))\n'
                '  )\n'
                '  (footprint "Connector_USB:USB_C_Receptacle" (layer "F.Cu") (at 20 15 90)\n'
                '    (property "Reference" "J1")\n'
                '    (pad "S1" thru_hole oval (at 0 0 90) (size 3.0 1.6) (drill oval 2.0 0.8 (offset 0 0)) (layers "*.Cu" "*.Mask"))\n'
                '    (pad "A1" smd rect (at 0 1.05 90) (size 0.6 0.4) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
                '  )\n'
                '  (footprint "Capacitor_SMD:CP_Elec_6.3x5.4" (layer "F.Cu") (at 34 2.5)\n'
                '    (property "Reference" "C_BULK")\n'
                '    (pad "1" smd rect (at -1.5 0) (size 1.2 1.2) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
                '    (pad "2" smd rect (at 1.5 0) (size 1.2 1.2) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
                '  )\n'
                '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 28 10)\n'
                '    (property "Reference" "R1")\n'
                '    (pad "1" smd rect (at -0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
                '    (pad "2" smd rect (at 0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
                '  )\n'
            ),
            encoding="utf-8",
        )

        # 2. Edge-grazing via encroaching SMD pad edge (center OUTSIDE pad by 0.10 mm, drill_r=0.15 mm -> overlaps by 0.05 mm!)
        graze_pcb = root / "graze.kicad_pcb"
        graze_pcb.write_text(
            _make_pcb(
                '  (footprint "Crystal:Y_3225" (layer "F.Cu") (at 15 15)\n'
                '    (property "Reference" "Y1")\n'
                '    (pad "1" smd rect (at 0 0) (size 1.0 1.0) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
                '  )\n'
                '  (via (at 15.60 15.0) (size 0.6) (drill 0.30) (layers "F.Cu" "B.Cu"))\n'
            ),
            encoding="utf-8",
        )

        # 3. Multi-defect board: back side + QFN spacing + MLCC edge + internal PTH VIPPO + mounting hole collision + thin THT annular ring
        bad_pcb = root / "bad.kicad_pcb"
        bad_pcb.write_text(
            _make_pcb(
                '  (footprint "Package_DFN_QFN:QFN-24" (layer "F.Cu") (at 12 15)\n'
                '    (property "Reference" "U1")\n'
                '    (pad "25" smd rect (at 0 0) (size 3.0 3.0) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
                '    (pad "25" thru_hole circle (at 0.5 0.5) (size 0.5 0.5) (drill 0.3) (layers "*.Cu" "*.Mask"))\n'
                '  )\n'
                '  (footprint "Package_DFN_QFN:QFN-24" (layer "F.Cu") (at 15.4 15)\n'
                '    (property "Reference" "U2")\n'
                '    (pad "25" smd rect (at 0 0) (size 3.0 3.0) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
                '  )\n'
                '  (footprint "Capacitor_SMD:C_0603" (layer "F.Cu") (at 1.0 15)\n'
                '    (property "Reference" "C2")\n'
                '    (pad "1" smd rect (at -0.4 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
                '    (pad "2" smd rect (at 0.4 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
                '  )\n'
                '  (footprint "Resistor_SMD:R_0603" (layer "B.Cu") (at 30 15)\n'
                '    (property "Reference" "R_BACK")\n'
                '    (pad "1" smd rect (at -0.8 0) (size 0.8 0.9) (layers "B.Cu" "B.Paste" "B.Mask"))\n'
                '  )\n'
                '  (footprint "MountingHole:MountingHole_3.2mm" (layer "F.Cu") (at 28 24)\n'
                '    (property "Reference" "H1")\n'
                '    (pad "" np_thru_hole circle (at 0 0) (size 3.2 3.2) (drill 3.2) (layers "*.Cu" "*.Mask"))\n'
                '  )\n'
                '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 29.5 24)\n'
                '    (property "Reference" "R_MH")\n'
                '    (pad "1" smd rect (at 0 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
                '  )\n'
            ),
            encoding="utf-8",
        )

        empty_pcb = root / "empty.kicad_pcb"
        empty_pcb.write_text(_make_pcb(""), encoding="utf-8")

        # 4. v6.2.0: 2oz outer (.kicad_pro 0.20/0.20 mm) + 0.50 mm pitch QFN-16 -> FINE_PITCH_HEAVY_COPPER_ESCAPE_RISK warning
        heavy_pcb = root / "heavy_qfn.kicad_pcb"
        heavy_pro = root / "heavy_qfn.kicad_pro"
        qfn_pads = "\n".join(
            [f'    (pad "{i+1}" smd rect (at {-0.75 + i*0.5:.2f} 2.0) (size 0.25 0.6) (layers "F.Cu" "F.Paste" "F.Mask"))' for i in range(4)]
            + [f'    (pad "{i+5}" smd rect (at 2.0 {0.75 - i*0.5:.2f}) (size 0.6 0.25) (layers "F.Cu" "F.Paste" "F.Mask"))' for i in range(4)]
            + [f'    (pad "{i+9}" smd rect (at {0.75 - i*0.5:.2f} -2.0) (size 0.25 0.6) (layers "F.Cu" "F.Paste" "F.Mask"))' for i in range(4)]
            + [f'    (pad "{i+13}" smd rect (at -2.0 {-0.75 + i*0.5:.2f}) (size 0.6 0.25) (layers "F.Cu" "F.Paste" "F.Mask"))' for i in range(4)]
            + ['    (pad "17" smd rect (at 0 0) (size 2.2 2.2) (layers "F.Cu" "F.Paste" "F.Mask"))']
        )
        heavy_pcb.write_text(
            _make_pcb(
                '  (footprint "Package_DFN_QFN:QFN-16-1EP_4x4mm_P0.5mm" (layer "F.Cu") (at 20 15)\n'
                '    (property "Reference" "U_FINE")\n'
                + qfn_pads + "\n  )\n"
            ),
            encoding="utf-8",
        )
        heavy_pro.write_text(
            json.dumps({
                "board": {
                    "design_settings": {
                        "rules": {
                            "min_track_width": 0.20,
                            "min_clearance": 0.20,
                            "min_via_diameter": 0.50,
                        }
                    }
                }
            }),
            encoding="utf-8",
        )

        # 5. v7.1.0: inward edge connector, blocked wire-entry corridor, excessive protrusion,
        #    missing 3D model (--require-3d-models), and unnecessary double-sided assembly!
        v71_pcb = root / "v71_conn_3d.kicad_pcb"
        v71_pcb.write_text(
            _make_pcb(
                # J1 on left edge (x=5, rot=+90 -> local +Y maps to +X INWARD into board!), blocked by R_BLK at x=12!
                '  (footprint "TerminalBlock_Phoenix:Phoenix_MC_1x02_Horizontal" (layer "F.Cu") (at 5 15 90)\n'
                '    (property "Reference" "J1")\n'
                '    (fp_rect (start -2 -1) (end 5 6) (layer "F.Fab"))\n'
                '    (pad "1" thru_hole circle (at 0 0) (size 2.0 2.0) (drill 1.0) (layers "*.Cu" "*.Mask"))\n'
                '    (pad "2" thru_hole circle (at 3.5 0) (size 2.0 2.0) (drill 1.0) (layers "*.Cu" "*.Mask"))\n'
                '  )\n'
                '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 12.5 13.5)\n'
                '    (property "Reference" "R_BLK")\n'
                '    (model "${KICAD10_3DMODEL_DIR}/Resistor_SMD.3dshapes/R_0603.step")\n'
                '    (pad "1" smd rect (at -0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
                '    (pad "2" smd rect (at 0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
                '  )\n'
                # J2 on right edge (x=37, rot=0 -> local +X extends to 43.0 -> 3.0mm protrusion > 2.5mm)
                '  (footprint "Connector_PinHeader:PinHeader_1x02_Horizontal" (layer "F.Cu") (at 37 15 0)\n'
                '    (property "Reference" "J2")\n'
                '    (model "${KICAD10_3DMODEL_DIR}/Connector_PinHeader.3dshapes/PinHeader_1x02_H.step")\n'
                '    (fp_rect (start -1 -2) (end 6 4) (layer "F.Fab"))\n'
                '    (pad "1" thru_hole circle (at 0 0) (size 1.8 1.8) (drill 1.0) (layers "*.Cu" "*.Mask"))\n'
                '    (pad "2" thru_hole circle (at 0 2.54) (size 1.8 1.8) (drill 1.0) (layers "*.Cu" "*.Mask"))\n'
                '  )\n'
                '  (footprint "Package_TO_SOT_SMD:TO-252-2" (layer "B.Cu") (at 22 20)\n'
                '    (property "Reference" "Q_BACK")\n'
                '    (model "${KICAD10_3DMODEL_DIR}/Package_TO_SOT_SMD.3dshapes/TO-252-2.step")\n'
                '    (pad "1" smd rect (at -2 0) (size 1.5 1.5) (layers "B.Cu" "B.Paste" "B.Mask"))\n'
                '    (pad "2" smd rect (at 2 0) (size 1.5 1.5) (layers "B.Cu" "B.Paste" "B.Mask"))\n'
                '  )\n'
            ),
            encoding="utf-8",
        )

        # 6. v7.2.0: 3D model fail-closed resolution (existing local .step PASS, missing local & unresolved fake FAIL)
        models_dir = root / "models"
        models_dir.mkdir(exist_ok=True)
        (models_dir / "real_r0603.step").write_text("ISO-10303-21;\nEND-ISO-10303-21;\n", encoding="utf-8")

        m3d_ok_pcb = root / "m3d_local_ok.kicad_pcb"
        m3d_ok_pcb.write_text(
            _make_pcb(
                '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 20 15)\n'
                '    (property "Reference" "R1")\n'
                '    (model "${KIPRJMOD}/models/real_r0603.step")\n'
                '    (pad "1" smd rect (at -0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
                '    (pad "2" smd rect (at 0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
                '  )\n'
            ),
            encoding="utf-8",
        )
        m3d_fake_pcb = root / "m3d_fake_unresolved.kicad_pcb"
        m3d_fake_pcb.write_text(
            _make_pcb(
                '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 15 15)\n'
                '    (property "Reference" "R1")\n'
                '    (model "${KICAD10_3DMODEL_DIR}/Missing_Fake.step")\n'
                '    (pad "1" smd rect (at -0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
                '    (pad "2" smd rect (at 0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
                '  )\n'
                '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 25 15)\n'
                '    (property "Reference" "R2")\n'
                '    (model "nonexistent.step")\n'
                '    (pad "1" smd rect (at -0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
                '    (pad "2" smd rect (at 0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
                '  )\n'
            ),
            encoding="utf-8",
        )

        rc_clean, out_clean = analyze_pcb_placement(clean_pcb, max_assembly_sides=1, allow_vippo=False)
        rc_graze, out_graze = analyze_pcb_placement(graze_pcb, max_assembly_sides=1, allow_vippo=False)
        rc_bad, out_bad = analyze_pcb_placement(bad_pcb, max_assembly_sides=1, allow_vippo=False)
        rc_empty, out_empty = analyze_pcb_placement(empty_pcb, max_assembly_sides=1, allow_vippo=False)
        rc_heavy, out_heavy = analyze_pcb_placement(heavy_pcb, max_assembly_sides=1, allow_vippo=False)
        rc_v71, out_v71 = analyze_pcb_placement(
            v71_pcb,
            max_assembly_sides=2,
            allow_vippo=False,
            check_connector_orientation=True,
            require_3d_models=True,
        )
        rc_m3d_ok, out_m3d_ok = analyze_pcb_placement(
            m3d_ok_pcb, max_assembly_sides=1, require_3d_models=True, verify_3d_paths=True
        )
        rc_m3d_fake, out_m3d_fake = analyze_pcb_placement(
            m3d_fake_pcb, max_assembly_sides=1, require_3d_models=True
        )

        clean_warns = {w["code"] for w in out_clean["warnings"]}
        bad_codes = {v["code"] for v in out_bad["violations"]}
        v71_viol_codes = {v["code"] for v in out_v71["violations"]}
        v71_warn_codes = {w["code"] for w in out_v71["warnings"]}
        v71_ok = (
            rc_v71 == EXIT_DESIGN_VIOLATION
            and {"CONNECTOR_FACING_INWARD", "CONNECTOR_ENTRY_BLOCKED", "MISSING_3D_MODEL"}.issubset(v71_viol_codes)
            and {"CONNECTOR_EDGE_PROTRUSION", "UNNECESSARY_DOUBLE_SIDED_ASSEMBLY"}.issubset(v71_warn_codes)
            and out_v71.get("model_3d_coverage", {}).get("missing_3d_models") == ["J1"]
        )
        v72_3d_fail_closed_ok = (
            rc_m3d_ok == EXIT_PASS
            and out_m3d_ok.get("model_3d_coverage", {}).get("missing_3d_models") == []
            and out_m3d_ok.get("model_3d_coverage", {}).get("unresolved_3d_models") == []
            and rc_m3d_fake == EXIT_DESIGN_VIOLATION
            and any(v["code"] == "MISSING_3D_MODEL" for v in out_m3d_fake.get("violations", []))
            and set(out_m3d_fake.get("model_3d_coverage", {}).get("missing_3d_models", [])) == {"R1", "R2"}
            and "R1" in (out_m3d_fake.get("model_3d_coverage", {}).get("unresolved_3d_models", []))
        )
        heavy_cu_ok = (
            rc_heavy == EXIT_PASS
            and any(
                w["code"] == "FINE_PITCH_HEAVY_COPPER_ESCAPE_RISK" and w.get("ref") == "U_FINE"
                for w in out_heavy["warnings"]
            )
        )
        ok = (
            rc_clean == EXIT_PASS
            and out_clean["vippo_hits_count"] == 0
            and "PLACEHOLDER_3D_MODEL" in clean_warns
            and rc_graze == EXIT_DESIGN_VIOLATION
            and out_graze["vippo_edge_encroachment_count"] == 1
            and rc_bad == EXIT_DESIGN_VIOLATION
            and rc_empty == EXIT_VALIDATION_INCOMPLETE
            and out_empty.get("reason") == "EMPTY_BOARD_NO_ASSEMBLED_FOOTPRINTS"
            and heavy_cu_ok
            and v71_ok
            and v72_3d_fail_closed_ok
            and {
                "DOUBLE_SIDED_PLACEMENT_FORBIDDEN",
                "PACKAGE_PAIR_SPACING_VIOLATION",
                "MLCC_EDGE_FLEX_CRACK_RISK",
                "MOUNTING_HOLE_PAD_COLLISION",
                "UNDECLARED_VIPPO_ON_SMD_PAD",
                "THT_ANNULAR_RING_INSUFFICIENT",
            }.issubset(bad_codes)
        )
        _emit_report(
            {
                "self_test": "PASS" if ok else "FAIL",
                "clean_with_xxx_3d_rc": rc_clean,
                "clean_warns": sorted(clean_warns),
                "edge_graze_vippo_rc": rc_graze,
                "edge_graze_count": out_graze["vippo_edge_encroachment_count"],
                "bad_rc": rc_bad,
                "empty_board_rc": rc_empty,
                "heavy_copper_fine_pitch_ok": heavy_cu_ok,
                "v71_connector_3d_single_side_ok": v71_ok,
                "v72_3d_fail_closed_ok": v72_3d_fail_closed_ok,
                "v71_viol_codes": sorted(v71_viol_codes),
                "v71_warn_codes": sorted(v71_warn_codes),
                "bad_codes": sorted(bad_codes),
            },
            out,
        )
        return 0 if ok else EXIT_VALIDATION_INCOMPLETE


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Physical & DFM/DFA placement verification gate for KiCad .kicad_pcb files (v7.2.0)."
    )
    parser.add_argument("--example-spec", action="store_true", help="Print a valid example placement DFM spec JSON and exit")
    parser.add_argument("--pcb", type=Path, help="Path to .kicad_pcb file")
    parser.add_argument(
        "--sides",
        choices=("single", "double"),
        default=None,
        help="Assembly side policy: single (default) or double",
    )
    parser.add_argument(
        "--max-assembly-sides",
        type=int,
        default=1,
        choices=(1, 2),
        help="Maximum allowed populated component sides (default: 1)",
    )
    parser.add_argument("--allow-vippo", action="store_true", help="Allow declared VIPPO across board")
    parser.add_argument(
        "--allow-vippo-pads",
        default="",
        help="Comma-separated Ref.Pad whitelist for declared VIPPO (e.g. U1.25,U2.9)",
    )
    parser.add_argument(
        "--allowed-overhang-refs",
        default="",
        help="Comma-separated Refs with intentional edge overhang (e.g. U1,J1)",
    )
    parser.add_argument(
        "--parts-lock",
        type=Path,
        default=None,
        help="Optional parts.lock.json for accurate MLCC, wire_entry_deg, overhang, and 3D model checks",
    )
    parser.add_argument(
        "--check-connector-orientation",
        dest="check_connector_orientation",
        action="store_true",
        default=True,
        help="Enable edge-entry connector mating-vector, corridor, and protrusion checks (default: ON)",
    )
    parser.add_argument(
        "--no-connector-orientation",
        dest="check_connector_orientation",
        action="store_false",
        help="Disable edge-entry connector mating-vector orientation checks",
    )
    parser.add_argument(
        "--strict-connector-protrusion",
        action="store_true",
        help="Escalate CONNECTOR_EDGE_PROTRUSION (> 2.5 mm) from warning to error (exit 3)",
    )
    parser.add_argument(
        "--check-3d-models",
        action="store_true",
        help="Audit 3D model completeness on all assembled footprints (emits MISSING_3D_MODEL warning)",
    )
    parser.add_argument(
        "--require-3d-models",
        action="store_true",
        help="Require valid 3D models on all assembled footprints (emits MISSING_3D_MODEL error, exit 3)",
    )
    parser.add_argument(
        "--verify-3d-paths",
        action="store_true",
        help="Fail closed on any 3D model path (including unset ${KICAD*_3DMODEL_DIR}) that cannot be verified on local disk",
    )
    parser.add_argument(
        "--strict-visual",
        action="store_true",
        help="Enable visual/3D completeness checks (activates --check-3d-models)",
    )
    parser.add_argument(
        "--allow-empty",
        action="store_true",
        help="Allow 0-component empty PCB without exit 4 EMPTY_BOARD_NO_ASSEMBLED_FOOTPRINTS",
    )
    parser.add_argument("--self-test", action="store_true", help="Run built-in DFM/slot-capsule/VIPPO/connector/3D/empty-board self-tests")
    parser.add_argument("--out", type=Path, help="Write the JSON report to this path as well as stdout")
    return parser.parse_args()


def _main_inner(args: argparse.Namespace) -> int:
    if args.example_spec:
        print(
            json.dumps(
                {
                    "_example_template": True,
                    "max_assembly_sides": 1,
                    "sides": "single",
                    "allow_vippo": False,
                    "allow_vippo_pads": ["U1.25"],
                    "allowed_overhang_refs": ["J1"],
                    "check_connector_orientation": True,
                    "strict_connector_protrusion": False,
                    "check_3d_models": True,
                    "require_3d_models": True,
                    "verify_3d_paths": False,
                },
                indent=2,
            )
        )
        return EXIT_PASS

    if args.self_test:
        return run_self_test(args.out)

    if not args.pcb:
        raise ValueError("--pcb is required")

    max_sides = (2 if args.sides == "double" else 1) if args.sides else args.max_assembly_sides
    allow_pads = {x.strip() for x in args.allow_vippo_pads.split(",") if x.strip()}
    allow_overhang = {x.strip() for x in args.allowed_overhang_refs.split(",") if x.strip()}

    rc, result = analyze_pcb_placement(
        args.pcb,
        max_assembly_sides=max_sides,
        allow_vippo=args.allow_vippo,
        allow_vippo_pads=allow_pads,
        allowed_overhang_refs=allow_overhang,
        parts_lock_path=args.parts_lock,
        allow_empty=args.allow_empty,
        check_connector_orientation=args.check_connector_orientation,
        strict_connector_protrusion=args.strict_connector_protrusion,
        check_3d_models=args.check_3d_models,
        require_3d_models=args.require_3d_models,
        strict_visual=args.strict_visual,
        verify_3d_paths=args.verify_3d_paths,
    )
    _emit_report(result, args.out)
    return rc


def main() -> int:
    args = _parse_args()
    try:
        return _main_inner(args)
    except Exception as exc:
        report = {"status": "ERROR", "exit_code": EXIT_VALIDATION_INCOMPLETE, "error": f"{type(exc).__name__}: {exc}"}
        try:
            _emit_report(report, args.out)
        except OSError:
            print(json.dumps(report))
        return EXIT_VALIDATION_INCOMPLETE


if __name__ == "__main__":
    sys.exit(main())

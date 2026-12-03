#!/usr/bin/env python3
"""Shared Real-Copper Geometry & Port IR Extractor for KiCad 9/10 PCBs (v6.1.0).

Extracts an immutable, deterministic, layer-by-layer, net-by-net,
connected-component-by-connected-component real copper Intermediate Representation
(IR) directly from a KiCad 9/10 `.kicad_pcb` file using a pure-Python MIT
S-expression parser and Shapely — with zero dependency on `pcbnew` or `kiutils`.

Key guarantees:
  1. Per-layer fidelity: `(zone ... (filled_polygon (layer "L") ...))` is strictly
     scoped to each `filled_polygon`'s own `(layer ...)` — NEVER broadcast across
     layers.
  2. Connected-component isolation: Each `(layer, net)` copper union is decomposed
     into explicit disjoint connected components (`component_id`). Split planes
     sharing a net name remain separate components.
  3. Exact via span & physical contact resolution: Blind/buried/through vias are
     resolved against the board's physical copper stackup and linked only to the
     exact `(layer, component_id)` pairs they physically touch within their span.
  4. Stackup provenance: Tracks `"pcb_stackup" | "explicit_override" | "missing"`
     without fabricating copper thicknesses.
  5. Optional Gerber cross-check (`--gerber`): Converts Gerber primitives via
     `gerbonara` `to_primitives()` preserving dark/clear polarity order, exact
     obround/rotated-rect shapes, and interior flash holes (zero bbox fallbacks).

Unified Semantic Exit Codes (precedence: 5 > 1 > 4 > 3 > 6 > 0):
    0 = PASS
    1 = TOOL_MISSING
    3 = DESIGN_VIOLATION (e.g., Gerber geometry audit mismatch)
    4 = VALIDATION_INCOMPLETE (parse error, corrupt/empty PCB, unknown layer, etc.)
    5 = UNSOUND_TAMPER
    6 = EXTERNAL_CONFIRMATION
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import resource
import sys
import tempfile
import time
import traceback
import zipfile
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


TOOL_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def _report_json(report: dict[str, Any], exit_code: int) -> str:
    """Serialize a CLI report, preserving the gate's native result fields."""
    report = dict(report)
    report["tool_sha256"] = TOOL_SHA256
    report["exit_code"] = exit_code
    report.setdefault("status", report.get("self_test", "ERROR" if exit_code else "PASS"))
    findings = report.setdefault("findings", [])
    if not findings and (exit_code or report.get("error")):
        findings = [{
            "code": report.get("reason", report.get("code", report["status"])),
            "detail": report.get("error") or report.get("detail") or report["status"],
        }]
        report["findings"] = findings
    report.setdefault("summary", {"finding_count": len(findings)})
    return json.dumps(report, indent=2)


SCHEMA_VERSION = "v6.1.0"
# Use the same angular resolution for physical copper and its Gerber exposure.
COPPER_QUAD_SEGS = 32

EXIT_PASS = 0
EXIT_TOOL_MISSING = 1
EXIT_DESIGN_VIOLATION = 3
EXIT_VALIDATION_INCOMPLETE = 4
EXIT_UNSOUND_TAMPER = 5
EXIT_EXTERNAL_CONFIRMATION = 6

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


def combine_exit_codes(codes: list[int]) -> int:
    """Aggregate exit codes under strict precedence 5 > 1 > 4 > 3 > 6 > 0."""
    best = EXIT_PASS
    best_rank = EXIT_PRECEDENCE[EXIT_PASS]
    for c in codes:
        rank = EXIT_PRECEDENCE.get(c, EXIT_PRECEDENCE[EXIT_VALIDATION_INCOMPLETE])
        if rank > best_rank:
            best = c if c in EXIT_PRECEDENCE else EXIT_VALIDATION_INCOMPLETE
            best_rank = rank
    return best


def peak_rss_bytes() -> int:
    """Return process peak resident set size in bytes (Linux ru_maxrss is KiB)."""
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(rss * 1024)


try:
    import shapely
    from shapely import affinity
    from shapely.geometry import (
        GeometryCollection,
        LineString,
        MultiLineString,
        MultiPolygon,
        Point,
        Polygon,
        box as shp_box,
    )
    from shapely.ops import polygonize, unary_union
    from shapely import wkt as shp_wkt
    from shapely.validation import make_valid
except ImportError as exc:
    print(
        _report_json(
            {
                "schema_version": SCHEMA_VERSION,
                "status": "TOOL_MISSING",
                "exit_code": EXIT_TOOL_MISSING,
                "error": f"Required Python package 'shapely' is not installed: {exc}",
            },
            EXIT_TOOL_MISSING,
        )
    )
    sys.exit(EXIT_TOOL_MISSING)


# ---------------------------------------------------------------------------
# Strict MIT S-Expression Parser (KiCad 9/10 compatible)
# ---------------------------------------------------------------------------


class QuotedStr(str):
    """String subclass preserving whether an S-expr token was quoted."""


def parse_sexpr_strict(text: str) -> list[Any]:
    """Fail-closed KiCad S-expression parser rejecting unbalanced parens & bad strings."""
    if not text or not text.strip():
        raise ValueError("Empty S-expression input")

    tokens: list[Any] = []
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c in " \t\r\n":
            i += 1
        elif c == ";":
            while i < n and text[i] != "\n":
                i += 1
        elif c in "()":
            tokens.append(c)
            i += 1
        elif c == '"':
            j = i + 1
            buf: list[str] = []
            closed = False
            while j < n:
                ch = text[j]
                if ch == "\\" and j + 1 < n:
                    nxt = text[j + 1]
                    if nxt == "n":
                        buf.append("\n")
                    elif nxt == "t":
                        buf.append("\t")
                    elif nxt == "r":
                        buf.append("\r")
                    else:
                        buf.append(nxt)
                    j += 2
                elif ch == '"':
                    closed = True
                    j += 1
                    break
                else:
                    buf.append(ch)
                    j += 1
            if not closed:
                raise ValueError(f"Unterminated string literal at offset {i}")
            tokens.append(QuotedStr("".join(buf)))
            i = j
        else:
            j = i
            while j < n and text[j] not in ' \t\r\n()";':
                j += 1
            tokens.append(text[i:j])
            i = j

    if not tokens:
        raise ValueError("No S-expression tokens found")

    stack: list[list[Any]] = [[]]
    for tok in tokens:
        if tok == "(":
            new_list: list[Any] = []
            stack[-1].append(new_list)
            stack.append(new_list)
        elif tok == ")":
            if len(stack) == 1:
                raise ValueError("Unbalanced S-expression: unexpected closing ')'")
            stack.pop()
        else:
            stack[-1].append(tok)

    if len(stack) != 1:
        raise ValueError(f"Unbalanced S-expression: {len(stack) - 1} unclosed '('")
    return stack[0]


def _unquote(tok: Any) -> str:
    if isinstance(tok, str):
        return str(tok)
    return str(tok)


def _find_child(node: list[Any], tag: str) -> list[Any] | None:
    for ch in node[1:]:
        if isinstance(ch, list) and ch and isinstance(ch[0], str) and ch[0] == tag:
            return ch
    return None


def _find_children(node: list[Any], tag: str) -> list[list[Any]]:
    return [ch for ch in node[1:] if isinstance(ch, list) and ch and isinstance(ch[0], str) and ch[0] == tag]


def _parse_net_node(net_node: list[Any] | None, id_to_net: dict[int, str]) -> str:
    """Resolve KiCad 9 `(net N "NAME")` / `(net N)` and KiCad 10 `(net "NAME")`."""
    if not net_node or len(net_node) < 2:
        return ""
    if len(net_node) >= 3:
        # KiCad 9: (net 1 "GND")
        name = _unquote(net_node[2])
        if name:
            return name
        try:
            nid = int(str(net_node[1]))
            return id_to_net.get(nid, "")
        except ValueError:
            return _unquote(net_node[1])
    # 1 argument: KiCad 10 `(net "NAME")` or KiCad 9 `(net 1)`
    arg = net_node[1]
    if isinstance(arg, QuotedStr):
        return str(arg)
    try:
        nid = int(str(arg))
        if nid == 0:
            return ""
        if nid in id_to_net:
            return id_to_net[nid]
        return str(arg)
    except ValueError:
        return str(arg)


# ---------------------------------------------------------------------------
# Geometry Helpers
# ---------------------------------------------------------------------------


def _clean_polygons(geom: Any) -> list[Polygon]:
    """Extract valid non-empty Polygon objects from any Shapely geometry."""
    if geom is None or geom.is_empty:
        return []
    if not geom.is_valid:
        try:
            geom = make_valid(geom)
        except Exception:
            geom = geom.buffer(0)
    out: list[Polygon] = []
    if isinstance(geom, Polygon):
        if not geom.is_empty and geom.area > 1e-12:
            out.append(geom)
    elif isinstance(geom, (MultiPolygon, GeometryCollection)):
        for g in geom.geoms:
            out.extend(_clean_polygons(g))
    return out


def _union_to_polygons(geoms: list[Any]) -> list[Polygon]:
    valid: list[Polygon] = []
    for g in geoms:
        valid.extend(_clean_polygons(g))
    if not valid:
        return []
    merged = unary_union(valid)
    return _clean_polygons(merged)


def discretize_arc_3pt(
    x1: float,
    y1: float,
    xm: float,
    ym: float,
    x2: float,
    y2: float,
    max_chord_error_mm: float = 0.005,
) -> list[tuple[float, float]]:
    """Discretize circular arc through (start, mid, end) with chord error <= max_chord_error_mm."""
    ax, ay, bx, by, cx, cy = x1, y1, xm, ym, x2, y2
    d = 2.0 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(d) < 1e-12:
        return [(x1, y1), (xm, ym), (x2, y2)]
    ux = ((ax * ax + ay * ay) * (by - cy) + (bx * bx + by * by) * (cy - ay) + (cx * cx + cy * cy) * (ay - by)) / d
    uy = ((ax * ax + ay * ay) * (cx - bx) + (bx * bx + by * by) * (ax - cx) + (cx * cx + cy * cy) * (bx - ax)) / d
    r = math.hypot(ax - ux, ay - uy)
    if r < 1e-9:
        return [(x1, y1), (x2, y2)]

    a1 = math.atan2(ay - uy, ax - ux)
    am = math.atan2(by - uy, bx - ux)
    a2 = math.atan2(cy - uy, cx - ux)

    na1 = a1 % (2.0 * math.pi)
    nam = am % (2.0 * math.pi)
    na2 = a2 % (2.0 * math.pi)
    ccw_span = (na2 - na1) % (2.0 * math.pi)
    ccw_mid = (nam - na1) % (2.0 * math.pi)
    delta = ccw_span if ccw_mid <= ccw_span else -(2.0 * math.pi - ccw_span)

    # Chord sagitta s = r * (1 - cos(dtheta / 2)) <= max_chord_error_mm
    ratio = min(max(max_chord_error_mm / r, 1e-9), 0.5)
    dtheta_max = 2.0 * math.acos(1.0 - ratio)
    steps = max(4, min(512, int(math.ceil(abs(delta) / max(dtheta_max, 1e-4)))))

    pts: list[tuple[float, float]] = []
    for k in range(steps + 1):
        ang = a1 + delta * (k / steps)
        pts.append((ux + r * math.cos(ang), uy + r * math.sin(ang)))
    pts[0] = (x1, y1)
    pts[-1] = (x2, y2)
    return pts


def _custom_pad_primitive(node: list[Any]) -> Any:
    """Build one filled or stroked KiCad primitive in local pad coordinates."""
    kind = node[0]

    def xy(tag: str) -> tuple[float, float]:
        point = _find_child(node, tag)
        if not point or len(point) != 3:
            raise ValueError(f"Invalid {tag} in custom pad {kind}")
        return float(point[1]), float(point[2])

    width_node = _find_child(node, "width")
    width = float(width_node[1]) if width_node else 0.0
    fill = _find_child(node, "fill")
    filled = fill is not None and fill[1] in ("yes", "solid")
    if kind == "gr_poly":
        pts = _find_child(node, "pts") or []
        if any(p[0] != "xy" for p in pts[1:]):
            raise ValueError("Unsupported custom pad gr_poly vertex")
        geom = Polygon([(float(p[1]), float(p[2])) for p in pts[1:]])
    elif kind == "gr_rect":
        geom = shp_box(*xy("start"), *xy("end"))
    elif kind == "gr_circle":
        center = xy("center")
        geom = Point(center).buffer(math.dist(center, xy("end")), quad_segs=COPPER_QUAD_SEGS)
    elif kind == "gr_line":
        geom = LineString([xy("start"), xy("end")])
    elif kind == "gr_arc":
        geom = LineString(discretize_arc_3pt(*xy("start"), *xy("mid"), *xy("end")))
    else:
        raise ValueError(f"UNSUPPORTED_CUSTOM_PAD_PRIMITIVE: {kind}")
    if isinstance(geom, Polygon) and not filled:
        geom = geom.boundary
    if width > 0:
        geom = geom.buffer(width / 2, quad_segs=COPPER_QUAD_SEGS)
    if geom.is_empty or geom.area <= 0 or not geom.is_valid:
        raise ValueError(f"Invalid custom pad copper primitive: {kind}")
    return geom


def _make_pad_polygon(
    shape: str,
    sx: float,
    sy: float,
    wx: float,
    wy: float,
    rot_deg: float,
    rratio: float = 0.25,
    pad_node: list[Any] | None = None,
) -> Polygon:
    """Create exact Shapely polygon for a KiCad pad transformed to board coordinates."""
    hx = max(sx / 2.0, 0.005)
    hy = max(sy / 2.0, 0.005)
    shape_l = shape.lower()
    if shape_l == "custom":
        anchor = _find_child(_find_child(pad_node or [], "options") or [], "anchor")
        anchor_shape = anchor[1] if anchor else "circle"
        if anchor_shape not in ("rect", "circle"):
            raise ValueError(f"Unsupported custom pad anchor: {anchor_shape}")
        primitives = _find_child(pad_node or [], "primitives") or []
        anchor_poly = _make_pad_polygon(anchor_shape, sx, sy, 0, 0, 0)
        poly = unary_union([anchor_poly, *(_custom_pad_primitive(n) for n in primitives[1:])])
        if not isinstance(poly, Polygon):
            raise ValueError("Unsupported disconnected custom pad copper")
    elif shape_l == "circle":
        poly = Point(0.0, 0.0).buffer(max(hx, hy), quad_segs=COPPER_QUAD_SEGS)
    elif shape_l in ("oval", "obround"):
        if sx >= sy:
            half_seg = max(0.0, (sx - sy) / 2.0)
            if half_seg < 1e-9:
                poly = Point(0.0, 0.0).buffer(hy, quad_segs=COPPER_QUAD_SEGS)
            else:
                poly = LineString([(-half_seg, 0.0), (half_seg, 0.0)]).buffer(hy, cap_style=1, quad_segs=COPPER_QUAD_SEGS)
        else:
            half_seg = max(0.0, (sy - sx) / 2.0)
            if half_seg < 1e-9:
                poly = Point(0.0, 0.0).buffer(hx, quad_segs=COPPER_QUAD_SEGS)
            else:
                poly = LineString([(0.0, -half_seg), (0.0, half_seg)]).buffer(hx, cap_style=1, quad_segs=COPPER_QUAD_SEGS)
    elif shape_l == "roundrect":
        r = max(0.0, min(rratio, 0.5)) * min(sx, sy)
        if r < 1e-6:
            poly = shp_box(-hx, -hy, hx, hy)
        else:
            ihx = max(0.0, hx - r)
            ihy = max(0.0, hy - r)
            if ihx < 1e-9 and ihy < 1e-9:
                poly = Point(0.0, 0.0).buffer(r, quad_segs=COPPER_QUAD_SEGS)
            elif ihx < 1e-9:
                poly = LineString([(0.0, -ihy), (0.0, ihy)]).buffer(r, cap_style=1, quad_segs=COPPER_QUAD_SEGS)
            elif ihy < 1e-9:
                poly = LineString([(-ihx, 0.0), (ihx, 0.0)]).buffer(r, cap_style=1, quad_segs=COPPER_QUAD_SEGS)
            else:
                poly = shp_box(-ihx, -ihy, ihx, ihy).buffer(r, join_style=1, quad_segs=COPPER_QUAD_SEGS)
    else:
        poly = shp_box(-hx, -hy, hx, hy)

    if abs(rot_deg) > 1e-9:
        # KiCad Y-down rotation: x' = x cos(a) + y sin(a), y' = -x sin(a) + y cos(a)
        poly = affinity.rotate(poly, -rot_deg, origin=(0.0, 0.0))
    poly = affinity.translate(poly, xoff=wx, yoff=wy)
    cleaned = _clean_polygons(poly)
    return cleaned[0] if cleaned else shp_box(wx - hx, wy - hy, wx + hx, wy + hy)


def _drill_dimensions(node: list[Any] | None, default: float) -> tuple[float, float]:
    if not node:
        return default, default
    if node[1] == "oval":
        return float(node[2]), float(node[3])
    diameter = float(node[1])
    return diameter, diameter


def _drill_polygon(x: float, y: float, dx: float, dy: float, angle: float) -> Polygon:
    """Circumscribe the round ends so sheet copper never extends into the bore."""
    radius = min(dx, dy) / 2
    straight = abs(dx - dy) / 2
    axis = (straight, 0.0) if dx >= dy else (0.0, straight)
    spine = LineString([(-axis[0], -axis[1]), axis]) if straight else Point(0, 0)
    segments = 32
    bore = spine.buffer(radius / math.cos(math.pi / (4 * segments)), quad_segs=segments)
    return affinity.translate(affinity.rotate(bore, -angle, origin=(0, 0)), x, y)


def _expand_copper_layers(raw_layers: list[str], copper_layers: list[str]) -> list[str]:
    out: list[str] = []
    for lyr in raw_layers:
        if lyr == "*.Cu":
            for c in copper_layers:
                if c not in out:
                    out.append(c)
        elif lyr == "F&B.Cu":
            for c in ("F.Cu", "B.Cu"):
                if c in copper_layers and c not in out:
                    out.append(c)
        elif lyr in copper_layers and lyr not in out:
            out.append(lyr)
    return out


# ---------------------------------------------------------------------------
# IR Data Structures
# ---------------------------------------------------------------------------


@dataclass
class CopperLayerInfo:
    name: str
    index: int
    layer_type: str = "signal"
    z_mm: float | None = None
    copper_thickness_mm: float | None = None
    stackup_provenance: str = "missing"

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "index": self.index,
            "layer_type": self.layer_type,
            "z_mm": self.z_mm,
            "copper_thickness_mm": self.copper_thickness_mm,
            "stackup_provenance": self.stackup_provenance,
        }


@dataclass
class DielectricLayerInfo:
    name: str
    layer_type: str
    thickness_mm: float | None
    epsilon_r: float | None = None
    loss_tangent: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "layer_type": self.layer_type,
            "thickness_mm": self.thickness_mm,
            "epsilon_r": self.epsilon_r,
            "loss_tangent": self.loss_tangent,
        }


@dataclass
class CopperComponent:
    component_id: str
    layer: str
    net: str
    area_mm2: float
    bounds_mm: tuple[float, float, float, float]
    centroid_mm: tuple[float, float]
    num_holes: int
    polygon: Polygon = field(repr=False)

    def to_dict(self, include_wkt: bool = True) -> dict[str, Any]:
        d: dict[str, Any] = {
            "component_id": self.component_id,
            "layer": self.layer,
            "net": self.net,
            "area_mm2": round(self.area_mm2, 6),
            "bounds_mm": [round(v, 6) for v in self.bounds_mm],
            "centroid_mm": [round(self.centroid_mm[0], 6), round(self.centroid_mm[1], 6)],
            "num_holes": self.num_holes,
        }
        if include_wkt:
            d["polygon_wkt"] = self.polygon.wkt
        return d


@dataclass
class SegmentRecord:
    segment_id: str
    net: str
    layer: str
    x1: float
    y1: float
    x2: float
    y2: float
    width_mm: float
    length_mm: float
    is_arc: bool = False
    polyline: list[tuple[float, float]] = field(default_factory=list)

    def centerline(self) -> LineString:
        if self.polyline and len(self.polyline) >= 2:
            return LineString(self.polyline)
        return LineString([(self.x1, self.y1), (self.x2, self.y2)])

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "segment_id": self.segment_id,
            "net": self.net,
            "layer": self.layer,
            "x1": round(self.x1, 6),
            "y1": round(self.y1, 6),
            "x2": round(self.x2, 6),
            "y2": round(self.y2, 6),
            "width_mm": round(self.width_mm, 6),
            "length_mm": round(self.length_mm, 6),
            "is_arc": self.is_arc,
        }
        if self.is_arc and self.polyline:
            d["polyline"] = [[round(px, 6), round(py, 6)] for px, py in self.polyline]
        return d


@dataclass
class PadRecord:
    pad_id: str
    ref: str
    pin: str
    pad_type: str
    shape: str
    net: str
    center_mm: tuple[float, float]
    size_mm: tuple[float, float]
    rot_deg: float
    drill_mm: float
    layers: list[str]
    is_thru: bool
    plating_thickness_mm: float = 0.025
    component_ids: dict[str, str] = field(default_factory=dict)
    polygon: Polygon | None = field(default=None, repr=False)
    drill_y_mm: float | None = None
    value: str = ""  # Parent footprint value

    @property
    def x_mm(self) -> float:
        return self.center_mm[0]

    @property
    def y_mm(self) -> float:
        return self.center_mm[1]

    @property
    def layer(self) -> str | None:
        """Single copper layer, or None for a pad without a unique copper layer."""
        return self.layers[0] if len(self.layers) == 1 else None

    def to_dict(self, include_wkt: bool = True) -> dict[str, Any]:
        d: dict[str, Any] = {
            "drill_y_mm": self.drill_y_mm or self.drill_mm,
            "pad_id": self.pad_id,
            "ref": self.ref,
            "pin": self.pin,
            "pad_type": self.pad_type,
            "shape": self.shape,
            "net": self.net,
            "center_mm": [round(self.center_mm[0], 6), round(self.center_mm[1], 6)],
            "size_mm": [round(self.size_mm[0], 6), round(self.size_mm[1], 6)],
            "rot_deg": round(self.rot_deg, 4),
            "drill_mm": round(self.drill_mm, 6),
            "layers": list(self.layers),
            "is_thru": self.is_thru,
            "plating_thickness_mm": round(self.plating_thickness_mm, 6),
            "component_ids": dict(self.component_ids),
        }
        if include_wkt and self.polygon is not None and not self.polygon.is_empty:
            d["polygon_wkt"] = self.polygon.wkt
        return d


@dataclass
class ViaRecord:
    via_id: str
    net: str
    x_mm: float
    y_mm: float
    size_mm: float
    drill_mm: float
    start_layer: str
    end_layer: str
    span_layers: list[str]
    plating_thickness_mm: float = 0.025
    is_blind: bool = False
    is_micro: bool = False
    contacts: dict[str, str] = field(default_factory=dict)  # layer -> component_id

    drill_y_mm: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "drill_y_mm": self.drill_y_mm or self.drill_mm,
            "via_id": self.via_id,
            "net": self.net,
            "x_mm": round(self.x_mm, 6),
            "y_mm": round(self.y_mm, 6),
            "size_mm": round(self.size_mm, 6),
            "drill_mm": round(self.drill_mm, 6),
            "start_layer": self.start_layer,
            "end_layer": self.end_layer,
            "span_layers": list(self.span_layers),
            "plating_thickness_mm": round(self.plating_thickness_mm, 6),
            "is_blind": self.is_blind,
            "is_micro": self.is_micro,
            "contacts": dict(self.contacts),
        }


@dataclass
class FootprintRecord:
    ref: str
    value: str
    layer: str
    center_mm: tuple[float, float]
    rot_deg: float
    pad_ids: list[str] = field(default_factory=list)
    nets: list[str] = field(default_factory=list)


    @property
    def x_mm(self) -> float:
        return self.center_mm[0]

    @property
    def y_mm(self) -> float:
        return self.center_mm[1]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref": self.ref,
            "value": self.value,
            "layer": self.layer,
            "center_mm": [round(self.center_mm[0], 6), round(self.center_mm[1], 6)],
            "rot_deg": round(self.rot_deg, 4),
            "pad_ids": list(self.pad_ids),
            "nets": list(self.nets),
        }


@dataclass
class DrillHoleRecord:
    x_mm: float
    y_mm: float
    drill_mm: float
    drill_y_mm: float
    rot_deg: float
    plated: bool
    source_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "x_mm": round(self.x_mm, 6),
            "y_mm": round(self.y_mm, 6),
            "drill_mm": round(self.drill_mm, 6),
            "drill_y_mm": round(self.drill_y_mm, 6),
            "rot_deg": round(self.rot_deg, 4),
            "plated": self.plated,
            "source_id": self.source_id,
        }


@dataclass
class BoardIR:
    source_path: str
    source_sha256: str
    kicad_version: str
    stackup_provenance: str  # "pcb_stackup" | "explicit_override" | "missing"
    board_thickness_mm: float | None
    board_outline: Polygon | None
    copper_layers: list[CopperLayerInfo]
    dielectric_layers: list[DielectricLayerInfo]
    nets: dict[int, str]
    all_nets: set[str]
    # conductors[layer][net] -> list[CopperComponent]
    conductors: dict[str, dict[str, list[CopperComponent]]]
    segments: list[SegmentRecord]
    pads: list[PadRecord]
    vias: list[ViaRecord]
    footprints: dict[str, FootprintRecord]
    drills: list[DrillHoleRecord]
    unfilled_copper_zones: list[dict[str, Any]]
    ports: dict[str, dict[str, Any]]
    geometry_audit: dict[str, Any] | None = None
    # Plated bore interiors that were exposed in the copper artwork before drilling.
    drilled_artwork: dict[str, Any] = field(default_factory=dict)

    def copper_layer_names(self) -> list[str]:
        return [l.name for l in self.copper_layers]

    def layer_info(self, layer: str) -> CopperLayerInfo | None:
        for l in self.copper_layers:
            if l.name == layer:
                return l
        return None

    def adjacent_copper_layers(self, layer: str) -> list[str]:
        names = self.copper_layer_names()
        if layer not in names:
            return []
        idx = names.index(layer)
        adj: list[str] = []
        if idx - 1 >= 0:
            adj.append(names[idx - 1])
        if idx + 1 < len(names):
            adj.append(names[idx + 1])
        return adj

    def layer_z_span_mm(self, start_layer: str, end_layer: str) -> float | None:
        """Compute vertical barrel length between start_layer and end_layer."""
        l1 = self.layer_info(start_layer)
        l2 = self.layer_info(end_layer)
        if l1 and l2 and l1.z_mm is not None and l2.z_mm is not None:
            return abs(l2.z_mm - l1.z_mm)
        names = self.copper_layer_names()
        if (
            self.board_thickness_mm is not None
            and start_layer in names
            and end_layer in names
            and len(names) >= 2
        ):
            i1, i2 = names.index(start_layer), names.index(end_layer)
            if min(i1, i2) == 0 and max(i1, i2) == len(names) - 1:
                return float(self.board_thickness_mm)
        return None

    def get_component(self, component_id: str) -> CopperComponent | None:
        for layer_map in self.conductors.values():
            for comps in layer_map.values():
                for c in comps:
                    if c.component_id == component_id:
                        return c
        return None

    def get_pads_by_id(self, pad_id: str) -> list[PadRecord]:
        return [p for p in self.pads if p.pad_id == pad_id]

    def resolve_coordinate(self, layer: str, net: str, x: float, y: float, tol_mm: float = 1e-4) -> CopperComponent | None:
        comps = self.conductors.get(layer, {}).get(net, [])
        pt = Point(x, y)
        for c in comps:
            if c.polygon.covers(pt):
                return c
        if tol_mm > 0:
            for c in comps:
                if c.polygon.distance(pt) <= tol_mm:
                    return c
        return None

    def to_dict(self, include_wkt: bool = True) -> dict[str, Any]:
        board_meta: dict[str, Any] = {
            "source_path": self.source_path,
            "source_sha256": self.source_sha256,
            "kicad_version": self.kicad_version,
            "stackup_provenance": self.stackup_provenance,
            "board_thickness_mm": round(self.board_thickness_mm, 6) if self.board_thickness_mm is not None else None,
            "board_area_mm2": round(float(self.board_outline.area), 6) if self.board_outline is not None else 0.0,
            "board_bounds_mm": (
                [round(v, 6) for v in self.board_outline.bounds] if self.board_outline is not None else None
            ),
            "board_outline_wkt": self.board_outline.wkt if (include_wkt and self.board_outline is not None) else None,
            "layers": [l.to_dict() for l in self.copper_layers],
            "dielectrics": [d.to_dict() for d in self.dielectric_layers],
        }
        cond_out: dict[str, dict[str, list[dict[str, Any]]]] = {}
        for lyr in self.copper_layer_names():
            net_map = self.conductors.get(lyr, {})
            cond_out[lyr] = {}
            for net_name in sorted(net_map.keys()):
                cond_out[lyr][net_name] = [c.to_dict(include_wkt=include_wkt) for c in net_map[net_name]]

        return {
            "schema_version": SCHEMA_VERSION,
            "board_meta": board_meta,
            "tool_sha256": TOOL_SHA256,
            "nets": {str(k): v for k, v in sorted(self.nets.items())},
            "all_nets": sorted(self.all_nets),
            "conductors": cond_out,
            "segments": [s.to_dict() for s in self.segments],
            "pads": [p.to_dict(include_wkt=include_wkt) for p in self.pads],
            "vias": [v.to_dict() for v in self.vias],
            "footprints": {k: v.to_dict() for k, v in sorted(self.footprints.items())},
            "drills": [d.to_dict() for d in self.drills],
            "unfilled_copper_zones": list(self.unfilled_copper_zones),
            "ports": dict(self.ports),
            "geometry_audit": self.geometry_audit,
            "drilled_artwork_wkt": {l: g.wkt for l, g in self.drilled_artwork.items()} if include_wkt else {},
        }


# ---------------------------------------------------------------------------
# Board Outline Extraction
# ---------------------------------------------------------------------------


def _extract_board_outline(root: list[Any]) -> Polygon | None:
    """Reconstruct exact board outline Polygon from Edge.Cuts primitives."""
    line_edges: list[LineString] = []
    direct_polys: list[Polygon] = []

    for gr_rect in _find_children(root, "gr_rect"):
        ln = _find_child(gr_rect, "layer")
        if not (ln and len(ln) >= 2 and _unquote(ln[1]) == "Edge.Cuts"):
            continue
        st = _find_child(gr_rect, "start")
        en = _find_child(gr_rect, "end")
        if st and en and len(st) >= 3 and len(en) >= 3:
            x1, y1 = float(st[1]), float(st[2])
            x2, y2 = float(en[1]), float(en[2])
            direct_polys.append(shp_box(min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)))

    for gr_circle in _find_children(root, "gr_circle"):
        ln = _find_child(gr_circle, "layer")
        if not (ln and len(ln) >= 2 and _unquote(ln[1]) == "Edge.Cuts"):
            continue
        ct = _find_child(gr_circle, "center")
        en = _find_child(gr_circle, "end")
        if ct and en and len(ct) >= 3 and len(en) >= 3:
            cx, cy = float(ct[1]), float(ct[2])
            r = math.hypot(float(en[1]) - cx, float(en[2]) - cy)
            if r > 1e-6:
                direct_polys.append(Point(cx, cy).buffer(r, quad_segs=32))

    for gr_poly in _find_children(root, "gr_poly"):
        ln = _find_child(gr_poly, "layer")
        if not (ln and len(ln) >= 2 and _unquote(ln[1]) == "Edge.Cuts"):
            continue
        pts_n = _find_child(gr_poly, "pts")
        if pts_n:
            coords = [(float(xy[1]), float(xy[2])) for xy in _find_children(pts_n, "xy") if len(xy) >= 3]
            if len(coords) >= 3:
                direct_polys.extend(_clean_polygons(Polygon(coords)))

    for gr_line in _find_children(root, "gr_line"):
        ln = _find_child(gr_line, "layer")
        if not (ln and len(ln) >= 2 and _unquote(ln[1]) == "Edge.Cuts"):
            continue
        st = _find_child(gr_line, "start")
        en = _find_child(gr_line, "end")
        if st and en and len(st) >= 3 and len(en) >= 3:
            p1 = (round(float(st[1]), 5), round(float(st[2]), 5))
            p2 = (round(float(en[1]), 5), round(float(en[2]), 5))
            if p1 != p2:
                line_edges.append(LineString([p1, p2]))

    for gr_arc in _find_children(root, "gr_arc"):
        ln = _find_child(gr_arc, "layer")
        if not (ln and len(ln) >= 2 and _unquote(ln[1]) == "Edge.Cuts"):
            continue
        st = _find_child(gr_arc, "start")
        md = _find_child(gr_arc, "mid")
        en = _find_child(gr_arc, "end")
        if st and md and en and len(st) >= 3 and len(md) >= 3 and len(en) >= 3:
            pts = discretize_arc_3pt(
                float(st[1]),
                float(st[2]),
                float(md[1]),
                float(md[2]),
                float(en[1]),
                float(en[2]),
                max_chord_error_mm=0.005,
            )
            rpts = [(round(px, 5), round(py, 5)) for px, py in pts]
            line_edges.append(LineString(rpts))

    if line_edges:
        polys = list(polygonize(unary_union(line_edges)))
        for p in polys:
            direct_polys.extend(_clean_polygons(p))

    if not direct_polys:
        return None
    # Largest polygon is the outer board outline (subtract any internal cutouts)
    direct_polys.sort(key=lambda p: p.area, reverse=True)
    outer = direct_polys[0]
    for inner in direct_polys[1:]:
        if outer.contains(inner):
            outer = outer.difference(inner)
    cleaned = _clean_polygons(outer)
    return cleaned[0] if cleaned else direct_polys[0]


# ---------------------------------------------------------------------------
# Stackup Extraction
# ---------------------------------------------------------------------------


def _cu_stack_sort_key(name: str) -> tuple[int, int, str]:
    if name == "F.Cu":
        return (0, 0, name)
    if name == "B.Cu":
        return (2, 0, name)
    if name.startswith("In") and name.endswith(".Cu"):
        try:
            return (1, int(name[2:-3]), name)
        except ValueError:
            pass
    return (1, 999, name)


def _parse_stackup(
    root: list[Any],
    stackup_override: dict[str, Any] | None = None,
) -> tuple[list[CopperLayerInfo], list[DielectricLayerInfo], float | None, str]:
    """Parse copper stackup order, z_mm, thicknesses, and provenance (fail-closed)."""
    layers_node = _find_child(root, "layers")
    declared_cu: list[str] = []
    declared_types: dict[str, str] = {}
    if layers_node:
        for ch in layers_node[1:]:
            if isinstance(ch, list) and len(ch) >= 3:
                l_name = _unquote(ch[1])
                l_type = _unquote(ch[2])
                if l_name.endswith(".Cu"):
                    declared_cu.append(l_name)
                    declared_types[l_name] = l_type

    gen_n = _find_child(root, "general")
    gen_thick_n = _find_child(gen_n, "thickness") if gen_n else None
    general_thickness_mm: float | None = None
    if gen_thick_n and len(gen_thick_n) >= 2:
        try:
            general_thickness_mm = float(gen_thick_n[1])
        except ValueError:
            general_thickness_mm = None

    setup_n = _find_child(root, "setup")
    stackup_n = _find_child(setup_n, "stackup") if setup_n else None

    cu_order: list[str] = []
    cu_thick_pcb: dict[str, float] = {}
    cu_z_pcb: dict[str, float] = {}
    dielectrics: list[DielectricLayerInfo] = []

    z_cursor = 0.0
    all_thicknesses_known = False

    if stackup_n:
        st_layers = _find_children(stackup_n, "layer")
        has_any_cu_in_stackup = False
        temp_z = 0.0
        z_valid = True
        for st in st_layers:
            if len(st) < 2:
                continue
            lname = _unquote(st[1])
            tn = _find_child(st, "type")
            ltype = _unquote(tn[1]) if tn and len(tn) >= 2 else ""
            th_n = _find_child(st, "thickness")
            thick: float | None = None
            if th_n and len(th_n) >= 2:
                try:
                    thick = float(th_n[1])
                except ValueError:
                    thick = None
            er_n = _find_child(st, "epsilon_r")
            er = float(er_n[1]) if er_n and len(er_n) >= 2 else None
            lt_n = _find_child(st, "loss_tangent")
            lt = float(lt_n[1]) if lt_n and len(lt_n) >= 2 else None

            if lname.endswith(".Cu") or ltype == "copper":
                has_any_cu_in_stackup = True
                if lname not in cu_order:
                    cu_order.append(lname)
                if thick is not None and thick > 0:
                    cu_thick_pcb[lname] = thick
                    if z_valid:
                        # Record mid-plane z of copper layer
                        cu_z_pcb[lname] = temp_z + thick / 2.0
                        temp_z += thick
                else:
                    z_valid = False
            elif ltype in ("core", "prepreg", "dielectric") or lname.startswith("dielectric"):
                dielectrics.append(
                    DielectricLayerInfo(
                        name=lname,
                        layer_type=ltype or "dielectric",
                        thickness_mm=thick,
                        epsilon_r=er,
                        loss_tangent=lt,
                    )
                )
                if thick is not None and thick > 0:
                    if z_valid:
                        temp_z += thick
                else:
                    z_valid = False
        if has_any_cu_in_stackup and z_valid and cu_order:
            z_cursor = temp_z
            all_thicknesses_known = True

    if not cu_order:
        if declared_cu:
            cu_order = sorted(set(declared_cu), key=_cu_stack_sort_key)
        else:
            raise ValueError("No copper layers declared in (layers ...) or (stackup ...)")
    else:
        for l_name in declared_cu:
            if l_name not in cu_order:
                cu_order.append(l_name)

    # Apply explicit override if supplied
    override_cu: dict[str, float] = {}
    override_z: dict[str, float] = {}
    override_board_thick: float | None = None
    if stackup_override:
        if "copper_thickness_mm" in stackup_override:
            ct = stackup_override["copper_thickness_mm"]
            if isinstance(ct, (int, float)):
                for lname in cu_order:
                    override_cu[lname] = float(ct)
            elif isinstance(ct, dict):
                for k, v in ct.items():
                    override_cu[str(k)] = float(v)
        if "z_mm" in stackup_override and isinstance(stackup_override["z_mm"], dict):
            for k, v in stackup_override["z_mm"].items():
                override_z[str(k)] = float(v)
        if "board_thickness_mm" in stackup_override and stackup_override["board_thickness_mm"] is not None:
            override_board_thick = float(stackup_override["board_thickness_mm"])

    copper_infos: list[CopperLayerInfo] = []
    provenances: set[str] = set()
    for idx, lname in enumerate(cu_order):
        if lname in override_cu:
            c_thick = override_cu[lname]
            c_prov = "explicit_override"
        elif lname in cu_thick_pcb:
            c_thick = cu_thick_pcb[lname]
            c_prov = "pcb_stackup"
        else:
            c_thick = None
            c_prov = "missing"

        if lname in override_z:
            c_z = override_z[lname]
        elif lname in cu_z_pcb:
            c_z = round(cu_z_pcb[lname], 6)
        else:
            c_z = None

        provenances.add(c_prov)
        copper_infos.append(
            CopperLayerInfo(
                name=lname,
                index=idx,
                layer_type=declared_types.get(lname, "signal"),
                z_mm=c_z,
                copper_thickness_mm=c_thick,
                stackup_provenance=c_prov,
            )
        )

    if "missing" in provenances:
        board_prov = "missing"
    elif "explicit_override" in provenances:
        board_prov = "explicit_override"
    else:
        board_prov = "pcb_stackup"

    if override_board_thick is not None:
        board_thickness_mm = override_board_thick
    elif all_thicknesses_known and z_cursor > 0:
        board_thickness_mm = round(z_cursor, 6)
    else:
        board_thickness_mm = general_thickness_mm

    return copper_infos, dielectrics, board_thickness_mm, board_prov


# ---------------------------------------------------------------------------
# Core Extractor
# ---------------------------------------------------------------------------


def extract_board_ir(
    pcb_path: Path,
    *,
    stackup_override: dict[str, Any] | None = None,
    default_via_plating_mm: float = 0.025,
    arc_chord_error_mm: float = 0.005,
) -> BoardIR:
    """Extract immutable layer-by-layer, net-by-net, component-by-component BoardIR."""
    if not pcb_path.is_file():
        raise FileNotFoundError(f"PCB file not found: {pcb_path}")
    raw_bytes = pcb_path.read_bytes()
    if not raw_bytes.strip():
        raise ValueError(f"PCB file is empty: {pcb_path}")
    source_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    text = raw_bytes.decode("utf-8", errors="strict")

    tree = parse_sexpr_strict(text)
    roots = [n for n in tree if isinstance(n, list) and n and isinstance(n[0], str) and n[0] == "kicad_pcb"]
    if len(roots) != 1:
        raise ValueError(f"Expected exactly 1 top-level (kicad_pcb ...) root, found {len(roots)}")
    root = roots[0]

    ver_n = _find_child(root, "version")
    gver_n = _find_child(root, "generator_version")
    kicad_version = _unquote(gver_n[1]) if (gver_n and len(gver_n) >= 2) else (
        _unquote(ver_n[1]) if (ver_n and len(ver_n) >= 2) else "unknown"
    )

    # 1. Stackup & Board Outline
    copper_infos, dielectrics, board_thickness_mm, stackup_provenance = _parse_stackup(
        root, stackup_override=stackup_override
    )
    copper_layer_names = [c.name for c in copper_infos]
    copper_layer_set = set(copper_layer_names)
    board_outline = _extract_board_outline(root)

    # 2. Net table
    id_to_net: dict[int, str] = {}
    all_nets: set[str] = set()
    for net_n in _find_children(root, "net"):
        if len(net_n) >= 3:
            try:
                nid = int(str(net_n[1]))
                nname = _unquote(net_n[2])
                id_to_net[nid] = nname
                if nname:
                    all_nets.add(nname)
            except ValueError:
                pass
        elif len(net_n) == 2:
            nname = _unquote(net_n[1])
            if nname:
                all_nets.add(nname)

    # Raw polygon accumulators per (layer, net)
    raw_polys: dict[str, dict[str, list[Polygon]]] = {l: defaultdict(list) for l in copper_layer_names}
    npth_cutouts: list[Polygon] = []
    plated_cutouts: dict[str, list[Polygon]] = defaultdict(list)
    drills: list[DrillHoleRecord] = []

    # Keep optional lands separate until all same-net artwork is known.
    optional_lands: dict[tuple[str, str], list[tuple[Polygon, PadRecord | None]]] = defaultdict(list)

    def add_lands(node: list[Any], net: str, polygon: Polygon,
                  layers: list[str], pad_record: PadRecord | None = None) -> None:
        remove = _find_child(node, "remove_unused_layers")
        keep_ends = _find_child(node, "keep_end_layers")
        ends = {layers[0], layers[-1]} if keep_ends and keep_ends[1:] != ["no"] else set()
        for layer in layers:
            if remove and remove[1:] != ["no"] and layer not in ends:
                optional_lands[layer, net].append((polygon, pad_record))
            else:
                raw_polys[layer][net].append(polygon)

    # 3. Footprints & Pads
    footprints: dict[str, FootprintRecord] = {}
    pads: list[PadRecord] = []
    unfilled_copper_zones: list[dict[str, Any]] = []

    def _ingest_zone_node(zn: list[Any], zone_ctx: str) -> None:
        if _find_child(zn, "keepout") is not None:
            return
        nn = _find_child(zn, "net_name")
        net_name = _unquote(nn[1]) if (nn and len(nn) >= 2) else _parse_net_node(_find_child(zn, "net"), id_to_net)
        if net_name:
            all_nets.add(net_name)

        ln = _find_child(zn, "layer")
        declared_lyrs: list[str] = []
        if ln and len(ln) >= 2:
            declared_lyrs = _expand_copper_layers([_unquote(ln[1])], copper_layer_names)
        else:
            lsn = _find_child(zn, "layers")
            if lsn and len(lsn) >= 2:
                declared_lyrs = _expand_copper_layers([_unquote(x) for x in lsn[1:]], copper_layer_names)
        if not declared_lyrs:
            return

        filled_nodes = _find_children(zn, "filled_polygon")
        filled_layers_seen: set[str] = set()

        for fp_node in filled_nodes:
            fl_n = _find_child(fp_node, "layer")
            if fl_n and len(fl_n) >= 2:
                target_lyr = _unquote(fl_n[1])
                if target_lyr not in copper_layer_set:
                    raise ValueError(
                        f"Zone filled_polygon references unknown copper layer '{target_lyr}' ({zone_ctx})"
                    )
            elif len(declared_lyrs) == 1:
                target_lyr = declared_lyrs[0]
            else:
                raise ValueError(
                    f"Multilayer zone filled_polygon missing explicit (layer ...) child ({zone_ctx})"
                )

            pts_n = _find_child(fp_node, "pts")
            if not pts_n:
                continue
            coords = [(float(xy[1]), float(xy[2])) for xy in _find_children(pts_n, "xy") if len(xy) >= 3]
            if len(coords) < 3:
                continue
            polys = _clean_polygons(Polygon(coords))
            for p in polys:
                raw_polys[target_lyr][net_name].append(p)
                filled_layers_seen.add(target_lyr)

        if not filled_nodes:
            unfilled_copper_zones.append(
                {
                    "context": zone_ctx,
                    "net": net_name,
                    "declared_layers": declared_lyrs,
                }
            )

    for fp_idx, fp in enumerate(_find_children(root, "footprint")):
        at_n = _find_child(fp, "at")
        fx = float(at_n[1]) if (at_n and len(at_n) >= 3) else 0.0
        fy = float(at_n[2]) if (at_n and len(at_n) >= 3) else 0.0
        frot = float(at_n[3]) if (at_n and len(at_n) >= 4) else 0.0
        fl_n = _find_child(fp, "layer")
        flayer = _unquote(fl_n[1]) if (fl_n and len(fl_n) >= 2) else "F.Cu"

        ref = ""
        val = ""
        for prop in _find_children(fp, "property"):
            if len(prop) >= 3:
                pname = _unquote(prop[1])
                if pname == "Reference":
                    ref = _unquote(prop[2])
                elif pname == "Value":
                    val = _unquote(prop[2])
        if not ref or not val:
            for ft in _find_children(fp, "fp_text"):
                if not ref and len(ft) >= 3 and _unquote(ft[1]) == "reference":
                    ref = _unquote(ft[2])
                elif not val and len(ft) >= 3 and _unquote(ft[1]) == "value":
                    val = _unquote(ft[2])
        if not ref:
            ref = f"FP_{fp_idx}"

        rad = math.radians(frot)
        cos_r = math.cos(rad)
        sin_r = math.sin(rad)

        fp_pad_ids: list[str] = []
        fp_nets: set[str] = set()

        for pad in _find_children(fp, "pad"):
            if len(pad) < 4:
                continue
            pnum = _unquote(pad[1])
            ptype = _unquote(pad[2])
            pshape = _unquote(pad[3])
            pat = _find_child(pad, "at")
            px = float(pat[1]) if (pat and len(pat) >= 3) else 0.0
            py = float(pat[2]) if (pat and len(pat) >= 3) else 0.0
            # In KiCad .kicad_pcb S-expressions, a pad's (at px py [angle]) stores
            # the ABSOLUTE board-frame orientation and omits the 4th token when 0.0 deg;
            # only (px, py) is footprint-local and rotated by frot.
            prot = float(pat[3]) if (pat and len(pat) >= 4) else 0.0
            wx = fx + px * cos_r + py * sin_r
            wy = fy - px * sin_r + py * cos_r

            sz_n = _find_child(pad, "size")
            sx = float(sz_n[1]) if (sz_n and len(sz_n) >= 3) else 0.5
            sy = float(sz_n[2]) if (sz_n and len(sz_n) >= 3) else 0.5

            rr_n = _find_child(pad, "roundrect_rratio")
            rratio = float(rr_n[1]) if (rr_n and len(rr_n) >= 2) else 0.25

            drill_n = _find_child(pad, "drill")
            drill_x, drill_y = _drill_dimensions(drill_n, 0.0)

            pad_id = f"{ref}.{pnum}" if pnum else f"{ref}._"

            if ptype == "np_thru_hole" and drill_x > 0:
                hole_poly = _make_pad_polygon(
                    "oval" if abs(drill_x - drill_y) > 1e-6 else "circle",
                    drill_x,
                    drill_y,
                    wx,
                    wy,
                    prot,
                )
                npth_cutouts.append(hole_poly)
                drills.append(
                    DrillHoleRecord(
                        x_mm=wx,
                        y_mm=wy,
                        drill_mm=drill_x,
                        drill_y_mm=drill_y,
                        rot_deg=prot,
                        plated=False,
                        source_id=pad_id,
                    )
                )
                continue

            lyrs_n = _find_child(pad, "layers")
            raw_lyrs = [_unquote(x) for x in lyrs_n[1:]] if lyrs_n else []
            cu_lyrs = _expand_copper_layers(raw_lyrs, copper_layer_names)
            if not cu_lyrs:
                continue

            net_name = _parse_net_node(_find_child(pad, "net"), id_to_net)
            if net_name:
                all_nets.add(net_name)
                fp_nets.add(net_name)

            pad_poly = _make_pad_polygon(pshape, sx, sy, wx, wy, prot, rratio=rratio, pad_node=pad)
            is_thru = ptype == "thru_hole"
            if is_thru and drill_x > 0:
                bore = _drill_polygon(wx, wy, drill_x, drill_y, prot)
                for lyr in copper_layer_names:
                    plated_cutouts[lyr].append(bore)
                drills.append(
                    DrillHoleRecord(
                        x_mm=wx,
                        y_mm=wy,
                        drill_mm=drill_x,
                        drill_y_mm=drill_y,
                        rot_deg=prot,
                        plated=True,
                        source_id=pad_id,
                    )
                )

            fp_pad_ids.append(pad_id)
            pads.append(
                PadRecord(
                    pad_id=pad_id,
                    value=val,
                    ref=ref,
                    pin=pnum,
                    pad_type=ptype,
                    shape=pshape,
                    net=net_name,
                    center_mm=(wx, wy),
                    size_mm=(sx, sy),
                    rot_deg=prot,
                    drill_mm=drill_x,
                    drill_y_mm=drill_y,
                    layers=cu_lyrs,
                    is_thru=is_thru,
                    plating_thickness_mm=default_via_plating_mm,
                    polygon=pad_poly,
                )
            )

            add_lands(pad, net_name, pad_poly, sorted(cu_lyrs, key=copper_layer_names.index), pads[-1])

        # Footprint-local zones (if any)
        for fz_idx, fzn in enumerate(_find_children(fp, "zone")):
            _ingest_zone_node(fzn, f"footprint:{ref}:zone:{fz_idx}")

        footprints[ref] = FootprintRecord(
            ref=ref,
            value=val,
            layer=flayer,
            center_mm=(fx, fy),
            rot_deg=frot,
            pad_ids=fp_pad_ids,
            nets=sorted(fp_nets),
        )

    # 4. Segments
    segments: list[SegmentRecord] = []
    seg_counter = 0
    for seg in _find_children(root, "segment"):
        st = _find_child(seg, "start")
        en = _find_child(seg, "end")
        wn = _find_child(seg, "width")
        ln = _find_child(seg, "layer")
        if not (st and en and wn and ln and len(st) >= 3 and len(en) >= 3):
            continue
        x1, y1 = float(st[1]), float(st[2])
        x2, y2 = float(en[1]), float(en[2])
        w = max(float(wn[1]), 0.005)
        lyr = _unquote(ln[1])
        if lyr not in copper_layer_set:
            raise ValueError(f"Segment references unknown copper layer '{lyr}'")
        net_name = _parse_net_node(_find_child(seg, "net"), id_to_net)
        if net_name:
            all_nets.add(net_name)
        length = math.hypot(x2 - x1, y2 - y1)
        if length < 1e-7:
            poly = Point(x1, y1).buffer(w / 2.0, quad_segs=COPPER_QUAD_SEGS)
        else:
            poly = LineString([(x1, y1), (x2, y2)]).buffer(w / 2.0, cap_style=1, quad_segs=COPPER_QUAD_SEGS)
        for p in _clean_polygons(poly):
            raw_polys[lyr][net_name].append(p)
        seg_counter += 1
        segments.append(
            SegmentRecord(
                segment_id=f"SEG_{seg_counter}",
                net=net_name,
                layer=lyr,
                x1=x1,
                y1=y1,
                x2=x2,
                y2=y2,
                width_mm=w,
                length_mm=length,
                is_arc=False,
                polyline=[(x1, y1), (x2, y2)],
            )
        )

    # 5. Arcs (exact chord error <= arc_chord_error_mm)
    for arc in _find_children(root, "arc"):
        st = _find_child(arc, "start")
        md = _find_child(arc, "mid")
        en = _find_child(arc, "end")
        wn = _find_child(arc, "width")
        ln = _find_child(arc, "layer")
        if not (st and md and en and wn and ln and len(st) >= 3 and len(md) >= 3 and len(en) >= 3):
            continue
        x1, y1 = float(st[1]), float(st[2])
        xm, ym = float(md[1]), float(md[2])
        x2, y2 = float(en[1]), float(en[2])
        w = max(float(wn[1]), 0.005)
        lyr = _unquote(ln[1])
        if lyr not in copper_layer_set:
            raise ValueError(f"Arc references unknown copper layer '{lyr}'")
        net_name = _parse_net_node(_find_child(arc, "net"), id_to_net)
        if net_name:
            all_nets.add(net_name)
        pts = discretize_arc_3pt(x1, y1, xm, ym, x2, y2, max_chord_error_mm=arc_chord_error_mm)
        line = LineString(pts)
        poly = line.buffer(w / 2.0, cap_style=1, quad_segs=COPPER_QUAD_SEGS)
        for p in _clean_polygons(poly):
            raw_polys[lyr][net_name].append(p)
        seg_counter += 1
        segments.append(
            SegmentRecord(
                segment_id=f"ARC_{seg_counter}",
                net=net_name,
                layer=lyr,
                x1=x1,
                y1=y1,
                x2=x2,
                y2=y2,
                width_mm=w,
                length_mm=float(line.length),
                is_arc=True,
                polyline=pts,
            )
        )

    # 6. Board-level Zones (strict per-filled_polygon layer scoping!)
    for z_idx, zn in enumerate(_find_children(root, "zone")):
        _ingest_zone_node(zn, f"board:zone:{z_idx}")

    # 7. Add via artwork and drill only the physical span.
    vias: list[ViaRecord] = []
    via_nodes = _find_children(root, "via")
    for v_idx, vn in enumerate(via_nodes):
        at_n = _find_child(vn, "at")
        sz_n = _find_child(vn, "size")
        dr_n = _find_child(vn, "drill")
        ly_n = _find_child(vn, "layers")
        if not (at_n and len(at_n) >= 3):
            continue
        vx, vy = float(at_n[1]), float(at_n[2])
        vsize = float(sz_n[1]) if (sz_n and len(sz_n) >= 2) else 0.6
        vdrill, vdrill_y = _drill_dimensions(dr_n, 0.3)
        net_name = _parse_net_node(_find_child(vn, "net"), id_to_net)
        if net_name:
            all_nets.add(net_name)

        is_blind = any(tok == "blind" for tok in vn[1:] if isinstance(tok, str))
        is_micro = any(tok == "micro" for tok in vn[1:] if isinstance(tok, str))

        if ly_n and len(ly_n) >= 3:
            l_a, l_b = _unquote(ly_n[1]), _unquote(ly_n[2])
            if l_a not in copper_layer_set or l_b not in copper_layer_set:
                raise ValueError(f"Via {v_idx + 1} references unknown copper layer span ({l_a}, {l_b})")
            ia, ib = copper_layer_names.index(l_a), copper_layer_names.index(l_b)
            if ia <= ib:
                start_l, end_l = l_a, l_b
                span_lyrs = copper_layer_names[ia : ib + 1]
            else:
                start_l, end_l = l_b, l_a
                span_lyrs = copper_layer_names[ib : ia + 1]
        else:
            start_l, end_l = copper_layer_names[0], copper_layer_names[-1]
            span_lyrs = list(copper_layer_names)

        if len(span_lyrs) < len(copper_layer_names):
            is_blind = True

        via_id = f"VIA_{v_idx + 1}"
        drills.append(
            DrillHoleRecord(
                x_mm=vx,
                y_mm=vy,
                drill_mm=vdrill,
                drill_y_mm=vdrill_y,
                rot_deg=0.0,
                plated=True,
                source_id=via_id,
            )
        )
        vias.append(
            ViaRecord(
                via_id=via_id,
                net=net_name,
                x_mm=vx,
                y_mm=vy,
                size_mm=vsize,
                drill_mm=vdrill,
                drill_y_mm=vdrill_y,
                start_layer=start_l,
                end_layer=end_l,
                span_layers=span_lyrs,
                plating_thickness_mm=default_via_plating_mm,
                is_blind=is_blind,
                is_micro=is_micro,
            )
        )

        vpad = Point(vx, vy).buffer(vsize / 2.0, quad_segs=COPPER_QUAD_SEGS)
        bore = _drill_polygon(vx, vy, vdrill, vdrill_y, 0)
        for lyr in span_lyrs:
            plated_cutouts[lyr].append(bore)
        add_lands(vn, net_name, vpad, span_lyrs)

    for (layer, net), lands in optional_lands.items():
        fixed = raw_polys[layer][net]
        # Query other copper only. A land must never keep itself on a layer.
        offset = len(fixed)
        index = shapely.STRtree(fixed + [poly for poly, _ in lands])
        for i, (poly, pad_record) in enumerate(lands, offset):
            if net and any(j != i for j in index.query(poly, predicate="intersects")):
                fixed.append(poly)
            elif pad_record is not None:
                pad_record.layers.remove(layer)

    # Save the copper removed by plated drills for pre-drill artwork comparison.
    drilled_artwork: dict[str, Any] = {}
    npth_union = unary_union(npth_cutouts) if npth_cutouts else None
    conductors: dict[str, dict[str, list[CopperComponent]]] = {l: {} for l in copper_layer_names}

    for lyr in copper_layer_names:
        holes = plated_cutouts[lyr]
        hole_index = shapely.STRtree(holes)
        removed = []
        for net_name in sorted(raw_polys[lyr].keys()):
            plist = raw_polys[lyr][net_name]
            if not plist:
                continue
            polys = _union_to_polygons(plist)
            if npth_union is not None and not npth_union.is_empty:
                cut_polys: list[Polygon] = []
                for p in polys:
                    if p.intersects(npth_union):
                        cut_polys.extend(_clean_polygons(p.difference(npth_union)))
                    else:
                        cut_polys.append(p)
                polys = cut_polys

            sheets = []
            for poly in polys:
                hits = hole_index.query(poly, predicate="intersects")
                if len(hits):
                    bores = unary_union([holes[i] for i in hits])
                    removed.append(poly.intersection(bores))
                    sheets.extend(_clean_polygons(poly.difference(bores)))
                else:
                    sheets.append(poly)
            polys = sheets

            # Deterministic sort by (minx, miny, -area)
            polys.sort(key=lambda p: (round(p.bounds[0], 5), round(p.bounds[1], 5), -round(p.area, 6)))
            comps: list[CopperComponent] = []
            for idx, p in enumerate(polys):
                net_tag = net_name if net_name else "_UNCONNECTED"
                cid = f"{lyr}::{net_tag}::C{idx}"
                c_pt = p.centroid
                comps.append(
                    CopperComponent(
                        component_id=cid,
                        layer=lyr,
                        net=net_name,
                        area_mm2=float(p.area),
                        bounds_mm=tuple(float(v) for v in p.bounds),
                        centroid_mm=(float(c_pt.x), float(c_pt.y)),
                        num_holes=len(p.interiors),
                        polygon=p,
                    )
                )
            if comps:
                conductors[lyr][net_name] = comps

        if removed:
            drilled_artwork[lyr] = unary_union(removed)

    # 9. Resolve exact physical contacts for every via (STRICTLY within span_layers!)
    for v in vias:
        vpad = Point(v.x_mm, v.y_mm).buffer(v.size_mm / 2.0, quad_segs=COPPER_QUAD_SEGS)
        for lyr in v.span_layers:
            comps = conductors.get(lyr, {}).get(v.net, [])
            for c in comps:
                if c.polygon.intersects(vpad) and c.polygon.intersection(vpad).area > 0:
                    v.contacts[lyr] = c.component_id
                    break

    # 10. Resolve exact pad component_ids and build port map
    for p in pads:
        for lyr in p.layers:
            comps = conductors.get(lyr, {}).get(p.net, [])
            for c in comps:
                if c.polygon.intersects(p.polygon) and c.polygon.intersection(p.polygon).area > 0:
                    p.component_ids[lyr] = c.component_id
                    break

    return BoardIR(
        drilled_artwork=drilled_artwork,
        source_path=str(pcb_path),
        source_sha256=source_sha256,
        kicad_version=kicad_version,
        stackup_provenance=stackup_provenance,
        board_thickness_mm=board_thickness_mm,
        board_outline=board_outline,
        copper_layers=copper_infos,
        dielectric_layers=dielectrics,
        nets=id_to_net,
        all_nets=all_nets,
        conductors=conductors,
        segments=segments,
        pads=pads,
        vias=vias,
        footprints=footprints,
        drills=drills,
        unfilled_copper_zones=unfilled_copper_zones,
        ports=_ports_from_pads(pads),
    )


# ---------------------------------------------------------------------------
# Serialization Reload (`load_board_ir`)
# ---------------------------------------------------------------------------


def build_component_connectivity_graph(ir: BoardIR) -> dict[str, set[str]]:
    """Build undirected graph of component_ids connected by real vias or PTH pads (same net)."""
    adj: dict[str, set[str]] = defaultdict(set)
    for v in ir.vias:
        cids = list(v.contacts.values())
        for i in range(len(cids)):
            for j in range(i + 1, len(cids)):
                adj[cids[i]].add(cids[j])
                adj[cids[j]].add(cids[i])
    for p in ir.pads:
        if p.is_thru and len(p.component_ids) >= 2:
            cids = list(p.component_ids.values())
            for i in range(len(cids)):
                for j in range(i + 1, len(cids)):
                    adj[cids[i]].add(cids[j])
                    adj[cids[j]].add(cids[i])
    return adj


def _ports_from_pads(pads: list[PadRecord]) -> dict[str, dict[str, Any]]:
    ports: dict[str, dict[str, Any]] = {}
    for pad_index, p in enumerate(pads):
        land = {
            "pad_index": pad_index,
            "pad_id": p.pad_id,
            "ref": p.ref,
            "pin": p.pin,
            "net": p.net,
            "center_mm": [round(p.center_mm[0], 6), round(p.center_mm[1], 6)],
            "layers": list(p.layers),
            "component_ids": dict(p.component_ids),
            "drill_mm": round(p.drill_mm, 6),
            "drill_y_mm": round(p.drill_y_mm or p.drill_mm, 6),
            "is_thru": p.is_thru,
        }

        lands = ports.get(p.pad_id, {}).get("lands", [])
        lands.append(land)
        ports[p.pad_id] = {**land, "lands": lands}
    return ports


def load_board_ir(ir_path: Path) -> BoardIR:
    """Reconstruct a full BoardIR (with live Shapely geometries) from an IR JSON file."""
    data = json.loads(ir_path.read_text(encoding="utf-8"))
    if "ir" in data and isinstance(data["ir"], dict):
        data = data["ir"]
    bm = data["board_meta"]

    copper_layers = [
        CopperLayerInfo(
            name=l["name"],
            index=int(l["index"]),
            layer_type=l.get("layer_type", "signal"),
            z_mm=l.get("z_mm"),
            copper_thickness_mm=l.get("copper_thickness_mm"),
            stackup_provenance=l.get("stackup_provenance", "missing"),
        )
        for l in bm["layers"]
    ]
    dielectrics = [
        DielectricLayerInfo(
            name=d["name"],
            layer_type=d.get("layer_type", "dielectric"),
            thickness_mm=d.get("thickness_mm"),
            epsilon_r=d.get("epsilon_r"),
            loss_tangent=d.get("loss_tangent"),
        )
        for d in bm.get("dielectrics", [])
    ]
    # Old exports omitted unused inner lands, custom primitives and bore cutouts.
    # Recover missing geometry only from the PCB that produced this cache.
    legacy_copper = data.get("vias") or any(
        p.get("is_thru") or p.get("shape") == "custom" for p in data.get("pads", [])
    )
    if "drilled_artwork_wkt" not in data and legacy_copper:
        source = Path(bm["source_path"])
        for candidate in (source, ir_path.parent / source):
            if candidate.is_file() and hashlib.sha256(candidate.read_bytes()).hexdigest() == bm["source_sha256"]:
                records = data.get("vias") or data.get("pads") or [{}]
                rebuilt = extract_board_ir(candidate, default_via_plating_mm=records[0].get("plating_thickness_mm", 0.025))
                if rebuilt.source_sha256 != bm["source_sha256"]:
                    raise ValueError("PCB changed while rebuilding legacy copper geometry")
                rebuilt.copper_layers = copper_layers
                rebuilt.dielectric_layers = dielectrics
                rebuilt.board_thickness_mm = bm.get("board_thickness_mm")
                rebuilt.stackup_provenance = bm.get("stackup_provenance", "missing")
                return rebuilt
        raise ValueError("Legacy copper IR requires regeneration from its matching source PCB")

    outline = shp_wkt.loads(bm["board_outline_wkt"]) if bm.get("board_outline_wkt") else None

    conductors: dict[str, dict[str, list[CopperComponent]]] = {}
    for lyr, net_map in data["conductors"].items():
        conductors[lyr] = {}
        for net_name, comp_list in net_map.items():
            comps: list[CopperComponent] = []
            for cd in comp_list:
                poly = shp_wkt.loads(cd["polygon_wkt"])
                comps.append(
                    CopperComponent(
                        component_id=cd["component_id"],
                        layer=cd["layer"],
                        net=cd["net"],
                        area_mm2=float(cd["area_mm2"]),
                        bounds_mm=tuple(float(x) for x in cd["bounds_mm"]),
                        centroid_mm=(float(cd["centroid_mm"][0]), float(cd["centroid_mm"][1])),
                        num_holes=int(cd["num_holes"]),
                        polygon=poly,
                    )
                )
            conductors[lyr][net_name] = comps

    segments = [
        SegmentRecord(
            segment_id=s["segment_id"],
            net=s["net"],
            layer=s["layer"],
            x1=float(s["x1"]),
            y1=float(s["y1"]),
            x2=float(s["x2"]),
            y2=float(s["y2"]),
            width_mm=float(s["width_mm"]),
            length_mm=float(s["length_mm"]),
            is_arc=bool(s.get("is_arc", False)),
            polyline=[(float(p[0]), float(p[1])) for p in s.get("polyline", [])],
        )
        for s in data.get("segments", [])
    ]

    pads = [
        PadRecord(
            pad_id=p["pad_id"],
            value=data.get("footprints", {}).get(p["ref"], {}).get("value", ""),
            ref=p["ref"],
            pin=p["pin"],
            pad_type=p["pad_type"],
            shape=p["shape"],
            net=p["net"],
            center_mm=(float(p["center_mm"][0]), float(p["center_mm"][1])),
            size_mm=(float(p["size_mm"][0]), float(p["size_mm"][1])),
            rot_deg=float(p.get("rot_deg", 0.0)),
            drill_mm=float(p.get("drill_mm", 0.0)),
            drill_y_mm=float(p.get("drill_y_mm", p.get("drill_mm", 0.0))),
            layers=list(p["layers"]),
            is_thru=bool(p.get("is_thru", False)),
            plating_thickness_mm=float(p.get("plating_thickness_mm", 0.025)),
            component_ids=dict(p.get("component_ids", {})),
            polygon=shp_wkt.loads(p["polygon_wkt"]) if p.get("polygon_wkt") else None,
        )
        for p in data.get("pads", [])
    ]

    vias = [
        ViaRecord(
            via_id=v["via_id"],
            net=v["net"],
            x_mm=float(v["x_mm"]),
            y_mm=float(v["y_mm"]),
            size_mm=float(v["size_mm"]),
            drill_mm=float(v["drill_mm"]),
            drill_y_mm=float(v.get("drill_y_mm", v["drill_mm"])),
            start_layer=v["start_layer"],
            end_layer=v["end_layer"],
            span_layers=list(v["span_layers"]),
            plating_thickness_mm=float(v.get("plating_thickness_mm", 0.025)),
            is_blind=bool(v.get("is_blind", False)),
            is_micro=bool(v.get("is_micro", False)),
            contacts=dict(v.get("contacts", {})),
        )
        for v in data.get("vias", [])
    ]

    footprints = {
        ref: FootprintRecord(
            ref=fd["ref"],
            value=fd.get("value", ""),
            layer=fd.get("layer", "F.Cu"),
            center_mm=(float(fd["center_mm"][0]), float(fd["center_mm"][1])),
            rot_deg=float(fd.get("rot_deg", 0.0)),
            pad_ids=list(fd.get("pad_ids", [])),
            nets=list(fd.get("nets", [])),
        )
        for ref, fd in data.get("footprints", {}).items()
    }

    drills = [
        DrillHoleRecord(
            x_mm=float(d["x_mm"]),
            y_mm=float(d["y_mm"]),
            drill_mm=float(d["drill_mm"]),
            drill_y_mm=float(d["drill_y_mm"]),
            rot_deg=float(d.get("rot_deg", 0.0)),
            plated=bool(d["plated"]),
            source_id=d["source_id"],
        )
        for d in data.get("drills", [])
    ]

    nets = {int(k): v for k, v in data.get("nets", {}).items()}
    return BoardIR(
        source_path=bm["source_path"],
        source_sha256=bm["source_sha256"],
        kicad_version=bm.get("kicad_version", "unknown"),
        stackup_provenance=bm.get("stackup_provenance", "missing"),
        board_thickness_mm=bm.get("board_thickness_mm"),
        board_outline=outline,
        copper_layers=copper_layers,
        dielectric_layers=dielectrics,
        nets=nets,
        all_nets=set(data.get("all_nets", [])),
        conductors=conductors,
        segments=segments,
        pads=pads,
        vias=vias,
        footprints=footprints,
        drills=drills,
        unfilled_copper_zones=list(data.get("unfilled_copper_zones", [])),
        ports=_ports_from_pads(pads),
        geometry_audit=data.get("geometry_audit"),
        drilled_artwork={l: shp_wkt.loads(w) for l, w in data.get("drilled_artwork_wkt", {}).items()},
    )


# ---------------------------------------------------------------------------
# Exact Gerber Primitive Conversion & Cross-Check (via gerbonara)
# ---------------------------------------------------------------------------


def gerber_primitive_to_shapely(prim: Any, max_chord_error_mm: float = 0.005) -> Polygon | None:
    """Convert a gerbonara GraphicPrimitive to an exact Shapely Polygon (no bbox fallbacks)."""
    import gerbonara.graphic_primitives as gp
    from gerbonara.utils import approximate_arc

    if isinstance(prim, gp.Circle):
        r = abs(float(prim.r))
        if r < 1e-9:
            return None
        return Point(float(prim.x), float(prim.y)).buffer(r, quad_segs=COPPER_QUAD_SEGS)

    if isinstance(prim, gp.Rectangle):
        w = abs(float(prim.w))
        h = abs(float(prim.h))
        if w < 1e-9 or h < 1e-9:
            return None
        poly = shp_box(-w / 2.0, -h / 2.0, w / 2.0, h / 2.0)
        rot_rad = float(getattr(prim, "rotation", 0.0) or 0.0)
        if abs(rot_rad) > 1e-9:
            poly = affinity.rotate(poly, math.degrees(rot_rad), origin=(0.0, 0.0))
        return affinity.translate(poly, xoff=float(prim.x), yoff=float(prim.y))

    if isinstance(prim, gp.Line):
        r = abs(float(prim.width)) / 2.0
        if r < 1e-9:
            return None
        x1, y1, x2, y2 = float(prim.x1), float(prim.y1), float(prim.x2), float(prim.y2)
        if math.hypot(x2 - x1, y2 - y1) < 1e-9:
            return Point(x1, y1).buffer(r, quad_segs=COPPER_QUAD_SEGS)
        return LineString([(x1, y1), (x2, y2)]).buffer(r, cap_style=1, quad_segs=COPPER_QUAD_SEGS)

    if isinstance(prim, gp.Arc):
        r = abs(float(prim.width)) / 2.0
        if r < 1e-9:
            return None
        pts = list(
            approximate_arc(
                float(prim.cx),
                float(prim.cy),
                float(prim.x1),
                float(prim.y1),
                float(prim.x2),
                float(prim.y2),
                bool(prim.clockwise),
                max_error=max_chord_error_mm,
            )
        )
        if len(pts) < 2:
            return Point(float(prim.x1), float(prim.y1)).buffer(r, quad_segs=COPPER_QUAD_SEGS)
        return LineString(pts).buffer(r, cap_style=1, quad_segs=COPPER_QUAD_SEGS)

    if isinstance(prim, gp.ArcPoly):
        approx = prim.approximate_arcs(max_error=max_chord_error_mm)
        if len(approx.outline) < 3:
            return None
        polys = _clean_polygons(Polygon(approx.outline))
        return unary_union(polys) if polys else None

    raise ValueError(f"Unsupported gerbonara primitive type: {type(prim).__name__}")


def gerber_objects_to_copper_polygons(objects: list[Any], max_chord_error_mm: float = 0.005) -> list[Polygon]:
    """Composite Gerber objects in exact dark/clear polarity order preserving flash holes."""
    from gerbonara.graphic_objects import Flash
    from gerbonara.utils import MM

    active: list[Polygon] = []
    for obj in objects:
        if isinstance(obj, Flash):
            flash = obj.converted(MM)
            body = Polygon()
            for prim in obj.aperture.flash(flash.x, flash.y, MM, True):
                geom = gerber_primitive_to_shapely(prim, max_chord_error_mm)
                if geom is not None:
                    body = body.union(geom) if prim.polarity_dark else body.difference(geom)
        else:
            parts = (gerber_primitive_to_shapely(p, max_chord_error_mm) for p in obj.to_primitives(unit=MM))
            body = unary_union([p for p in parts if p is not None])
        if body.is_empty:
            continue
        if obj.polarity_dark:
            active.extend(_clean_polygons(body))
        else:
            active = [piece for prev in active for piece in
                      (_clean_polygons(prev.difference(body)) if prev.intersects(body) else [prev])]
    return _union_to_polygons(active)


def _gerber_copper_layer_id(filename: str, gfile: Any) -> tuple[str | None, str | None]:
    """Identify artwork with the same X2/filename classifier used by the fab gate."""
    from fab_geometry_gate import _classify_layer

    attrs = getattr(gfile, "file_attrs", {}) or {}
    ff = attrs.get(".FileFunction", attrs.get("FileFunction"))
    if ff:
        parts = ff.split(",") if isinstance(ff, str) else list(ff)
        if parts[0].lower() != "copper":
            return None, None
        kind, layer_id = _classify_layer(filename, {".FileFunction": parts})
        side = next((p.lower() for p in parts[1:] if p.lower() in ("top", "bot", "bottom", "inr")), None)
        if str(layer_id).lower() in ("top", "bot", "bottom"):
            layer_id = "L1" if side == "top" else "Bot"
    else:
        kind, layer_id = _classify_layer(filename, {})
        side = None
        # Legacy KiCad inner-layer filenames may retain the dot in InN.Cu.
        if kind != "copper" and (inner := re.search(r"in(\d+)\.cu", filename.lower())):
            return f"L{int(inner[1]) + 1}", "inr"
    return (layer_id, side) if kind == "copper" else (None, None)


def _match_gerber_to_copper_layer(filename: str, gfile: Any, copper_layers: list[str]) -> str | None:
    layer_id, side = _gerber_copper_layer_id(filename, gfile)
    if layer_id == "Bot":
        return "B.Cu" if "B.Cu" in copper_layers else None
    if not layer_id or not re.fullmatch(r"L[0-9]+", layer_id, re.I):
        return None
    index = int(layer_id[1:]) - 1
    if not 0 <= index < len(copper_layers):
        return None
    layer = copper_layers[index]
    outer = {"top": "F.Cu", "bot": "B.Cu", "bottom": "B.Cu"}.get(side)
    if (outer and outer != layer) or (side == "inr" and layer in ("F.Cu", "B.Cu")):
        return None
    return layer


def audit_ir_against_gerber(
    ir: BoardIR,
    gerber_path: Path,
    xor_tolerance_mm2: float = 0.05,
) -> dict[str, Any]:
    """Cross-check BoardIR copper geometry against Gerber fabrication files via gerbonara."""
    try:
        from gerbonara import GerberFile
    except ImportError as exc:
        raise RuntimeError(f"gerbonara is required for --gerber audit: {exc}") from exc

    if not gerber_path.exists():
        raise FileNotFoundError(f"Gerber path not found: {gerber_path}")

    tmpdir_obj: tempfile.TemporaryDirectory[str] | None = None
    try:
        if gerber_path.is_file() and gerber_path.suffix.lower() == ".zip":
            tmpdir_obj = tempfile.TemporaryDirectory(prefix="em_ir_gerber_")
            with zipfile.ZipFile(gerber_path, "r") as zf:
                zf.extractall(tmpdir_obj.name)
            scan_dir = Path(tmpdir_obj.name)
        elif gerber_path.is_dir():
            scan_dir = gerber_path
        else:
            raise ValueError(f"--gerber must be a directory or .zip archive: {gerber_path}")

        gerber_exts = {".gbr", ".gtl", ".gbl", ".ger", ".pho"}
        gerber_files = [
            p for p in sorted(scan_dir.rglob("*")) if p.is_file()
            and (p.suffix.lower() in gerber_exts or re.fullmatch(r"\.g[0-9]+", p.suffix.lower()))
        ]

        copper_names = ir.copper_layer_names()
        layer_reports: dict[str, Any] = {}
        matched_layers: set[str] = set()
        duplicate_layers: list[str] = []
        unexpected_files: list[str] = []
        unreadable_files: list[str] = []
        total_xor = 0.0
        any_mismatch = False

        for gf_path in gerber_files:
            try:
                gfile = GerberFile.open(gf_path)
            except Exception:
                unreadable_files.append(gf_path.name)
                continue
            lyr = _match_gerber_to_copper_layer(gf_path.name, gfile, copper_names)
            if not lyr:
                layer_id, _ = _gerber_copper_layer_id(gf_path.name, gfile)
                if layer_id is not None:
                    unexpected_files.append(gf_path.name)
                continue
            if lyr in matched_layers:
                duplicate_layers.append(lyr)
                continue
            matched_layers.add(lyr)

            g_polys = gerber_objects_to_copper_polygons(list(gfile.objects))
            # KiCad exports Gerber with Y negated (Y-up vs KiCad Y-down); pick orientation
            # that matches KiCad copper overlap (or Y-negated default).
            k_polys = [c.polygon for comps in ir.conductors.get(lyr, {}).values() for c in comps]
            if lyr in ir.drilled_artwork:
                k_polys.append(ir.drilled_artwork[lyr])
            k_union = unary_union(k_polys) if k_polys else Polygon()
            g_union_raw = unary_union(g_polys) if g_polys else Polygon()
            g_union_yflip = affinity.scale(g_union_raw, xfact=1.0, yfact=-1.0, origin=(0.0, 0.0)) if not g_union_raw.is_empty else Polygon()

            xor_raw = float(k_union.symmetric_difference(g_union_raw).area)
            xor_flip = float(k_union.symmetric_difference(g_union_yflip).area)
            if xor_flip <= xor_raw:
                g_union = g_union_yflip
                g_polys_aligned = _clean_polygons(g_union)
                xor_area = xor_flip
                y_flipped = True
            else:
                g_union = g_union_raw
                g_polys_aligned = g_polys
                xor_area = xor_raw
                y_flipped = False

            missing_comps: list[str] = []
            for comps in ir.conductors.get(lyr, {}).values():
                for c in comps:
                    if not g_union.intersects(c.polygon):
                        missing_comps.append(c.component_id)

            layer_mismatch = (xor_area > xor_tolerance_mm2) or bool(missing_comps)
            if layer_mismatch:
                any_mismatch = True
            total_xor += xor_area

            layer_reports[lyr] = {
                "gerber_file": gf_path.name,
                "y_flipped_aligned": y_flipped,
                "kicad_area_mm2": round(float(k_union.area), 6),
                "gerber_area_mm2": round(float(g_union.area), 6),
                "xor_area_mm2": round(xor_area, 6),
                "kicad_components": sum(len(v) for v in ir.conductors.get(lyr, {}).values()),
                "gerber_components": len(g_polys_aligned),
                "missing_components": missing_comps,
                "pass": not layer_mismatch,
            }

        unmatched_copper = [l for l in copper_names if l not in matched_layers]
        return {
            "gerber_source": str(gerber_path),
            "xor_tolerance_mm2": xor_tolerance_mm2,
            "total_xor_area_mm2": round(total_xor, 6),
            "matched_layers": sorted(matched_layers),
            "unmatched_copper_layers": unmatched_copper,
            "layers": layer_reports,
            "duplicate_layers": duplicate_layers,
            "unexpected_copper_files": unexpected_files,
            "unreadable_files": unreadable_files,
            "pass": bool(matched_layers) and not (any_mismatch or unmatched_copper or duplicate_layers
                                                  or unexpected_files or unreadable_files),
        }
    finally:
        if tmpdir_obj is not None:
            tmpdir_obj.cleanup()


# ---------------------------------------------------------------------------
# Self-Test Suite
# ---------------------------------------------------------------------------


def _run_self_test() -> dict[str, Any]:
    """Prove all v6.1.0 real-copper IR invariants mechanically."""
    t0 = time.perf_counter()
    checks: list[dict[str, Any]] = []
    all_ok = True

    with tempfile.TemporaryDirectory(prefix="em_ir_selftest_") as td:
        tmp = Path(td)

        # Test 1: Multilayer zone with 1 mm² on F.Cu and 1 mm² on B.Cu stays 1.0 mm² per layer
        # Test 2: Split ground plane on In1.Cu produces 2 distinct connected components
        # Test 3: Blind via spanning F.Cu..In1.Cu contacts ONLY F.Cu and In1.Cu, NOT In2.Cu/B.Cu
        # Also tests KiCad 10 1-arg (net "NAME") syntax and arc chord discretization
        pcb_good = tmp / "test_4l_ir.kicad_pcb"
        pcb_good.write_text(
            """(kicad_pcb
  (version 20241229)
  (generator "selftest")
  (generator_version "10.0")
  (general (thickness 1.6))
  (layers
    (0 "F.Cu" signal)
    (1 "In1.Cu" power)
    (2 "In2.Cu" power)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (setup
    (stackup
      (layer "F.Cu" (type "copper") (thickness 0.035))
      (layer "dielectric 1" (type "prepreg") (thickness 0.2) (epsilon_r 4.2))
      (layer "In1.Cu" (type "copper") (thickness 0.035))
      (layer "dielectric 2" (type "core") (thickness 1.06) (epsilon_r 4.5))
      (layer "In2.Cu" (type "copper") (thickness 0.035))
      (layer "dielectric 3" (type "prepreg") (thickness 0.2) (epsilon_r 4.2))
      (layer "B.Cu" (type "copper") (thickness 0.035))
    )
  )
  (net 0 "")
  (net 1 "GND")
  (net 2 "PWR")
  (gr_rect (start 0 0) (end 20 20) (layer "Edge.Cuts"))
  (zone (net 2) (net_name "PWR") (layers "F.Cu" "B.Cu")
    (filled_polygon (layer "F.Cu")
      (pts (xy 1 1) (xy 2 1) (xy 2 2) (xy 1 2))
    )
    (filled_polygon (layer "B.Cu")
      (pts (xy 5 5) (xy 6 5) (xy 6 6) (xy 5 6))
    )
  )
  (zone (net 1) (net_name "GND") (layer "In1.Cu")
    (filled_polygon (layer "In1.Cu")
      (pts (xy 0 0) (xy 9 0) (xy 9 20) (xy 0 20))
    )
    (filled_polygon (layer "In1.Cu")
      (pts (xy 11 0) (xy 20 0) (xy 20 20) (xy 11 20))
    )
  )
  (zone (net 1) (net_name "GND") (layer "In2.Cu")
    (filled_polygon (layer "In2.Cu")
      (pts (xy 0 0) (xy 20 0) (xy 20 20) (xy 0 20))
    )
  )
  (zone (net 1) (net_name "GND") (layer "B.Cu")
    (filled_polygon (layer "B.Cu")
      (pts (xy 0 0) (xy 20 0) (xy 20 20) (xy 0 20))
    )
  )
  (segment (start 3 3) (end 6 3) (width 0.4) (layer "F.Cu") (net "GND"))
  (via blind (at 4 3) (size 0.5) (drill 0.25) (layers "F.Cu" "In1.Cu") (net "GND"))
)
""",
            encoding="utf-8",
        )

        ir = extract_board_ir(pcb_good)

        # Check 1: Multilayer zone isolation (1.0 mm² on F.Cu, 1.0 mm² on B.Cu — NOT 2.0 mm²)
        f_pwr = sum(c.area_mm2 for c in ir.conductors["F.Cu"].get("PWR", []))
        b_pwr = sum(c.area_mm2 for c in ir.conductors["B.Cu"].get("PWR", []))
        in1_pwr = sum(c.area_mm2 for c in ir.conductors["In1.Cu"].get("PWR", []))
        c1_ok = abs(f_pwr - 1.0) < 1e-4 and abs(b_pwr - 1.0) < 1e-4 and abs(in1_pwr) < 1e-9
        checks.append(
            {
                "name": "multilayer_zone_layer_scoping",
                "pass": c1_ok,
                "f_cu_pwr_mm2": round(f_pwr, 6),
                "b_cu_pwr_mm2": round(b_pwr, 6),
                "in1_cu_pwr_mm2": round(in1_pwr, 6),
                "expected_each_mm2": 1.0,
            }
        )
        all_ok = all_ok and c1_ok

        # Check 2: Split ground plane on In1.Cu produces 2 distinct connected components
        in1_gnd = ir.conductors["In1.Cu"].get("GND", [])
        c2_ok = (
            len(in1_gnd) == 2
            and in1_gnd[0].component_id != in1_gnd[1].component_id
            and abs(in1_gnd[0].area_mm2 - 180.0) < 0.05
            and abs(in1_gnd[1].area_mm2 - 180.0) < 0.05
        )
        checks.append(
            {
                "name": "split_ground_plane_components",
                "pass": c2_ok,
                "in1_gnd_component_count": len(in1_gnd),
                "component_ids": [c.component_id for c in in1_gnd],
                "areas_mm2": [round(c.area_mm2, 4) for c in in1_gnd],
            }
        )
        all_ok = all_ok and c2_ok

        # Check 3: Blind via spanning F.Cu..In1.Cu contacts ONLY F.Cu and In1.Cu, NOT In2.Cu/B.Cu
        v0 = ir.vias[0]
        contact_layers = sorted(v0.contacts.keys())
        c3_ok = (
            v0.span_layers == ["F.Cu", "In1.Cu"]
            and contact_layers == ["F.Cu", "In1.Cu"]
            and "In2.Cu" not in v0.contacts
            and "B.Cu" not in v0.contacts
            and v0.contacts["In1.Cu"] == in1_gnd[0].component_id
        )
        checks.append(
            {
                "name": "blind_via_span_and_contacts",
                "pass": c3_ok,
                "span_layers": v0.span_layers,
                "contacts": v0.contacts,
            }
        )
        all_ok = all_ok and c3_ok

        # Check 4: Stackup provenance and z coordinates
        c4_ok = (
            ir.stackup_provenance == "pcb_stackup"
            and ir.board_thickness_mm is not None
            and abs(ir.board_thickness_mm - 1.6) < 1e-4
            and all(l.copper_thickness_mm == 0.035 for l in ir.copper_layers)
        )
        checks.append(
            {
                "name": "stackup_provenance_and_z",
                "pass": c4_ok,
                "stackup_provenance": ir.stackup_provenance,
                "board_thickness_mm": ir.board_thickness_mm,
                "layer_z_mm": {l.name: l.z_mm for l in ir.copper_layers},
            }
        )
        all_ok = all_ok and c4_ok

        # Check 5: JSON roundtrip fidelity
        ir_json_path = tmp / "roundtrip.ir.json"
        ir_json_path.write_text(json.dumps(ir.to_dict(), indent=2), encoding="utf-8")
        ir2 = load_board_ir(ir_json_path)
        c5_ok = (
            len(ir2.conductors["In1.Cu"]["GND"]) == 2
            and ir2.vias[0].contacts == ir.vias[0].contacts
            and ir2.source_sha256 == ir.source_sha256
        )
        checks.append({"name": "json_serialization_roundtrip", "pass": c5_ok})
        all_ok = all_ok and c5_ok

        # Check 6: Gerber flash-with-hole & obround exact area (no bbox fallback!)
        try:
            from gerbonara.apertures import CircleAperture, ObroundAperture
            from gerbonara.graphic_objects import Flash
            from gerbonara.utils import MM

            fl_hole = Flash(0.0, 0.0, CircleAperture(1.0, hole_dia=0.5, unit=MM), unit=MM)
            polys_hole = gerber_objects_to_copper_polygons([fl_hole])
            area_hole = sum(p.area for p in polys_hole)
            expected_hole = math.pi * (0.5**2 - 0.25**2)  # 0.589049 mm²
            has_interior_hole = len(polys_hole) == 1 and len(polys_hole[0].interiors) == 1

            fl_ob = Flash(0.0, 0.0, ObroundAperture(2.0, 1.0, unit=MM), unit=MM)
            polys_ob = gerber_objects_to_copper_polygons([fl_ob])
            area_ob = sum(p.area for p in polys_ob)
            expected_ob = 1.0 * 1.0 + math.pi * (0.5**2)  # 1.785398 mm²

            c6_ok = (
                has_interior_hole
                and abs(area_hole - expected_hole) / expected_hole < 0.01
                and abs(area_ob - expected_ob) / expected_ob < 0.01
            )
            checks.append(
                {
                    "name": "gerber_flash_hole_and_obround_exact",
                    "pass": c6_ok,
                    "circle_hole_area_mm2": round(area_hole, 6),
                    "circle_hole_expected_mm2": round(expected_hole, 6),
                    "has_interior_hole": has_interior_hole,
                    "obround_area_mm2": round(area_ob, 6),
                    "obround_expected_mm2": round(expected_ob, 6),
                }
            )
            # Transparent aperture holes leave previous artwork intact in both polarities.
            solid = Flash(0, 0, CircleAperture(2.0, unit=MM), unit=MM)
            ring_clear = Flash(0, 0, fl_hole.aperture, polarity_dark=False, unit=MM)
            stacked = unary_union(gerber_objects_to_copper_polygons([solid, fl_hole]))
            cleared = unary_union(gerber_objects_to_copper_polygons([solid, ring_clear]))
            ok = (stacked.covers(Point(0, 0)) and cleared.covers(Point(0, 0))
                  and not cleared.covers(Point(0.4, 0))
                  and not gerber_objects_to_copper_polygons([ring_clear]))
            checks.append({"name": "aperture_polarity_before_layer_polarity", "pass": ok})
            all_ok = all_ok and ok
            all_ok = all_ok and c6_ok
        except ImportError:
            checks.append({"name": "gerber_flash_hole_and_obround_exact", "pass": False, "error": "gerbonara missing"})
            all_ok = False

        via_board = tmp / "via_artwork.kicad_pcb"
        via_board.write_text(
            '(kicad_pcb (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (31 "B.Cu" signal))'
            ' (via (at 0 0) (size 1) (drill 0.4) (layers "F.Cu" "B.Cu") (net "GND")))'
        )
        via_ir = extract_board_ir(via_board)
        trimmed = tmp / "trimmed.kicad_pcb"
        trimmed.write_text(
            '(kicad_pcb (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (31 "B.Cu" signal))'
            ' (footprint "J" (property "Reference" "J1") (property "Value" "Header") (pad "1" thru_hole circle (at 0 0)'
            ' (size 1 1) (drill 0.4) (layers "*.Cu") (remove_unused_layers yes) (keep_end_layers yes) (net "A")))'
            ' (via (at 3 0) (size 1) (drill 0.4) (layers "F.Cu" "B.Cu") (remove_unused_layers yes) (net "A"))'
            ' (segment (start 2 0) (end 3 0) (width 0.2) (layer "In1.Cu") (net "A"))'
            ' (segment (start -1 0) (end 0 0) (width 0.2) (layer "In1.Cu") (net "B")))')
        trimmed_ir = extract_board_ir(trimmed)
        ir_json_path.write_text(json.dumps(trimmed_ir.to_dict()), encoding="utf-8")
        for board in (trimmed_ir, load_board_ir(ir_json_path)):
            fp, pad = board.footprints["J1"], board.pads[0]
            assert (fp.x_mm, fp.y_mm, fp.value) == (*fp.center_mm, "Header")
            assert (pad.x_mm, pad.y_mm, pad.value, pad.layer) == (*pad.center_mm, fp.value, None)
        ok = (trimmed_ir.pads[0].layers == ["F.Cu", "B.Cu"] and set(trimmed_ir.vias[0].contacts) == {"In1.Cu"})
        checks.append({"name": "unused_pad_and_via_layers", "pass": ok})
        all_ok = all_ok and ok
        film_dir = tmp / "films"
        film_dir.mkdir()
        for n, side in enumerate(("Top", "Inr", "Bot"), 1):
            film = (f"%FSLAX36Y36*%\n%MOMM*%\n%TF.FileFunction,Copper,L{n},{side}*%\n"
                    "%ADD10C,1*%\nD10*\nX0Y0D03*\nM02*")
            (film_dir / f"{n}.gbr").write_text(film)
        complete = audit_ir_against_gerber(via_ir, film_dir)
        duplicate = film_dir / "duplicate.gbr"
        duplicate.write_bytes((film_dir / "2.gbr").read_bytes())
        duplicated = audit_ir_against_gerber(via_ir, film_dir)
        duplicate.unlink()
        (film_dir / "2.gbr").unlink()
        missing = audit_ir_against_gerber(via_ir, film_dir)
        sheets = [via_ir.get_component(cid).polygon for cid in via_ir.vias[0].contacts.values()]
        ok = (len(sheets) == 3 and all(s.covers(Point(0.35, 0)) and not s.covers(Point(0, 0))
                                       for s in sheets) and complete["pass"]
              and not duplicated["pass"] and duplicated["duplicate_layers"] == ["In1.Cu"]
              and not missing["pass"] and missing["unmatched_copper_layers"] == ["In1.Cu"])
        checks.append({"name": "drilled_sheets_and_complete_unique_x2_artwork", "pass": ok})
        all_ok = all_ok and ok

        # Check 7: Unbalanced & empty PCB fail closed (exit 4)
        pcb_bad = tmp / "broken.kicad_pcb"
        pcb_bad.write_text("(kicad_pcb (version 20241229) (layers (0 \"F.Cu\" signal)", encoding="utf-8")
        bad_failed = False
        try:
            extract_board_ir(pcb_bad)
        except ValueError:
            bad_failed = True

        pcb_empty = tmp / "empty.kicad_pcb"
        pcb_empty.write_text("", encoding="utf-8")
        empty_failed = False
        try:
            extract_board_ir(pcb_empty)
        except ValueError:
            empty_failed = True

        c7_ok = bad_failed and empty_failed
        checks.append(
            {
                "name": "unbalanced_and_empty_pcb_fail_closed",
                "pass": c7_ok,
                "unbalanced_rejected": bad_failed,
                "empty_rejected": empty_failed,
                "expected_exit_code": EXIT_VALIDATION_INCOMPLETE,
            }
        )
        all_ok = all_ok and c7_ok

        # Check 8: KiCad rotated footprint pad orientation (omitted 4th token in pad (at x y) is absolute 0.0 deg, NOT frot!)
        rot_pcb = tmp / "rot_pad_abs.kicad_pcb"
        rot_pcb.write_text(
            '(kicad_pcb (version 20241229)\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "SIG")\n'
            '  (gr_rect (start 0 0) (end 20 20) (layer "Edge.Cuts"))\n'
            '  (footprint "TestRot" (layer "F.Cu") (at 10 10 90)\n'
            '    (property "Reference" "U1")\n'
            '    (pad "1" smd rect (at 1 0) (size 2.0 0.5) (layers "F.Cu") (net 1 "SIG"))\n'
            '    (pad "2" smd rect (at -1 0 90) (size 2.0 0.5) (layers "F.Cu") (net 1 "SIG"))\n'
            '  )\n'
            ')\n',
            encoding="utf-8",
        )
        rot_ir = extract_board_ir(rot_pcb)
        p1 = next(p for p in rot_ir.pads if p.pad_id == "U1.1")
        p2 = next(p for p in rot_ir.pads if p.pad_id == "U1.2")
        b1 = p1.polygon.bounds
        b2 = p2.polygon.bounds
        c8_ok = (
            abs(p1.rot_deg - 0.0) < 1e-6
            and abs(p1.center_mm[0] - 10.0) < 1e-6
            and abs(p1.center_mm[1] - 9.0) < 1e-6
            and abs((b1[2] - b1[0]) - 2.0) < 1e-4
            and abs((b1[3] - b1[1]) - 0.5) < 1e-4
            and abs(p2.rot_deg - 90.0) < 1e-6
            and abs(p2.center_mm[0] - 10.0) < 1e-6
            and abs(p2.center_mm[1] - 11.0) < 1e-6
            and abs((b2[2] - b2[0]) - 0.5) < 1e-4
            and abs((b2[3] - b2[1]) - 2.0) < 1e-4
        )
        checks.append(
            {
                "name": "rotated_footprint_pad_absolute_angle",
                "pass": c8_ok,
                "p1_rot_deg": p1.rot_deg,
                "p1_wh_mm": [round(b1[2] - b1[0], 4), round(b1[3] - b1[1], 4)],
                "p2_rot_deg": p2.rot_deg,
                "p2_wh_mm": [round(b2[2] - b2[0], 4), round(b2[3] - b2[1], 4)],
            }
        )
        all_ok = all_ok and c8_ok

    exit_code = EXIT_PASS if all_ok else EXIT_VALIDATION_INCOMPLETE
    return {
        "schema_version": SCHEMA_VERSION,
        "status": EXIT_STATUS_NAMES[exit_code],
        "exit_code": exit_code,
        "mode": "self_test",
        "solver_version": {
            "em_geometry_ir": SCHEMA_VERSION,
            "shapely": shapely.__version__,
        },
        "expected_scope": {"checks": len(checks)},
        "executed_scope": {"checks": len(checks)},
        "validity_band_hz": [0.0, 0.0],
        "convergence": {"arc_chord_error_mm": 0.005},
        "checks": checks,
        "findings": [c for c in checks if not c["pass"]],
        "artifacts": {},
        "wall_s": round(time.perf_counter() - t0, 4),
        "peak_rss_bytes": peak_rss_bytes(),
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    t0 = time.perf_counter()
    parser = argparse.ArgumentParser(description="KiCad 9/10 Real-Copper Geometry & Port IR Extractor (v6.1.0)")
    parser.add_argument("--pcb", type=Path, help="Input KiCad 9/10 .kicad_pcb file")
    parser.add_argument("--gerber", type=Path, help="Optional Gerber directory or .zip archive for geometry cross-check")
    parser.add_argument("--out", type=Path, help="Write full IR JSON (with WKT polygons) to this path")
    parser.add_argument("--via-plating-mm", type=float, default=0.025, help="Default plated via wall thickness (mm)")
    parser.add_argument("--xor-tol-mm2", type=float, default=0.05, help="Gerber audit XOR area tolerance (mm²)")
    parser.add_argument("--self-test", action="store_true", help="Run built-in verification self-tests")
    args = parser.parse_args(argv)

    if args.self_test:
        res = _run_self_test()
        print(_report_json(res, int(res["exit_code"])))
        return int(res["exit_code"])

    if not args.pcb:
        out = {
            "schema_version": SCHEMA_VERSION,
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "error": "Missing required --pcb <board.kicad_pcb> (or pass --self-test)",
            "wall_s": round(time.perf_counter() - t0, 4),
            "peak_rss_bytes": peak_rss_bytes(),
        }
        print(_report_json(out, EXIT_VALIDATION_INCOMPLETE))
        return EXIT_VALIDATION_INCOMPLETE

    ir = extract_board_ir(args.pcb, default_via_plating_mm=args.via_plating_mm)
    findings: list[dict[str, Any]] = []
    codes: list[int] = [EXIT_PASS]

    if args.gerber:
        audit = audit_ir_against_gerber(ir, args.gerber, xor_tolerance_mm2=args.xor_tol_mm2)
        ir.geometry_audit = audit
        if not audit["pass"]:
            codes.append(EXIT_DESIGN_VIOLATION)
            findings.append(
                {
                    "code": "GERBER_GEOMETRY_MISMATCH",
                    "severity": "error",
                    "total_xor_area_mm2": audit["total_xor_area_mm2"],
                    "unmatched_copper_layers": audit["unmatched_copper_layers"],
                    "layers": audit["layers"],
                }
            )

    artifacts: dict[str, str] = {}
    exit_code = combine_exit_codes(codes)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        full_ir = ir.to_dict(include_wkt=True)
        full_ir.update(status=EXIT_STATUS_NAMES[exit_code], findings=findings)
        args.out.write_text(_report_json(full_ir, exit_code), encoding="utf-8")
        artifacts["ir_json"] = str(args.out)

    summary = {
        "schema_version": SCHEMA_VERSION,
        "status": EXIT_STATUS_NAMES[exit_code],
        "exit_code": exit_code,
        "input_hashes": {"pcb_sha256": ir.source_sha256},
        "solver_version": {
            "em_geometry_ir": SCHEMA_VERSION,
            "shapely": shapely.__version__,
        },
        "expected_scope": {
            "copper_layers": ir.copper_layer_names(),
            "gerber_audit": bool(args.gerber),
        },
        "executed_scope": {
            "copper_layers": ir.copper_layer_names(),
            "component_counts": {
                lyr: sum(len(v) for v in ir.conductors[lyr].values()) for lyr in ir.copper_layer_names()
            },
            "segment_count": len(ir.segments),
            "pad_count": len(ir.pads),
            "via_count": len(ir.vias),
            "unfilled_copper_zone_count": len(ir.unfilled_copper_zones),
        },
        "validity_band_hz": [0.0, 0.0],
        "convergence": {"arc_chord_error_mm": 0.005},
        "board_meta": ir.to_dict(include_wkt=False)["board_meta"],
        "geometry_audit": ir.geometry_audit,
        "findings": findings,
        "artifacts": artifacts,
        "wall_s": round(time.perf_counter() - t0, 4),
        "peak_rss_bytes": peak_rss_bytes(),
    }
    print(_report_json(summary, exit_code))
    return exit_code


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as exc:
        print(
            _report_json(
                {
                    "schema_version": SCHEMA_VERSION,
                    "status": "VALIDATION_INCOMPLETE",
                    "exit_code": EXIT_VALIDATION_INCOMPLETE,
                    "error": f"{type(exc).__name__}: {exc}",
                    "traceback": traceback.format_exc().splitlines()[-6:],
                    "peak_rss_bytes": peak_rss_bytes(),
                },
                EXIT_VALIDATION_INCOMPLETE,
            )
        )
        sys.exit(EXIT_VALIDATION_INCOMPLETE)

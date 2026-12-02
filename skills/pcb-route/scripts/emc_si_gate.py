#!/usr/bin/env python3
"""Universal geometric EMC/EMI/SI verification gate for KiCad 9/10 .kicad_pcb files (v5.0.0).

Directly parses `.kicad_pcb` copper geometry (pads, segments, arcs, vias, zones,
and stackup layers — supporting both KiCad 8/9 2-arg and KiCad 10 1-arg net syntax)
to mechanically audit five universal EMC/SI failure modes:

  1. ESD Physical Pass-Through Order (`ESD_TVS_BYPASSED`):
     Constructs the real per-layer copper + via topology graph for each declared
     protection net and subtracts the TVS pad copper. If any path still links the
     connector pad to the downstream IC pad without traversing the TVS pad, exits 3.
  2. Unshielded Adjacent-Layer Broadside Crosstalk & Kelvin-vs-Switching Projection
     Overlap (`BROADSIDE_CROSSTALK_OVERLAP`, `KELVIN_SW_PROJECTION_OVERLAP`):
     Detects parallel copper overlap across adjacent signal layers lacking an
     intervening solid reference plane, and detects ANY XY projection overlap
     (pads + traces + vias) between declared sensitive nets and aggressor nets.
  3. Differential Pair Same-Layer, Parallel Coupling Ratio & Skew
     (`DIFF_PAIR_SPLIT_LAYER`, `DIFF_PAIR_LOW_COUPLING`, `DIFF_PAIR_SKEW`):
     Enforces identical routing layers (no split layers or reference-plane intrusion),
     minimum parallel coupling ratio, and maximum length skew.
  4. Switching Node Antenna Length & High-Speed Layer-Transition Stitch Via Distance
     (`SW_NODE_TOO_LONG`, `MISSING_STITCH_VIA`):
     Enforces maximum routed length (and optional area) on switching nodes and
     maximum Euclidean distance from high-speed signal vias to nearest reference via.
  5. Analog Rail Digital Leakage & High-Speed ESD Parasitic Capacitance
     (`AVDD_DIGITAL_LEAKAGE`, `ESD_CAPACITANCE_EXCEEDED`):
     Detects digital/clock/switching components directly tied to declared analog
     power rails and flags high-speed ESD diodes exceeding their capacitance limit.

Unified Semantic Exit Codes:
    0 = PASS (zero EMC/SI violations)
    1 = TOOL_MISSING (required geometric dependency e.g. shapely missing)
    3 = DESIGN_VIOLATION (one or more EMC/SI violations detected)
    4 = VALIDATION_INCOMPLETE (missing/unparseable PCB, spec, or parts lock)
    5 = UNSOUND_TAMPER (reserved for contract consistency)
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import tempfile
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

EXIT_PASS = 0
EXIT_TOOL_MISSING = 1
EXIT_DESIGN_VIOLATION = 3
EXIT_VALIDATION_INCOMPLETE = 4
EXIT_UNSOUND_TAMPER = 5

try:
    from shapely.geometry import LineString, Point, Polygon, box as shp_box
    from shapely.ops import unary_union
    from shapely import affinity
except ImportError:
    print(
        json.dumps(
            {
                "status": "TOOL_MISSING",
                "exit_code": EXIT_TOOL_MISSING,
                "error": "Required Python package 'shapely' is not installed (run with pcb-python)",
            },
            indent=2,
        )
    )
    sys.exit(EXIT_TOOL_MISSING)


# ---------------------------------------------------------------------------
# KiCad 9/10 S-Expression Parser & Geometry Model
# ---------------------------------------------------------------------------

def parse_sexpr(text: str) -> list[Any]:
    tokens: list[str] = []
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
            stack[-1].append(tok)
    return root


def _unquote(val: Any) -> str:
    s = str(val)
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        return s[1:-1]
    return s


def _find_child(node: list[Any], tag: str) -> list[Any] | None:
    for ch in node[1:]:
        if isinstance(ch, list) and ch and _unquote(ch[0]) == tag:
            return ch
    return None


def _find_children(node: list[Any], tag: str) -> list[list[Any]]:
    return [ch for ch in node[1:] if isinstance(ch, list) and ch and _unquote(ch[0]) == tag]


def _parse_net_node(net_node: list[Any] | None, id_to_name: dict[int, str]) -> str:
    """Supports both KiCad 8/9 `(net <id> "<name>")` and KiCad 10 `(net "<name>")` or `(net <id>)`."""
    if not net_node or len(net_node) < 2:
        return ""
    if len(net_node) >= 3:
        return _unquote(net_node[2])
    raw = str(net_node[1])
    if raw.startswith('"'):
        return _unquote(raw)
    try:
        nid = int(raw)
        return id_to_name.get(nid, "")
    except ValueError:
        return _unquote(raw)


def _norm_net(name: str) -> str:
    return name.strip().lstrip("/")


def _net_matches(actual: str, target: str) -> bool:
    if not actual or not target:
        return False
    return actual == target or _norm_net(actual) == _norm_net(target)


@dataclass
class PadObj:
    ref: str
    pad_num: str
    net: str
    x: float
    y: float
    layers: list[str]
    geom: Any  # shapely Polygon
    is_thru: bool


@dataclass
class SegmentObj:
    net: str
    layer: str
    x1: float
    y1: float
    x2: float
    y2: float
    width: float
    length: float
    angle_deg: float  # normalized [0, 180)
    line: LineString
    geom: Any  # buffered shapely Polygon


@dataclass
class ViaObj:
    net: str
    x: float
    y: float
    size: float
    drill: float
    layers: list[str]
    geom: Any  # circular shapely Polygon


@dataclass
class ZoneObj:
    net: str
    layer: str
    area_mm2: float


@dataclass
class BoardModel:
    copper_layers: list[str] = field(default_factory=list)
    layer_types: dict[str, str] = field(default_factory=dict)
    id_to_net: dict[int, str] = field(default_factory=dict)
    pads: list[PadObj] = field(default_factory=list)
    segments: list[SegmentObj] = field(default_factory=list)
    vias: list[ViaObj] = field(default_factory=list)
    zones: list[ZoneObj] = field(default_factory=list)
    fp_values: dict[str, str] = field(default_factory=dict)
    board_area_mm2: float = 0.0


def _expand_copper_layers(raw_layers: list[str], all_cu: list[str]) -> list[str]:
    out: list[str] = []
    for lyr in raw_layers:
        if lyr == "*.Cu":
            for c in all_cu:
                if c not in out:
                    out.append(c)
        elif lyr in all_cu and lyr not in out:
            out.append(lyr)
    return out


def _make_pad_polygon(shape: str, sx: float, sy: float, wx: float, wy: float, rot_deg: float) -> Any:
    hx = max(sx / 2.0, 0.01)
    hy = max(sy / 2.0, 0.01)
    if shape == "circle":
        poly = Point(0.0, 0.0).buffer(max(hx, hy), quad_segs=12)
    elif shape == "oval":
        if sx >= sy:
            half_seg = max(0.0, (sx - sy) / 2.0)
            poly = LineString([(-half_seg, 0.0), (half_seg, 0.0)]).buffer(hy, quad_segs=12)
        else:
            half_seg = max(0.0, (sy - sx) / 2.0)
            poly = LineString([(0.0, -half_seg), (0.0, half_seg)]).buffer(hx, quad_segs=12)
    else:
        poly = shp_box(-hx, -hy, hx, hy)
    if abs(rot_deg) > 1e-6:
        poly = affinity.rotate(poly, -rot_deg, origin=(0.0, 0.0))
    return affinity.translate(poly, xoff=wx, yoff=wy)


def _discretize_arc(x1: float, y1: float, xm: float, ym: float, x2: float, y2: float, steps: int = 12) -> list[tuple[float, float]]:
    # 3-point circumcircle arc discretization; falls back to 2-segment polyline if collinear
    ax, ay, bx, by, cx, cy = x1, y1, xm, ym, x2, y2
    d = 2.0 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(d) < 1e-9:
        return [(x1, y1), (xm, ym), (x2, y2)]
    ux = ((ax * ax + ay * ay) * (by - cy) + (bx * bx + by * by) * (cy - ay) + (cx * cx + cy * cy) * (ay - by)) / d
    uy = ((ax * ax + ay * ay) * (cx - bx) + (bx * bx + by * by) * (ax - cx) + (cx * cx + cy * cy) * (bx - ax)) / d
    r = math.hypot(ax - ux, ay - uy)
    a1 = math.atan2(ay - uy, ax - ux)
    am = math.atan2(by - uy, bx - ux)
    a2 = math.atan2(cy - uy, cx - ux)

    def _norm_a(a: float) -> float:
        return a % (2.0 * math.pi)

    na1, nam, na2 = _norm_a(a1), _norm_a(am), _norm_a(a2)
    ccw_span = (na2 - na1) % (2.0 * math.pi)
    ccw_mid = (nam - na1) % (2.0 * math.pi)
    if ccw_mid <= ccw_span:
        delta = ccw_span
    else:
        delta = -(2.0 * math.pi - ccw_span)

    pts: list[tuple[float, float]] = []
    for k in range(steps + 1):
        ang = a1 + delta * (k / steps)
        pts.append((ux + r * math.cos(ang), uy + r * math.sin(ang)))
    return pts


def parse_board(pcb_path: Path) -> BoardModel:
    text = pcb_path.read_text(encoding="utf-8", errors="strict")
    tree = parse_sexpr(text)
    root = next((n for n in tree if isinstance(n, list) and n and _unquote(n[0]) == "kicad_pcb"), None)
    if root is None:
        raise ValueError("Missing top-level (kicad_pcb ...) S-expression")

    bm = BoardModel()

    # 1. Layers (physical top-to-bottom stackup order: F.Cu -> In1.Cu -> In2.Cu -> ... -> B.Cu)
    # Note: KiCad 9/10 assigns numeric layer ID 2 to B.Cu and 4/6/... to In1.Cu/In2.Cu,
    # so numeric ID order is NOT physical stackup order! Read (setup (stackup ...)) first,
    # and fall back to canonical physical ordering (F.Cu, In1.Cu..In30.Cu, B.Cu).
    layers_node = _find_child(root, "layers")
    cu_names: list[str] = []
    if layers_node:
        for ch in layers_node[1:]:
            if isinstance(ch, list) and len(ch) >= 3:
                l_name = _unquote(ch[1])
                l_type = _unquote(ch[2])
                if l_name.endswith(".Cu"):
                    cu_names.append(l_name)
                    bm.layer_types[l_name] = l_type

    stackup_cu: list[str] = []
    setup_n = _find_child(root, "setup")
    stackup_n = _find_child(setup_n, "stackup") if setup_n else None
    if stackup_n:
        for ch in _find_children(stackup_n, "layer"):
            if len(ch) >= 2:
                lname = _unquote(ch[1])
                if lname.endswith(".Cu") and lname not in stackup_cu:
                    stackup_cu.append(lname)

    def _cu_stack_key(name: str) -> tuple[int, int, str]:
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

    if stackup_cu:
        bm.copper_layers = stackup_cu
        for l_name in cu_names:
            if l_name not in bm.copper_layers:
                bm.copper_layers.append(l_name)
    elif cu_names:
        bm.copper_layers = sorted(set(cu_names), key=_cu_stack_key)
    else:
        bm.copper_layers = ["F.Cu", "B.Cu"]
        bm.layer_types = {"F.Cu": "signal", "B.Cu": "signal"}

    # 2. Net table
    for net_n in _find_children(root, "net"):
        if len(net_n) >= 3:
            try:
                bm.id_to_net[int(str(net_n[1]))] = _unquote(net_n[2])
            except ValueError:
                pass

    # 3. Edge.Cuts bounding box (for zone-fill coverage heuristic)
    ex_xs: list[float] = []
    ex_ys: list[float] = []
    for tag in ("gr_line", "gr_rect", "gr_arc"):
        for g in _find_children(root, tag):
            ln = _find_child(g, "layer")
            if ln and len(ln) >= 2 and _unquote(ln[1]) == "Edge.Cuts":
                for pt_tag in ("start", "end", "mid"):
                    pt = _find_child(g, pt_tag)
                    if pt and len(pt) >= 3:
                        try:
                            ex_xs.append(float(pt[1]))
                            ex_ys.append(float(pt[2]))
                        except ValueError:
                            pass
    if ex_xs and ex_ys:
        bm.board_area_mm2 = max(0.0, (max(ex_xs) - min(ex_xs)) * (max(ex_ys) - min(ex_ys)))

    # 4. Footprints & Pads
    for fp in _find_children(root, "footprint"):
        at_n = _find_child(fp, "at")
        fx = float(at_n[1]) if at_n and len(at_n) >= 3 else 0.0
        fy = float(at_n[2]) if at_n and len(at_n) >= 3 else 0.0
        frot = float(at_n[3]) if at_n and len(at_n) >= 4 else 0.0
        fp_lyr_n = _find_child(fp, "layer")
        fp_on_back = bool(fp_lyr_n and len(fp_lyr_n) >= 2 and _unquote(fp_lyr_n[1]) == "B.Cu")

        ref = ""
        val = ""
        for prop in _find_children(fp, "property"):
            if len(prop) >= 3:
                pname = _unquote(prop[1])
                if pname == "Reference":
                    ref = _unquote(prop[2])
                elif pname == "Value":
                    val = _unquote(prop[2])
        if not ref:
            for ft in _find_children(fp, "fp_text"):
                if len(ft) >= 3 and _unquote(ft[1]) == "reference":
                    ref = _unquote(ft[2])
                elif len(ft) >= 3 and _unquote(ft[1]) == "value":
                    val = _unquote(ft[2])
        if ref:
            bm.fp_values[ref] = val

        rad = math.radians(frot)
        cos_r = math.cos(rad)
        sin_r = math.sin(rad)

        for pad in _find_children(fp, "pad"):
            if len(pad) < 4:
                continue
            pnum = _unquote(pad[1])
            ptype = _unquote(pad[2])
            pshape = _unquote(pad[3])
            pat = _find_child(pad, "at")
            px = float(pat[1]) if pat and len(pat) >= 3 else 0.0
            py = float(pat[2]) if pat and len(pat) >= 3 else 0.0
            prot = float(pat[3]) if pat and len(pat) >= 4 else frot
            # KiCad footprint coordinate transform: counter-clockwise in screen-down Y -> +rot rotates (x,y) by -rot
            if fp_on_back:
                px_t = px
                py_t = -py
            else:
                px_t = px
                py_t = py
            wx = fx + px_t * cos_r + py_t * sin_r
            wy = fy - px_t * sin_r + py_t * cos_r

            sz_n = _find_child(pad, "size")
            sx = float(sz_n[1]) if sz_n and len(sz_n) >= 3 else 0.5
            sy = float(sz_n[2]) if sz_n and len(sz_n) >= 3 else 0.5
            lyrs_n = _find_child(pad, "layers")
            raw_lyrs = [_unquote(x) for x in lyrs_n[1:]] if lyrs_n else []
            cu_lyrs = _expand_copper_layers(raw_lyrs, bm.copper_layers)
            if not cu_lyrs:
                continue
            net_name = _parse_net_node(_find_child(pad, "net"), bm.id_to_net)
            poly = _make_pad_polygon(pshape, sx, sy, wx, wy, prot)
            bm.pads.append(
                PadObj(
                    ref=ref,
                    pad_num=pnum,
                    net=net_name,
                    x=wx,
                    y=wy,
                    layers=cu_lyrs,
                    geom=poly,
                    is_thru=(ptype == "thru_hole"),
                )
            )

    # 5. Segments
    for seg in _find_children(root, "segment"):
        st = _find_child(seg, "start")
        en = _find_child(seg, "end")
        wn = _find_child(seg, "width")
        ln = _find_child(seg, "layer")
        if not (st and en and wn and ln and len(st) >= 3 and len(en) >= 3):
            continue
        x1, y1 = float(st[1]), float(st[2])
        x2, y2 = float(en[1]), float(en[2])
        w = max(float(wn[1]), 0.01)
        lyr = _unquote(ln[1])
        net_name = _parse_net_node(_find_child(seg, "net"), bm.id_to_net)
        length = math.hypot(x2 - x1, y2 - y1)
        if length < 1e-6:
            continue
        ang = math.degrees(math.atan2(y2 - y1, x2 - x1)) % 180.0
        line = LineString([(x1, y1), (x2, y2)])
        bm.segments.append(
            SegmentObj(
                net=net_name,
                layer=lyr,
                x1=x1,
                y1=y1,
                x2=x2,
                y2=y2,
                width=w,
                length=length,
                angle_deg=ang,
                line=line,
                geom=line.buffer(w / 2.0, cap_style=1, quad_segs=6),
            )
        )

    # 6. Arcs (discretized into short segments for unified topology/coupling/length math)
    for arc in _find_children(root, "arc"):
        st = _find_child(arc, "start")
        md = _find_child(arc, "mid")
        en = _find_child(arc, "end")
        wn = _find_child(arc, "width")
        ln = _find_child(arc, "layer")
        if not (st and md and en and wn and ln):
            continue
        pts = _discretize_arc(
            float(st[1]), float(st[2]), float(md[1]), float(md[2]), float(en[1]), float(en[2]), steps=10
        )
        w = max(float(wn[1]), 0.01)
        lyr = _unquote(ln[1])
        net_name = _parse_net_node(_find_child(arc, "net"), bm.id_to_net)
        for (ax, ay), (bx, by) in zip(pts[:-1], pts[1:]):
            length = math.hypot(bx - ax, by - ay)
            if length < 1e-6:
                continue
            ang = math.degrees(math.atan2(by - ay, bx - ax)) % 180.0
            line = LineString([(ax, ay), (bx, by)])
            bm.segments.append(
                SegmentObj(
                    net=net_name,
                    layer=lyr,
                    x1=ax,
                    y1=ay,
                    x2=bx,
                    y2=by,
                    width=w,
                    length=length,
                    angle_deg=ang,
                    line=line,
                    geom=line.buffer(w / 2.0, cap_style=1, quad_segs=6),
                )
            )

    # 7. Vias
    for via in _find_children(root, "via"):
        at_n = _find_child(via, "at")
        sz_n = _find_child(via, "size")
        dr_n = _find_child(via, "drill")
        ly_n = _find_child(via, "layers")
        if not (at_n and len(at_n) >= 3):
            continue
        vx, vy = float(at_n[1]), float(at_n[2])
        vsize = float(sz_n[1]) if sz_n and len(sz_n) >= 2 else 0.6
        vdrill = float(dr_n[1]) if dr_n and len(dr_n) >= 2 else 0.3
        net_name = _parse_net_node(_find_child(via, "net"), bm.id_to_net)
        if ly_n and len(ly_n) >= 3:
            l_a, l_b = _unquote(ly_n[1]), _unquote(ly_n[2])
            if l_a in bm.copper_layers and l_b in bm.copper_layers:
                ia, ib = bm.copper_layers.index(l_a), bm.copper_layers.index(l_b)
                v_lyrs = bm.copper_layers[min(ia, ib) : max(ia, ib) + 1]
            else:
                v_lyrs = list(bm.copper_layers)
        else:
            v_lyrs = list(bm.copper_layers)
        bm.vias.append(
            ViaObj(
                net=net_name,
                x=vx,
                y=vy,
                size=vsize,
                drill=vdrill,
                layers=v_lyrs,
                geom=Point(vx, vy).buffer(max(vsize / 2.0, 0.05), quad_segs=10),
            )
        )

    # 8. Zones (for reference plane detection)
    for zn in _find_children(root, "zone"):
        nn = _find_child(zn, "net_name")
        net_name = _unquote(nn[1]) if nn and len(nn) >= 2 else _parse_net_node(_find_child(zn, "net"), bm.id_to_net)
        ln = _find_child(zn, "layer")
        lyrs = [_unquote(ln[1])] if ln and len(ln) >= 2 else []
        if not lyrs:
            lsn = _find_child(zn, "layers")
            if lsn:
                lyrs = _expand_copper_layers([_unquote(x) for x in lsn[1:]], bm.copper_layers)
        area = 0.0
        for pnode in _find_children(zn, "filled_polygon") or _find_children(zn, "polygon"):
            pts_n = _find_child(pnode, "pts")
            if pts_n:
                coords = []
                for xy in _find_children(pts_n, "xy"):
                    if len(xy) >= 3:
                        coords.append((float(xy[1]), float(xy[2])))
                if len(coords) >= 3:
                    try:
                        area += Polygon(coords).area
                    except Exception:
                        pass
        for lyr in lyrs:
            bm.zones.append(ZoneObj(net=net_name, layer=lyr, area_mm2=area))

    return bm


def _detect_reference_layers(bm: BoardModel, spec: dict[str, Any]) -> set[str]:
    if "reference_layers" in spec and isinstance(spec["reference_layers"], list):
        return {str(x) for x in spec["reference_layers"]}
    ref_lyrs: set[str] = set()
    ref_nets = {
        _norm_net(x).upper()
        for x in spec.get("reference_nets", ["GND", "PGND", "AGND", "DGND", "VSS"])
    }
    for lyr, ltype in bm.layer_types.items():
        if ltype == "power":
            ref_lyrs.add(lyr)
    # Also detect inner copper layers dominated by a reference-net zone and minimal signal tracks
    for lyr in bm.copper_layers[1:-1]:
        z_area = sum(z.area_mm2 for z in bm.zones if z.layer == lyr and _norm_net(z.net).upper() in ref_nets)
        sig_segs = sum(1 for s in bm.segments if s.layer == lyr and _norm_net(s.net).upper() not in ref_nets)
        if z_area > 0 and sig_segs == 0 and (bm.board_area_mm2 <= 0 or z_area >= 0.35 * bm.board_area_mm2):
            ref_lyrs.add(lyr)
    return ref_lyrs


def _angle_diff_deg(a1: float, a2: float) -> float:
    d = abs(a1 - a2) % 180.0
    return min(d, 180.0 - d)


# ---------------------------------------------------------------------------
# Check 1: ESD Physical Pass-Through Order (`ESD_TVS_BYPASSED`)
# ---------------------------------------------------------------------------

def check_esd_pass_through(bm: BoardModel, spec: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    entries = spec.get("esd_nets", [])
    checked = 0

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        net = str(entry.get("net", "")).strip()
        conn_ref = str(entry.get("connector_ref", "")).strip()
        tvs_ref = str(entry.get("tvs_ref", "")).strip()
        ic_ref = str(entry.get("ic_ref") or entry.get("downstream_ref") or "").strip()
        if not (net and conn_ref and tvs_ref and ic_ref):
            continue
        checked += 1

        net_pads = [p for p in bm.pads if _net_matches(p.net, net)]
        net_segs = [s for s in bm.segments if _net_matches(s.net, net)]
        net_vias = [v for v in bm.vias if _net_matches(v.net, net)]

        conn_pads = [p for p in net_pads if p.ref == conn_ref]
        tvs_pads = [p for p in net_pads if p.ref == tvs_ref]
        ic_pads = [p for p in net_pads if p.ref == ic_ref]

        if not (conn_pads and tvs_pads and ic_pads):
            violations.append(
                {
                    "code": "ESD_TVS_BYPASSED",
                    "net": net,
                    "connector_ref": conn_ref,
                    "tvs_ref": tvs_ref,
                    "ic_ref": ic_ref,
                    "detail": (
                        f"Missing required pads on net '{net}' "
                        f"(connector={len(conn_pads)}, tvs={len(tvs_pads)}, ic={len(ic_pads)})."
                    ),
                }
            )
            continue

        def _is_reachable(subtract_tvs: bool) -> bool:
            # Build layer-wise copper shapes (buffered slightly by 0.005 mm for touch continuity)
            # Nodes: ('seg', idx), ('pad', idx), ('via', idx)
            # When subtract_tvs=True, subtract TVS pad polygons (+0.005 mm) from all non-TVS copper on TVS layers
            # and omit TVS pad nodes completely.
            tvs_cut_by_layer: dict[str, Any] = {}
            if subtract_tvs:
                by_l: dict[str, list[Any]] = defaultdict(list)
                for tp in tvs_pads:
                    for lyr in tp.layers:
                        by_l[lyr].append(tp.geom.buffer(0.005))
                for lyr, geoms in by_l.items():
                    tvs_cut_by_layer[lyr] = unary_union(geoms)

            # Build connected components of physical copper shapes per layer, then link across layers via vias & thru pads
            layer_shapes: dict[str, list[tuple[str, Any]]] = defaultdict(list)

            def _add_clipped(lyr: str, tag: str, geom: Any) -> None:
                g = geom
                if subtract_tvs and lyr in tvs_cut_by_layer:
                    g = g.difference(tvs_cut_by_layer[lyr])
                if g.is_empty:
                    return
                if g.geom_type == "MultiPolygon":
                    for sub in g.geoms:
                        if not sub.is_empty and sub.area > 1e-6:
                            layer_shapes[lyr].append((tag, sub))
                elif g.geom_type == "GeometryCollection":
                    for sub in g.geoms:
                        if not sub.is_empty and getattr(sub, "area", 0.0) > 1e-6:
                            layer_shapes[lyr].append((tag, sub))
                else:
                    layer_shapes[lyr].append((tag, g))

            for idx, p in enumerate(net_pads):
                if subtract_tvs and p.ref == tvs_ref:
                    continue
                tag = f"pad:{idx}"
                for lyr in p.layers:
                    _add_clipped(lyr, tag, p.geom)

            for idx, s in enumerate(net_segs):
                _add_clipped(s.layer, f"seg:{idx}", s.geom)

            for idx, v in enumerate(net_vias):
                tag = f"via:{idx}"
                for lyr in v.layers:
                    _add_clipped(lyr, tag, v.geom)

            # Build adjacency graph over (lyr, shape_idx) + cross-layer links for vias and thru-hole pads
            adj: dict[tuple[str, int], set[tuple[str, int]]] = defaultdict(set)
            tag_nodes: dict[str, list[tuple[str, int]]] = defaultdict(list)
            for lyr, items in layer_shapes.items():
                n_it = len(items)
                for i in range(n_it):
                    node_i = (lyr, i)
                    tag_nodes[items[i][0]].append(node_i)
                for i in range(n_it):
                    gi = items[i][1].buffer(0.002)
                    for j in range(i + 1, n_it):
                        if gi.intersects(items[j][1]):
                            adj[(lyr, i)].add((lyr, j))
                            adj[(lyr, j)].add((lyr, i))

            # Link cross-layer nodes belonging to the same via or thru-hole pad
            for tag, nodes in tag_nodes.items():
                if len(nodes) > 1 and (tag.startswith("via:") or (tag.startswith("pad:") and net_pads[int(tag.split(":")[1])].is_thru)):
                    for a in nodes:
                        for b in nodes:
                            if a != b:
                                adj[a].add(b)

            conn_idxs = {i for i, p in enumerate(net_pads) if p.ref == conn_ref}
            ic_idxs = {i for i, p in enumerate(net_pads) if p.ref == ic_ref}
            starts: list[tuple[str, int]] = []
            goals: set[tuple[str, int]] = set()
            for ci in conn_idxs:
                starts.extend(tag_nodes.get(f"pad:{ci}", []))
            for ii in ic_idxs:
                goals.update(tag_nodes.get(f"pad:{ii}", []))

            if not starts or not goals:
                return False

            seen = set(starts)
            q = deque(starts)
            while q:
                cur = q.popleft()
                if cur in goals:
                    return True
                for nxt in adj.get(cur, ()):
                    if nxt not in seen:
                        seen.add(nxt)
                        q.append(nxt)
            return False

        connected_with_tvs = _is_reachable(subtract_tvs=False)
        still_connected_without_tvs = _is_reachable(subtract_tvs=True)

        if not connected_with_tvs:
            violations.append(
                {
                    "code": "ESD_TVS_BYPASSED",
                    "net": net,
                    "connector_ref": conn_ref,
                    "tvs_ref": tvs_ref,
                    "ic_ref": ic_ref,
                    "detail": f"Net '{net}' has no continuous copper path from {conn_ref} to {ic_ref}.",
                }
            )
        elif still_connected_without_tvs:
            violations.append(
                {
                    "code": "ESD_TVS_BYPASSED",
                    "net": net,
                    "connector_ref": conn_ref,
                    "tvs_ref": tvs_ref,
                    "ic_ref": ic_ref,
                    "detail": (
                        f"Net '{net}' bypasses TVS '{tvs_ref}': removing TVS pad copper still leaves "
                        f"a continuous copper path from '{conn_ref}' to '{ic_ref}' (tee/stub branch before TVS)."
                    ),
                }
            )

    return violations, {"checked_esd_nets": checked, "violations": len(violations)}


# ---------------------------------------------------------------------------
# Check 2: Broadside Crosstalk & Kelvin-vs-SW Projection Overlap
# ---------------------------------------------------------------------------

def _net_full_xy_copper(bm: BoardModel, net_name: str) -> Any:
    geoms: list[Any] = []
    for p in bm.pads:
        if _net_matches(p.net, net_name):
            geoms.append(p.geom)
    for s in bm.segments:
        if _net_matches(s.net, net_name):
            geoms.append(s.geom)
    for v in bm.vias:
        if _net_matches(v.net, net_name):
            geoms.append(v.geom)
    return unary_union(geoms) if geoms else Polygon()


def check_broadside_and_kelvin_sw(
    bm: BoardModel,
    spec: dict[str, Any],
    *,
    max_broadside_mm2: float,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    ref_layers = _detect_reference_layers(bm, spec)
    ref_nets = {
        _norm_net(x).upper()
        for x in spec.get("reference_nets", ["GND", "PGND", "AGND", "DGND", "VSS"])
    }

    # 2A: Sensitive (Kelvin / analog) vs Aggressor (SW / high-dv/dt) full copper XY projection (pads + traces + vias)
    sensitive_nets = [str(x) for x in spec.get("sensitive_nets", [])]
    aggressor_nets = [str(x) for x in spec.get("aggressor_nets", [])]
    if not aggressor_nets and spec.get("switching_nets"):
        aggressor_nets = [
            str(x["net"]) if isinstance(x, dict) else str(x)
            for x in spec.get("switching_nets", [])
        ]

    sens_geoms = {n: _net_full_xy_copper(bm, n) for n in sensitive_nets}
    agg_geoms = {n: _net_full_xy_copper(bm, n) for n in aggressor_nets}
    kelvin_pairs_checked = 0
    for sn, sg in sens_geoms.items():
        if sg.is_empty:
            continue
        for an, ag in agg_geoms.items():
            if ag.is_empty or _net_matches(sn, an):
                continue
            kelvin_pairs_checked += 1
            inter = sg.intersection(ag)
            area = float(inter.area) if not inter.is_empty else 0.0
            if area > max_broadside_mm2:
                bx1, by1, bx2, by2 = inter.bounds
                violations.append(
                    {
                        "code": "KELVIN_SW_PROJECTION_OVERLAP",
                        "sensitive_net": sn,
                        "aggressor_net": an,
                        "overlap_area_mm2": round(area, 6),
                        "limit_mm2": max_broadside_mm2,
                        "bbox_mm": [round(bx1, 3), round(by1, 3), round(bx2, 3), round(by2, 3)],
                        "detail": (
                            f"Sensitive net '{sn}' overlaps aggressor net '{an}' in XY copper projection "
                            f"(pads+traces) by {area:.4f} mm^2 (> {max_broadside_mm2:.4f} mm^2)."
                        ),
                    }
                )

    # 2B: Unshielded adjacent-layer broadside parallel crosstalk (auto-detects adjacent signal layers without GND between)
    if "broadside_layer_pairs" in spec and isinstance(spec["broadside_layer_pairs"], list):
        adj_pairs = [(str(a), str(b)) for a, b in spec["broadside_layer_pairs"]]
    else:
        adj_pairs = []
        for l_a, l_b in zip(bm.copper_layers[:-1], bm.copper_layers[1:]):
            if l_a not in ref_layers and l_b not in ref_layers:
                adj_pairs.append((l_a, l_b))

    # Build diff-pair mate set so intentional broadside-coupled diff pairs (if ever declared) aren't false positives
    diff_mates: set[tuple[str, str]] = set()
    for dp in spec.get("diff_pairs", []):
        if isinstance(dp, dict) and dp.get("p") and dp.get("n"):
            p_n, n_n = _norm_net(str(dp["p"])), _norm_net(str(dp["n"]))
            diff_mates.add((p_n, n_n))
            diff_mates.add((n_n, p_n))

    segs_by_layer: dict[str, list[SegmentObj]] = defaultdict(list)
    for s in bm.segments:
        if s.net and _norm_net(s.net).upper() not in ref_nets:
            segs_by_layer[s.layer].append(s)

    broadside_hits = 0
    for l_a, l_b in adj_pairs:
        sa_list = segs_by_layer.get(l_a, [])
        sb_list = segs_by_layer.get(l_b, [])
        pair_overlap: dict[tuple[str, str], float] = defaultdict(float)
        for sa in sa_list:
            for sb in sb_list:
                if _net_matches(sa.net, sb.net):
                    continue
                if (_norm_net(sa.net), _norm_net(sb.net)) in diff_mates:
                    continue
                # Only count parallel / near-parallel broadside runs (ignore 90-deg orthogonal crossings!)
                if _angle_diff_deg(sa.angle_deg, sb.angle_deg) > 20.0:
                    continue
                if not sa.geom.intersects(sb.geom):
                    continue
                area = float(sa.geom.intersection(sb.geom).area)
                if area > 1e-6:
                    key = tuple(sorted((sa.net, sb.net)))
                    pair_overlap[key] += area
        for (na, nb), total_area in sorted(pair_overlap.items()):
            if total_area > max_broadside_mm2:
                broadside_hits += 1
                violations.append(
                    {
                        "code": "BROADSIDE_CROSSTALK_OVERLAP",
                        "layers": [l_a, l_b],
                        "nets": [na, nb],
                        "parallel_overlap_area_mm2": round(total_area, 6),
                        "limit_mm2": max_broadside_mm2,
                        "detail": (
                            f"Unshielded adjacent signal layers {l_a}/{l_b} have parallel broadside overlap "
                            f"between '{na}' and '{nb}' of {total_area:.4f} mm^2 (> {max_broadside_mm2:.4f} mm^2)."
                        ),
                    }
                )

    return violations, {
        "reference_layers_detected": sorted(ref_layers),
        "unshielded_adjacent_layer_pairs": adj_pairs,
        "kelvin_sw_pairs_checked": kelvin_pairs_checked,
        "broadside_violations": broadside_hits,
    }


# ---------------------------------------------------------------------------
# Check 3: Differential Pair Same-Layer, Coupling Ratio & Length Skew
# ---------------------------------------------------------------------------

def _calc_diff_coupling_ratio(
    segs_p: list[SegmentObj],
    segs_n: list[SegmentObj],
    target_gap_mm: float | None,
) -> float:
    len_p = sum(s.length for s in segs_p)
    len_n = sum(s.length for s in segs_n)
    denom = min(len_p, len_n)
    if denom <= 1e-6:
        return 0.0

    n_by_layer: dict[str, list[SegmentObj]] = defaultdict(list)
    for sn in segs_n:
        n_by_layer[sn.layer].append(sn)

    coupled_len = 0.0
    step_mm = 0.15
    for sp in segs_p:
        mates = n_by_layer.get(sp.layer, [])
        if not mates:
            continue
        n_steps = max(1, int(math.ceil(sp.length / step_mm)))
        ds = sp.length / n_steps
        for k in range(n_steps):
            frac = (k + 0.5) / n_steps
            pt = sp.line.interpolate(frac, normalized=True)
            is_coupled = False
            for sn in mates:
                if _angle_diff_deg(sp.angle_deg, sn.angle_deg) > 15.0:
                    continue
                c2c = pt.distance(sn.line)
                edge_gap = c2c - 0.5 * (sp.width + sn.width)
                max_gap = (target_gap_mm * 1.5) if target_gap_mm else max(0.50, 2.5 * max(sp.width, sn.width))
                if edge_gap <= max_gap:
                    is_coupled = True
                    break
            if is_coupled:
                coupled_len += ds
    return min(1.0, coupled_len / denom)


def check_diff_pairs(
    bm: BoardModel,
    spec: dict[str, Any],
    *,
    min_diff_coupling: float,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    ref_layers = _detect_reference_layers(bm, spec)
    pairs = spec.get("diff_pairs", [])
    summaries: list[dict[str, Any]] = []

    for dp in pairs:
        if not isinstance(dp, dict):
            continue
        p_net = str(dp.get("p", "")).strip()
        n_net = str(dp.get("n", "")).strip()
        if not (p_net and n_net):
            continue
        max_skew = float(dp.get("max_skew_mm", 0.50))
        target_gap = float(dp["target_gap_mm"]) if dp.get("target_gap_mm") is not None else None
        min_cpl = float(dp.get("min_coupling", min_diff_coupling))

        segs_p = [s for s in bm.segments if _net_matches(s.net, p_net)]
        segs_n = [s for s in bm.segments if _net_matches(s.net, n_net)]
        lyrs_p = sorted({s.layer for s in segs_p})
        lyrs_n = sorted({s.layer for s in segs_n})
        len_p = sum(s.length for s in segs_p)
        len_n = sum(s.length for s in segs_n)
        skew = abs(len_p - len_n)
        coupling = _calc_diff_coupling_ratio(segs_p, segs_n, target_gap)

        summaries.append(
            {
                "p": p_net,
                "n": n_net,
                "layers_p": lyrs_p,
                "layers_n": lyrs_n,
                "length_p_mm": round(len_p, 3),
                "length_n_mm": round(len_n, 3),
                "skew_mm": round(skew, 3),
                "coupling_ratio": round(coupling, 4),
            }
        )

        # 3A: Layer split or reference-plane intrusion
        intruded = sorted((set(lyrs_p) | set(lyrs_n)) & ref_layers)
        if lyrs_p != lyrs_n or intruded:
            violations.append(
                {
                    "code": "DIFF_PAIR_SPLIT_LAYER",
                    "p": p_net,
                    "n": n_net,
                    "layers_p": lyrs_p,
                    "layers_n": lyrs_n,
                    "reference_plane_intrusion": intruded,
                    "detail": (
                        f"Diff pair ({p_net}, {n_net}) split across layers ({lyrs_p} vs {lyrs_n}) "
                        f"or intruded onto reference plane(s) {intruded}."
                    ),
                }
            )

        # 3B: Coupling ratio
        if coupling < min_cpl:
            violations.append(
                {
                    "code": "DIFF_PAIR_LOW_COUPLING",
                    "p": p_net,
                    "n": n_net,
                    "coupling_ratio": round(coupling, 4),
                    "min_required": min_cpl,
                    "detail": (
                        f"Diff pair ({p_net}, {n_net}) parallel coupling ratio {coupling:.3f} "
                        f"< required minimum {min_cpl:.3f}."
                    ),
                }
            )

        # 3C: Length skew
        if skew > max_skew:
            violations.append(
                {
                    "code": "DIFF_PAIR_SKEW",
                    "p": p_net,
                    "n": n_net,
                    "length_p_mm": round(len_p, 3),
                    "length_n_mm": round(len_n, 3),
                    "skew_mm": round(skew, 3),
                    "max_skew_mm": max_skew,
                    "detail": (
                        f"Diff pair ({p_net}, {n_net}) length skew {skew:.3f} mm "
                        f"> limit {max_skew:.3f} mm."
                    ),
                }
            )

    return violations, {"checked_diff_pairs": len(summaries), "pairs": summaries}


# ---------------------------------------------------------------------------
# Check 4: SW Node Antenna Length & High-Speed Stitch Via Distance
# ---------------------------------------------------------------------------

def check_sw_and_stitch_vias(
    bm: BoardModel,
    spec: dict[str, Any],
    *,
    max_sw_len_mm: float,
    max_stitch_mm: float,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    violations: list[dict[str, Any]] = []

    # 4A: Switching node total trace length / area
    sw_entries = spec.get("switching_nets", [])
    sw_summaries: list[dict[str, Any]] = []
    for item in sw_entries:
        if isinstance(item, dict):
            net = str(item.get("net", "")).strip()
            lim_len = float(item.get("max_len_mm", max_sw_len_mm))
            lim_area = float(item["max_area_mm2"]) if item.get("max_area_mm2") is not None else None
        else:
            net = str(item).strip()
            lim_len = max_sw_len_mm
            lim_area = None
        if not net:
            continue
        segs = [s for s in bm.segments if _net_matches(s.net, net)]
        total_len = sum(s.length for s in segs)
        cu_union = unary_union([s.geom for s in segs]) if segs else Polygon()
        trace_area = float(cu_union.area) if not cu_union.is_empty else 0.0
        sw_summaries.append(
            {"net": net, "trace_length_mm": round(total_len, 3), "trace_area_mm2": round(trace_area, 3)}
        )
        if total_len > lim_len or (lim_area is not None and trace_area > lim_area):
            violations.append(
                {
                    "code": "SW_NODE_TOO_LONG",
                    "net": net,
                    "trace_length_mm": round(total_len, 3),
                    "max_len_mm": lim_len,
                    "trace_area_mm2": round(trace_area, 3),
                    "max_area_mm2": lim_area,
                    "detail": (
                        f"Switching node '{net}' routed length {total_len:.2f} mm (limit {lim_len:.2f} mm) / "
                        f"area {trace_area:.2f} mm^2 exceeds antenna limit."
                    ),
                }
            )

    # 4B: High-speed signal via -> nearest reference (GND) via distance
    hs_nets: list[str] = [str(x) for x in spec.get("high_speed_nets", []) if str(x).strip()]
    for dp in spec.get("diff_pairs", []):
        if isinstance(dp, dict):
            for k in ("p", "n"):
                v = str(dp.get(k, "")).strip()
                if v and v not in hs_nets:
                    hs_nets.append(v)

    ref_nets = {
        _norm_net(x).upper()
        for x in spec.get("reference_nets", ["GND", "PGND", "AGND", "DGND", "VSS"])
    }
    ref_vias = [v for v in bm.vias if _norm_net(v.net).upper() in ref_nets]
    vias_checked = 0
    for net in hs_nets:
        sig_vias = [v for v in bm.vias if _net_matches(v.net, net)]
        for sv in sig_vias:
            vias_checked += 1
            if not ref_vias:
                violations.append(
                    {
                        "code": "MISSING_STITCH_VIA",
                        "net": net,
                        "via_at": [round(sv.x, 3), round(sv.y, 3)],
                        "nearest_ref_via_mm": None,
                        "max_stitch_mm": max_stitch_mm,
                        "detail": f"High-speed via on '{net}' at ({sv.x:.2f}, {sv.y:.2f}) has 0 reference-net vias on board.",
                    }
                )
                continue
            min_d = min(math.hypot(sv.x - rv.x, sv.y - rv.y) for rv in ref_vias)
            if min_d > max_stitch_mm:
                violations.append(
                    {
                        "code": "MISSING_STITCH_VIA",
                        "net": net,
                        "via_at": [round(sv.x, 3), round(sv.y, 3)],
                        "nearest_ref_via_mm": round(min_d, 3),
                        "max_stitch_mm": max_stitch_mm,
                        "detail": (
                            f"High-speed via on '{net}' at ({sv.x:.2f}, {sv.y:.2f}) is {min_d:.2f} mm from "
                            f"nearest reference via (> {max_stitch_mm:.2f} mm limit)."
                        ),
                    }
                )

    return violations, {
        "switching_nets_checked": len(sw_summaries),
        "switching_nets": sw_summaries,
        "high_speed_vias_checked": vias_checked,
        "reference_vias_available": len(ref_vias),
    }


# ---------------------------------------------------------------------------
# Check 5: Analog Rail Digital Leakage & High-Speed ESD Capacitance
# ---------------------------------------------------------------------------

def _index_parts_lock(parts_lock: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    by_ref: dict[str, dict[str, Any]] = {}
    if not isinstance(parts_lock, dict):
        return by_ref
    parts = parts_lock.get("parts") or parts_lock.get("components") or []
    if isinstance(parts, dict):
        for ref, info in parts.items():
            if isinstance(info, dict):
                by_ref[str(ref)] = info
    elif isinstance(parts, list):
        for info in parts:
            if not isinstance(info, dict):
                continue
            refs = info.get("refs") or info.get("designators") or ([info["ref"]] if info.get("ref") else [])
            for r in refs:
                by_ref[str(r)] = info
    return by_ref


def _is_passive_ref(ref: str) -> bool:
    u = ref.upper()
    return any(u.startswith(p) and (len(u) == len(p) or u[len(p)].isdigit()) for p in ("C", "R", "L", "FB", "TP", "J", "H"))


def _is_digital_aggressor(ref: str, spec: dict[str, Any], lock_by_ref: dict[str, dict[str, Any]], fp_val: str) -> tuple[bool, str]:
    explicit_dig = {str(x) for x in spec.get("digital_aggressor_refs", [])}
    if ref in explicit_dig:
        return True, "declared in spec.digital_aggressor_refs"
    allowed_analog = {str(x) for x in spec.get("allowed_analog_refs", [])}
    if allowed_analog:
        if ref not in allowed_analog and not _is_passive_ref(ref):
            return True, "active component not in spec.allowed_analog_refs"
    info = lock_by_ref.get(ref, {})
    domain = str(info.get("domain", "")).lower()
    role = str(info.get("role", "")).lower()
    if info.get("is_digital_aggressor") is True:
        return True, "parts.lock is_digital_aggressor=true"
    if domain in ("digital", "switching", "clock", "digital_clock", "power_switching"):
        return True, f"parts.lock domain={domain!r}"
    if any(k in role for k in ("clock", "oscillator", "switching", "buck", "digital_core", "mcu_digital")):
        return True, f"parts.lock role={role!r}"
    # Fallback generic value check only for obvious clock oscillator / switching keywords on non-passive refs
    if not _is_passive_ref(ref):
        v_low = fp_val.lower()
        if any(k in v_low for k in ("oscillator", "clk_gen", "clock_buf")):
            return True, f"footprint value={fp_val!r}"
    return False, ""


def check_analog_and_esd_cap(
    bm: BoardModel,
    spec: dict[str, Any],
    parts_lock: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    lock_by_ref = _index_parts_lock(parts_lock)

    # 5A: Analog power rail digital leakage
    analog_rails = [str(x) for x in spec.get("analog_rails", []) if str(x).strip()]
    analog_checked = 0
    for rail in analog_rails:
        analog_checked += 1
        connected_refs = sorted({p.ref for p in bm.pads if p.ref and _net_matches(p.net, rail)})
        for ref in connected_refs:
            is_bad, reason = _is_digital_aggressor(ref, spec, lock_by_ref, bm.fp_values.get(ref, ""))
            if is_bad:
                violations.append(
                    {
                        "code": "AVDD_DIGITAL_LEAKAGE",
                        "analog_rail": rail,
                        "component_ref": ref,
                        "reason": reason,
                        "detail": (
                            f"Digital/clock/switching component '{ref}' is directly connected to "
                            f"analog rail '{rail}' ({reason})."
                        ),
                    }
                )

    # 5B: High-speed ESD parasitic capacitance check
    default_max_pf = spec.get("max_esd_pf")
    esd_checks: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, float]] = set()

    # From spec.esd_components
    for item in spec.get("esd_components", []):
        if isinstance(item, dict) and item.get("ref"):
            ref = str(item["ref"])
            cap_pf = item.get("capacitance_pf")
            lim_pf = item.get("max_esd_pf", default_max_pf)
            if cap_pf is None and ref in lock_by_ref:
                cap_pf = (
                    lock_by_ref[ref].get("capacitance_pf")
                    or lock_by_ref[ref].get("junction_capacitance_pf")
                    or lock_by_ref[ref].get("esd_capacitance_pf")
                )
            if cap_pf is not None and lim_pf is not None:
                esd_checks.append({"ref": ref, "capacitance_pf": float(cap_pf), "max_esd_pf": float(lim_pf)})
                seen_pairs.add((ref, float(lim_pf)))

    # From spec.esd_nets (if tvs_ref has capacitance_pf in spec or parts.lock)
    for item in spec.get("esd_nets", []):
        if isinstance(item, dict) and item.get("tvs_ref"):
            ref = str(item["tvs_ref"])
            lim_pf = item.get("max_esd_pf", default_max_pf)
            if lim_pf is None:
                continue
            lim_pf_f = float(lim_pf)
            if (ref, lim_pf_f) in seen_pairs:
                continue
            cap_pf = item.get("capacitance_pf")
            if cap_pf is None and ref in lock_by_ref:
                cap_pf = (
                    lock_by_ref[ref].get("capacitance_pf")
                    or lock_by_ref[ref].get("junction_capacitance_pf")
                    or lock_by_ref[ref].get("esd_capacitance_pf")
                )
            if cap_pf is not None:
                esd_checks.append({"ref": ref, "capacitance_pf": float(cap_pf), "max_esd_pf": lim_pf_f})
                seen_pairs.add((ref, lim_pf_f))

    for chk in esd_checks:
        if chk["capacitance_pf"] > chk["max_esd_pf"]:
            violations.append(
                {
                    "code": "ESD_CAPACITANCE_EXCEEDED",
                    "component_ref": chk["ref"],
                    "capacitance_pf": chk["capacitance_pf"],
                    "max_esd_pf": chk["max_esd_pf"],
                    "detail": (
                        f"High-speed ESD device '{chk['ref']}' parasitic capacitance "
                        f"{chk['capacitance_pf']} pF > limit {chk['max_esd_pf']} pF."
                    ),
                }
            )

    return violations, {
        "analog_rails_checked": analog_checked,
        "esd_capacitance_checked": len(esd_checks),
    }


def evaluate_board(
    pcb_path: Path,
    *,
    spec: dict[str, Any] | None = None,
    parts_lock: dict[str, Any] | None = None,
    max_sw_len_mm: float = 15.0,
    max_stitch_mm: float = 2.0,
    min_diff_coupling: float = 0.50,
    max_broadside_mm2: float = 0.05,
) -> tuple[int, dict[str, Any]]:
    if not pcb_path.exists():
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "error": f"PCB file not found: {pcb_path}",
        }
    try:
        bm = parse_board(pcb_path)
    except Exception as exc:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "error": f"Failed to parse .kicad_pcb: {exc}",
        }

    cfg = spec if isinstance(spec, dict) else {}
    v1, s1 = check_esd_pass_through(bm, cfg)
    v2, s2 = check_broadside_and_kelvin_sw(bm, cfg, max_broadside_mm2=max_broadside_mm2)
    v3, s3 = check_diff_pairs(bm, cfg, min_diff_coupling=min_diff_coupling)
    v4, s4 = check_sw_and_stitch_vias(bm, cfg, max_sw_len_mm=max_sw_len_mm, max_stitch_mm=max_stitch_mm)
    v5, s5 = check_analog_and_esd_cap(bm, cfg, parts_lock)

    all_v = v1 + v2 + v3 + v4 + v5
    rc = EXIT_DESIGN_VIOLATION if all_v else EXIT_PASS
    return rc, {
        "status": "DESIGN_VIOLATION" if all_v else "PASS",
        "exit_code": rc,
        "pcb": str(pcb_path),
        "copper_layers": bm.copper_layers,
        "violation_count": len(all_v),
        "violations": all_v,
        "checks": {
            "esd_pass_through": s1,
            "broadside_and_kelvin_sw": s2,
            "diff_pairs": s3,
            "sw_and_stitch_vias": s4,
            "analog_and_esd_cap": s5,
        },
    }


# ---------------------------------------------------------------------------
# Built-in Self-Tests (PASS + Defect-Injection FAIL for all 5 EMC/SI gates)
# ---------------------------------------------------------------------------

def _fp_block(ref: str, val: str, x: float, y: float, pads: list[tuple[str, float, float, float, float, str]]) -> str:
    pad_lines = []
    for pnum, px, py, sx, sy, net in pads:
        pad_lines.append(
            f'    (pad "{pnum}" smd rect (at {px} {py}) (size {sx} {sy}) (layers "F.Cu" "F.Paste" "F.Mask") (net "{net}"))'
        )
    return (
        f'  (footprint "Generic:FP" (layer "F.Cu") (at {x} {y})\n'
        f'    (property "Reference" "{ref}")\n'
        f'    (property "Value" "{val}")\n'
        + "\n".join(pad_lines)
        + "\n  )\n"
    )


def _build_synthetic_pcb(
    *,
    esd_bypass: bool = False,
    broadside_parallel: bool = False,
    kelvin_sw_overlap: bool = False,
    diff_split_layer: bool = False,
    diff_low_coupling: bool = False,
    diff_skew: bool = False,
    sw_too_long: bool = False,
    missing_stitch: bool = False,
    digital_on_avdd: bool = False,
) -> str:
    # 4-layer board: F.Cu (signal), In1.Cu (power/GND), In2.Cu (signal), B.Cu (signal)
    # Note In2.Cu & B.Cu are adjacent signal layers with NO GND plane between them!
    parts: list[str] = [
        '(kicad_pcb (version 20241229) (generator "pcbnew")\n',
        '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" signal) (31 "B.Cu" signal))\n',
        '  (gr_rect (start 0 0) (end 60 40) (layer "Edge.Cuts"))\n',
        '  (zone (net_name "GND") (layer "In1.Cu") (polygon (pts (xy 0 0) (xy 60 0) (xy 60 40) (xy 0 40)))'
        '    (filled_polygon (layer "In1.Cu") (pts (xy 0 0) (xy 60 0) (xy 60 40) (xy 0 40))))\n',
    ]

    # 1. ESD chain: J1(10,10) -> D1(15,10) -> U1(22,10) on net "IO_ESD"
    parts.append(_fp_block("J1", "CONN", 10, 10, [("1", 0, 0, 1.0, 1.0, "IO_ESD")]))
    parts.append(_fp_block("D1", "TVS", 15, 10, [("1", 0, 0, 1.0, 1.0, "IO_ESD"), ("2", 0, 2, 1.0, 1.0, "GND")]))
    parts.append(_fp_block("U1", "IC_HOST", 22, 10, [("1", 0, 0, 1.0, 1.0, "IO_ESD")]))
    if not esd_bypass:
        parts.append('  (segment (start 10 10) (end 15 10) (width 0.25) (layer "F.Cu") (net "IO_ESD"))\n')
        parts.append('  (segment (start 15 10) (end 22 10) (width 0.25) (layer "F.Cu") (net "IO_ESD"))\n')
    else:
        # Tee branch at x=12 goes around D1 directly to U1, stub goes up to D1 -> bypass!
        parts.append('  (segment (start 10 10) (end 12 10) (width 0.25) (layer "F.Cu") (net "IO_ESD"))\n')
        parts.append('  (segment (start 12 10) (end 15 10) (width 0.25) (layer "F.Cu") (net "IO_ESD"))\n')
        parts.append('  (segment (start 12 10) (end 12 7) (width 0.25) (layer "F.Cu") (net "IO_ESD"))\n')
        parts.append('  (segment (start 12 7) (end 22 7) (width 0.25) (layer "F.Cu") (net "IO_ESD"))\n')
        parts.append('  (segment (start 22 7) (end 22 10) (width 0.25) (layer "F.Cu") (net "IO_ESD"))\n')

    # 2. SW node + Kelvin sensitive net
    parts.append(_fp_block("L1", "IND", 40, 10, [("1", 0, 0, 3.0, 3.0, "SW_NODE")]))
    sw_end_x = 58.0 if sw_too_long else 46.0
    parts.append(f'  (segment (start 40 10) (end {sw_end_x} 10) (width 0.6) (layer "F.Cu") (net "SW_NODE"))\n')
    if kelvin_sw_overlap:
        # Route KELVIN_S directly underneath L1.1 pad on In2.Cu -> XY pad-to-trace projection overlap!
        parts.append('  (segment (start 38 10) (end 42 10) (width 0.2) (layer "In2.Cu") (net "KELVIN_S"))\n')
    else:
        parts.append('  (segment (start 38 16) (end 42 16) (width 0.2) (layer "In2.Cu") (net "KELVIN_S"))\n')

    # 2B. Unshielded adjacent signal layers In2.Cu & B.Cu broadside parallel vs orthogonal
    parts.append('  (segment (start 5 30) (end 15 30) (width 0.2) (layer "In2.Cu") (net "SIG_X"))\n')
    if broadside_parallel:
        parts.append('  (segment (start 5 30) (end 15 30) (width 0.2) (layer "B.Cu") (net "SIG_Y"))\n')
    else:
        # Orthogonal 90-degree crossing -> zero parallel broadside violation!
        parts.append('  (segment (start 10 25) (end 10 35) (width 0.2) (layer "B.Cu") (net "SIG_Y"))\n')

    # 3. Diff pair (DP_P, DP_N)
    dp_n_layer = "B.Cu" if diff_split_layer else "F.Cu"
    dp_n_y = 24.0 if diff_low_coupling else 20.5  # width=0.25 -> gap=0.25 mm when y=20.5 vs 3.75 mm when y=24.0
    dp_n_end_x = 34.0 if diff_skew else 30.0
    parts.append('  (segment (start 20 20) (end 30 20) (width 0.25) (layer "F.Cu") (net "DP_P"))\n')
    parts.append(f'  (segment (start 20 {dp_n_y}) (end {dp_n_end_x} {dp_n_y}) (width 0.25) (layer "{dp_n_layer}") (net "DP_N"))\n')

    # 4. High-speed signal via & GND stitch via
    parts.append('  (via (at 30 20) (size 0.5) (drill 0.25) (layers "F.Cu" "B.Cu") (net "DP_P"))\n')
    gnd_via_x = 36.0 if missing_stitch else 31.0  # 6.0 mm (>2.0) vs 1.0 mm (<=2.0)
    parts.append(f'  (via (at {gnd_via_x} 20) (size 0.5) (drill 0.25) (layers "F.Cu" "B.Cu") (net "GND"))\n')

    # 5. Analog rail AVDD + analog amp U2 + optional digital clock IC U3
    parts.append(_fp_block("U2", "AFE_AMP", 50, 30, [("1", 0, 0, 0.8, 0.8, "AVDD")]))
    u3_pwr = "AVDD" if digital_on_avdd else "DVDD"
    parts.append(_fp_block("U3", "CLK_GEN", 55, 30, [("1", 0, 0, 0.8, 0.8, u3_pwr)]))

    parts.append(")\n")
    return "".join(parts)


def run_self_test() -> tuple[int, dict[str, Any]]:
    base_spec: dict[str, Any] = {
        "esd_nets": [{"net": "IO_ESD", "connector_ref": "J1", "tvs_ref": "D1", "ic_ref": "U1", "max_esd_pf": 3.0}],
        "sensitive_nets": ["KELVIN_S"],
        "aggressor_nets": ["SW_NODE"],
        "switching_nets": ["SW_NODE"],
        "diff_pairs": [{"p": "DP_P", "n": "DP_N", "max_skew_mm": 0.5, "target_gap_mm": 0.25}],
        "high_speed_nets": ["DP_P"],
        "analog_rails": ["AVDD"],
        "digital_aggressor_refs": ["U3"],
    }
    clean_lock = {"parts": [{"ref": "D1", "capacitance_pf": 1.2}, {"ref": "U3", "domain": "digital"}]}
    bad_cap_lock = {"parts": [{"ref": "D1", "capacitance_pf": 15.0}, {"ref": "U3", "domain": "digital"}]}

    cases: list[tuple[str, dict[str, bool], dict[str, Any], int, set[str]]] = [
        ("clean_board_all_5_pass", {}, clean_lock, EXIT_PASS, set()),
        ("inject_esd_tvs_bypass", {"esd_bypass": True}, clean_lock, EXIT_DESIGN_VIOLATION, {"ESD_TVS_BYPASSED"}),
        ("inject_broadside_parallel", {"broadside_parallel": True}, clean_lock, EXIT_DESIGN_VIOLATION, {"BROADSIDE_CROSSTALK_OVERLAP"}),
        ("inject_kelvin_sw_pad_overlap", {"kelvin_sw_overlap": True}, clean_lock, EXIT_DESIGN_VIOLATION, {"KELVIN_SW_PROJECTION_OVERLAP"}),
        ("inject_diff_split_and_coupling", {"diff_split_layer": True}, clean_lock, EXIT_DESIGN_VIOLATION, {"DIFF_PAIR_SPLIT_LAYER", "DIFF_PAIR_LOW_COUPLING"}),
        ("inject_diff_low_coupling", {"diff_low_coupling": True}, clean_lock, EXIT_DESIGN_VIOLATION, {"DIFF_PAIR_LOW_COUPLING"}),
        ("inject_diff_skew", {"diff_skew": True}, clean_lock, EXIT_DESIGN_VIOLATION, {"DIFF_PAIR_SKEW"}),
        ("inject_sw_too_long", {"sw_too_long": True}, clean_lock, EXIT_DESIGN_VIOLATION, {"SW_NODE_TOO_LONG"}),
        ("inject_missing_stitch_via", {"missing_stitch": True}, clean_lock, EXIT_DESIGN_VIOLATION, {"MISSING_STITCH_VIA"}),
        ("inject_avdd_digital_leakage", {"digital_on_avdd": True}, clean_lock, EXIT_DESIGN_VIOLATION, {"AVDD_DIGITAL_LEAKAGE"}),
        ("inject_esd_cap_exceeded", {}, bad_cap_lock, EXIT_DESIGN_VIOLATION, {"ESD_CAPACITANCE_EXCEEDED"}),
    ]

    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="emc_si_selftest_") as td_str:
        td = Path(td_str)
        for name, pcb_kwargs, lock_data, expected_rc, expected_codes in cases:
            p_path = td / f"{name}.kicad_pcb"
            p_path.write_text(_build_synthetic_pcb(**pcb_kwargs), encoding="utf-8")
            rc, rep = evaluate_board(p_path, spec=base_spec, parts_lock=lock_data)
            got_codes = {v["code"] for v in rep.get("violations", [])}
            passed = (rc == expected_rc) and (expected_codes == got_codes)
            results.append(
                {
                    "name": name,
                    "passed": passed,
                    "rc": rc,
                    "expected_rc": expected_rc,
                    "got_codes": sorted(got_codes),
                    "expected_codes": sorted(expected_codes),
                }
            )

    all_passed = all(r["passed"] for r in results)
    return (EXIT_PASS if all_passed else EXIT_DESIGN_VIOLATION), {
        "status": "PASS" if all_passed else "FAIL",
        "self_test": True,
        "tests_passed": sum(1 for r in results if r["passed"]),
        "tests_total": len(results),
        "tests": results,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Mechanical 5-pillar EMC/EMI/SI verification gate for KiCad 9/10 .kicad_pcb boards (v5.0.0)."
    )
    p.add_argument("--pcb", type=Path, help="Path to .kicad_pcb file")
    p.add_argument("--spec", type=Path, help="Optional path to emc_spec.json")
    p.add_argument("--parts-lock", type=Path, help="Optional path to parts.lock.json")
    p.add_argument("--max-sw-len-mm", type=float, default=15.0, help="Max switching-node routed length mm (default: 15.0)")
    p.add_argument("--max-stitch-mm", type=float, default=2.0, help="Max high-speed via to GND stitch via distance mm (default: 2.0)")
    p.add_argument("--min-diff-coupling", type=float, default=0.50, help="Minimum diff-pair parallel coupling ratio (default: 0.50)")
    p.add_argument("--max-broadside-mm2", type=float, default=0.05, help="Max broadside / Kelvin-SW overlap area mm^2 (default: 0.05)")
    p.add_argument("--self-test", action="store_true", help="Run built-in 5-pillar PASS/FAIL self-tests and exit")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.self_test:
        rc, report = run_self_test()
        print(json.dumps(report, indent=2))
        return rc

    if not args.pcb:
        print(
            json.dumps(
                {
                    "status": "VALIDATION_INCOMPLETE",
                    "exit_code": EXIT_VALIDATION_INCOMPLETE,
                    "error": "--pcb is required unless --self-test is set",
                },
                indent=2,
            )
        )
        return EXIT_VALIDATION_INCOMPLETE

    spec_data: dict[str, Any] | None = None
    if args.spec:
        if not args.spec.exists():
            print(
                json.dumps(
                    {
                        "status": "VALIDATION_INCOMPLETE",
                        "exit_code": EXIT_VALIDATION_INCOMPLETE,
                        "error": f"EMC spec file not found: {args.spec}",
                    },
                    indent=2,
                )
            )
            return EXIT_VALIDATION_INCOMPLETE
        try:
            spec_data = json.loads(args.spec.read_text(encoding="utf-8"))
        except Exception as exc:
            print(
                json.dumps(
                    {
                        "status": "VALIDATION_INCOMPLETE",
                        "exit_code": EXIT_VALIDATION_INCOMPLETE,
                        "error": f"Invalid JSON in --spec {args.spec}: {exc}",
                    },
                    indent=2,
                )
            )
            return EXIT_VALIDATION_INCOMPLETE

    lock_data: dict[str, Any] | None = None
    if args.parts_lock:
        if not args.parts_lock.exists():
            print(
                json.dumps(
                    {
                        "status": "VALIDATION_INCOMPLETE",
                        "exit_code": EXIT_VALIDATION_INCOMPLETE,
                        "error": f"Parts lock file not found: {args.parts_lock}",
                    },
                    indent=2,
                )
            )
            return EXIT_VALIDATION_INCOMPLETE
        try:
            lock_data = json.loads(args.parts_lock.read_text(encoding="utf-8"))
        except Exception as exc:
            print(
                json.dumps(
                    {
                        "status": "VALIDATION_INCOMPLETE",
                        "exit_code": EXIT_VALIDATION_INCOMPLETE,
                        "error": f"Invalid JSON in --parts-lock {args.parts_lock}: {exc}",
                    },
                    indent=2,
                )
            )
            return EXIT_VALIDATION_INCOMPLETE

    rc, report = evaluate_board(
        args.pcb,
        spec=spec_data,
        parts_lock=lock_data,
        max_sw_len_mm=args.max_sw_len_mm,
        max_stitch_mm=args.max_stitch_mm,
        min_diff_coupling=args.min_diff_coupling,
        max_broadside_mm2=args.max_broadside_mm2,
    )
    print(json.dumps(report, indent=2))
    return rc


if __name__ == "__main__":
    sys.exit(main())

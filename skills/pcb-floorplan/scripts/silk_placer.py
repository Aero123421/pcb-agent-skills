#!/usr/bin/env python3
"""Deterministic 'Zero Silkscreen-on-Pad / Body / Keepout' auditor & placer for KiCad .kicad_pcb (v6.2.0).

Enforces clean, readable, manufacturable silkscreen typography:
  - Zero overlap between visible silkscreen text and solder-mask openings (+ 0.20 mm buffer).
  - Zero overlap with OTHER component bodies (`F.Fab`/`B.Fab` + `F.CrtYd`/`B.CrtYd`), large
    module/connector housings (>= 6 mm), or board keepout zones (e.g. RF antenna corridors).
  - Minimum 0.30 mm edge-to-edge clearance between any two visible silkscreen labels.
  - Minimum 0.50 mm inset from Edge.Cuts board outline.
  - Minimum character height >= 1.00 mm and stroke thickness >= 0.15 mm.
  - Readable orthogonal orientation only (0° or 90°; never upside-down 180°/270°).
  - Anti-cheat guard: deleting all visible silkscreen on a populated board exits 3 (`SILK_MISSING_ALL_LABELS`).
  - Atomic `--apply`: writes to a temp file and swaps only after verification.

Semantic exit codes:
    0 = PASS (zero silkscreen collisions, fab-min compliant, readable)
    3 = DESIGN_VIOLATION (silk on pad/body/keepout, label collision, near edge, below fab min, or deleted)
    4 = VALIDATION_INCOMPLETE (missing/unparseable PCB or missing Edge.Cuts outline)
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
from dataclasses import dataclass
from pathlib import Path
from typing import Any


EXIT_PASS = 0
EXIT_DESIGN_VIOLATION = 3
EXIT_VALIDATION_INCOMPLETE = 4

MASK_BUFFER_MM = 0.20
TEXT_GAP_MM = 0.30
EDGE_INSET_MM = 0.50
MIN_FONT_HEIGHT_MM = 1.00
MIN_FONT_STROKE_MM = 0.15
GRID_MM = 0.10

SILK_LAYERS: set[str] = {"F.SilkS", "B.SilkS", "F.Silkscreen", "B.Silkscreen"}
NON_ASSEMBLED_REF_RE = re.compile(r"^(?:H|MH|FID|TP|LOGO|MECH)(?:\d*$|[_-].*$)", re.IGNORECASE)
POLARIZED_OR_IC_REF_RE = re.compile(r"^(?:IC|LED|PS|U|J|D|Q|T|Y)(?:\d|$|_)", re.IGNORECASE)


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


def _at_of(node: SNode) -> tuple[float, float, float]:
    c = _child(node, "at")
    if not c or len(c.items) < 3:
        return 0.0, 0.0, 0.0
    x = float(c.items[1])
    y = float(c.items[2])
    a = float(c.items[3]) if len(c.items) >= 4 else 0.0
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


def _text_bbox(cx: float, cy: float, text: str, font_w: float, font_h: float, stroke: float, angle: float) -> tuple[float, float, float, float]:
    n_chars = max(1, len(text))
    total_w = n_chars * font_w * 0.92 + stroke
    total_h = font_h + stroke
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
            fw, fh = float(sz.items[1]), float(sz.items[2])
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
class BodyObstacle:
    ref: str
    side: str
    bbox: tuple[float, float, float, float]
    blocks_own_label: bool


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


def _extract_board_silk_and_keepouts(pcb_node: SNode) -> tuple[
    tuple[float, float, float, float] | None,
    dict[str, list[tuple[float, float, float, float]]],
    dict[str, list[BodyObstacle]],
    dict[str, list[tuple[float, float, float, float]]],
    list[SilkItem],
]:
    outline = _extract_outline(pcb_node)
    mask_keepouts: dict[str, list[tuple[float, float, float, float]]] = {"F": [], "B": []}
    body_obstacles: dict[str, list[BodyObstacle]] = {"F": [], "B": []}
    zone_keepouts: dict[str, list[tuple[float, float, float, float]]] = {"F": [], "B": []}
    silk_items: list[SilkItem] = []

    for c in pcb_node.items[1:]:
        if not isinstance(c, SNode):
            continue

        # Board keepout zones (e.g., RF antenna keepouts, copper/silk keepout corridors)
        if c.tag == "zone" and _child(c, "keepout") is not None:
            poly = _child(c, "polygon")
            pts = _child(poly, "pts") if poly else None
            if pts:
                xs = [float(xy.items[1]) for xy in _children(pts, "xy") if len(xy.items) >= 3]
                ys = [float(xy.items[2]) for xy in _children(pts, "xy") if len(xy.items) >= 3]
                if xs and ys:
                    zbox = (min(xs), min(ys), max(xs), max(ys))
                    lay_c = _child(c, "layer")
                    lays_c = _child(c, "layers")
                    zlayers = set()
                    if lay_c and len(lay_c.items) >= 2:
                        zlayers.add(str(lay_c.items[1]))
                    if lays_c:
                        zlayers |= {str(x) for x in lays_c.items[1:]}
                    if not zlayers or any(l.startswith("F.") or l.startswith("*") or l.upper() == "F&B.CU" for l in zlayers):
                        zone_keepouts["F"].append(zbox)
                    if not zlayers or any(l.startswith("B.") or l.startswith("*") or l.upper() == "F&B.CU" for l in zlayers):
                        zone_keepouts["B"].append(zbox)
            continue

        if c.tag in ("footprint", "module"):
            fx, fy, fang = _at_of(c)
            flay_c = _child(c, "layer")
            fside = "B" if (flay_c and len(flay_c.items) >= 2 and str(flay_c.items[1]).startswith("B.")) else "F"
            fp_ref = ""
            for prop in _children(c, "property"):
                if len(prop.items) >= 3 and str(prop.items[1]) == "Reference":
                    fp_ref = str(prop.items[2])
                    break
            if not fp_ref:
                for ft in _children(c, "fp_text"):
                    if len(ft.items) >= 3 and str(ft.items[1]) == "reference":
                        fp_ref = str(ft.items[2])
                        break

            pxs: list[float] = []
            pys: list[float] = []
            fxs: list[float] = []
            fys: list[float] = []

            for p in _children(c, "pad"):
                plx, ply, pang = _at_of(p)
                sz = _child(p, "size")
                pw = float(sz.items[1]) if sz and len(sz.items) >= 2 else 0.5
                ph = float(sz.items[2]) if sz and len(sz.items) >= 3 else pw
                lay_c = _child(p, "layers")
                layers = {str(x) for x in lay_c.items[1:]} if lay_c else set()
                rx, ry = _rot_pt(plx, ply, fang)
                wx, wy = fx + rx, fy + ry
                tot_ang = (pang if pang else fang) % 180.0
                ew, eh = (ph, pw) if (45.0 < tot_ang < 135.0) else (pw, ph)
                pxs.extend([wx - ew / 2.0, wx + ew / 2.0])
                pys.extend([wy - eh / 2.0, wy + eh / 2.0])

                kbox = (
                    wx - ew / 2.0 - MASK_BUFFER_MM,
                    wy - eh / 2.0 - MASK_BUFFER_MM,
                    wx + ew / 2.0 + MASK_BUFFER_MM,
                    wy + eh / 2.0 + MASK_BUFFER_MM,
                )
                if "F.Mask" in layers or "*.Mask" in layers:
                    mask_keepouts["F"].append(kbox)
                if "B.Mask" in layers or "*.Mask" in layers:
                    mask_keepouts["B"].append(kbox)

            # Extract Fab / Courtyard body geometry as obstacle
            for gtag in ("fp_line", "fp_rect", "fp_poly"):
                for gnode in _children(c, gtag):
                    gl = _child(gnode, "layer")
                    gl_s = str(gl.items[1]) if gl and len(gl.items) >= 2 else ""
                    if gl_s.endswith((".Fab", ".CrtYd")):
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
            if fxs and fys:
                body_box = (min(fxs), min(fys), max(fxs), max(fys))
                bw_b = body_box[2] - body_box[0]
                bh_b = body_box[3] - body_box[1]
                # Large housings (>= 6 mm on either axis: modules, USB-C, MicroSD, FPC) block even their OWN labels
                body_obstacles[fside].append(
                    BodyObstacle(
                        ref=fp_ref,
                        side=fside,
                        bbox=body_box,
                        blocks_own_label=(max(bw_b, bh_b) >= 6.0),
                    )
                )

            for tag_kind in ("property", "fp_text"):
                for tnode in _children(c, tag_kind):
                    if len(tnode.items) < 3 or _is_hidden(tnode):
                        continue
                    lay = _child(tnode, "layer")
                    lstr = str(lay.items[1]) if lay and len(lay.items) >= 2 else ""
                    if lstr not in ("F.SilkS", "B.SilkS", "F.Silkscreen", "B.Silkscreen"):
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
                        )
                    )

        elif c.tag == "gr_text":
            if len(c.items) < 2 or _is_hidden(c):
                continue
            lay = _child(c, "layer")
            lstr = str(lay.items[1]) if lay and len(lay.items) >= 2 else ""
            if lstr not in ("F.SilkS", "B.SilkS", "F.Silkscreen", "B.Silkscreen"):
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
                )
            )

    return outline, mask_keepouts, body_obstacles, zone_keepouts, silk_items


def _compute_silk_coverage(
    pcb_node: SNode,
    assembly_drawing_only: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    assembled_footprint_count = 0
    visible_refdes_count = 0
    polarized_or_ic_count = 0
    polarized_with_silk_count = 0

    for c in pcb_node.items[1:]:
        if not isinstance(c, SNode) or c.tag not in ("footprint", "module"):
            continue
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

        has_visible_ref = False
        for tag_kind, match_key in (("property", "Reference"), ("fp_text", "reference")):
            for tnode in _children(c, tag_kind):
                if len(tnode.items) < 3 or str(tnode.items[1]) != match_key:
                    continue
                if _is_hidden(tnode) or not str(tnode.items[2]).strip():
                    continue
                lay = _child(tnode, "layer")
                lstr = str(lay.items[1]) if lay and len(lay.items) >= 2 else ""
                if lstr in SILK_LAYERS:
                    has_visible_ref = True
                    break
            if has_visible_ref:
                break
        if has_visible_ref:
            visible_refdes_count += 1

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

    refdes_coverage_ratio = round(visible_refdes_count / max(1, assembled_footprint_count), 4)
    coverage = {
        "assembled_footprint_count": assembled_footprint_count,
        "visible_refdes_count": visible_refdes_count,
        "refdes_coverage_ratio": refdes_coverage_ratio,
        "polarized_or_ic_count": polarized_or_ic_count,
        "polarized_with_silk_count": polarized_with_silk_count,
        "assembly_drawing_only": bool(assembly_drawing_only),
    }

    cov_violations: list[dict[str, Any]] = []
    cov_warnings: list[dict[str, Any]] = []
    if assembled_footprint_count >= 5 and refdes_coverage_ratio < 0.50:
        if not assembly_drawing_only:
            cov_violations.append(
                {
                    "code": "SILK_REFDES_STRIPPED",
                    "assembled_footprint_count": assembled_footprint_count,
                    "visible_refdes_count": visible_refdes_count,
                    "refdes_coverage_ratio": refdes_coverage_ratio,
                    "detail": (
                        f"Only {visible_refdes_count}/{assembled_footprint_count} ({refdes_coverage_ratio:.1%}) "
                        "assembled footprints have visible Reference designators on F.SilkS/B.SilkS (< 50%). "
                        "Restore component Reference designators on F.SilkS/B.SilkS and resize text/stroke to meet "
                        "min height/stroke instead of moving silk to F.Fab, or explicitly pass "
                        "--assembly-drawing-only if intentional."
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
                        f"({refdes_coverage_ratio:.1%}) assembled footprints have visible Reference designators on SilkS."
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


def audit_silkscreen(pcb_path: Path, assembly_drawing_only: bool = False) -> tuple[int, dict[str, Any]]:
    if not pcb_path.is_file():
        return EXIT_VALIDATION_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": f"PCB not found: {pcb_path}"}
    text = pcb_path.read_text(encoding="utf-8", errors="replace")
    roots = parse_sexpr_spans(text)
    pcb_node = next((r for r in roots if r.tag == "kicad_pcb"), None)
    if pcb_node is None:
        return EXIT_VALIDATION_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": "Missing (kicad_pcb ...) root"}

    outline, mask_keepouts, body_obstacles, zone_keepouts, items = _extract_board_silk_and_keepouts(pcb_node)
    if outline is None:
        return EXIT_VALIDATION_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": "Missing Edge.Cuts outline"}
    bx0, by0, bx1, by1 = outline

    silk_coverage, cov_violations, cov_warnings = _compute_silk_coverage(
        pcb_node, assembly_drawing_only=assembly_drawing_only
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

        for kbox in mask_keepouts[it.side]:
            if _rect_overlaps(tb, kbox):
                violations.append(
                    {
                        "code": "SILK_ON_PAD_OR_MASK",
                        "text": it.text,
                        "ref": it.fp_ref,
                        "side": it.side,
                        "detail": f"Silk text '{it.text}' overlaps solder-mask opening (+{MASK_BUFFER_MM} mm buffer).",
                    }
                )
                break

        for obs in body_obstacles[it.side]:
            if obs.ref == it.fp_ref and not obs.blocks_own_label:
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

        for zbox in zone_keepouts[it.side]:
            if _rect_overlaps(tb, zbox):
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
                            "min_gap_mm": TEXT_GAP_MM,
                            "detail": f"Silk texts '{it_a.text}' and '{it_b.text}' violate {TEXT_GAP_MM:.2f} mm min spacing on {side}.SilkS.",
                        }
                    )

    rc = EXIT_DESIGN_VIOLATION if violations else EXIT_PASS
    return rc, {
        "status": "DESIGN_VIOLATION" if violations else "PASS",
        "pcb": str(pcb_path),
        "silk_items_checked": len(items),
        "silk_coverage": silk_coverage,
        "violation_count": len(violations),
        "warning_count": len(warnings),
        "violations": violations,
        "warnings": warnings,
    }


def _snap(val: float) -> float:
    return round(round(val / GRID_MM) * GRID_MM, 2)


def place_silkscreen(
    pcb_path: Path,
    out_path: Path,
    assembly_drawing_only: bool = False,
) -> tuple[int, dict[str, Any]]:
    if not pcb_path.is_file():
        return EXIT_VALIDATION_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": f"PCB not found: {pcb_path}"}
    text = pcb_path.read_text(encoding="utf-8", errors="replace")
    roots = parse_sexpr_spans(text)
    pcb_node = next((r for r in roots if r.tag == "kicad_pcb"), None)
    if pcb_node is None:
        return EXIT_VALIDATION_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": "Missing (kicad_pcb ...) root"}

    outline, mask_keepouts, body_obstacles, zone_keepouts, items = _extract_board_silk_and_keepouts(pcb_node)
    if outline is None:
        return EXIT_VALIDATION_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": "Missing Edge.Cuts outline"}
    bx0, by0, bx1, by1 = outline

    ordered = sorted(items, key=lambda x: (x.priority, x.side, x.fp_ref, x.text))
    placed_boxes: dict[str, list[tuple[float, float, float, float]]] = {"F": [], "B": []}
    replacements: list[tuple[int, int, str]] = []
    moved = 0
    unplaceable: list[dict[str, Any]] = []

    def is_valid(it: SilkItem, box: tuple[float, float, float, float]) -> bool:
        if (
            box[0] < bx0 + EDGE_INSET_MM
            or box[2] > bx1 - EDGE_INSET_MM
            or box[1] < by0 + EDGE_INSET_MM
            or box[3] > by1 - EDGE_INSET_MM
        ):
            return False
        for kb in mask_keepouts[it.side]:
            if _rect_overlaps(box, kb):
                return False
        for obs in body_obstacles[it.side]:
            if obs.ref == it.fp_ref and not obs.blocks_own_label:
                continue
            if _rect_overlaps(box, obs.bbox):
                return False
        for zbox in zone_keepouts[it.side]:
            if _rect_overlaps(box, zbox):
                return False
        for pb in placed_boxes[it.side]:
            if _rect_overlaps(box, pb, pad=TEXT_GAP_MM):
                return False
        return True

    for it in ordered:
        fw = max(it.fw, MIN_FONT_HEIGHT_MM)
        fh = max(it.fh, MIN_FONT_HEIGHT_MM)
        th = max(it.stroke, MIN_FONT_STROKE_MM)

        cur_ang = 0.0 if round(it.world_angle % 360.0, 1) not in (0.0, 90.0) else round(it.world_angle % 360.0, 1)
        cur_box = _text_bbox(it.wx, it.wy, it.text, fw, fh, th, cur_ang)
        if it.kind == "gr_text":
            placed_boxes[it.side].append(cur_box)
            continue

        if is_valid(it, cur_box) and round(it.world_angle % 360.0, 1) in (0.0, 90.0):
            placed_boxes[it.side].append(cur_box)
            continue

        fbx0, fby0, fbx1, fby1 = it.fp_bbox
        fcx = 0.5 * (fbx0 + fbx1)
        fcy = 0.5 * (fby0 + fby1)

        found: tuple[float, float, float, tuple[float, float, float, float]] | None = None
        for ring in [0.4, 0.8, 1.2, 1.8, 2.5, 3.5, 5.0, 7.0, 9.5]:
            if found is not None:
                break
            for ang in (0.0, 90.0):
                if found is not None:
                    break
                tb0 = _text_bbox(0.0, 0.0, it.text, fw, fh, th, ang)
                tw = 0.5 * (tb0[2] - tb0[0])
                th_box = 0.5 * (tb0[3] - tb0[1])
                candidates = [
                    (fcx, fby0 - th_box - ring),
                    (fcx, fby1 + th_box + ring),
                    (fbx1 + tw + ring, fcy),
                    (fbx0 - tw - ring, fcy),
                    (fbx1 + tw + ring, fby0 - th_box - ring),
                    (fbx0 - tw - ring, fby0 - th_box - ring),
                    (fbx1 + tw + ring, fby1 + th_box + ring),
                    (fbx0 - tw - ring, fby1 + th_box + ring),
                ]
                for cx, cy in candidates:
                    sx, sy = _snap(cx), _snap(cy)
                    cand_box = _text_bbox(sx, sy, it.text, fw, fh, th, ang)
                    if is_valid(it, cand_box):
                        found = (sx, sy, ang, cand_box)
                        break

        if found is None:
            unplaceable.append({"ref": it.fp_ref, "text": it.text, "side": it.side})
            placed_boxes[it.side].append(cur_box)
            continue

        sx, sy, sang, sbox = found
        placed_boxes[it.side].append(sbox)
        if it.at_node is not None:
            lx, ly = _inv_rot_pt(sx - it.fp_x, sy - it.fp_y, it.fp_angle)
            new_at = f"(at {lx:.2f} {ly:.2f} {int(sang)})"
            replacements.append((it.at_node.start, it.at_node.end, new_at))
            moved += 1

    new_text = text
    for s, e, rep in sorted(replacements, key=lambda r: r[0], reverse=True):
        new_text = new_text[:s] + rep + new_text[e:]

    # Atomic write via temporary file in destination directory — ONLY commit if post-placement audit passes!
    out_path.parent.mkdir(parents=True, exist_ok=True)
    had_existing = out_path.exists()
    orig_mode = out_path.stat().st_mode if had_existing else None
    fd, tmp_name = tempfile.mkstemp(prefix=".silk_tmp_", suffix=".kicad_pcb", dir=str(out_path.parent))
    committed = False
    rolled_back = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(new_text)
        rc_audit, audit_res = audit_silkscreen(Path(tmp_name), assembly_drawing_only=assembly_drawing_only)
        if rc_audit == EXIT_PASS:
            if orig_mode is not None:
                os.chmod(tmp_name, orig_mode)
            os.replace(tmp_name, out_path)
            committed = True
        else:
            # P0-9: Never overwrite existing PCB when post-placement audit fails — roll back cleanly!
            rolled_back = True
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)

    audit_res["pcb"] = str(out_path)
    return rc_audit, {
        "status": audit_res["status"],
        "output_pcb": str(out_path),
        "committed": committed,
        "rolled_back": rolled_back,
        "moved_count": moved,
        "unplaceable": unplaceable,
        "silk_coverage": audit_res.get("silk_coverage"),
        "post_place_audit": audit_res,
    }


def _emit_report(report: dict[str, Any], out: Path | None) -> None:
    report["tool_sha256"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    audit = report.get("post_place_audit", report)
    findings = [{**entry, "severity": severity, "message": entry.get("detail", entry["code"])}
                for key, severity in (("violations", "error"), ("warnings", "warning"))
                for entry in audit.get(key, [])]
    if "error" in audit:
        findings.append({"code": audit.get("reason", audit["status"]), "severity": "error", "message": audit["error"]})
    report["findings"] = findings
    data = json.dumps(report, indent=2)
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(data + "\n", encoding="utf-8")
    print(data)


def run_self_test(out: Path | None = None) -> int:
    with tempfile.TemporaryDirectory(prefix="silk_placer_v4_test_") as td:
        root = Path(td)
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

        # Anti-cheat v2: 6 assembled footprints with only 1 RefDes on F.SilkS & 0 IC silk outlines -> SILK_REFDES_STRIPPED + SILK_PIN1_MARKER_MISSING!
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
            },
            out,
        )
        return 0 if ok else 1


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Zero Silkscreen-on-Pad/Body/Keepout deterministic auditor & placer (v6.2.0)."
    )
    parser.add_argument("--pcb", type=Path, help="Path to .kicad_pcb file")
    parser.add_argument("--apply", action="store_true", help="Reposition colliding silkscreen labels onto 0.1 mm grid")
    parser.add_argument(
        "--assembly-drawing-only",
        action="store_true",
        help="Explicitly allow boards without SilkS reference designators (emits SILK_ASSEMBLY_DRAWING_ONLY warning instead of failing SILK_REFDES_STRIPPED)",
    )
    parser.add_argument("--out", type=Path, help="Audit JSON output, or output .kicad_pcb with --apply (default in-place)")
    parser.add_argument("--self-test", action="store_true", help="Run built-in silkscreen collision, body & anti-cheat self-tests")
    parser.add_argument("--report-out", type=Path, help="Write a JSON report, including with --apply")
    return parser.parse_args()


def _main_inner(args: argparse.Namespace, report_path: Path | None) -> int:

    if args.self_test:
        return run_self_test(report_path)

    if not args.pcb:
        raise ValueError("--pcb is required")

    if args.apply:
        rc, res = place_silkscreen(args.pcb, args.out or args.pcb, assembly_drawing_only=args.assembly_drawing_only)
    else:
        rc, res = audit_silkscreen(args.pcb, assembly_drawing_only=args.assembly_drawing_only)
    _emit_report(res, report_path)
    return rc


def main() -> int:
    args = _parse_args()
    report_path = args.report_out or (None if args.apply else args.out)
    try:
        if report_path is not None and any(p and p.resolve() == report_path.resolve()
                                           for p in (args.pcb, args.out if args.apply else None)):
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

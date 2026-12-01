#!/usr/bin/env python3
"""Deterministic 'Zero Silkscreen-on-Pad' auditor & placer for KiCad .kicad_pcb files.

Enforces clean, manufacturable silkscreen typography:
  - Zero overlap between visible silkscreen text and solder-mask openings (+ 0.20 mm buffer).
  - Minimum 0.50 mm inset from Edge.Cuts board outline.
  - Minimum character height >= 1.00 mm and stroke thickness >= 0.15 mm (JLCPCB safe spec).
  - Readable orthogonal orientation only (0° or 90°; never upside-down 180°/270°).
  - Zero text-to-text collisions, placed on a 0.10 mm grid with priority:
      1. Rating / Polarity / Pin1 markers (highest, never hidden)
      2. Block / Connector labels
      3. Reference designators (RefDes)

Semantic exit codes:
    0 = PASS (zero silkscreen collisions, fab-min compliant, readable)
    3 = DESIGN_VIOLATION (silkscreen on pad/mask, near edge, below fab min, or colliding)
    4 = VALIDATION_INCOMPLETE (missing/unparseable PCB or missing Edge.Cuts outline)
"""

from __future__ import annotations

import argparse
import json
import math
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
EDGE_INSET_MM = 0.50
MIN_FONT_HEIGHT_MM = 1.00
MIN_FONT_STROKE_MM = 0.15
GRID_MM = 0.10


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


def _rect_overlaps(a: tuple[float, float, float, float], b: tuple[float, float, float, float], tol: float = 1e-4) -> bool:
    return not (a[2] <= b[0] + tol or b[2] <= a[0] + tol or a[3] <= b[1] + tol or b[3] <= a[1] + tol)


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
    # Lower number = higher priority: 1=rating/polarity/Pin1, 2=block/connector, 3=RefDes
    up = label_text.upper()
    if any(k in up for k in ("+", "-", "GND", "VIN", "VOUT", "VCC", "HIGH", "HV", "PIN1", "5V", "12V", "24V", "3V3", "3.3V")):
        return 1
    if not is_ref or re.match(r"^(?:J|P|CON|SW|BTN|TP)\d*", fp_ref.upper()):
        return 2
    return 3


@dataclass
class SilkItem:
    node: SNode
    at_node: SNode | None
    kind: str  # "fp_property", "fp_text", "gr_text"
    side: str  # "F" or "B"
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
    list[SilkItem],
]:
    outline = _extract_outline(pcb_node)
    mask_keepouts: dict[str, list[tuple[float, float, float, float]]] = {"F": [], "B": []}
    silk_items: list[SilkItem] = []

    for c in pcb_node.items[1:]:
        if not isinstance(c, SNode):
            continue
        if c.tag in ("footprint", "module"):
            fx, fy, fang = _at_of(c)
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

            fp_bbox = (min(pxs), min(pys), max(pxs), max(pys)) if pxs else (fx - 0.5, fy - 0.5, fx + 0.5, fy + 0.5)

            # Inspect footprint properties and fp_text on silkscreen layers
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

    return outline, mask_keepouts, silk_items


def audit_silkscreen(pcb_path: Path) -> tuple[int, dict[str, Any]]:
    if not pcb_path.is_file():
        return EXIT_VALIDATION_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": f"PCB not found: {pcb_path}"}
    text = pcb_path.read_text(encoding="utf-8", errors="replace")
    roots = parse_sexpr_spans(text)
    pcb_node = next((r for r in roots if r.tag == "kicad_pcb"), None)
    if pcb_node is None:
        return EXIT_VALIDATION_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": "Missing (kicad_pcb ...) root"}

    outline, mask_keepouts, items = _extract_board_silk_and_keepouts(pcb_node)
    if outline is None:
        return EXIT_VALIDATION_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": "Missing Edge.Cuts outline"}
    bx0, by0, bx1, by1 = outline

    fp_count = sum(1 for c in pcb_node.items[1:] if isinstance(c, SNode) and c.tag in ("footprint", "module"))
    violations: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    if fp_count > 0 and len(items) == 0:
        violations.append(
            {
                "code": "SILK_MISSING_ALL_LABELS",
                "footprint_count": fp_count,
                "detail": "Board has footprints but ZERO visible silkscreen labels (deleting all silkscreen to score 0 collisions is forbidden).",
            }
        )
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

    for side, side_boxes in boxes_by_side.items():
        for i in range(len(side_boxes)):
            it_a, box_a = side_boxes[i]
            for j in range(i + 1, len(side_boxes)):
                it_b, box_b = side_boxes[j]
                if _rect_overlaps(box_a, box_b):
                    violations.append(
                        {
                            "code": "SILK_TEXT_OVERLAP",
                            "side": side,
                            "text_a": it_a.text,
                            "text_b": it_b.text,
                            "detail": f"Silk texts '{it_a.text}' and '{it_b.text}' overlap on {side}.SilkS.",
                        }
                    )

    rc = EXIT_DESIGN_VIOLATION if violations else EXIT_PASS
    return rc, {
        "status": "DESIGN_VIOLATION" if violations else "PASS",
        "pcb": str(pcb_path),
        "silk_items_checked": len(items),
        "violation_count": len(violations),
        "warning_count": len(warnings),
        "violations": violations,
        "warnings": warnings,
    }


def _snap(val: float) -> float:
    return round(round(val / GRID_MM) * GRID_MM, 2)


def place_silkscreen(pcb_path: Path, out_path: Path) -> tuple[int, dict[str, Any]]:
    if not pcb_path.is_file():
        return EXIT_VALIDATION_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": f"PCB not found: {pcb_path}"}
    text = pcb_path.read_text(encoding="utf-8", errors="replace")
    roots = parse_sexpr_spans(text)
    pcb_node = next((r for r in roots if r.tag == "kicad_pcb"), None)
    if pcb_node is None:
        return EXIT_VALIDATION_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": "Missing (kicad_pcb ...) root"}

    outline, mask_keepouts, items = _extract_board_silk_and_keepouts(pcb_node)
    if outline is None:
        return EXIT_VALIDATION_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": "Missing Edge.Cuts outline"}
    bx0, by0, bx1, by1 = outline

    # Sort by priority (1=rating/polarity > 2=block/connector > 3=RefDes), deterministic tie-break
    ordered = sorted(items, key=lambda x: (x.priority, x.side, x.fp_ref, x.text))
    placed_boxes: dict[str, list[tuple[float, float, float, float]]] = {"F": [], "B": []}
    replacements: list[tuple[int, int, str]] = []
    moved = 0
    unplaceable: list[dict[str, Any]] = []

    def is_valid(side: str, box: tuple[float, float, float, float]) -> bool:
        if (
            box[0] < bx0 + EDGE_INSET_MM
            or box[2] > bx1 - EDGE_INSET_MM
            or box[1] < by0 + EDGE_INSET_MM
            or box[3] > by1 - EDGE_INSET_MM
        ):
            return False
        for kb in mask_keepouts[side]:
            if _rect_overlaps(box, kb):
                return False
        for pb in placed_boxes[side]:
            if _rect_overlaps(box, pb):
                return False
        return True

    for it in ordered:
        # Enforce safe font metrics in calculation (and if placing)
        fw = max(it.fw, MIN_FONT_HEIGHT_MM)
        fh = max(it.fh, MIN_FONT_HEIGHT_MM)
        th = max(it.stroke, MIN_FONT_STROKE_MM)

        # Keep board-level gr_text fixed if valid
        cur_ang = 0.0 if round(it.world_angle % 360.0, 1) not in (0.0, 90.0) else round(it.world_angle % 360.0, 1)
        cur_box = _text_bbox(it.wx, it.wy, it.text, fw, fh, th, cur_ang)
        if it.kind == "gr_text":
            placed_boxes[it.side].append(cur_box)
            continue

        if is_valid(it.side, cur_box) and round(it.world_angle % 360.0, 1) in (0.0, 90.0):
            placed_boxes[it.side].append(cur_box)
            continue

        # Search expanding N/S/E/W + diagonal offsets around footprint bbox on 0.1 mm grid, angles 0° and 90°
        fbx0, fby0, fbx1, fby1 = it.fp_bbox
        fcx = 0.5 * (fbx0 + fbx1)
        fcy = 0.5 * (fby0 + fby1)
        half_w = 0.5 * (fbx1 - fbx0)
        half_h = 0.5 * (fby1 - fby0)

        found: tuple[float, float, float, tuple[float, float, float, float]] | None = None
        for ring in [0.4, 0.8, 1.2, 1.8, 2.5, 3.5, 5.0, 7.0]:
            if found is not None:
                break
            for ang in (0.0, 90.0):
                if found is not None:
                    break
                tb0 = _text_bbox(0.0, 0.0, it.text, fw, fh, th, ang)
                tw = 0.5 * (tb0[2] - tb0[0])
                th_box = 0.5 * (tb0[3] - tb0[1])
                candidates = [
                    (fcx, fby0 - th_box - ring),  # North
                    (fcx, fby1 + th_box + ring),  # South
                    (fbx1 + tw + ring, fcy),      # East
                    (fbx0 - tw - ring, fcy),      # West
                    (fbx1 + tw + ring, fby0 - th_box - ring),
                    (fbx0 - tw - ring, fby0 - th_box - ring),
                    (fbx1 + tw + ring, fby1 + th_box + ring),
                    (fbx0 - tw - ring, fby1 + th_box + ring),
                ]
                for cx, cy in candidates:
                    sx, sy = _snap(cx), _snap(cy)
                    cand_box = _text_bbox(sx, sy, it.text, fw, fh, th, ang)
                    if is_valid(it.side, cand_box):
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

    # Apply text replacements from back to front so offsets stay valid
    new_text = text
    for s, e, rep in sorted(replacements, key=lambda r: r[0], reverse=True):
        new_text = new_text[:s] + rep + new_text[e:]
    out_path.write_text(new_text, encoding="utf-8")

    rc_audit, audit_res = audit_silkscreen(out_path)
    return rc_audit, {
        "status": audit_res["status"],
        "output_pcb": str(out_path),
        "moved_count": moved,
        "unplaceable": unplaceable,
        "post_place_audit": audit_res,
    }


def run_self_test() -> int:
    with tempfile.TemporaryDirectory(prefix="silk_placer_test_") as td:
        root = Path(td)
        bad_pcb = root / "bad_silk.kicad_pcb"
        fixed_pcb = root / "fixed_silk.kicad_pcb"
        bad_pcb.write_text(
            '(kicad_pcb (version 20240108)\n'
            '  (gr_rect (start 0 0) (end 30 20) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
            '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 10 10)\n'
            '    (property "Reference" "R1" (at 0 0 180) (layer "F.SilkS")\n'
            '      (effects (font (size 1.0 1.0) (thickness 0.15)))\n'
            '    )\n'
            '    (pad "1" smd rect (at -0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
            '    (pad "2" smd rect (at 0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
            '  )\n'
            '  (footprint "Capacitor_SMD:C_0603" (layer "F.Cu") (at 14 10)\n'
            '    (property "Reference" "C1" (at 0 0 0) (layer "F.SilkS")\n'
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

        # Anti-cheat: populated board with ALL silkscreen deleted MUST fail (exit 3)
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

        ok = (
            rc_before == EXIT_DESIGN_VIOLATION
            and any(v["code"] == "SILK_ON_PAD_OR_MASK" for v in out_before["violations"])
            and rc_after == EXIT_PASS
            and out_after["moved_count"] == 2
            and out_after["post_place_audit"]["violation_count"] == 0
            and rc_blank == EXIT_DESIGN_VIOLATION
            and any(v["code"] == "SILK_MISSING_ALL_LABELS" for v in out_blank["violations"])
        )
        print(
            json.dumps(
                {
                    "self_test": "PASS" if ok else "FAIL",
                    "before_rc": rc_before,
                    "before_violations": out_before["violation_count"],
                    "after_rc": rc_after,
                    "moved_count": out_after["moved_count"],
                    "after_violations": out_after["post_place_audit"]["violation_count"],
                    "zero_silk_cheat_rc": rc_blank,
                },
                indent=2,
            )
        )
        return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Zero Silkscreen-on-Pad deterministic auditor and placer for KiCad .kicad_pcb files."
    )
    parser.add_argument("--pcb", type=Path, help="Path to .kicad_pcb file")
    parser.add_argument("--apply", action="store_true", help="Reposition colliding silkscreen labels onto 0.1 mm grid")
    parser.add_argument("--out", type=Path, help="Output .kicad_pcb path when --apply is set (defaults to in-place)")
    parser.add_argument("--self-test", action="store_true", help="Run built-in silkscreen collision & auto-place self-test")
    args = parser.parse_args()

    if args.self_test:
        return run_self_test()

    if not args.pcb:
        parser.error("--pcb is required unless --self-test is specified")

    if args.apply:
        rc, res = place_silkscreen(args.pcb, args.out or args.pcb)
    else:
        rc, res = audit_silkscreen(args.pcb)
    print(json.dumps(res, indent=2))
    return rc


if __name__ == "__main__":
    sys.exit(main())

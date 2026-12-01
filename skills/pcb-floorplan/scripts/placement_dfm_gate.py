#!/usr/bin/env python3
"""Physical & DFM/DFA placement verification gate for KiCad .kicad_pcb boards.

Directly parses `.kicad_pcb` S-expressions (zero GUI dependency) and checks:
  1. Single-sided vs double-sided assembly enforcement (`--max-assembly-sides 1|2`).
  2. Official JLCPCB 2026-09-09 package-pair spacing matrix (0402/0603/0805/1206/SOT/SOP/QFP/QFN/BGA).
  3. MLCC board-edge flex-crack clearance (<1.5 mm violation; <5.0 mm warning).
  4. 0402 thermal symmetry / tombstone risk screening.
  5. Mounting-hole screw-head pad collision & geometric symmetry check.
  6. Undeclared Via-in-Pad (VIPPO) detection on exposed SMD pads — inspecting BOTH board `(via ...)`
     objects AND footprint-internal `(pad ... thru_hole ...)` thermal drills!
  7. Large exposed thermal pad (EP > 4.0 mm^2) solder-paste coverage (>75% window-pane warning).

Semantic exit codes:
    0 = PASS (zero physical/DFM placement violations)
    3 = DESIGN_VIOLATION (one or more placement/DFM/VIPPO violations found)
    4 = VALIDATION_INCOMPLETE (missing/unparseable PCB or missing Edge.Cuts outline)
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


EXIT_PASS = 0
EXIT_DESIGN_VIOLATION = 3
EXIT_VALIDATION_INCOMPLETE = 4

# Official JLCPCB 2026-09-09 minimum component-to-component body/pad spacing (mm)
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
    # Conservative defaults for unspecified pairs involving large packages
    if "BGA" in (cls_a, cls_b):
        return 1.50
    if "QFP" in (cls_a, cls_b):
        return 0.50
    if "QFN" in (cls_a, cls_b):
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
    # KiCad PCB footprint rotation: standard counter-clockwise in Y-down screen coords uses -deg for math,
    # Wait: KiCad stores footprint angle CCW (positive angle rotates +X toward -Y in Y-down PCB coordinates).
    rad = math.radians(-deg)
    ca, sa = math.cos(rad), math.sin(rad)
    return lx * ca - ly * sa, lx * sa + ly * ca


def _classify_package(fp_name: str, ref: str) -> str:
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
    if not pads:
        return True
    if all(p["type"] == "np_thru_hole" for p in pads):
        return True
    return False


def _is_edge_connector(fp_name: str, ref: str) -> bool:
    txt = f"{fp_name} {ref}".upper()
    return bool(re.match(r"^(?:J|P|CON|USB|SW|BTN)\d*", ref.upper())) or any(
        k in txt for k in ("USB", "CONN", "JACK", "RJ45", "HDMI", "SMA", "BARREL", "HEADER", "SWITCH", "BUTTON", "SD_", "MICROSD", "CARD", "ANTENNA")
    )


def _is_mounting_hole(fp_name: str, ref: str, pads: list[dict[str, Any]]) -> tuple[bool, float]:
    txt = f"{fp_name} {ref}".upper()
    max_drill = max((p["drill"] for p in pads if p["type"] in ("np_thru_hole", "thru_hole")), default=0.0)
    if "MOUNTINGHOLE" in txt or re.match(r"^(?:H|MH)\d+$", ref.upper()):
        return True, max(max_drill, 2.2)
    if pads and all(p["type"] == "np_thru_hole" for p in pads) and max_drill >= 2.0:
        return True, max_drill
    return False, 0.0


@dataclass
class PadInfo:
    number: str
    pad_type: str
    wx: float
    wy: float
    w: float
    h: float
    drill: float
    layers: set[str]
    paste_ratio: float | None = None
    net: str = ""

    @property
    def bbox(self) -> tuple[float, float, float, float]:
        return (self.wx - self.w / 2.0, self.wy - self.h / 2.0, self.wx + self.w / 2.0, self.wy + self.h / 2.0)

    @property
    def area(self) -> float:
        return self.w * self.h

    def contains_point(self, x: float, y: float, margin: float = 0.0) -> bool:
        x0, y0, x1, y1 = self.bbox
        return (x0 - margin <= x <= x1 + margin) and (y0 - margin <= y <= y1 + margin)


@dataclass
class FootprintInfo:
    ref: str
    name: str
    side: str  # "F" or "B"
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


def _bbox_gap(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    dx = max(0.0, max(a[0] - b[2], b[0] - a[2]))
    dy = max(0.0, max(a[1] - b[3], b[1] - a[3]))
    if dx == 0.0 and dy == 0.0:
        # Overlapping; return negative penetration depth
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


def analyze_pcb_placement(
    pcb_path: Path,
    max_assembly_sides: int = 1,
    allow_vippo: bool = False,
) -> tuple[int, dict[str, Any]]:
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

        # Reference extraction (KiCad 8/9/10 `property "Reference"` or legacy `fp_text reference`)
        ref = ""
        for prop in _find_children(node, "property"):
            if len(prop) >= 3 and str(prop[1]) == "Reference":
                ref = str(prop[2])
                break
        if not ref:
            for fpt in _find_children(node, "fp_text"):
                if len(fpt) >= 3 and str(fpt[1]) == "reference":
                    ref = str(fpt[2])
                    break

        attrs: set[str] = set()
        attr_node = _find_child(node, "attr")
        if attr_node:
            attrs = {str(a).lower() for a in attr_node[1:] if isinstance(a, str)}

        # Flag placeholder 3D model paths (e.g. XXX / TBD / PLACEHOLDER)
        for mnode in _find_children(node, "model"):
            if len(mnode) >= 2:
                mpath = str(mnode[1])
                if re.search(r"(?:^|[/\\_\-])(?:XXX|TBD|PLACEHOLDER|DUMMY)(?:$|[./\\_\-])", mpath, re.IGNORECASE):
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

        for pnode in _find_children(node, "pad"):
            pnum = str(pnode[1]) if len(pnode) >= 2 else ""
            ptype = str(pnode[2]) if len(pnode) >= 3 else "smd"
            plx, ply, pang = _parse_at(pnode)
            sz = _find_child(pnode, "size")
            pw = float(sz[1]) if sz and len(sz) >= 2 else 0.5
            ph = float(sz[2]) if sz and len(sz) >= 3 else pw
            dr_node = _find_child(pnode, "drill")
            drill = 0.0
            if dr_node and len(dr_node) >= 2:
                try:
                    drill = float(dr_node[1])
                except ValueError:
                    if len(dr_node) >= 3:
                        try:
                            drill = float(dr_node[2])
                        except ValueError:
                            drill = 0.0
            lay_node = _find_child(pnode, "layers")
            layers = {str(x) for x in lay_node[1:]} if lay_node else set()
            pr_node = _find_child(pnode, "solder_paste_ratio")
            paste_ratio = float(pr_node[1]) if pr_node and len(pr_node) >= 2 else None
            net_node = _find_child(pnode, "net")
            net_name = str(net_node[2]) if net_node and len(net_node) >= 3 else (str(net_node[1]) if net_node and len(net_node) >= 2 else "")

            # Transform local pad coordinates to board coordinates
            rx, ry = _rot_pt(plx, ply, fang)
            wx, wy = fx + rx, fy + ry

            # Axis-aligned pad bounding extent after total rotation
            tot_ang = (pang if pang else fang) % 180.0
            if 45.0 < tot_ang < 135.0:
                ew, eh = ph, pw
            else:
                ew, eh = pw, ph

            raw_pad_dicts.append({"type": ptype, "drill": drill})
            pads.append(
                PadInfo(
                    number=pnum,
                    pad_type=ptype,
                    wx=wx,
                    wy=wy,
                    w=ew,
                    h=eh,
                    drill=drill,
                    layers=layers,
                    paste_ratio=paste_ratio,
                    net=net_name,
                )
            )
            p_xs.extend([wx - ew / 2.0, wx + ew / 2.0])
            p_ys.extend([wy - eh / 2.0, wy + eh / 2.0])

        # Also incorporate Fab layer body lines/rects into physical body bbox
        for gtag in ("fp_line", "fp_rect"):
            for gnode in _find_children(node, gtag):
                gl = _find_child(gnode, "layer")
                if gl and len(gl) >= 2 and str(gl[1]).endswith(".Fab"):
                    for ptag in ("start", "end"):
                        pt = _find_child(gnode, ptag)
                        if pt and len(pt) >= 3:
                            rx, ry = _rot_pt(float(pt[1]), float(pt[2]), fang)
                            p_xs.append(fx + rx)
                            p_ys.append(fy + ry)

        bbox = (min(p_xs), min(p_ys), max(p_xs), max(p_ys)) if p_xs else (fx - 0.5, fy - 0.5, fx + 0.5, fy + 0.5)
        pkg_cls = _classify_package(fp_name, ref)
        non_asm = _is_non_assembly_footprint(fp_name, ref, attrs, raw_pad_dicts)
        is_mh, mh_drill = _is_mounting_hole(fp_name, ref, raw_pad_dicts)
        is_conn = _is_edge_connector(fp_name, ref)
        is_mlcc = (
            not non_asm
            and (bool(re.match(r"^C\d+", ref.upper())) or "CAPACITOR_SMD" in fp_name.upper())
            and any(p.pad_type == "smd" for p in pads)
            and pkg_cls in ("0402", "0603", "0805", "1206", "OTHER")
            and "ELECTROLYTIC" not in fp_name.upper()
            and "TANTALUM" not in fp_name.upper()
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
            )
        )

    violations: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    assembled = [fp for fp in footprints if not fp.non_assembly]
    front_asm = [fp for fp in assembled if fp.side == "F"]
    back_asm = [fp for fp in assembled if fp.side == "B"]
    populated_sides = (1 if front_asm else 0) + (1 if back_asm else 0)

    # 1. Single-sided vs double-sided assembly check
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

    # 3. Board-edge clearance (MLCC flex-crack + general SMD edge margin)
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
        elif not fp.is_connector and d_edge < 0.5 - 1e-4:
            violations.append(
                {
                    "code": "COMPONENT_TOO_CLOSE_TO_EDGE",
                    "ref": fp.ref,
                    "edge_clearance_mm": round(d_edge, 3),
                    "required_min_mm": 0.5,
                    "detail": f"Non-connector component {fp.ref} is {d_edge:.2f} mm from Edge.Cuts (<0.5 mm).",
                }
            )

    # 4. 0402 thermal symmetry / tombstone risk screening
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
            # Check incoming track width ratio at pad centers
            w_list = []
            for p in (p1, p2):
                widths = [
                    w for (x1, y1, x2, y2, w) in segments
                    if math.hypot(x1 - p.wx, y1 - p.wy) < 0.25 or math.hypot(x2 - p.wx, y2 - p.wy) < 0.25
                ]
                w_list.append(max(widths) if widths else 0.0)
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

    # 5. Mounting-hole screw-head pad collision & symmetry check
    mounting_holes = [fp for fp in footprints if fp.is_mounting_hole]
    for mh in mounting_holes:
        keepout_r = mh.mounting_drill / 2.0 + 1.0  # minimum screw-head annular ring margin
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

    # 6. Undeclared Via-in-Pad (VIPPO) check: BOTH standalone `(via ...)` AND footprint-internal `(pad ... thru_hole ...)`
    vippo_hits: list[dict[str, Any]] = []
    for fp in footprints:
        smd_exposed = [
            p for p in fp.pads
            if p.pad_type == "smd" and ({"F.Mask", "B.Mask", "*.Mask"} & p.layers)
        ]
        internal_pth = [
            p for p in fp.pads
            if p.pad_type in ("thru_hole", "np_thru_hole") and p.drill > 0.0
        ]
        for pad in smd_exposed:
            # 6a. Standalone board vias landing inside SMD pad
            for v in vias:
                if pad.contains_point(v["x"], v["y"], margin=-0.02):
                    vippo_hits.append(
                        {
                            "source": "board_via",
                            "ref": fp.ref,
                            "pad": pad.number,
                            "via_at": [round(v["x"], 3), round(v["y"], 3)],
                            "drill_mm": v["drill"],
                        }
                    )
            # 6b. Footprint-internal small thru_hole thermal pads inside the SMD pad (e.g. QFN EP)
            for pth in internal_pth:
                if pad.contains_point(pth.wx, pth.wy, margin=-0.02):
                    vippo_hits.append(
                        {
                            "source": "footprint_internal_pth",
                            "ref": fp.ref,
                            "pad": pad.number,
                            "internal_pad": pth.number,
                            "at": [round(pth.wx, 3), round(pth.wy, 3)],
                            "drill_mm": pth.drill,
                        }
                    )

            # 7. Large Exposed Thermal Pad (> 4.0 mm^2) paste coverage check
            if pad.area > 4.0 and ({"F.Paste", "B.Paste", "*.Paste"} & pad.layers):
                # In KiCad, paste_ratio=0.0 means 100% of pad area; negative reduces margin
                effective_coverage = 1.0 if (pad.paste_ratio is None or pad.paste_ratio >= 0.0) else max(0.0, (1.0 + 2.0 * pad.paste_ratio) ** 2)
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

    if vippo_hits:
        if not allow_vippo:
            violations.append(
                {
                    "code": "UNDECLARED_VIPPO_ON_SMD_PAD",
                    "vippo_count": len(vippo_hits),
                    "sources": sorted({h["source"] for h in vippo_hits}),
                    "hits_sample": vippo_hits[:10],
                    "detail": (
                        f"Detected {len(vippo_hits)} undeclared via-in-pad hit(s) on exposed SMD pads "
                        "(causes solder wicking unless IPC-4761 Type VII resin+cap POFV is explicitly ordered)."
                    ),
                }
            )
        else:
            warnings.append(
                {
                    "code": "VIPPO_DECLARED_VERIFY_FAB_TIER",
                    "vippo_count": len(vippo_hits),
                    "detail": "VIPPO allowed by flag; confirm 6L+ conditional POFV or 4L Standard manual quote in jlc_order_gate.py.",
                }
            )

    rc = EXIT_DESIGN_VIOLATION if violations else EXIT_PASS
    return rc, {
        "status": "DESIGN_VIOLATION" if violations else "PASS",
        "pcb": str(pcb_path),
        "board_mm": [round(bx1 - bx0, 2), round(by1 - by0, 2)],
        "populated_counts": {"front": len(front_asm), "back": len(back_asm), "total": len(assembled)},
        "vippo_hits_count": len(vippo_hits),
        "violation_count": len(violations),
        "warning_count": len(warnings),
        "violations": violations,
        "warnings": warnings,
    }


def _make_pcb(body: str) -> str:
    return (
        '(kicad_pcb (version 20240108)\n'
        '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
        f'{body}\n'
        ')\n'
    )


def run_self_test() -> int:
    with tempfile.TemporaryDirectory(prefix="placement_dfm_test_") as td:
        root = Path(td)

        # 1. Clean single-sided board with well-spaced parts
        clean_pcb = root / "clean.kicad_pcb"
        clean_pcb.write_text(
            _make_pcb(
                '  (footprint "Capacitor_SMD:C_0603" (layer "F.Cu") (at 10 10)\n'
                '    (property "Reference" "C1")\n'
                '    (pad "1" smd rect (at -0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
                '    (pad "2" smd rect (at 0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
                '  )\n'
                '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 20 10)\n'
                '    (property "Reference" "R1")\n'
                '    (pad "1" smd rect (at -0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
                '    (pad "2" smd rect (at 0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
                '  )\n'
            ),
            encoding="utf-8",
        )

        # 2. Violation board: back-side part + QFN-QFN too close + MLCC near edge + standalone via-in-pad + internal PTH in EP + mounting hole collision + large EP paste warning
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
                '  (via (at 15.4 15.0) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu"))\n'
                '  (footprint "Capacitor_SMD:C_0603" (layer "F.Cu") (at 1.0 15)\n'
                '    (property "Reference" "C_EDGE")\n'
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

        rc_clean, out_clean = analyze_pcb_placement(clean_pcb, max_assembly_sides=1, allow_vippo=False)
        rc_bad, out_bad = analyze_pcb_placement(bad_pcb, max_assembly_sides=1, allow_vippo=False)

        bad_codes = {v["code"] for v in out_bad["violations"]}
        warn_codes = {w["code"] for w in out_bad["warnings"]}
        vippo_v = next((v for v in out_bad["violations"] if v["code"] == "UNDECLARED_VIPPO_ON_SMD_PAD"), {})
        vippo_sources = set(vippo_v.get("sources", []))

        expected_codes = {
            "DOUBLE_SIDED_PLACEMENT_FORBIDDEN",
            "PACKAGE_PAIR_SPACING_VIOLATION",
            "MLCC_EDGE_FLEX_CRACK_RISK",
            "MOUNTING_HOLE_PAD_COLLISION",
            "UNDECLARED_VIPPO_ON_SMD_PAD",
        }
        ok = (
            rc_clean == EXIT_PASS
            and rc_bad == EXIT_DESIGN_VIOLATION
            and expected_codes.issubset(bad_codes)
            and vippo_sources == {"board_via", "footprint_internal_pth"}
            and "EP_WINDOW_PANE_PASTE_WARNING" in warn_codes
        )
        print(
            json.dumps(
                {
                    "self_test": "PASS" if ok else "FAIL",
                    "clean_rc": rc_clean,
                    "bad_rc": rc_bad,
                    "detected_violation_codes": sorted(bad_codes),
                    "vippo_sources": sorted(vippo_sources),
                    "detected_warning_codes": sorted(warn_codes),
                },
                indent=2,
            )
        )
        return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Physical & DFM/DFA placement verification gate for KiCad .kicad_pcb files."
    )
    parser.add_argument("--pcb", type=Path, help="Path to .kicad_pcb file")
    parser.add_argument(
        "--max-assembly-sides",
        type=int,
        default=1,
        choices=(1, 2),
        help="Maximum allowed populated component sides (default: 1 for Economic PCBA)",
    )
    parser.add_argument(
        "--allow-vippo",
        action="store_true",
        help="Allow declared IPC-4761 Type VII resin+cap VIPPO (downgrades undeclared VIPPO error to warning)",
    )
    parser.add_argument("--self-test", action="store_true", help="Run built-in DFM/spacing/VIPPO self-tests")
    args = parser.parse_args()

    if args.self_test:
        return run_self_test()

    if not args.pcb:
        parser.error("--pcb is required unless --self-test is specified")

    rc, result = analyze_pcb_placement(
        args.pcb,
        max_assembly_sides=args.max_assembly_sides,
        allow_vippo=args.allow_vippo,
    )
    print(json.dumps(result, indent=2))
    return rc


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Real-Gerber manufacturing geometry, zone-fill, paste-stencil & stackup gate powered by gerbonara + shapely + rtree (v6.2.0).

Audits the ACTUAL exported Gerber ZIP or folder:
  1. `.gbrjob` LayerNumber & L1..LN vs Gerber X2 `%TF.FileFunction` stackup consistency + duplicate-layer guard.
  2. Exact Gerber primitive-to-Shapely expansion (ZERO hole erasure, ZERO silent bounding-box fallback!):
       - CircleAperture (with exact inner hole subtraction when hole_dia > 0)
       - ObroundAperture (exact stadium capsule minus hole)
       - RectangleAperture & PolygonAperture (exact rotated corners / N-gon minus hole)
       - ApertureMacroInstance (dark/clear sub-primitive sequence in exact Gerber order)
       - Region / ArcPoly (curved arc approximation & inch-to-mm scaling)
       - Unconvertible or unsupported primitives record `unconverted_primitives` and fail closed (`exit 4`).
  3. Unfilled-Zone / Missing-Plane Gerber Detection (`UNFILLED_ZONE_GERBER`, exit 3):
       - Composites dark/clear polarity (`LPD`/`LPC`) properly (holed LPC clears ring without painting dark inside hole).
       - If `--pcb` is given, cross-checks every layer containing a non-keepout `(zone ...)` in `.kicad_pcb`
         (and fails closed with exit 4 if explicit `--pcb` is unreadable/missing).
       - Even without `--pcb`, flags any 4L+ inner reference plane (`L2`) containing zero poured Region copper.
  4. Real remaining solder-mask dam width between adjacent mask openings:
       - 1 oz green/red/yellow/blue/purple: >= 0.10 mm
       - 1 oz black/white/matte_black/matte_green: >= 0.13 mm
       - 2 oz all colors: >= 0.20 mm
  5. Zero silkscreen-on-solder-mask-opening overlap + silkscreen >= 0.15 mm stroke / >= 1.00 mm height.
  6. Plated through-hole & routed-slot (Excellon `.drl` `Flash` + `G85` `Line`) minimum copper annular ring
     audit across ALL plated diameters (no naive `<= 0.45 mm` skip!) on L1 & bottom copper layers
     (2L >= 0.18 mm, 4L+ >= 0.13 mm). Fails closed (`exit 4`) on unparseable Excellon files.
  7. Optional Paste Stencil CAM Audit (`--stencil-thickness-mm` / `--stencil-spec` / `--check-stencil`):
     delegates to `stencil_gate.py` for exact Area Ratio (>= 0.66), Aspect Ratio (>= 1.5), web & step-stencil checks.

Semantic exit codes:
    0 = PASS (all Gerber X2, zone-fill, mask dam, annular ring, silkscreen & optional stencil checks passed)
    1 = TOOL_MISSING_FAIL_CLOSED (`gerbonara`, `shapely`, or `rtree` not installed)
    3 = DESIGN_VIOLATION (unfilled zone Gerber, stackup mismatch, narrow mask dam, thin annular ring, silk/stencil defect)
    4 = VALIDATION_INCOMPLETE (missing/corrupt Gerber/Excellon, unconverted primitives, duplicate layers, unreadable --pcb)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
import tempfile
import warnings
import zipfile
from pathlib import Path
from typing import Any


EXAMPLE_SPEC = r"""{
  "_example_template": true,
  "default_thickness_mm": 0.10,
  "thickness_regions": [
    {
      "name": "fine_pitch",
      "side": "Top",
      "bbox": [10, 10, 20, 20],
      "thickness_mm": 0.08
    }
  ]
}"""


def _emit_report(report: dict[str, Any], exit_code: int, out: Path | None = None) -> None:
    payload = _report_json(report, exit_code)
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(payload + "\n", encoding="utf-8")
    print(payload)


def _report_json(report: dict[str, Any], exit_code: int) -> str:
    """Serialize a CLI report, preserving the gate's native result fields."""
    report = dict(report)
    report["tool_sha256"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    report["exit_code"] = exit_code
    report.setdefault("status", report.get("self_test", "ERROR" if exit_code else "PASS"))
    findings = report.setdefault("findings", report.get("violations", []))
    if not findings and (exit_code or report.get("error")):
        findings = [{
            "code": report.get("reason", report.get("code", report["status"])),
            "detail": report.get("error") or report.get("detail") or report["status"],
        }]
        report["findings"] = findings
    report.setdefault("summary", {"finding_count": len(findings)})
    return json.dumps(report, indent=2)


EXIT_PASS = 0
EXIT_TOOL_MISSING = 1
EXIT_DESIGN_VIOLATION = 3
EXIT_VALIDATION_INCOMPLETE = 4

MAX_ZIP_ENTRY_BYTES = 100 * 1024 * 1024  # 100 MiB safety cap per archive member

_SILK_LAYERS: set[str] = {"F.SilkS", "B.SilkS", "F.Silkscreen", "B.Silkscreen"}
_NON_ASSEMBLED_REF_RE = re.compile(r"^(?:H|MH|FID|TP|LOGO|MECH)(?:\d*$|[_-].*$)", re.IGNORECASE)
_POLARIZED_OR_IC_REF_RE = re.compile(r"^(?:IC|LED|PS|U|J|D|Q|T|Y)(?:\d|$|_)", re.IGNORECASE)

try:
    from gerbonara import ExcellonFile, GerberFile
    from gerbonara import apertures as gerb_apertures
    from gerbonara import graphic_primitives as gp
    from gerbonara.graphic_objects import Arc, Flash, Line, Region
    from rtree import index as rtree_index
    from shapely.geometry import LineString, Point, Polygon
    from shapely.ops import unary_union
    DEPS_OK = True
    DEPS_ERR = ""
except Exception as _exc:
    DEPS_OK = False
    DEPS_ERR = str(_exc)


def min_mask_dam_mm(copper_oz: float, mask_color: str) -> float:
    if copper_oz >= 2.0 - 1e-6:
        return 0.20
    c = re.sub(r"[\s\-]+", "_", mask_color.strip().lower())
    if c in ("black", "white", "matte_black", "matte_green"):
        return 0.13
    return 0.10


def _unit_scale_mm(obj: Any) -> float:
    u = str(getattr(obj, "unit", "mm") or "mm").strip().lower()
    if u in ("in", "inch", "inches"):
        return 25.4
    return 1.0


def _aperture_width_mm(ap: Any, scale: float = 1.0) -> float:
    if ap is None:
        return 0.0
    ap_scale = _unit_scale_mm(ap) if getattr(ap, "unit", None) is not None else scale
    if hasattr(ap, "diameter") and ap.diameter is not None:
        return float(ap.diameter) * ap_scale
    w = getattr(ap, "w", None)
    h = getattr(ap, "h", None)
    if w is not None and h is not None:
        return float(min(w, h)) * ap_scale
    bb = ap.bounding_box() if hasattr(ap, "bounding_box") else None
    if bb:
        return float(min(abs(bb[1][0] - bb[0][0]), abs(bb[1][1] - bb[0][1]))) * ap_scale
    return 0.0


def _sample_arc_pts_abs(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    cx: float,
    cy: float,
    clockwise: bool,
    max_chord_error_mm: float = 0.002,
) -> list[tuple[float, float]]:
    """Sample circular arc from (x1, y1) to (x2, y2) around absolute center (cx, cy)."""
    r = math.hypot(x1 - cx, y1 - cy)
    if r < 1e-9:
        return [(x1, y1), (x2, y2)]
    a1 = math.atan2(y1 - cy, x1 - cx)
    if math.hypot(x2 - x1, y2 - y1) <= 1e-6:
        delta = -2.0 * math.pi if clockwise else 2.0 * math.pi
    else:
        a2 = math.atan2(y2 - cy, x2 - cx)
        if clockwise:
            delta = a2 - a1
            if delta >= -1e-9:
                delta -= 2.0 * math.pi
        else:
            delta = a2 - a1
            if delta <= 1e-9:
                delta += 2.0 * math.pi
    # Sagitta = 2 R sin²(theta / 4). This form is stable for large radii.
    max_angle = 4 * math.asin(math.sqrt(min(1.0, max_chord_error_mm / (2 * r))))
    steps = max(1, math.ceil(abs(delta) / min(math.pi / 32, max_angle)))
    pts = [(x1, y1)]
    for k in range(1, steps):
        ang = a1 + delta * (k / steps)
        pts.append((cx + r * math.cos(ang), cy + r * math.sin(ang)))
    pts.append((x2, y2))
    return pts


def _rotated_rect_polygon(cx: float, cy: float, w: float, h: float, rotation_rad: float = 0.0) -> Any | None:
    """Exact rotated rectangle polygon centered at (cx, cy) rotated CCW by rotation_rad.

    NOTE: Avoids gerbonara's Rectangle.to_arc_poly() which computes an axis-aligned inflated box on rotation.
    """
    hw = float(w) / 2.0
    hh = float(h) / 2.0
    if not (math.isfinite(cx) and math.isfinite(cy) and math.isfinite(hw) and math.isfinite(hh) and math.isfinite(rotation_rad)):
        raise ValueError(f"Non-finite rectangle parameters: cx={cx}, cy={cy}, w={w}, h={h}, rot={rotation_rad}")
    if hw <= 1e-9 or hh <= 1e-9:
        return None
    c = math.cos(float(rotation_rad))
    s = math.sin(float(rotation_rad))
    corners = [
        (float(cx) + dx * c - dy * s, float(cy) + dx * s + dy * c)
        for dx, dy in ((-hw, -hh), (hw, -hh), (hw, hh), (-hw, hh))
    ]
    poly = Polygon(corners)
    if not poly.is_valid:
        poly = poly.buffer(0)
    return poly if not poly.is_empty else None


def _primitive_to_shapely(prim: Any) -> Any | None:
    """Convert a single gerbonara GraphicPrimitive (already in mm) to an exact Shapely geometry."""
    if isinstance(prim, gp.Circle):
        x, y, r = float(prim.x), float(prim.y), float(prim.r)
        if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(r)) or r < 0.0:
            raise ValueError(f"Invalid Circle primitive: x={x}, y={y}, r={r}")
        if r <= 1e-9:
            return None
        return Point(x, y).buffer(r, quad_segs=64)

    if isinstance(prim, gp.Rectangle):
        return _rotated_rect_polygon(
            float(prim.x),
            float(prim.y),
            float(prim.w),
            float(prim.h),
            float(getattr(prim, "rotation", 0.0) or 0.0),
        )

    if isinstance(prim, gp.Line):
        x1, y1 = float(prim.x1), float(prim.y1)
        x2, y2 = float(prim.x2), float(prim.y2)
        w = float(prim.width)
        if not all(math.isfinite(v) for v in (x1, y1, x2, y2, w)) or w < 0.0:
            raise ValueError(f"Invalid Line primitive: ({x1},{y1})->({x2},{y2}) w={w}")
        r = w / 2.0
        if r <= 1e-9:
            return None
        if math.hypot(x2 - x1, y2 - y1) <= 1e-9:
            return Point(x1, y1).buffer(r, quad_segs=64)
        return LineString([(x1, y1), (x2, y2)]).buffer(r, quad_segs=64)

    if isinstance(prim, gp.Arc):
        x1, y1 = float(prim.x1), float(prim.y1)
        x2, y2 = float(prim.x2), float(prim.y2)
        cx, cy = float(prim.cx), float(prim.cy)
        w = float(prim.width)
        if not all(math.isfinite(v) for v in (x1, y1, x2, y2, cx, cy, w)) or w < 0.0:
            raise ValueError(f"Invalid Arc primitive: ({x1},{y1})->({x2},{y2}) c=({cx},{cy}) w={w}")
        r = w / 2.0
        if r <= 1e-9:
            return None
        pts = _sample_arc_pts_abs(x1, y1, x2, y2, cx, cy, bool(prim.clockwise))
        if len(pts) < 2:
            return Point(x1, y1).buffer(r, quad_segs=32)
        return LineString(pts).buffer(r, quad_segs=16)

    if isinstance(prim, gp.ArcPoly):
        outline = getattr(prim, "outline", None)
        if not outline or len(outline) < 2:
            return None
        arc_centers = getattr(prim, "arc_centers", None) or []
        if any(ac is not None for ac in arc_centers):
            approx = prim.approximate_arcs(max_error=1e-3, clip_max_error=True)
            pts_raw = approx.outline
        else:
            pts_raw = outline
        pts = [(float(p[0]), float(p[1])) for p in pts_raw]
        if len(pts) < 3:
            return None
        for px, py in pts:
            if not (math.isfinite(px) and math.isfinite(py)):
                raise ValueError(f"Non-finite ArcPoly vertex: ({px}, {py})")
        poly = Polygon(pts)
        if not poly.is_valid:
            poly = poly.buffer(0)
        return poly if not poly.is_empty else None

    raise TypeError(f"Unsupported Gerber graphic primitive type: {type(prim).__name__}")


def _obj_to_shapely(
    obj: Any,
    ignore_polarity: bool = False,
    unconverted: list[dict[str, Any]] | None = None,
) -> Any | None:
    """Convert a gerbonara GraphicObject into an exact mm-unit Shapely geometry.

    NEVER silently falls back to a coarse bounding box!
    - Preserves circular/rectangular/obround/polygon inner holes (`hole_dia > 0`).
    - Expands ApertureMacroInstance dark/clear sub-primitives in exact sequence.
    - Builds a Flash's intrinsic positive geometry first so LPC clears the ring without painting dark inside holes.
    - Records any unconvertible/unknown primitive into `unconverted` so callers fail closed (`exit 4`).
    """
    if not ignore_polarity and not getattr(obj, "polarity_dark", True):
        return None

    def _record_err(reason: str) -> None:
        if unconverted is not None:
            ap_obj = getattr(obj, "aperture", None)
            unconverted.append(
                {
                    "object_type": type(obj).__name__,
                    "aperture_type": type(ap_obj).__name__ if ap_obj is not None else None,
                    "detail": reason,
                }
            )

    try:
        if isinstance(obj, Flash):
            ap = getattr(obj, "aperture", None)
            if ap is None:
                _record_err("Flash has no aperture")
                return None
            conv = obj.converted("mm")
            # Always expand intrinsic positive aperture geometry (dark=True) so holes/clear macro sub-primitives
            # subtract from the flash body rather than painting spurious dark copper when the Flash itself is LPC!
            prims = list(ap.flash(float(conv.x), float(conv.y), "mm", True))
            geom: Any | None = None
            for prim in prims:
                pg = _primitive_to_shapely(prim)
                if pg is None or pg.is_empty:
                    continue
                if getattr(prim, "polarity_dark", True):
                    geom = pg if geom is None else geom.union(pg)
                else:
                    if geom is not None and not geom.is_empty:
                        geom = geom.difference(pg)
            if geom is not None and not geom.is_valid:
                geom = geom.buffer(0)
            return geom if (geom is not None and not geom.is_empty) else None

        if isinstance(obj, Line):
            ap = getattr(obj, "aperture", None)
            if isinstance(ap, gerb_apertures.RectangleAperture):
                conv = obj.converted("mm")
                ap_scale = _unit_scale_mm(ap)
                w = float(ap.w) * ap_scale
                h = float(ap.h) * ap_scale
                r1 = _rotated_rect_polygon(float(conv.x1), float(conv.y1), w, h, 0.0)
                r2 = _rotated_rect_polygon(float(conv.x2), float(conv.y2), w, h, 0.0)
                if r1 is None or r2 is None:
                    return None
                return unary_union([r1, r2]).convex_hull
            prims = list(obj.to_primitives("mm"))
            geoms = [pg for pg in (_primitive_to_shapely(p) for p in prims) if pg is not None and not pg.is_empty]
            return unary_union(geoms) if geoms else None

        if isinstance(obj, (Arc, Region)):
            prims = list(obj.to_primitives("mm"))
            geoms = [pg for pg in (_primitive_to_shapely(p) for p in prims) if pg is not None and not pg.is_empty]
            return unary_union(geoms) if geoms else None

        _record_err(f"Unsupported Gerber object type: {type(obj).__name__}")
        return None
    except Exception as exc:
        _record_err(f"{type(exc).__name__}: {exc}")
        return None


def _composite_polarity_geoms(
    objects: list[Any],
    unconverted: list[dict[str, Any]] | None = None,
) -> tuple[list[Any], bool]:
    """Return effective dark geometries after subtracting any subsequent LPC (clear polarity) objects."""
    has_clear = any(not getattr(o, "polarity_dark", True) for o in objects)
    if not has_clear:
        geoms = []
        for obj in objects:
            g = _obj_to_shapely(obj, ignore_polarity=False, unconverted=unconverted)
            if g is not None and not g.is_empty:
                geoms.append(g)
        return geoms, False

    active: list[Any] = []
    for obj in objects:
        g = _obj_to_shapely(obj, ignore_polarity=True, unconverted=unconverted)
        if g is None or g.is_empty:
            continue
        if getattr(obj, "polarity_dark", True):
            active.append(g)
        else:
            gb = g.bounds
            next_active: list[Any] = []
            for prev in active:
                pb = prev.bounds
                if not (pb[2] < gb[0] or gb[2] < pb[0] or pb[3] < gb[1] or gb[3] < pb[1]):
                    diff = prev.difference(g)
                    if not diff.is_empty:
                        next_active.append(diff)
                else:
                    next_active.append(prev)
            active = next_active
    return active, True


def _parse_gerber_strict(raw_text: str, filename: str, unconverted: list[dict[str, Any]] | None = None) -> GerberFile:
    """Parse Gerber string while capturing unsupported aperture transform/block statements (LM/LR/LS/AB)."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        gf = GerberFile.from_string(raw_text, filename=filename)
    if unconverted is not None:
        for w in caught:
            msg = str(w.message)
            # Flag unsupported Gerber geometry-mutating commands that gerbonara ignores
            if re.search(r'"(LM|LR|LS|AB|SR)', msg):
                unconverted.append(
                    {
                        "file": filename,
                        "object_type": "GerberStatement",
                        "aperture_type": None,
                        "detail": f"Unsupported Gerber statement ignored by parser: {msg}",
                    }
                )
    return gf


def _extract_pcb_zone_layers(pcb_path: Path) -> tuple[set[str] | None, str | None]:
    """Return (zone_layers, error). Fails closed if explicit --pcb is missing or unreadable."""
    if not pcb_path.is_file():
        return None, f"Explicit --pcb file not found: {pcb_path}"
    try:
        txt = pcb_path.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:
        return None, f"Failed to read --pcb {pcb_path}: {exc}"
    if "(kicad_pcb" not in txt:
        return None, f"Explicit --pcb file does not contain (kicad_pcb ...): {pcb_path}"

    zone_layers: set[str] = set()
    idx = 0
    n = len(txt)
    while idx < n:
        pos = txt.find("(zone", idx)
        if pos == -1:
            break
        depth = 0
        j = pos
        in_str = False
        while j < n:
            ch = txt[j]
            if ch == '"' and (j == 0 or txt[j - 1] != "\\"):
                in_str = not in_str
            elif not in_str:
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        j += 1
                        break
            j += 1
        block = txt[pos:j]
        idx = j
        if "(keepout" in block:
            continue
        m_lay = re.search(r'\(layer\s+"([^"]+\.Cu)"\)', block)
        if m_lay:
            zone_layers.add(m_lay.group(1))
        m_lays = re.search(r'\(layers\s+([^)]+)\)', block)
        if m_lays:
            for ltok in re.findall(r'"([^"]+\.Cu)"', m_lays.group(1)):
                zone_layers.add(ltok)
    return zone_layers, None


def _parse_pcb_sexpr_simple(text: str) -> list[Any]:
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


def _unq_tok(val: Any) -> str:
    s = str(val)
    return s[1:-1] if len(s) >= 2 and s[0] == '"' and s[-1] == '"' else s


def _s_child(node: list[Any], tag: str) -> list[Any] | None:
    for ch in node[1:]:
        if isinstance(ch, list) and ch and _unq_tok(ch[0]) == tag:
            return ch
    return None


def _s_children(node: list[Any], tag: str) -> list[list[Any]]:
    return [ch for ch in node[1:] if isinstance(ch, list) and ch and _unq_tok(ch[0]) == tag]


def _s_is_hidden(node: list[Any]) -> bool:
    if any(isinstance(x, str) and _unq_tok(x) == "hide" for x in node[1:]):
        return True
    hc = _s_child(node, "hide")
    if hc and len(hc) >= 2 and _unq_tok(hc[1]).lower() == "yes":
        return True
    eff = _s_child(node, "effects")
    if eff:
        if any(isinstance(x, str) and _unq_tok(x) == "hide" for x in eff[1:]):
            return True
        eh = _s_child(eff, "hide")
        if eh and len(eh) >= 2 and _unq_tok(eh[1]).lower() == "yes":
            return True
    return False


def _audit_pcb_silk_coverage(
    pcb_path: Path,
    assembly_drawing_only: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    txt = pcb_path.read_text(encoding="utf-8", errors="replace")
    tree = _parse_pcb_sexpr_simple(txt)
    pcb_node = next((n for n in tree if isinstance(n, list) and n and _unq_tok(n[0]) == "kicad_pcb"), None)
    if pcb_node is None:
        return (
            {
                "assembled_footprint_count": 0,
                "visible_refdes_count": 0,
                "refdes_coverage_ratio": 0.0,
                "polarized_or_ic_count": 0,
                "polarized_with_silk_count": 0,
                "assembly_drawing_only": bool(assembly_drawing_only),
            },
            [],
            [],
        )

    assembled_footprint_count = 0
    visible_refdes_count = 0
    polarized_or_ic_count = 0
    polarized_with_silk_count = 0

    for fp in _s_children(pcb_node, "footprint") + _s_children(pcb_node, "module"):
        fp_ref = ""
        for prop in _s_children(fp, "property"):
            if len(prop) >= 3 and _unq_tok(prop[1]) == "Reference":
                fp_ref = _unq_tok(prop[2]).strip()
                break
        if not fp_ref:
            for ft in _s_children(fp, "fp_text"):
                if len(ft) >= 3 and _unq_tok(ft[1]) == "reference":
                    fp_ref = _unq_tok(ft[2]).strip()
                    break

        elec_pad_count = 0
        for p in _s_children(fp, "pad"):
            ptype = _unq_tok(p[2]).lower() if len(p) >= 3 else ""
            if ptype == "np_thru_hole":
                continue
            lay_c = _s_child(p, "layers")
            layers = {_unq_tok(x) for x in lay_c[1:]} if lay_c else set()
            if not layers or any(l.endswith(".Cu") or l == "*.Cu" or l.upper() == "F&B.CU" for l in layers):
                elec_pad_count += 1

        if elec_pad_count == 0 or (fp_ref and _NON_ASSEMBLED_REF_RE.match(fp_ref)):
            continue

        assembled_footprint_count += 1

        has_visible_ref = False
        for tag_kind, match_key in (("property", "Reference"), ("fp_text", "reference")):
            for tnode in _s_children(fp, tag_kind):
                if len(tnode) < 3 or _unq_tok(tnode[1]) != match_key:
                    continue
                if _s_is_hidden(tnode) or not _unq_tok(tnode[2]).strip():
                    continue
                lay = _s_child(tnode, "layer")
                lstr = _unq_tok(lay[1]) if lay and len(lay) >= 2 else ""
                if lstr in _SILK_LAYERS:
                    has_visible_ref = True
                    break
            if has_visible_ref:
                break
        if has_visible_ref:
            visible_refdes_count += 1

        is_pol_or_ic = (bool(fp_ref) and bool(_POLARIZED_OR_IC_REF_RE.match(fp_ref))) or elec_pad_count >= 4
        if is_pol_or_ic:
            polarized_or_ic_count += 1
            has_silk_gfx = False
            for gtag in ("fp_line", "fp_arc", "fp_circle", "fp_poly", "fp_rect"):
                for gnode in _s_children(fp, gtag):
                    gl = _s_child(gnode, "layer")
                    gl_s = _unq_tok(gl[1]) if gl and len(gl) >= 2 else ""
                    if gl_s in _SILK_LAYERS:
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


def _kicad_layer_to_lnum(layer_name: str, total_layers: int) -> str:
    if layer_name == "F.Cu":
        return "L1"
    if layer_name == "B.Cu":
        return f"L{total_layers}"
    m = re.fullmatch(r"In(\d+)\.Cu", layer_name)
    if m:
        return f"L{int(m.group(1)) + 1}"
    return layer_name


def _classify_layer(filename: str, file_attrs: dict[str, Any]) -> tuple[str, str]:
    ff = file_attrs.get(".FileFunction")
    if isinstance(ff, (list, tuple)) and ff:
        head = str(ff[0]).lower()
        tail = [str(x) for x in ff[1:]]
        if head == "copper":
            return "copper", (tail[0] if tail else "L?")
        if head == "soldermask":
            side = "Top" if any(t.lower() == "top" for t in tail) else ("Bot" if any(t.lower() in ("bot", "bottom") for t in tail) else "Unknown")
            return "soldermask", side
        if head in ("legend", "silkscreen"):
            side = "Top" if any(t.lower() == "top" for t in tail) else ("Bot" if any(t.lower() in ("bot", "bottom") for t in tail) else "Unknown")
            return "silkscreen", side
        if head == "profile":
            return "profile", "Edge"
        if head == "paste":
            side = "Top" if any(t.lower() == "top" for t in tail) else "Bot"
            return "paste", side

    fn = filename.lower()
    if fn.endswith(".gtl") or "f_cu" in fn or "f.cu" in fn:
        return "copper", "L1"
    if fn.endswith(".gbl") or "b_cu" in fn or "b.cu" in fn:
        return "copper", "Bot"
    m_in = re.search(r"in(\d+)_cu|\.g(\d+)", fn)
    if m_in:
        idx = int(m_in.group(1) or m_in.group(2))
        return "copper", f"L{idx + 1}"
    if fn.endswith(".gts") or "f_mask" in fn or "f.mask" in fn:
        return "soldermask", "Top"
    if fn.endswith(".gbs") or "b_mask" in fn or "b.mask" in fn:
        return "soldermask", "Bot"
    if fn.endswith(".gto") or "f_silks" in fn or "f_silkscreen" in fn or "f.silks" in fn or "f.silkscreen" in fn:
        return "silkscreen", "Top"
    if fn.endswith(".gbo") or "b_silks" in fn or "b_silkscreen" in fn or "b.silks" in fn or "b.silkscreen" in fn:
        return "silkscreen", "Bot"
    if fn.endswith(".gtp") or "f_paste" in fn or "f.paste" in fn or "paste_top" in fn or "top_paste" in fn:
        return "paste", "Top"
    if fn.endswith(".gbp") or "b_paste" in fn or "b.paste" in fn or "paste_bot" in fn or "bot_paste" in fn or "bottom_paste" in fn:
        return "paste", "Bot"
    if fn.endswith((".gm1", ".gko")) or "edge_cuts" in fn or "edge.cuts" in fn or "profile" in fn:
        return "profile", "Edge"
    return "other", ""


def _load_gerber_inputs(gerber_path: Path) -> tuple[list[tuple[str, bytes]], list[tuple[str, bytes]], dict[str, Any] | None, str | None]:
    gerber_files: list[tuple[str, bytes]] = []
    drill_files: list[tuple[str, bytes]] = []
    gbrjob: dict[str, Any] | None = None
    g_exts = (".gbr", ".gtl", ".gbl", ".gts", ".gbs", ".gto", ".gbo", ".gtp", ".gbp", ".gm1", ".gko", ".g1", ".g2", ".g3", ".g4")

    if gerber_path.is_file() and gerber_path.suffix.lower() == ".zip":
        try:
            with zipfile.ZipFile(gerber_path, "r") as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    if info.file_size > MAX_ZIP_ENTRY_BYTES:
                        return [], [], None, f"ZIP entry '{info.filename}' exceeds {MAX_ZIP_ENTRY_BYTES} byte safety limit."
                    name = Path(info.filename).name
                    raw = zf.read(info)
                    if name.lower().endswith(".gbrjob"):
                        gbrjob = json.loads(raw.decode("utf-8", errors="replace"))
                    elif name.lower().endswith(g_exts):
                        gerber_files.append((name, raw))
                    elif name.lower().endswith((".drl", ".xln")):
                        drill_files.append((name, raw))
        except Exception as exc:
            return [], [], None, f"Failed to read Gerber ZIP {gerber_path}: {exc}"
    elif gerber_path.is_dir():
        root_resolved = gerber_path.resolve()
        for p in sorted(gerber_path.rglob("*")):
            if not p.is_file():
                continue
            try:
                p.resolve().relative_to(root_resolved)
            except ValueError:
                continue  # Ignore symlinks escaping gerber_path
            name = p.name
            try:
                if name.lower().endswith(".gbrjob"):
                    gbrjob = json.loads(p.read_text(encoding="utf-8", errors="replace"))
                elif name.lower().endswith(g_exts):
                    gerber_files.append((name, p.read_bytes()))
                elif name.lower().endswith((".drl", ".xln")):
                    drill_files.append((name, p.read_bytes()))
            except Exception as exc:
                return [], [], None, f"Failed to read Gerber file '{p}': {exc}"
    else:
        return [], [], None, f"Gerber path must be a .zip file or directory: {gerber_path}"

    if not gerber_files:
        return [], drill_files, gbrjob, f"No Gerber layer files found in {gerber_path}"
    return gerber_files, drill_files, gbrjob, None


def audit_gerbers(
    gerber_path: Path,
    copper_oz: float = 1.0,
    mask_color: str = "green",
    pcb_path: Path | None = None,
    min_silk_stroke_mm: float = 0.15,
    min_silk_height_mm: float = 1.00,
    stencil_thickness_mm: float | None = None,
    stencil_spec: Path | None = None,
    check_stencil: bool = False,
    min_area_ratio: float | None = None,
    min_aspect_ratio: float | None = None,
    min_web_mm: float | None = None,
    assembly_drawing_only: bool = False,
) -> tuple[int, dict[str, Any]]:
    if not DEPS_OK:
        return EXIT_TOOL_MISSING, {
            "status": "TOOL_MISSING_FAIL_CLOSED",
            "error": f"Required Python dependencies missing (gerbonara/shapely/rtree): {DEPS_ERR}",
        }

    if not (math.isfinite(copper_oz) and copper_oz > 0):
        return EXIT_VALIDATION_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": f"Invalid copper_oz={copper_oz}"}

    pcb_zone_layers: set[str] | None = None
    silk_coverage: dict[str, Any] | None = None
    cov_violations: list[dict[str, Any]] = []
    cov_warnings: list[dict[str, Any]] = []
    if pcb_path is not None:
        pcb_zone_layers, pcb_err = _extract_pcb_zone_layers(pcb_path)
        if pcb_err:
            return EXIT_VALIDATION_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": pcb_err}
        silk_coverage, cov_violations, cov_warnings = _audit_pcb_silk_coverage(
            pcb_path, assembly_drawing_only=assembly_drawing_only
        )

    raw_files, drill_files, gbrjob, err = _load_gerber_inputs(gerber_path)
    if err:
        return EXIT_VALIDATION_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": err}

    req_dam = min_mask_dam_mm(copper_oz, mask_color)
    violations: list[dict[str, Any]] = list(cov_violations)
    warnings_out: list[dict[str, Any]] = list(cov_warnings)
    unconverted_primitives: list[dict[str, Any]] = []

    copper_layers: dict[str, tuple[str, GerberFile]] = {}
    mask_files: dict[str, GerberFile] = {}
    silk_files: dict[str, GerberFile] = {}
    paste_files_found: dict[str, str] = {}
    profile_gf: GerberFile | None = None
    has_profile = False
    x2_map: dict[str, Any] = {}
    duplicate_layers: list[dict[str, str]] = []

    for fname, data in raw_files:
        try:
            gf = _parse_gerber_strict(data.decode("utf-8", errors="replace"), filename=fname, unconverted=unconverted_primitives)
        except Exception as exc:
            return EXIT_VALIDATION_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "error": f"Failed to parse Gerber '{fname}': {exc}",
            }
        attrs = getattr(gf, "file_attrs", {}) or {}
        role, tag = _classify_layer(fname, attrs)
        x2_map[fname] = {"role": role, "tag": tag, "x2_file_function": list(attrs[".FileFunction"]) if ".FileFunction" in attrs else None}
        if role == "copper":
            if tag in copper_layers:
                duplicate_layers.append({"role": role, "tag": tag, "existing": copper_layers[tag][0], "duplicate": fname})
            copper_layers[tag] = (fname, gf)
        elif role == "soldermask" and tag in ("Top", "Bot"):
            if tag in mask_files:
                duplicate_layers.append({"role": role, "tag": tag, "duplicate": fname})
            mask_files[tag] = gf
        elif role == "silkscreen" and tag in ("Top", "Bot"):
            if tag in silk_files:
                duplicate_layers.append({"role": role, "tag": tag, "duplicate": fname})
            silk_files[tag] = gf
        elif role == "paste" and tag in ("Top", "Bot"):
            paste_files_found[tag] = fname
        elif role == "profile":
            has_profile = True
            profile_gf = gf

    if duplicate_layers:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "code": "DUPLICATE_GERBER_LAYER",
            "duplicates": duplicate_layers,
            "error": f"Archive/folder contains duplicate Gerber files for the same layer: {duplicate_layers}",
        }

    n_copper = len(copper_layers)
    if n_copper == 0:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "code": "FAB_PACKAGE_NO_COPPER_LAYERS",
            "gerber_source": str(gerber_path),
            "copper_layers_found": 0,
            "has_profile": has_profile,
            "error": (
                "Gerber package contains 0 copper layers (e.g. Edge.Cuts-only archive); "
                "refusing vacuous PASS on non-manufacturable package."
            ),
        }
    if "Bot" in copper_layers and f"L{n_copper}" not in copper_layers:
        copper_layers[f"L{n_copper}"] = copper_layers.pop("Bot")

    # Compute approximate board area from Profile Gerber (for sanity reporting)
    board_area_mm2: float | None = None
    if profile_gf is not None:
        p_geoms, _ = _composite_polarity_geoms(profile_gf.objects, unconverted=unconverted_primitives)
        if p_geoms:
            pu = unary_union(p_geoms)
            bx0, by0, bx1, by1 = pu.bounds
            board_area_mm2 = round((bx1 - bx0) * (by1 - by0), 2)
        else:
            pbb = profile_gf.bounding_box("mm")
            if pbb is not None:
                (bx0, by0), (bx1, by1) = pbb
                board_area_mm2 = round(abs(bx1 - bx0) * abs(by1 - by0), 2)

    # 1. .gbrjob vs actual Gerber X2 stackup consistency
    if not has_profile:
        violations.append(
            {
                "code": "MISSING_PROFILE_OUTLINE_GERBER",
                "detail": "No Edge.Cuts / Profile Gerber layer found in fabrication package.",
            }
        )
    if gbrjob is not None:
        decl_layers = (gbrjob.get("GeneralSpecs") or {}).get("LayerNumber")
        if decl_layers is not None and int(decl_layers) != n_copper:
            violations.append(
                {
                    "code": "GBRJOB_STACKUP_MISMATCH",
                    "gbrjob_layer_number": int(decl_layers),
                    "actual_copper_gerbers": n_copper,
                    "copper_files": [f for f, _ in copper_layers.values()],
                    "detail": f".gbrjob declares LayerNumber={decl_layers}, but ZIP contains {n_copper} copper Gerber file(s).",
                }
            )
        x2_copper_tags = [
            str(x2_map[f]["x2_file_function"][1])
            for f, _ in copper_layers.values()
            if x2_map[f]["x2_file_function"] and len(x2_map[f]["x2_file_function"]) >= 2
        ]
        if decl_layers is not None and x2_copper_tags:
            expected_tags = {f"L{i}" for i in range(1, int(decl_layers) + 1)}
            missing_tags = sorted(expected_tags - set(x2_copper_tags))
            if missing_tags:
                violations.append(
                    {
                        "code": "GBRJOB_MISSING_COPPER_X2_LAYERS",
                        "missing_layers": missing_tags,
                        "found_layers": sorted(set(x2_copper_tags)),
                        "detail": f"Expected Gerber X2 copper layers {sorted(expected_tags)}, missing {missing_tags}.",
                    }
                )

    # 2. Unfilled-Zone / Missing-Plane Copper Gerber Audit (using TRUE polygons + polarity compositing!)
    zone_layer_stats: dict[str, dict[str, Any]] = {}
    all_cu_geoms_cache: dict[str, list[Any]] = {}
    for ltag, (fname, gf) in sorted(copper_layers.items()):
        # Convert ALL copper objects to catch any unconverted primitives/macros on any copper layer
        cu_all, _ = _composite_polarity_geoms(gf.objects, unconverted=unconverted_primitives)
        all_cu_geoms_cache[ltag] = cu_all
        region_all = [o for o in gf.objects if isinstance(o, Region)]
        dark_regions = [o for o in region_all if getattr(o, "polarity_dark", True)]
        # Composite all Region dark+clear objects (plus any clear cutouts on copper layer)
        region_and_clear = [o for o in gf.objects if isinstance(o, Region) or not getattr(o, "polarity_dark", True)]
        eff_region_geoms, had_cu_clear = _composite_polarity_geoms(region_and_clear)
        if eff_region_geoms:
            merged_cu = unary_union(eff_region_geoms)
            region_area = float(merged_cu.area)
        else:
            region_area = 0.0
        zone_layer_stats[ltag] = {
            "file": fname,
            "total_objects": len(gf.objects),
            "region_count": len(dark_regions),
            "region_area_mm2": round(region_area, 2),
            "clear_polarity_composited": had_cu_clear,
            "fill_pct_of_board_bbox": round(100.0 * region_area / board_area_mm2, 1) if board_area_mm2 and board_area_mm2 > 0 else None,
        }

    expected_zone_ltags: set[str] = set()
    if pcb_zone_layers is not None:
        for klay in pcb_zone_layers:
            expected_zone_ltags.add(_kicad_layer_to_lnum(klay, n_copper))
    elif n_copper >= 4 and "L2" in copper_layers:
        l2_st = zone_layer_stats["L2"]
        if l2_st["region_count"] == 0 and l2_st["total_objects"] < 25:
            expected_zone_ltags.add("L2")

    for ltag in sorted(expected_zone_ltags):
        st = zone_layer_stats.get(ltag)
        if st is None or st["region_count"] == 0 or st["region_area_mm2"] < 1.0:
            violations.append(
                {
                    "code": "UNFILLED_ZONE_GERBER",
                    "layer": ltag,
                    "file": st["file"] if st else None,
                    "region_count": st["region_count"] if st else 0,
                    "region_area_mm2": st["region_area_mm2"] if st else 0.0,
                    "detail": (
                        f"Copper layer {ltag} has a declared zone/plane but exported Gerber contains "
                        f"NO poured copper regions (area={st['region_area_mm2'] if st else 0.0} mm^2). "
                        "Refill and SAVE zones into .kicad_pcb before exporting Gerbers!"
                    ),
                }
            )

    # 3. Solder-mask dam width + 4. Silkscreen-on-mask-opening (with exact polygon & LPC clear-polarity compositing)
    mask_stats: dict[str, Any] = {}
    silk_stats: dict[str, Any] = {}

    for side in ("Top", "Bot"):
        mask_geoms: list[Any] = []
        idx_mask = rtree_index.Index()
        if side in mask_files:
            mask_geoms, _ = _composite_polarity_geoms(mask_files[side].objects, unconverted=unconverted_primitives)
            for i, g in enumerate(mask_geoms):
                idx_mask.insert(i, g.bounds)

            narrow_dams: list[dict[str, Any]] = []
            gang_merges = 0
            search_pad = req_dam + 0.02
            for i, g1 in enumerate(mask_geoms):
                b = g1.bounds
                for j in idx_mask.intersection((b[0] - search_pad, b[1] - search_pad, b[2] + search_pad, b[3] + search_pad)):
                    if j <= i:
                        continue
                    g2 = mask_geoms[j]
                    d = float(g1.distance(g2))
                    if d == 0.0:
                        gang_merges += 1
                    elif d < req_dam - 1e-4:
                        narrow_dams.append({"pair": [i, j], "dam_width_mm": round(d, 4), "required_min_mm": req_dam})

            mask_stats[side] = {
                "openings": len(mask_geoms),
                "narrow_dam_count": len(narrow_dams),
                "gang_mask_merges": gang_merges,
            }
            if narrow_dams:
                violations.append(
                    {
                        "code": "SOLDER_MASK_DAM_TOO_NARROW",
                        "side": side,
                        "required_min_mm": req_dam,
                        "count": len(narrow_dams),
                        "min_observed_mm": min(x["dam_width_mm"] for x in narrow_dams),
                        "samples": narrow_dams[:10],
                        "detail": (
                            f"{side} soldermask has {len(narrow_dams)} dam sliver(s) narrower than "
                            f"{req_dam:.2f} mm ({copper_oz}oz / {mask_color})."
                        ),
                    }
                )
            if gang_merges > 0:
                warnings_out.append(
                    {
                        "code": "GANG_MASK_MERGED_OPENINGS",
                        "side": side,
                        "count": gang_merges,
                        "detail": f"{side} soldermask has {gang_merges} merged opening pair(s).",
                    }
                )

        if side in silk_files:
            silk_layer_name = "F.SilkS" if side == "Top" else "B.SilkS"
            thin_strokes: list[dict[str, Any]] = []
            for obj in silk_files[side].objects:
                if not getattr(obj, "polarity_dark", True):
                    continue
                if isinstance(obj, (Line, Arc)):
                    w_mm = _aperture_width_mm(getattr(obj, "aperture", None), _unit_scale_mm(obj))
                    if 0.0 < w_mm < min_silk_stroke_mm - 1e-4:
                        try:
                            cobj = obj.converted("mm")
                            x1, y1 = float(cobj.x1), float(cobj.y1)
                            x2, y2 = float(cobj.x2), float(cobj.y2)
                        except Exception:
                            sc = _unit_scale_mm(obj)
                            x1, y1 = float(getattr(obj, "x1", 0.0)) * sc, float(getattr(obj, "y1", 0.0)) * sc
                            x2, y2 = float(getattr(obj, "x2", 0.0)) * sc, float(getattr(obj, "y2", 0.0)) * sc
                        mx = round(0.5 * (x1 + x2), 3)
                        my = round(0.5 * (y1 + y2), 3)
                        sbox = [round(min(x1, x2), 3), round(min(y1, y2), 3), round(max(x1, x2), 3), round(max(y1, y2), 3)]
                        thin_strokes.append(
                            {
                                "layer": silk_layer_name,
                                "x_mm": mx,
                                "y_mm": my,
                                "bbox_mm": sbox,
                                "width_mm": round(w_mm, 4),
                                "required_min_mm": min_silk_stroke_mm,
                            }
                        )

            silk_geoms, had_clear = _composite_polarity_geoms(silk_files[side].objects, unconverted=unconverted_primitives)
            silk_on_mask_hits = 0
            for g in silk_geoms:
                if mask_geoms:
                    for m_idx in idx_mask.intersection(g.bounds):
                        inter = g.intersection(mask_geoms[m_idx])
                        if not inter.is_empty and getattr(inter, "area", 0.0) > 1e-5:
                            silk_on_mask_hits += 1
                            break

            tiny_cluster_samples: list[dict[str, Any]] = []
            if silk_geoms:
                s_idx = rtree_index.Index()
                for i, sg in enumerate(silk_geoms):
                    s_idx.insert(i, sg.bounds)
                parent = list(range(len(silk_geoms)))

                def find(x: int) -> int:
                    while parent[x] != x:
                        parent[x] = parent[parent[x]]
                        x = parent[x]
                    return x

                def union(a: int, b: int) -> None:
                    ra, rb = find(a), find(b)
                    if ra != rb:
                        parent[ra] = rb

                for i, sg in enumerate(silk_geoms):
                    b = sg.bounds
                    for j in s_idx.intersection((b[0] - 0.12, b[1] - 0.12, b[2] + 0.12, b[3] + 0.12)):
                        if j > i and sg.distance(silk_geoms[j]) <= 0.12:
                            union(i, j)

                clusters: dict[int, list[Any]] = {}
                for i, sg in enumerate(silk_geoms):
                    clusters.setdefault(find(i), []).append(sg)

                for c_geoms in clusters.values():
                    if len(c_geoms) < 2:
                        continue
                    bbs = [g.bounds for g in c_geoms]
                    x0 = min(b[0] for b in bbs)
                    y0 = min(b[1] for b in bbs)
                    x1 = max(b[2] for b in bbs)
                    y1 = max(b[3] for b in bbs)
                    minor, major = min(x1 - x0, y1 - y0), max(x1 - x0, y1 - y0)
                    # Exclude small standalone geometric Pin-1 markers (tiny closed triangle/diamond/dot:
                    # <= 4 primitives, bbox <= 0.9 mm) so real Pin-1 markers aren't flagged as tiny text.
                    if len(c_geoms) <= 4 and major <= 0.90 + 1e-6:
                        is_pin1_marker = False
                        if len(c_geoms) >= 3:
                            # Closed triangle / diamond / square / arc-circle: every primitive touches >= 2 others
                            touch_deg = [
                                sum(
                                    1
                                    for j, gj in enumerate(c_geoms)
                                    if j != idx and gi.distance(gj) <= 0.05
                                )
                                for idx, gi in enumerate(c_geoms)
                            ]
                            if all(d >= 2 for d in touch_deg):
                                is_pin1_marker = True
                        if not is_pin1_marker:
                            try:
                                u_poly = unary_union(c_geoms)
                                bbox_area = max((x1 - x0) * (y1 - y0), 1e-9)
                                has_interior = False
                                if u_poly.geom_type == "Polygon":
                                    has_interior = len(u_poly.interiors) > 0
                                elif u_poly.geom_type == "MultiPolygon":
                                    has_interior = any(len(p.interiors) > 0 for p in u_poly.geoms)
                                if has_interior or (u_poly.area / bbox_area) >= 0.65:
                                    is_pin1_marker = True
                            except Exception:
                                pass
                        if is_pin1_marker:
                            continue
                    if 0.35 <= minor < min_silk_height_mm - 0.05 and major < 4.0 * minor:
                        cx = round(0.5 * (x0 + x1), 3)
                        cy = round(0.5 * (y0 + y1), 3)
                        tiny_cluster_samples.append(
                            {
                                "layer": silk_layer_name,
                                "x_mm": cx,
                                "y_mm": cy,
                                "bbox_mm": [round(x0, 3), round(y0, 3), round(x1, 3), round(y1, 3)],
                                "height_mm": round(minor, 3),
                                "required_min_mm": min_silk_height_mm,
                            }
                        )
            tiny_clusters = len(tiny_cluster_samples)

            silk_stats[side] = {
                "primitives": len(silk_geoms),
                "clear_polarity_composited": had_clear,
                "silk_on_mask_hits": silk_on_mask_hits,
                "thin_stroke_count": len(thin_strokes),
                "tiny_glyph_clusters": tiny_clusters,
            }
            if silk_on_mask_hits > 0:
                violations.append(
                    {
                        "code": "SILK_ON_MASK_OPENING",
                        "side": side,
                        "layer": silk_layer_name,
                        "hit_count": silk_on_mask_hits,
                        "detail": f"{side} silkscreen has {silk_on_mask_hits} primitive(s) overlapping soldermask openings.",
                    }
                )
            if thin_strokes:
                worst_st = min(thin_strokes, key=lambda x: x["width_mm"])
                violations.append(
                    {
                        "code": "SILK_STROKE_TOO_THIN",
                        "side": side,
                        "layer": silk_layer_name,
                        "x_mm": worst_st["x_mm"],
                        "y_mm": worst_st["y_mm"],
                        "bbox_mm": worst_st["bbox_mm"],
                        "location_hint": (
                            f"{silk_layer_name} @ ({worst_st['x_mm']:.2f}, {worst_st['y_mm']:.2f}) mm "
                            f"(width {worst_st['width_mm']:.3f} mm < {min_silk_stroke_mm:.2f} mm): "
                            "enlarge silkscreen text/graphic stroke instead of stripping silkscreen"
                        ),
                        "count": len(thin_strokes),
                        "min_observed_mm": worst_st["width_mm"],
                        "required_min_mm": min_silk_stroke_mm,
                        "samples": thin_strokes[:15],
                        "detail": (
                            f"{side} silkscreen ({silk_layer_name}) has {len(thin_strokes)} stroke(s) thinner than "
                            f"{min_silk_stroke_mm:.2f} mm (worst at ({worst_st['x_mm']:.2f}, {worst_st['y_mm']:.2f}) mm)."
                        ),
                    }
                )
            if tiny_clusters > 0:
                worst_cl = min(tiny_cluster_samples, key=lambda x: x["height_mm"])
                violations.append(
                    {
                        "code": "SILK_HEIGHT_BELOW_MIN",
                        "side": side,
                        "layer": silk_layer_name,
                        "x_mm": worst_cl["x_mm"],
                        "y_mm": worst_cl["y_mm"],
                        "bbox_mm": worst_cl["bbox_mm"],
                        "location_hint": (
                            f"{silk_layer_name} @ ({worst_cl['x_mm']:.2f}, {worst_cl['y_mm']:.2f}) mm "
                            f"(height {worst_cl['height_mm']:.3f} mm < {min_silk_height_mm:.2f} mm): "
                            "enlarge text height to >= 1.00 mm instead of moving RefDes to F.Fab"
                        ),
                        "count": tiny_clusters,
                        "min_observed_mm": worst_cl["height_mm"],
                        "required_min_mm": min_silk_height_mm,
                        "samples": tiny_cluster_samples[:15],
                        "detail": (
                            f"{side} silkscreen ({silk_layer_name}) has {tiny_clusters} glyph cluster(s) smaller than "
                            f"{min_silk_height_mm:.2f} mm (worst at ({worst_cl['x_mm']:.2f}, {worst_cl['y_mm']:.2f}) mm)."
                        ),
                    }
                )

    # 5. Excellon PTH round-hole & G85 routed-slot annular ring check (NO <=0.45 mm skip, checks L1 & Bot!)
    min_ring = 0.18 if n_copper <= 2 else 0.13
    min_via_ring = 0.10 if n_copper >= 4 else 0.125
    pth_ring_violations: list[dict[str, Any]] = []
    pth_missing_pad_violations: list[dict[str, Any]] = []
    drills_audited = 0

    outer_cu_tags = [t for t in ("L1", f"L{n_copper}") if t in copper_layers]
    plated_hole_geoms: list[Any] = []
    layer_cu_geoms: dict[str, tuple[list[Any], Any]] = {}
    if drill_files and outer_cu_tags:
        for ltag in outer_cu_tags:
            cu_geoms = all_cu_geoms_cache[ltag]
            cidx = rtree_index.Index()
            for ci, cg in enumerate(cu_geoms):
                cidx.insert(ci, cg.bounds)
            layer_cu_geoms[ltag] = (cu_geoms, cidx)

        for dname, draw in drill_files:
            if "npth" in dname.lower():
                continue
            try:
                ef = ExcellonFile.from_string(draw.decode("utf-8", errors="replace"), filename=dname)
            except Exception as exc:
                return EXIT_VALIDATION_INCOMPLETE, {
                    "status": "VALIDATION_INCOMPLETE",
                    "code": "EXCELLON_PARSE_ERROR",
                    "error": f"Failed to parse Excellon drill file '{dname}': {exc}",
                }
            for obj in ef.objects:
                ap = getattr(obj, "aperture", None)
                if getattr(ap, "plated", None) is False:
                    continue
                scale = _unit_scale_mm(obj)
                dia = _aperture_width_mm(ap, scale)
                if dia <= 0.0:
                    continue
                hole_r = dia / 2.0
                if isinstance(obj, Flash):
                    hx, hy = float(obj.x) * scale, float(obj.y) * scale
                    hole_geom = Point(hx, hy).buffer(hole_r, quad_segs=12)
                    hole_kind = "round"
                    hole_loc = [round(hx, 3), round(hy, 3)]
                elif isinstance(obj, Line):
                    x1, y1 = float(obj.x1) * scale, float(obj.y1) * scale
                    x2, y2 = float(obj.x2) * scale, float(obj.y2) * scale
                    hole_geom = LineString([(x1, y1), (x2, y2)]).buffer(hole_r, quad_segs=10)
                    hole_kind = "slot"
                    hole_loc = [round(0.5 * (x1 + x2), 3), round(0.5 * (y1 + y2), 3)]
                else:
                    continue

                plated_hole_geoms.append(hole_geom)
                drills_audited += 1
                req_r = min_via_ring if (hole_kind == "round" and dia <= 0.35) else min_ring
                hb = hole_geom.bounds
                search_b = (hb[0] - req_r - 0.5, hb[1] - req_r - 0.5, hb[2] + req_r + 0.5, hb[3] + req_r + 0.5)

                for ltag, (cu_geoms, cidx) in layer_cu_geoms.items():
                    cand_ids = list(cidx.intersection(search_b))
                    nearby = [cu_geoms[ci] for ci in cand_ids if cu_geoms[ci].intersects(hole_geom)]
                    if not nearby:
                        pth_missing_pad_violations.append(
                            {
                                "drill_file": dname,
                                "layer": ltag,
                                "kind": hole_kind,
                                "at": hole_loc,
                                "drill_mm": round(dia, 3),
                            }
                        )
                        continue
                    cu_union = unary_union(nearby)
                    # Exact minimum radial copper annular ring around the hole/slot boundary:
                    # distance from hole exterior boundary to copper exterior boundary (0 if hole protrudes outside copper!)
                    if not cu_union.contains(hole_geom.buffer(-1e-4)):
                        ring = 0.0
                    else:
                        ring = float(hole_geom.boundary.distance(cu_union.boundary))
                    if ring < req_r - 1e-3:
                        pth_ring_violations.append(
                            {
                                "drill_file": dname,
                                "layer": ltag,
                                "kind": hole_kind,
                                "at": hole_loc,
                                "drill_mm": round(dia, 3),
                                "annular_ring_mm": round(ring, 3),
                                "required_min_mm": req_r,
                            }
                        )

    if pth_missing_pad_violations:
        violations.append(
            {
                "code": "PTH_MISSING_COPPER_PAD",
                "count": len(pth_missing_pad_violations),
                "samples": pth_missing_pad_violations[:10],
                "detail": f"Detected {len(pth_missing_pad_violations)} plated hole(s)/slot(s) with no copper land on an outer layer.",
            }
        )
    if pth_ring_violations:
        violations.append(
            {
                "code": "PTH_ANNULAR_RING_INSUFFICIENT",
                "count": len(pth_ring_violations),
                "required_min_mm": min_ring,
                "samples": pth_ring_violations[:10],
                "detail": f"Detected {len(pth_ring_violations)} plated through-hole(s)/slot(s) with insufficient copper annular ring.",
            }
        )

    # 6. Gerber + drill floating copper-pour island connectivity check (catches orphaned bypass-cap GND islands!)
    floating_islands: list[dict[str, Any]] = []
    if n_copper >= 2 and outer_cu_tags:
        hole_idx = rtree_index.Index()
        for hi, hg in enumerate(plated_hole_geoms):
            hole_idx.insert(hi, hg.bounds)

        for ltag in outer_cu_tags:
            fname, gf = copper_layers[ltag]
            dark_regions = [o for o in gf.objects if isinstance(o, Region) and getattr(o, "polarity_dark", True)]
            if not dark_regions:
                continue
            cu_geoms = layer_cu_geoms[ltag][0] if ltag in layer_cu_geoms else all_cu_geoms_cache[ltag]
            if not cu_geoms:
                continue
            region_geoms, _ = _composite_polarity_geoms(
                [o for o in gf.objects if isinstance(o, Region) or not getattr(o, "polarity_dark", True)]
            )
            if not region_geoms:
                continue
            region_union = unary_union(region_geoms)

            # Collect dark Flash pads (SMD pads vs via pads) for distinguishing 0/1-pad stranded islands from multi-pad local pours
            flash_objs = [o for o in gf.objects if isinstance(o, Flash) and getattr(o, "polarity_dark", True)]
            flash_geoms, _ = _composite_polarity_geoms(flash_objs) if flash_objs else ([], False)
            flash_idx = rtree_index.Index()
            for fi, fg in enumerate(flash_geoms):
                flash_idx.insert(fi, fg.bounds)

            merged = unary_union(cu_geoms)
            polys = list(merged.geoms) if hasattr(merged, "geoms") else [merged]
            for poly in polys:
                if poly.is_empty or poly.area < 0.05:
                    continue
                if not poly.intersects(region_union):
                    continue
                pb = poly.bounds
                # Count plated holes/vias intersecting this copper island
                via_hits = 0
                for hi in hole_idx.intersection(pb):
                    if poly.intersects(plated_hole_geoms[hi]):
                        via_hits += 1
                        break
                if via_hits > 0:
                    continue
                # Count distinct flashed pads inside this island (exclude pads if <=1: dead island or stranded single-pad island!)
                pad_hits = 0
                for fi in flash_idx.intersection(pb):
                    if poly.intersects(flash_geoms[fi]):
                        pad_hits += 1
                        if pad_hits >= 2:
                            break
                if pad_hits <= 1:
                    c = poly.centroid
                    floating_islands.append(
                        {
                            "layer": ltag,
                            "file": fname,
                            "area_mm2": round(float(poly.area), 4),
                            "centroid_mm": [round(float(c.x), 3), round(float(c.y), 3)],
                            "plated_vias_connected": 0,
                            "pads_connected": pad_hits,
                        }
                    )

    if floating_islands:
        violations.append(
            {
                "code": "FLOATING_COPPER_POUR_ISLAND",
                "count": len(floating_islands),
                "samples": floating_islands[:12],
                "detail": (
                    f"Detected {len(floating_islands)} floating outer-layer copper pour island(s) with 0 plated vias/PTHs "
                    "and <=1 pad (e.g. stranded bypass-cap GND island or ungrounded dead copper). Stitch with a via or remove island."
                ),
            }
        )

    if unconverted_primitives:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "code": "UNCONVERTED_GERBER_PRIMITIVES",
            "gerber_source": str(gerber_path),
            "unconverted_primitives_count": len(unconverted_primitives),
            "unconverted_primitives": unconverted_primitives[:20],
            "violations": violations,
            "warnings": warnings_out,
            "error": (
                f"Encountered {len(unconverted_primitives)} unconvertible/unsupported Gerber primitive(s); "
                "refusing silent bounding-box fallback (fail-closed)."
            ),
        }

    # 7. Optional Paste Stencil Audit delegation to stencil_gate.py
    stencil_audit: dict[str, Any] | None = None
    stencil_rc: int | None = None
    run_stencil = bool(check_stencil or stencil_thickness_mm is not None or stencil_spec is not None)
    if run_stencil:
        script_dir = str(Path(__file__).resolve().parent)
        if script_dir not in sys.path:
            sys.path.insert(0, script_dir)
        try:
            import stencil_gate as _sg
        except Exception as exc:
            return EXIT_TOOL_MISSING, {
                "status": "TOOL_MISSING_FAIL_CLOSED",
                "exit_code": EXIT_TOOL_MISSING,
                "error": f"Failed to import stencil_gate.py for paste stencil audit: {exc}",
            }
        stencil_rc, stencil_audit = _sg.audit_stencil(
            gerber_path=gerber_path,
            thickness_mm=stencil_thickness_mm,
            spec_path=stencil_spec,
            min_area_ratio=min_area_ratio,
            min_aspect_ratio=min_aspect_ratio,
            min_web_mm=min_web_mm,
        )
        if stencil_audit and isinstance(stencil_audit.get("violations"), list):
            violations.extend(stencil_audit["violations"])

    # Exit code precedence: 1 (TOOL_MISSING) > 4 (VALIDATION_INCOMPLETE) > 3 (DESIGN_VIOLATION) > 0 (PASS)
    if stencil_rc == EXIT_TOOL_MISSING:
        rc = EXIT_TOOL_MISSING
        status = "TOOL_MISSING_FAIL_CLOSED"
    elif stencil_rc == EXIT_VALIDATION_INCOMPLETE:
        rc = EXIT_VALIDATION_INCOMPLETE
        status = "VALIDATION_INCOMPLETE"
    elif violations or stencil_rc == EXIT_DESIGN_VIOLATION:
        rc = EXIT_DESIGN_VIOLATION
        status = "DESIGN_VIOLATION"
    else:
        rc = EXIT_PASS
        status = "PASS"

    all_findings = (
        [{**v, "severity": v.get("severity", "error")} for v in violations]
        + [{**w, "severity": w.get("severity", "warning")} for w in warnings_out]
    )
    out: dict[str, Any] = {
        "status": status,
        "exit_code": rc,
        "gerber_source": str(gerber_path),
        "copper_oz": copper_oz,
        "mask_color": mask_color,
        "required_mask_dam_mm": req_dam,
        "copper_layers_found": n_copper,
        "paste_layers_found": sorted(paste_files_found.keys()),
        "board_bbox_area_mm2": board_area_mm2,
        "drills_audited": drills_audited,
        "floating_copper_islands_count": len(floating_islands),
        "unconverted_primitives_count": 0,
        "has_profile": has_profile,
        "gbrjob_present": gbrjob is not None,
        "zone_layer_stats": zone_layer_stats,
        "mask_stats": mask_stats,
        "silk_stats": silk_stats,
        "silk_coverage": silk_coverage,
        "stencil_audit": stencil_audit,
        "violation_count": len(violations),
        "warning_count": len(warnings_out),
        "violations": violations,
        "warnings": warnings_out,
        "findings": all_findings,
    }
    return rc, out


def _make_gerber_zip(
    zip_path: Path,
    gbrjob_layers: int,
    mask_gap_mm: float,
    silk_stroke_mm: float,
    silk_on_mask: bool,
    include_l2_fill: bool = True,
    use_clear_silk_cutout: bool = False,
    l_shaped_l2_fill: bool = False,
    drill_file_text: str | None = None,
    extra_cu_pads: str = "",
) -> None:
    x2_um = int(round((1.0 + mask_gap_mm) * 1_000_000))
    f_mask = (
        "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Soldermask,Top*%\n"
        "%ADD10R,1.0X1.0*%\nG01*\nD10*\nX0Y0D03*\n"
        f"X{x2_um}Y0D03*\nM02*\n"
    )
    b_mask = "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Soldermask,Bot*%\nM02*\n"
    f_cu = (
        "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Copper,L1,Top*%\n"
        "%ADD10C,0.25*%\nG01*\nD10*\nX0Y0D02*\nX5000000Y0D01*\n"
        f"{extra_cu_pads}M02*\n"
    )
    if l_shaped_l2_fill:
        # L-shaped concave region: 10x10 bbox (100 mm^2) with exact polygon area = 36 mm^2!
        l2_fill = (
            "G36*\nX0Y0D02*\nX10000000Y0D01*\nX10000000Y2000000D01*\n"
            "X2000000Y2000000D01*\nX2000000Y10000000D01*\nX0Y10000000D01*\nX0Y0D01*\nG37*\n"
        )
    elif include_l2_fill:
        l2_fill = (
            "G36*\nX-4000000Y-4000000D02*\nX9000000Y-4000000D01*\nX9000000Y9000000D01*\n"
            "X-4000000Y9000000D01*\nX-4000000Y-4000000D01*\nG37*\n"
        )
    else:
        l2_fill = ""
    in1_cu = f"%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Copper,L2,Inr*%\n%ADD10C,0.25*%\nG01*\n{l2_fill}M02*\n"
    in2_cu = f"%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Copper,L3,Inr*%\n%ADD10C,0.25*%\nG01*\n{l2_fill}M02*\n"
    b_tag = f"L{gbrjob_layers}" if gbrjob_layers in (2, 4) else "L2"
    b_cu = (
        f"%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Copper,{b_tag},Bot*%\n"
        f"%ADD10C,0.25*%\nG01*\nD10*\nX0Y0D02*\nX5000000Y0D01*\n{extra_cu_pads}M02*\n"
    )
    profile = (
        "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Profile,NP*%\n%ADD10C,0.10*%\nG01*\nD10*\n"
        "X-5000000Y-5000000D02*\nX10000000Y-5000000D01*\nX10000000Y10000000D01*\nX-5000000Y10000000D01*\nX-5000000Y-5000000D01*\nM02*\n"
    )
    sy_um = 0 if silk_on_mask else 4_000_000
    h_um = 2_000_000 if use_clear_silk_cutout else 1_200_000
    clear_cut = (
        "%LPC*%\n%ADD11R,1.2X1.2*%\nD11*\nX0Y0D03*\n%LPD*%\n"
        if use_clear_silk_cutout
        else ""
    )
    f_silk = (
        f"%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Legend,Top*%\n%ADD10C,{silk_stroke_mm:.2f}*%\nG01*\nD10*\n"
        f"X0Y{sy_um}D02*\nX0Y{sy_um + h_um}D01*\n"
        f"X0Y{sy_um + h_um}D02*\nX800000Y{sy_um + h_um}D01*\n"
        f"{clear_cut}M02*\n"
    )
    gbrjob = json.dumps({"GeneralSpecs": {"LayerNumber": gbrjob_layers}}, indent=2)

    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("board-job.gbrjob", gbrjob)
        zf.writestr("board-F_Cu.gbr", f_cu)
        if gbrjob_layers >= 4:
            zf.writestr("board-In1_Cu.gbr", in1_cu)
            zf.writestr("board-In2_Cu.gbr", in2_cu)
        zf.writestr("board-B_Cu.gbr", b_cu)
        zf.writestr("board-F_Mask.gbr", f_mask)
        zf.writestr("board-B_Mask.gbr", b_mask)
        zf.writestr("board-F_Silkscreen.gbr", f_silk)
        zf.writestr("board-Edge_Cuts.gbr", profile)
        if drill_file_text is not None:
            zf.writestr("board-PTH.drl", drill_file_text)


def run_self_test(out: Path | None = None) -> int:
    if not DEPS_OK:
        _emit_report({"self_test": "FAIL", "error": DEPS_ERR}, EXIT_TOOL_MISSING, out)
        return EXIT_TOOL_MISSING

    with tempfile.TemporaryDirectory(prefix="fab_geom_v41_test_") as td:
        root = Path(td)
        clean_zip = root / "clean_4l.zip"
        lshape_zip = root / "lshape_4l.zip"
        unfilled_zip = root / "unfilled_4l.zip"
        clear_silk_zip = root / "clear_silk_2l.zip"
        bad_zip = root / "bad_gerbers.zip"
        slot_ok_zip = root / "slot_ok_4l.zip"
        slot_thin_zip = root / "slot_thin_4l.zip"

        _make_gerber_zip(clean_zip, gbrjob_layers=4, mask_gap_mm=0.25, silk_stroke_mm=0.15, silk_on_mask=False, include_l2_fill=True)
        # Concave L-shape polygon area MUST be 36.0 mm^2 (NOT 100.0 mm^2 bbox!)
        _make_gerber_zip(lshape_zip, gbrjob_layers=4, mask_gap_mm=0.25, silk_stroke_mm=0.15, silk_on_mask=False, l_shaped_l2_fill=True)
        _make_gerber_zip(unfilled_zip, gbrjob_layers=4, mask_gap_mm=0.25, silk_stroke_mm=0.15, silk_on_mask=False, include_l2_fill=False)
        _make_gerber_zip(clear_silk_zip, gbrjob_layers=2, mask_gap_mm=0.25, silk_stroke_mm=0.15, silk_on_mask=True, use_clear_silk_cutout=True)
        _make_gerber_zip(bad_zip, gbrjob_layers=2, mask_gap_mm=0.06, silk_stroke_mm=0.10, silk_on_mask=True)

        # Plated G85 slot (0.8mm tool from x=2 to x=4, y=6) + small 0.30mm plated via at (8, 6)
        drl = "M48\nMETRIC,TZ\nT1C0.300\nT2C0.800\n%\nT1\nX8.0Y6.0\nT2\nX2.0Y6.0G85X4.0Y6.0\nM30\n"
        # Good pads: 0.60mm pad for 0.30mm via (0.15mm ring >= 0.10mm) and 3.6x1.6mm obround/rect pad for 2.8x0.8mm slot (0.40mm ring >= 0.13mm)
        cu_good = "%ADD20C,0.60*%\n%ADD21R,3.60X1.60*%\nD20*\nX8000000Y6000000D03*\nD21*\nX3000000Y6000000D03*\n"
        # Thin pads: 0.36mm pad for 0.30mm via (0.03mm ring < 0.10mm!) + 2.9x0.9mm pad for 2.8x0.8mm slot (0.05mm ring < 0.13mm!)
        cu_thin = "%ADD20C,0.36*%\n%ADD21R,2.90X0.90*%\nD20*\nX8000000Y6000000D03*\nD21*\nX3000000Y6000000D03*\n"
        _make_gerber_zip(slot_ok_zip, gbrjob_layers=4, mask_gap_mm=0.25, silk_stroke_mm=0.15, silk_on_mask=False, drill_file_text=drl, extra_cu_pads=cu_good)
        _make_gerber_zip(slot_thin_zip, gbrjob_layers=4, mask_gap_mm=0.25, silk_stroke_mm=0.15, silk_on_mask=False, drill_file_text=drl, extra_cu_pads=cu_thin)

        # 8. Copper-less Edge.Cuts-only Gerber ZIP MUST fail closed (exit 4, FAB_PACKAGE_NO_COPPER_LAYERS)!
        edge_only_zip = root / "edge_only.zip"
        with zipfile.ZipFile(edge_only_zip, "w") as zf:
            zf.writestr(
                "board-Edge_Cuts.gbr",
                "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Profile,NP*%\n%ADD10C,0.10*%\nG01*\nD10*\n"
                "X0Y0D02*\nX10000000Y0D01*\nX10000000Y10000000D01*\nX0Y10000000D01*\nX0Y0D01*\nM02*\n",
            )
        rc_edge_only, out_edge_only = audit_gerbers(edge_only_zip, copper_oz=1.0, mask_color="green")

        # 9. Floating single-pad F.Cu copper pour island (0 vias connected) MUST fail with FLOATING_COPPER_POUR_ISLAND (exit 3)!
        island_zip = root / "floating_island_4l.zip"
        island_cu = (
            "%ADD20C,0.60*%\nD20*\nX8000000Y6000000D03*\n"
            "G36*\nX1000000Y2000000D02*\nX2500000Y2000000D01*\nX2500000Y3500000D01*\nX1000000Y3500000D01*\nX1000000Y2000000D01*\nG37*\n"
            "%ADD22R,0.60X0.60*%\nD22*\nX1750000Y2750000D03*\n"
        )
        drl_one_via = "M48\nMETRIC,TZ\nT1C0.300\n%\nT1\nX8.0Y6.0\nM30\n"
        _make_gerber_zip(island_zip, gbrjob_layers=4, mask_gap_mm=0.25, silk_stroke_mm=0.15, silk_on_mask=False, drill_file_text=drl_one_via, extra_cu_pads=island_cu)
        rc_island, out_island = audit_gerbers(island_zip, copper_oz=1.0, mask_color="green")
        island_codes = {v["code"] for v in out_island["violations"]}

        # 10. v6 Exact Gerber Primitive Regression Tests (ZERO hole erasure, ZERO bbox inflation!)
        # 10a. CircleAperture 1.0 mm OD / 0.5 mm hole -> exact area = pi*(0.5^2 - 0.25^2) = 0.589049 mm^2 (NOT 0.7832!)
        gf_circ_hole = _parse_gerber_strict(
            "%FSLAX46Y46*%\n%MOMM*%\n%ADD10C,1.0X0.5*%\nD10*\nX0Y0D03*\nM02*\n",
            "circ_hole.gbr",
        )
        unc_ch: list[dict[str, Any]] = []
        g_ch, _ = _composite_polarity_geoms(gf_circ_hole.objects, unconverted=unc_ch)
        ch_geom = unary_union(g_ch)
        ch_area = float(ch_geom.area)
        ch_expected = math.pi * (0.5**2 - 0.25**2)  # 0.589049 mm^2
        ch_center_covered = ch_geom.contains(Point(0.0, 0.0))

        # 10b. ObroundAperture 2.0 x 1.0 mm -> exact area = 1.0 + pi*0.25 = 1.785398 mm^2 (NOT 2.0000!)
        gf_obround = _parse_gerber_strict(
            "%FSLAX46Y46*%\n%MOMM*%\n%ADD10O,2.0X1.0*%\nD10*\nX0Y0D03*\nM02*\n",
            "obround.gbr",
        )
        g_ob, _ = _composite_polarity_geoms(gf_obround.objects)
        ob_area = float(unary_union(g_ob).area)
        ob_expected = 1.0 + math.pi * 0.25  # 1.785398 mm^2

        # 10c. 0.330 mm circumdiameter square (PolygonAperture n=4) -> side 0.2333 mm, AR = 0.583 @ t=0.100 mm (NOT 0.823!)
        gf_poly4 = _parse_gerber_strict(
            "%FSLAX46Y46*%\n%MOMM*%\n%ADD10P,0.330X4X0*%\nD10*\nX0Y0D03*\nM02*\n",
            "poly4.gbr",
        )
        g_p4, _ = _composite_polarity_geoms(gf_poly4.objects)
        p4_geom = unary_union(g_p4)
        p4_ar = float(p4_geom.area) / (float(p4_geom.length) * 0.100)
        p4_ar_expected = (0.330 / math.sqrt(2.0)) / (4.0 * 0.100)  # 0.583363

        # 10d. Rotated ApertureMacroInstance (45 deg 1.0 x 0.6 rect minus 0.2 hole) -> 0.6 - pi*0.01 = 0.568584 mm^2
        gf_macro = _parse_gerber_strict(
            "%FSLAX46Y46*%\n%MOMM*%\n%AMROTRECT*\n21,1,$1,$2,0,0,$3*\n1,0,$4,0,0*\n%\n"
            "%ADD14ROTRECT,1.0X0.6X45X0.2*%\nD14*\nX0Y0D03*\nM02*\n",
            "macro_rot.gbr",
        )
        g_mac, _ = _composite_polarity_geoms(gf_macro.objects)
        mac_area = float(unary_union(g_mac).area)
        mac_expected = 1.0 * 0.6 - math.pi * (0.1**2)

        # 10e. LPC clear flash of holed circle over empty space -> MUST produce empty geometry (zero spurious dark hole dot!)
        gf_lpc_hole = _parse_gerber_strict(
            "%FSLAX46Y46*%\n%MOMM*%\n%ADD10C,1.0X0.5*%\n%LPC*%\nD10*\nX0Y0D03*\nM02*\n",
            "lpc_hole.gbr",
        )
        g_lpc_h, _ = _composite_polarity_geoms(gf_lpc_hole.objects)
        lpc_hole_empty = len(g_lpc_h) == 0

        # 10f. Unconvertible macro (Moire) -> MUST fail closed (exit 4, UNCONVERTED_GERBER_PRIMITIVES)!
        bad_macro_zip = root / "bad_macro.zip"
        _make_gerber_zip(
            bad_macro_zip,
            gbrjob_layers=2,
            mask_gap_mm=0.25,
            silk_stroke_mm=0.15,
            silk_on_mask=False,
            extra_cu_pads="%AMBADMOIRE*\n6,0,0,2.0,0.1,0.1,2,0.1,2.5,0*\n%\n%ADD25BADMOIRE*%\nD25*\nX2000000Y2000000D03*\n",
        )
        rc_bad_macro, out_bad_macro = audit_gerbers(bad_macro_zip, copper_oz=1.0, mask_color="green")

        # 10g. Integrated paste stencil check delegation (--stencil-thickness-mm 0.100) on ZIP with 0.330 mm paste square -> exit 3!
        stencil_zip = root / "stencil_fail_2l.zip"
        _make_gerber_zip(stencil_zip, gbrjob_layers=2, mask_gap_mm=0.25, silk_stroke_mm=0.15, silk_on_mask=False)
        with zipfile.ZipFile(stencil_zip, "a") as zf:
            zf.writestr(
                "board-F_Paste.gbr",
                "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Paste,Top*%\n%ADD10P,0.330X4X0*%\nD10*\nX0Y0D03*\nM02*\n",
            )
        rc_stencil_int, out_stencil_int = audit_gerbers(
            stencil_zip,
            copper_oz=1.0,
            mask_color="green",
            stencil_thickness_mm=0.100,
        )
        stencil_int_codes = {v["code"] for v in out_stencil_int["violations"]}

        rc_clean, _ = audit_gerbers(clean_zip, copper_oz=1.0, mask_color="green")
        rc_lshape, out_lshape = audit_gerbers(lshape_zip, copper_oz=1.0, mask_color="green")
        l2_area = out_lshape["zone_layer_stats"]["L2"]["region_area_mm2"]
        rc_unfilled, out_unfilled = audit_gerbers(unfilled_zip, copper_oz=1.0, mask_color="green")
        rc_clear, _ = audit_gerbers(clear_silk_zip, copper_oz=1.0, mask_color="green")
        rc_bad, out_bad = audit_gerbers(bad_zip, copper_oz=1.0, mask_color="green")
        rc_slot_ok, out_slot_ok = audit_gerbers(slot_ok_zip, copper_oz=1.0, mask_color="green")
        rc_slot_thin, out_slot_thin = audit_gerbers(slot_thin_zip, copper_oz=1.0, mask_color="green")

        unfilled_codes = {v["code"] for v in out_unfilled["violations"]}
        bad_codes = {v["code"] for v in out_bad["violations"]}
        thin_codes = {v["code"] for v in out_slot_thin["violations"]}
        bad_thin_v = next((v for v in out_bad["violations"] if v["code"] == "SILK_STROKE_TOO_THIN"), {})
        thin_has_coords = (
            "x_mm" in bad_thin_v
            and "y_mm" in bad_thin_v
            and bad_thin_v.get("layer") == "F.SilkS"
            and bool(bad_thin_v.get("location_hint"))
        )

        # 11. v6.2 Anti-Cheat Silkscreen v2 when --pcb is supplied (6 footprints, only 1 RefDes on F.SilkS)
        stripped_pcb = root / "stripped_silk.kicad_pcb"
        stripped_fps = [
            '  (footprint "Pkg:QFN16" (layer "F.Cu") (at 8 10)\n'
            '    (property "Reference" "U1" (at 0 -4 0) (layer "F.SilkS"))\n'
            '    (pad "1" smd rect (at -1 0) (size 0.5 0.5) (layers "F.Cu" "F.Mask"))\n'
            '  )\n',
            '  (footprint "Pkg:SOIC8" (layer "F.Cu") (at 16 10)\n'
            '    (property "Reference" "U2" (at 0 -4 0) (layer "F.Fab"))\n'
            '    (pad "1" smd rect (at -1 0) (size 0.5 0.5) (layers "F.Cu" "F.Mask"))\n'
            '  )\n',
        ]
        for idx_r in range(1, 5):
            stripped_fps.append(
                f'  (footprint "R:0603" (layer "F.Cu") (at {6 + idx_r * 5} 20)\n'
                f'    (property "Reference" "R{idx_r}" (at 0 -2 0) (layer "F.Fab"))\n'
                f'    (pad "1" smd rect (at -0.8 0) (size 0.6 0.6) (layers "F.Cu" "F.Mask"))\n'
                f'  )\n'
            )
        stripped_pcb.write_text(
            '(kicad_pcb (version 20240108)\n'
            '  (zone (net 1) (net_name "GND") (layer "In1.Cu") (polygon (pts (xy 0 0) (xy 20 0) (xy 20 20) (xy 0 20))))\n'
            + "".join(stripped_fps)
            + ')\n',
            encoding="utf-8",
        )
        rc_silk_strip, out_silk_strip = audit_gerbers(clean_zip, copper_oz=1.0, mask_color="green", pcb_path=stripped_pcb)
        rc_silk_ado, out_silk_ado = audit_gerbers(
            clean_zip, copper_oz=1.0, mask_color="green", pcb_path=stripped_pcb, assembly_drawing_only=True
        )
        silk_strip_codes = {v["code"] for v in out_silk_strip["violations"]}
        silk_ado_warns = {w["code"] for w in out_silk_ado["warnings"]}

        # Check every chord, including a full turn requiring more than 128 segments.
        arc_errors = []
        for radius, end_angle, clockwise in ((70.0, math.pi / 2, False), (310.0, 0.0, True)):
            pts = _sample_arc_pts_abs(radius, 0, radius * math.cos(end_angle),
                                      radius * math.sin(end_angle), 0, 0, clockwise)
            for (ax, ay), (bx, by) in zip(pts, pts[1:]):
                arc_errors.append(radius - math.hypot((ax + bx) / 2, (ay + by) / 2))
        ok = (
            max(arc_errors) <= 0.002
            and rc_clean == EXIT_PASS
            and rc_lshape == EXIT_PASS
            and abs(l2_area - 36.0) < 0.2
            and rc_unfilled == EXIT_DESIGN_VIOLATION
            and "UNFILLED_ZONE_GERBER" in unfilled_codes
            and rc_clear == EXIT_PASS
            and rc_bad == EXIT_DESIGN_VIOLATION
            and {"SOLDER_MASK_DAM_TOO_NARROW", "SILK_ON_MASK_OPENING", "SILK_STROKE_TOO_THIN"}.issubset(bad_codes)
            and thin_has_coords
            and rc_slot_ok == EXIT_PASS
            and out_slot_ok["drills_audited"] == 2
            and rc_slot_thin == EXIT_DESIGN_VIOLATION
            and "PTH_ANNULAR_RING_INSUFFICIENT" in thin_codes
            and rc_edge_only == EXIT_VALIDATION_INCOMPLETE
            and out_edge_only.get("code") == "FAB_PACKAGE_NO_COPPER_LAYERS"
            and rc_island == EXIT_DESIGN_VIOLATION
            and "FLOATING_COPPER_POUR_ISLAND" in island_codes
            and len(unc_ch) == 0
            and abs(ch_area - ch_expected) / ch_expected < 0.005
            and (not ch_center_covered)
            and abs(ob_area - ob_expected) / ob_expected < 0.005
            and abs(p4_ar - p4_ar_expected) < 0.005
            and abs(mac_area - mac_expected) / mac_expected < 0.005
            and lpc_hole_empty
            and rc_bad_macro == EXIT_VALIDATION_INCOMPLETE
            and out_bad_macro.get("code") == "UNCONVERTED_GERBER_PRIMITIVES"
            and rc_stencil_int == EXIT_DESIGN_VIOLATION
            and "STENCIL_AREA_RATIO_LOW" in stencil_int_codes
            and rc_silk_strip == EXIT_DESIGN_VIOLATION
            and {"SILK_REFDES_STRIPPED", "SILK_PIN1_MARKER_MISSING"}.issubset(silk_strip_codes)
            and rc_silk_ado == EXIT_PASS
            and "SILK_ASSEMBLY_DRAWING_ONLY" in silk_ado_warns
        )
        _emit_report(
            {
                "self_test": "PASS" if ok else "FAIL",
                "max_test_arc_chord_error_mm": max(arc_errors),
                "clean_4l_rc": rc_clean,
                "lshape_polygon_area_mm2": l2_area,
                "unfilled_zone_rc": rc_unfilled,
                "unfilled_codes": sorted(unfilled_codes),
                "clear_polarity_silk_rc": rc_clear,
                "bad_rc": rc_bad,
                "thin_stroke_has_coords": thin_has_coords,
                "silk_stripped_rc": rc_silk_strip,
                "silk_assembly_drawing_only_rc": rc_silk_ado,
                "slot_and_small_drill_ok_rc": rc_slot_ok,
                "slot_and_small_drill_thin_rc": rc_slot_thin,
                "edge_only_no_copper_rc": rc_edge_only,
                "floating_island_rc": rc_island,
                "circle_1p0_hole_0p5_area_mm2": round(ch_area, 4),
                "circle_hole_center_covered": ch_center_covered,
                "obround_2x1_area_mm2": round(ob_area, 4),
                "poly4_0330_ar_at_0100": round(p4_ar, 4),
                "macro_rot45_hole_area_mm2": round(mac_area, 4),
                "lpc_holed_flash_over_empty_is_empty": lpc_hole_empty,
                "unconverted_macro_rc": rc_bad_macro,
                "integrated_stencil_rc": rc_stencil_int,
            },
            0 if ok else EXIT_VALIDATION_INCOMPLETE,
            out,
        )
        return 0 if ok else EXIT_VALIDATION_INCOMPLETE


def _main_inner() -> int:
    parser = argparse.ArgumentParser(
        description="Real-Gerber manufacturing geometry, exact primitive, zone-fill, paste-stencil & stackup gate (v6.2.0)."
    )
    parser.add_argument("--gerber", type=Path, help="Path to Gerber .zip archive or extracted directory")
    parser.add_argument("--pcb", type=Path, help="Optional .kicad_pcb to cross-check declared zone layers and silkscreen coverage against shipped Gerbers")
    parser.add_argument(
        "--assembly-drawing-only",
        action="store_true",
        help="Explicitly allow boards without SilkS reference designators (emits SILK_ASSEMBLY_DRAWING_ONLY warning instead of failing SILK_REFDES_STRIPPED)",
    )
    parser.add_argument("--copper-oz", type=float, default=1.0, help="Outer copper weight in oz (default: 1.0)")
    parser.add_argument("--mask-color", default="green", help="Solder mask color (default: green)")
    parser.add_argument("--check-stencil", action="store_true", help="Enable paste stencil CAM audit (delegates to stencil_gate.py)")
    parser.add_argument("--stencil-thickness-mm", type=float, default=None, help="Stencil foil thickness in mm (enables paste stencil audit)")
    parser.add_argument("--stencil-spec", type=Path, default=None, help="Optional stencil_spec.json for step-stencil audit (enables paste stencil audit)")
    parser.add_argument("--min-area-ratio", type=float, default=None, help="Override minimum paste Area Ratio (default: 0.66)")
    parser.add_argument("--min-aspect-ratio", type=float, default=None, help="Override minimum paste Aspect Ratio (default: 1.5)")
    parser.add_argument("--min-web-mm", type=float, default=None, help="Override minimum paste stencil web in mm (default: 0.12)")
    parser.add_argument("--out", type=Path, help="Optional output path for JSON report (also printed to stdout)")
    parser.add_argument("--example-spec", action="store_true", help="Print a template --stencil-spec JSON and exit")
    parser.add_argument("--self-test", action="store_true", help="Run built-in exact primitive, slot, zone-fill, stencil & LPC self-tests")
    args = parser.parse_args()

    if args.example_spec:
        print(EXAMPLE_SPEC)
        return 0

    if args.self_test:
        return run_self_test(args.out)

    if not args.gerber:
        parser.error("--gerber is required unless --self-test is specified")

    stencil_spec_sha256: str | None = None
    if args.stencil_spec and args.stencil_spec.is_file():
        stencil_spec_sha256 = hashlib.sha256(args.stencil_spec.read_bytes()).hexdigest()

    rc, res = audit_gerbers(
        args.gerber,
        copper_oz=args.copper_oz,
        mask_color=args.mask_color,
        pcb_path=args.pcb,
        stencil_thickness_mm=args.stencil_thickness_mm,
        stencil_spec=args.stencil_spec,
        check_stencil=args.check_stencil,
        min_area_ratio=args.min_area_ratio,
        min_aspect_ratio=args.min_aspect_ratio,
        min_web_mm=args.min_web_mm,
        assembly_drawing_only=args.assembly_drawing_only,
    )
    if stencil_spec_sha256 is not None:
        res["spec_sha256"] = stencil_spec_sha256
    _emit_report(res, rc, args.out)
    return rc


def main() -> int:
    try:
        return _main_inner()
    except SystemExit:
        raise
    except Exception as exc:
        print(_report_json({"status": "ERROR", "exit_code": EXIT_VALIDATION_INCOMPLETE, "error": f"{type(exc).__name__}: {exc}"}, EXIT_VALIDATION_INCOMPLETE))
        return EXIT_VALIDATION_INCOMPLETE


if __name__ == "__main__":
    sys.exit(main())

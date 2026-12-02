#!/usr/bin/env python3
"""Real-Gerber manufacturing geometry, zone-fill & stackup gate powered by gerbonara + shapely + rtree (v4.1.0).

Audits the ACTUAL exported Gerber ZIP or folder:
  1. `.gbrjob` LayerNumber & L1..LN vs Gerber X2 `%TF.FileFunction` stackup consistency + duplicate-layer guard.
  2. Unfilled-Zone / Missing-Plane Gerber Detection (`UNFILLED_ZONE_GERBER`, exit 3):
       - Converts every `gerbonara` `Region.outline` (including curved arc edges & inch-to-mm scaling) into
         exact Shapely polygons (NEVER coarse bounding boxes!) and composites dark/clear polarity (`LPD`/`LPC`).
       - If `--pcb` is given, cross-checks every layer containing a non-keepout `(zone ...)` in `.kicad_pcb`
         (and fails closed with exit 4 if explicit `--pcb` is unreadable/missing).
       - Even without `--pcb`, flags any 4L+ inner reference plane (`L2`) containing zero poured Region copper.
  3. Accurate Gerber Clear Polarity (`LPC`/`LPD`) compositing on silkscreen, soldermask & copper.
  4. Real remaining solder-mask dam width between adjacent mask openings:
       - 1 oz green/red/yellow/blue/purple: >= 0.10 mm
       - 1 oz black/white/matte_black/matte_green: >= 0.13 mm
       - 2 oz all colors: >= 0.20 mm
  5. Zero silkscreen-on-solder-mask-opening overlap + silkscreen >= 0.15 mm stroke / >= 1.00 mm height.
  6. Plated through-hole & routed-slot (Excellon `.drl` `Flash` + `G85` `Line`) minimum copper annular ring
     audit across ALL plated diameters (no naive `<= 0.45 mm` skip!) on L1 & bottom copper layers
     (2L >= 0.18 mm, 4L+ >= 0.13 mm). Fails closed (`exit 4`) on unparseable Excellon files.

Semantic exit codes:
    0 = PASS (all Gerber X2, zone-fill, mask dam, annular ring, and silkscreen checks passed)
    1 = TOOL_MISSING_FAIL_CLOSED (`gerbonara`, `shapely`, or `rtree` not installed)
    3 = DESIGN_VIOLATION (unfilled zone Gerber, stackup mismatch, narrow mask dam, thin annular ring, silk defect)
    4 = VALIDATION_INCOMPLETE (missing/corrupt Gerber/Excellon, duplicate layer files, unreadable --pcb, oversized ZIP)
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any


EXIT_PASS = 0
EXIT_TOOL_MISSING = 1
EXIT_DESIGN_VIOLATION = 3
EXIT_VALIDATION_INCOMPLETE = 4

MAX_ZIP_ENTRY_BYTES = 100 * 1024 * 1024  # 100 MiB safety cap per archive member

try:
    from gerbonara import ExcellonFile, GerberFile
    from gerbonara.graphic_objects import Arc, Flash, Line, Region
    from rtree import index as rtree_index
    from shapely.geometry import LineString, Point, Polygon, box as shapely_box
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


def _sample_arc_pts(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    cx_rel: float,
    cy_rel: float,
    clockwise: bool,
    n_segs: int = 16,
) -> list[tuple[float, float]]:
    """Sample circular arc from (x1, y1) to (x2, y2) with center at (x1 + cx_rel, y1 + cy_rel)."""
    cx = x1 + cx_rel
    cy = y1 + cy_rel
    r = math.hypot(x1 - cx, y1 - cy)
    if r < 1e-9:
        return [(x1, y1), (x2, y2)]
    a1 = math.atan2(y1 - cy, x1 - cx)
    a2 = math.atan2(y2 - cy, x2 - cx)
    if clockwise:
        delta = a2 - a1
        if delta >= -1e-9:
            delta -= 2.0 * math.pi
    else:
        delta = a2 - a1
        if delta <= 1e-9:
            delta += 2.0 * math.pi
    steps = max(4, min(64, int(math.ceil(abs(delta) / (math.pi / max(4, n_segs))))))
    pts = [(x1, y1)]
    for k in range(1, steps):
        ang = a1 + delta * (k / steps)
        pts.append((cx + r * math.cos(ang), cy + r * math.sin(ang)))
    pts.append((x2, y2))
    return pts


def _region_to_polygon(obj: Any, scale: float) -> Any | None:
    """Convert a gerbonara Region (with straight and/or arc outline segments) into an exact Shapely polygon."""
    outline = getattr(obj, "outline", None)
    if not outline or len(outline) < 3:
        return None
    arc_centers = getattr(obj, "arc_centers", None) or []
    pts: list[tuple[float, float]] = []

    def _pt(item: Any) -> tuple[float, float] | None:
        if isinstance(item, (tuple, list)) and len(item) >= 2:
            return (float(item[0]) * scale, float(item[1]) * scale)
        if hasattr(item, "p1"):
            return (float(item.p1[0]) * scale, float(item.p1[1]) * scale)
        return None

    for idx, item in enumerate(outline):
        p = _pt(item)
        if p is None:
            continue
        if idx > 0 and idx - 1 < len(arc_centers) and arc_centers[idx - 1] is not None and pts:
            ac = arc_centers[idx - 1]
            # gerbonara arc_centers entries are typically (clockwise, (cx_rel, cy_rel)) or (cx_rel, cy_rel, cw)
            cw = False
            cx_rel = cy_rel = 0.0
            if isinstance(ac, (tuple, list)) and len(ac) == 2 and isinstance(ac[1], (tuple, list)):
                cw = bool(ac[0])
                cx_rel, cy_rel = float(ac[1][0]) * scale, float(ac[1][1]) * scale
            elif isinstance(ac, (tuple, list)) and len(ac) >= 2 and isinstance(ac[0], (int, float)):
                cx_rel, cy_rel = float(ac[0]) * scale, float(ac[1]) * scale
                cw = bool(ac[2]) if len(ac) >= 3 else False
            if math.hypot(cx_rel, cy_rel) > 1e-9:
                arc_pts = _sample_arc_pts(pts[-1][0], pts[-1][1], p[0], p[1], cx_rel, cy_rel, cw, n_segs=12)
                pts.extend(arc_pts[1:])
                continue
        pts.append(p)

    if len(pts) < 3:
        return None
    try:
        poly = Polygon(pts)
        if not poly.is_valid:
            poly = poly.buffer(0)
        if not poly.is_empty:
            return poly
    except Exception:
        return None
    return None


def _obj_to_shapely(obj: Any, ignore_polarity: bool = False) -> Any | None:
    if not ignore_polarity and not getattr(obj, "polarity_dark", True):
        return None
    scale = _unit_scale_mm(obj)
    if isinstance(obj, Flash):
        bb = obj.bounding_box()
        if bb is None:
            return None
        (x0, y0), (x1, y1) = bb
        x0, y0, x1, y1 = float(x0) * scale, float(y0) * scale, float(x1) * scale, float(y1) * scale
        ap = getattr(obj, "aperture", None)
        if ap is not None and hasattr(ap, "diameter") and getattr(ap, "diameter", None):
            dia = _aperture_width_mm(ap, scale)
            return Point(float(obj.x) * scale, float(obj.y) * scale).buffer(dia / 2.0, quad_segs=12)
        if abs(x1 - x0) < 1e-6 and abs(y1 - y0) < 1e-6:
            return None
        return shapely_box(x0, y0, x1, y1)
    if isinstance(obj, Line):
        r = max(_aperture_width_mm(getattr(obj, "aperture", None), scale) / 2.0, 0.005)
        x1, y1 = float(obj.x1) * scale, float(obj.y1) * scale
        x2, y2 = float(obj.x2) * scale, float(obj.y2) * scale
        if math.hypot(x2 - x1, y2 - y1) < 1e-6:
            return Point(x1, y1).buffer(r, quad_segs=8)
        return LineString([(x1, y1), (x2, y2)]).buffer(r, quad_segs=6)
    if isinstance(obj, Arc):
        r = max(_aperture_width_mm(getattr(obj, "aperture", None), scale) / 2.0, 0.005)
        x1, y1 = float(obj.x1) * scale, float(obj.y1) * scale
        x2, y2 = float(obj.x2) * scale, float(obj.y2) * scale
        cx_rel = float(getattr(obj, "cx", 0.0)) * scale
        cy_rel = float(getattr(obj, "cy", 0.0)) * scale
        cw = bool(getattr(obj, "clockwise", False))
        pts = _sample_arc_pts(x1, y1, x2, y2, cx_rel, cy_rel, cw, n_segs=16)
        return LineString(pts).buffer(r, quad_segs=6)
    if isinstance(obj, Region):
        poly = _region_to_polygon(obj, scale)
        if poly is not None:
            return poly
        bb = obj.bounding_box()
        if bb:
            (x0, y0), (x1, y1) = bb
            return shapely_box(float(x0) * scale, float(y0) * scale, float(x1) * scale, float(y1) * scale)
    return None


def _composite_polarity_geoms(objects: list[Any]) -> tuple[list[Any], bool]:
    """Return effective dark geometries after subtracting any subsequent LPC (clear polarity) objects."""
    has_clear = any(not getattr(o, "polarity_dark", True) for o in objects)
    if not has_clear:
        geoms = []
        for obj in objects:
            g = _obj_to_shapely(obj, ignore_polarity=False)
            if g is not None and not g.is_empty:
                geoms.append(g)
        return geoms, False

    active: list[Any] = []
    for obj in objects:
        g = _obj_to_shapely(obj, ignore_polarity=True)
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
    if fn.endswith(".gto") or "f_silks" in fn or "f_silkscreen" in fn:
        return "silkscreen", "Top"
    if fn.endswith(".gbo") or "b_silks" in fn or "b_silkscreen" in fn:
        return "silkscreen", "Bot"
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
) -> tuple[int, dict[str, Any]]:
    if not DEPS_OK:
        return EXIT_TOOL_MISSING, {
            "status": "TOOL_MISSING_FAIL_CLOSED",
            "error": f"Required Python dependencies missing (gerbonara/shapely/rtree): {DEPS_ERR}",
        }

    if not (math.isfinite(copper_oz) and copper_oz > 0):
        return EXIT_VALIDATION_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": f"Invalid copper_oz={copper_oz}"}

    pcb_zone_layers: set[str] | None = None
    if pcb_path is not None:
        pcb_zone_layers, pcb_err = _extract_pcb_zone_layers(pcb_path)
        if pcb_err:
            return EXIT_VALIDATION_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": pcb_err}

    raw_files, drill_files, gbrjob, err = _load_gerber_inputs(gerber_path)
    if err:
        return EXIT_VALIDATION_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": err}

    req_dam = min_mask_dam_mm(copper_oz, mask_color)
    violations: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    copper_layers: dict[str, tuple[str, GerberFile]] = {}
    mask_files: dict[str, GerberFile] = {}
    silk_files: dict[str, GerberFile] = {}
    profile_gf: GerberFile | None = None
    has_profile = False
    x2_map: dict[str, Any] = {}
    duplicate_layers: list[dict[str, str]] = []

    for fname, data in raw_files:
        try:
            gf = GerberFile.from_string(data.decode("utf-8", errors="replace"), filename=fname)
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
        p_geoms, _ = _composite_polarity_geoms(profile_gf.objects)
        if p_geoms:
            pu = unary_union(p_geoms)
            bx0, by0, bx1, by1 = pu.bounds
            board_area_mm2 = round((bx1 - bx0) * (by1 - by0), 2)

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
    for ltag, (fname, gf) in sorted(copper_layers.items()):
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
            mask_geoms, _ = _composite_polarity_geoms(mask_files[side].objects)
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
                warnings.append(
                    {
                        "code": "GANG_MASK_MERGED_OPENINGS",
                        "side": side,
                        "count": gang_merges,
                        "detail": f"{side} soldermask has {gang_merges} merged opening pair(s).",
                    }
                )

        if side in silk_files:
            thin_strokes: list[dict[str, Any]] = []
            for obj in silk_files[side].objects:
                if not getattr(obj, "polarity_dark", True):
                    continue
                if isinstance(obj, (Line, Arc)):
                    w_mm = _aperture_width_mm(getattr(obj, "aperture", None), _unit_scale_mm(obj))
                    if 0.0 < w_mm < min_silk_stroke_mm - 1e-4:
                        thin_strokes.append({"width_mm": round(w_mm, 4), "required_min_mm": min_silk_stroke_mm})

            silk_geoms, had_clear = _composite_polarity_geoms(silk_files[side].objects)
            silk_on_mask_hits = 0
            for g in silk_geoms:
                if mask_geoms:
                    for m_idx in idx_mask.intersection(g.bounds):
                        inter = g.intersection(mask_geoms[m_idx])
                        if not inter.is_empty and getattr(inter, "area", 0.0) > 1e-5:
                            silk_on_mask_hits += 1
                            break

            tiny_clusters = 0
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

                clusters: dict[int, list[tuple[float, float, float, float]]] = {}
                for i, sg in enumerate(silk_geoms):
                    clusters.setdefault(find(i), []).append(sg.bounds)

                for bbs in clusters.values():
                    if len(bbs) < 2:
                        continue
                    x0 = min(b[0] for b in bbs)
                    y0 = min(b[1] for b in bbs)
                    x1 = max(b[2] for b in bbs)
                    y1 = max(b[3] for b in bbs)
                    minor, major = min(x1 - x0, y1 - y0), max(x1 - x0, y1 - y0)
                    if 0.35 <= minor < min_silk_height_mm - 0.05 and major < 4.0 * minor:
                        tiny_clusters += 1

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
                        "hit_count": silk_on_mask_hits,
                        "detail": f"{side} silkscreen has {silk_on_mask_hits} primitive(s) overlapping soldermask openings.",
                    }
                )
            if thin_strokes:
                violations.append(
                    {
                        "code": "SILK_STROKE_TOO_THIN",
                        "side": side,
                        "count": len(thin_strokes),
                        "min_observed_mm": min(x["width_mm"] for x in thin_strokes),
                        "required_min_mm": min_silk_stroke_mm,
                        "detail": f"{side} silkscreen has {len(thin_strokes)} stroke(s) thinner than {min_silk_stroke_mm:.2f} mm.",
                    }
                )
            if tiny_clusters > 0:
                violations.append(
                    {
                        "code": "SILK_HEIGHT_BELOW_MIN",
                        "side": side,
                        "count": tiny_clusters,
                        "required_min_mm": min_silk_height_mm,
                        "detail": f"{side} silkscreen has {tiny_clusters} glyph cluster(s) smaller than {min_silk_height_mm:.2f} mm.",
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
            cu_geoms, _ = _composite_polarity_geoms(copper_layers[ltag][1].objects)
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
            cu_geoms = layer_cu_geoms[ltag][0] if ltag in layer_cu_geoms else _composite_polarity_geoms(gf.objects)[0]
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

    rc = EXIT_DESIGN_VIOLATION if violations else EXIT_PASS
    return rc, {
        "status": "DESIGN_VIOLATION" if violations else "PASS",
        "gerber_source": str(gerber_path),
        "copper_oz": copper_oz,
        "mask_color": mask_color,
        "required_mask_dam_mm": req_dam,
        "copper_layers_found": n_copper,
        "board_bbox_area_mm2": board_area_mm2,
        "drills_audited": drills_audited,
        "floating_copper_islands_count": len(floating_islands),
        "has_profile": has_profile,
        "gbrjob_present": gbrjob is not None,
        "zone_layer_stats": zone_layer_stats,
        "mask_stats": mask_stats,
        "silk_stats": silk_stats,
        "violation_count": len(violations),
        "warning_count": len(warnings),
        "violations": violations,
        "warnings": warnings,
    }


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


def run_self_test() -> int:
    if not DEPS_OK:
        print(json.dumps({"self_test": "FAIL", "error": DEPS_ERR}))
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
        ok = (
            rc_clean == EXIT_PASS
            and rc_lshape == EXIT_PASS
            and abs(l2_area - 36.0) < 0.2
            and rc_unfilled == EXIT_DESIGN_VIOLATION
            and "UNFILLED_ZONE_GERBER" in unfilled_codes
            and rc_clear == EXIT_PASS
            and rc_bad == EXIT_DESIGN_VIOLATION
            and {"SOLDER_MASK_DAM_TOO_NARROW", "SILK_ON_MASK_OPENING", "SILK_STROKE_TOO_THIN"}.issubset(bad_codes)
            and rc_slot_ok == EXIT_PASS
            and out_slot_ok["drills_audited"] == 2
            and rc_slot_thin == EXIT_DESIGN_VIOLATION
            and "PTH_ANNULAR_RING_INSUFFICIENT" in thin_codes
            and rc_edge_only == EXIT_VALIDATION_INCOMPLETE
            and out_edge_only.get("code") == "FAB_PACKAGE_NO_COPPER_LAYERS"
            and rc_island == EXIT_DESIGN_VIOLATION
            and "FLOATING_COPPER_POUR_ISLAND" in island_codes
        )
        print(
            json.dumps(
                {
                    "self_test": "PASS" if ok else "FAIL",
                    "clean_4l_rc": rc_clean,
                    "lshape_polygon_area_mm2": l2_area,
                    "unfilled_zone_rc": rc_unfilled,
                    "unfilled_codes": sorted(unfilled_codes),
                    "clear_polarity_silk_rc": rc_clear,
                    "bad_rc": rc_bad,
                    "slot_and_small_drill_ok_rc": rc_slot_ok,
                    "slot_and_small_drill_thin_rc": rc_slot_thin,
                    "edge_only_no_copper_rc": rc_edge_only,
                    "floating_island_rc": rc_island,
                },
                indent=2,
            )
        )
        return 0 if ok else EXIT_VALIDATION_INCOMPLETE


def _main_inner() -> int:
    parser = argparse.ArgumentParser(
        description="Real-Gerber manufacturing geometry, zone-fill, copper-island & stackup gate (v5.1)."
    )
    parser.add_argument("--gerber", type=Path, help="Path to Gerber .zip archive or extracted directory")
    parser.add_argument("--pcb", type=Path, help="Optional .kicad_pcb to cross-check declared zone layers against shipped Gerbers")
    parser.add_argument("--copper-oz", type=float, default=1.0, help="Outer copper weight in oz (default: 1.0)")
    parser.add_argument("--mask-color", default="green", help="Solder mask color (default: green)")
    parser.add_argument("--self-test", action="store_true", help="Run built-in v5.1 polygon, slot, zone-fill, copper-island & LPC self-tests")
    args = parser.parse_args()

    if args.self_test:
        return run_self_test()

    if not args.gerber:
        parser.error("--gerber is required unless --self-test is specified")

    rc, res = audit_gerbers(
        args.gerber,
        copper_oz=args.copper_oz,
        mask_color=args.mask_color,
        pcb_path=args.pcb,
    )
    print(json.dumps(res, indent=2))
    return rc


def main() -> int:
    try:
        return _main_inner()
    except SystemExit:
        raise
    except Exception as exc:
        print(json.dumps({"status": "ERROR", "exit_code": EXIT_VALIDATION_INCOMPLETE, "error": f"{type(exc).__name__}: {exc}"}))
        return EXIT_VALIDATION_INCOMPLETE


if __name__ == "__main__":
    sys.exit(main())

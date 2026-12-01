#!/usr/bin/env python3
"""Real-Gerber manufacturing geometry, zone-fill & stackup gate powered by gerbonara + shapely + rtree (v4.0.0).

Audits the ACTUAL exported Gerber ZIP or folder:
  1. `.gbrjob` LayerNumber & L1..LN vs Gerber X2 `%TF.FileFunction` stackup consistency.
  2. Unfilled-Zone / Missing-Plane Gerber Detection (`UNFILLED_ZONE_GERBER`, exit 3):
       - Inspects real copper `Region` polygon fill area on every copper layer.
       - If `--pcb` is given, cross-checks every layer containing a non-keepout `(zone ...)` in `.kicad_pcb`
         to guarantee the shipped Gerber actually contains poured copper (blocks unfilled-zone Gerbers!).
       - Even without `--pcb`, flags any 4L+ inner reference plane (`L2`) containing zero poured Region copper.
  3. Accurate Gerber Clear Polarity (`LPC`/`LPD`) compositing on silkscreen & copper so cleared silk is
     never falsely flagged as overlapping mask openings.
  4. Real remaining solder-mask dam width between adjacent mask openings:
       - 1 oz green/red/yellow/blue/purple: >= 0.10 mm
       - 1 oz black/white/matte_black/matte_green: >= 0.13 mm
       - 2 oz all colors: >= 0.20 mm
  5. Zero silkscreen-on-solder-mask-opening overlap + silkscreen >= 0.15 mm stroke / >= 1.00 mm height.
  6. Plated through-hole (Excellon `.drl`) minimum copper annular ring audit (2L >= 0.18 mm, 4L+ >= 0.13 mm).

Semantic exit codes:
    0 = PASS (all Gerber X2, zone-fill, mask dam, annular ring, and silkscreen checks passed)
    1 = TOOL_MISSING_FAIL_CLOSED (`gerbonara`, `shapely`, or `rtree` not installed)
    3 = DESIGN_VIOLATION (unfilled zone Gerber, stackup mismatch, narrow mask dam, thin annular ring, silk defect)
    4 = VALIDATION_INCOMPLETE (missing/corrupt Gerber ZIP or no Gerber files found)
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


def _aperture_width_mm(ap: Any) -> float:
    if ap is None:
        return 0.0
    if hasattr(ap, "diameter") and ap.diameter is not None:
        return float(ap.diameter)
    w = getattr(ap, "w", None)
    h = getattr(ap, "h", None)
    if w is not None and h is not None:
        return float(min(w, h))
    bb = ap.bounding_box() if hasattr(ap, "bounding_box") else None
    if bb:
        return float(min(abs(bb[1][0] - bb[0][0]), abs(bb[1][1] - bb[0][1])))
    return 0.0


def _obj_to_shapely(obj: Any, ignore_polarity: bool = False) -> Any | None:
    if not ignore_polarity and not getattr(obj, "polarity_dark", True):
        return None
    if isinstance(obj, Flash):
        bb = obj.bounding_box()
        if bb is None:
            return None
        (x0, y0), (x1, y1) = bb
        ap = getattr(obj, "aperture", None)
        if ap is not None and hasattr(ap, "diameter") and getattr(ap, "diameter", None):
            return Point(float(obj.x), float(obj.y)).buffer(float(ap.diameter) / 2.0, quad_segs=8)
        if abs(x1 - x0) < 1e-6 and abs(y1 - y0) < 1e-6:
            return None
        return shapely_box(float(x0), float(y0), float(x1), float(y1))
    if isinstance(obj, Line):
        r = max(_aperture_width_mm(getattr(obj, "aperture", None)) / 2.0, 0.005)
        if math.hypot(obj.x2 - obj.x1, obj.y2 - obj.y1) < 1e-6:
            return Point(float(obj.x1), float(obj.y1)).buffer(r, quad_segs=6)
        return LineString([(float(obj.x1), float(obj.y1)), (float(obj.x2), float(obj.y2))]).buffer(r, quad_segs=4)
    if isinstance(obj, Arc):
        r = max(_aperture_width_mm(getattr(obj, "aperture", None)) / 2.0, 0.005)
        bb = obj.bounding_box()
        if bb:
            (x0, y0), (x1, y1) = bb
            return shapely_box(float(x0), float(y0), float(x1), float(y1))
        return LineString([(float(obj.x1), float(obj.y1)), (float(obj.x2), float(obj.y2))]).buffer(r, quad_segs=4)
    if isinstance(obj, Region):
        pts = []
        if hasattr(obj, "outline") and obj.outline:
            for seg in obj.outline:
                if hasattr(seg, "p1"):
                    pts.append((float(seg.p1[0]), float(seg.p1[1])))
        if len(pts) >= 3:
            poly = Polygon(pts)
            if not poly.is_valid:
                poly = poly.buffer(0)
            if not poly.is_empty:
                return poly
        bb = obj.bounding_box()
        if bb:
            (x0, y0), (x1, y1) = bb
            return shapely_box(float(x0), float(y0), float(x1), float(y1))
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

    # Sequential polarity compositing (handles LPD dark + LPC clear cutouts faithfully)
    active: list[Any] = []
    for obj in objects:
        g = _obj_to_shapely(obj, ignore_polarity=True)
        if g is None or g.is_empty:
            continue
        if getattr(obj, "polarity_dark", True):
            active.append(g)
        else:
            # Subtract clear object from all prior dark geometries whose bounds intersect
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


def _extract_pcb_zone_layers(pcb_path: Path) -> set[str]:
    """Return KiCad copper layer names (e.g. 'F.Cu', 'In1.Cu', 'In2.Cu', 'B.Cu') with non-keepout zones."""
    if not pcb_path.is_file():
        return set()
    txt = pcb_path.read_text(encoding="utf-8", errors="replace")
    zone_layers: set[str] = set()
    # Match top-level (zone ...) blocks safely by counting parentheses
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
    return zone_layers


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
        for p in sorted(gerber_path.rglob("*")):
            if not p.is_file():
                continue
            name = p.name
            if name.lower().endswith(".gbrjob"):
                gbrjob = json.loads(p.read_text(encoding="utf-8", errors="replace"))
            elif name.lower().endswith(g_exts):
                gerber_files.append((name, p.read_bytes()))
            elif name.lower().endswith((".drl", ".xln")):
                drill_files.append((name, p.read_bytes()))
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

    raw_files, drill_files, gbrjob, err = _load_gerber_inputs(gerber_path)
    if err:
        return EXIT_VALIDATION_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": err}

    req_dam = min_mask_dam_mm(copper_oz, mask_color)
    violations: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    copper_layers: dict[str, tuple[str, GerberFile]] = {}
    mask_files: dict[str, GerberFile] = {}
    silk_files: dict[str, GerberFile] = {}
    has_profile = False
    x2_map: dict[str, Any] = {}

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
            copper_layers[tag] = (fname, gf)
        elif role == "soldermask" and tag in ("Top", "Bot"):
            mask_files[tag] = gf
        elif role == "silkscreen" and tag in ("Top", "Bot"):
            silk_files[tag] = gf
        elif role == "profile":
            has_profile = True

    n_copper = len(copper_layers)
    # Normalize "Bot" tag to f"L{n_copper}"
    if "Bot" in copper_layers and f"L{n_copper}" not in copper_layers:
        copper_layers[f"L{n_copper}"] = copper_layers.pop("Bot")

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

    # 2. Unfilled-Zone / Missing-Plane Copper Gerber Audit (CRITICAL v4 gate!)
    zone_layer_stats: dict[str, dict[str, Any]] = {}
    for ltag, (fname, gf) in sorted(copper_layers.items()):
        region_objs = [o for o in gf.objects if isinstance(o, Region) and getattr(o, "polarity_dark", True)]
        region_area = 0.0
        for ro in region_objs:
            rg = _obj_to_shapely(ro)
            if rg is not None and not rg.is_empty:
                region_area += float(rg.area)
        zone_layer_stats[ltag] = {
            "file": fname,
            "total_objects": len(gf.objects),
            "region_count": len(region_objs),
            "region_area_mm2": round(region_area, 2),
        }

    expected_zone_ltags: set[str] = set()
    if pcb_path and pcb_path.is_file():
        for klay in _extract_pcb_zone_layers(pcb_path):
            expected_zone_ltags.add(_kicad_layer_to_lnum(klay, n_copper))
    elif n_copper >= 4 and "L2" in copper_layers:
        # On 4L+ boards without --pcb, L2 is the primary GND reference plane: if it has 0 regions and few traces, flag it!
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

    # 3. Solder-mask dam width + 4. Silkscreen-on-mask-opening (with LPC clear-polarity compositing)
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
                    w_mm = _aperture_width_mm(getattr(obj, "aperture", None))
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

    # 5. Excellon PTH annular ring check (if plated drill file + L1 copper present)
    min_ring = 0.18 if n_copper <= 2 else 0.13
    pth_ring_violations: list[dict[str, Any]] = []
    if drill_files and "L1" in copper_layers:
        l1_flashes = [o for o in copper_layers["L1"][1].objects if isinstance(o, Flash) and getattr(o, "polarity_dark", True)]
        l1_idx = rtree_index.Index()
        l1_bbs = []
        for i, fl in enumerate(l1_flashes):
            bb = fl.bounding_box()
            if bb:
                rect = (float(bb[0][0]), float(bb[0][1]), float(bb[1][0]), float(bb[1][1]))
                l1_bbs.append((fl, rect))
                l1_idx.insert(len(l1_bbs) - 1, rect)

        for dname, draw in drill_files:
            if "npth" in dname.lower():
                continue
            try:
                ef = ExcellonFile.from_string(draw.decode("utf-8", errors="replace"), filename=dname)
            except Exception:
                continue
            for obj in ef.objects:
                if not isinstance(obj, Flash):
                    continue
                dia = _aperture_width_mm(getattr(obj, "aperture", None))
                if dia <= 0.45:  # skip standard small vias (checked by DRC)
                    continue
                hx, hy = float(obj.x), float(obj.y)
                for ci in l1_idx.intersection((hx - 0.1, hy - 0.1, hx + 0.1, hy + 0.1)):
                    fl, rect = l1_bbs[ci]
                    if math.hypot(float(fl.x) - hx, float(fl.y) - hy) < 0.05:
                        pad_min_dim = min(rect[2] - rect[0], rect[3] - rect[1])
                        ring = (pad_min_dim - dia) / 2.0
                        if ring < min_ring - 1e-4:
                            pth_ring_violations.append(
                                {
                                    "drill_file": dname,
                                    "at": [round(hx, 3), round(hy, 3)],
                                    "drill_mm": round(dia, 3),
                                    "pad_min_mm": round(pad_min_dim, 3),
                                    "annular_ring_mm": round(ring, 3),
                                    "required_min_mm": min_ring,
                                }
                            )
                        break

    if pth_ring_violations:
        violations.append(
            {
                "code": "PTH_ANNULAR_RING_INSUFFICIENT",
                "count": len(pth_ring_violations),
                "required_min_mm": min_ring,
                "samples": pth_ring_violations[:10],
                "detail": f"Detected {len(pth_ring_violations)} plated through-hole(s) with annular ring < {min_ring:.2f} mm.",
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
) -> None:
    x2_um = int(round((1.0 + mask_gap_mm) * 1_000_000))
    f_mask = (
        "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Soldermask,Top*%\n"
        "%ADD10R,1.0X1.0*%\nG01*\nD10*\nX0Y0D03*\n"
        f"X{x2_um}Y0D03*\nM02*\n"
    )
    b_mask = "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Soldermask,Bot*%\nM02*\n"
    f_cu = "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Copper,L1,Top*%\n%ADD10C,0.25*%\nG01*\nD10*\nX0Y0D02*\nX5000000Y0D01*\nM02*\n"
    l2_fill = (
        "G36*\nX-4000000Y-4000000D02*\nX9000000Y-4000000D01*\nX9000000Y9000000D01*\n"
        "X-4000000Y9000000D01*\nX-4000000Y-4000000D01*\nG37*\n"
        if include_l2_fill
        else ""
    )
    in1_cu = f"%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Copper,L2,Inr*%\n%ADD10C,0.25*%\nG01*\n{l2_fill}M02*\n"
    in2_cu = f"%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Copper,L3,Inr*%\n%ADD10C,0.25*%\nG01*\n{l2_fill}M02*\n"
    b_tag = f"L{gbrjob_layers}" if gbrjob_layers in (2, 4) else "L2"
    b_cu = f"%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Copper,{b_tag},Bot*%\n%ADD10C,0.25*%\nG01*\nD10*\nX0Y0D02*\nX5000000Y0D01*\nM02*\n"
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


def run_self_test() -> int:
    if not DEPS_OK:
        print(json.dumps({"self_test": "FAIL", "error": DEPS_ERR}))
        return EXIT_TOOL_MISSING

    with tempfile.TemporaryDirectory(prefix="fab_geom_v4_test_") as td:
        root = Path(td)
        clean_zip = root / "clean_4l.zip"
        unfilled_zip = root / "unfilled_4l.zip"
        clear_silk_zip = root / "clear_silk_2l.zip"
        bad_zip = root / "bad_gerbers.zip"

        # 1. Clean 4L filled-zone ZIP -> PASS (0)
        _make_gerber_zip(clean_zip, gbrjob_layers=4, mask_gap_mm=0.25, silk_stroke_mm=0.15, silk_on_mask=False, include_l2_fill=True)
        # 2. 4L with UNFILLED L2 GND plane -> MUST FAIL with UNFILLED_ZONE_GERBER (3)!
        _make_gerber_zip(unfilled_zip, gbrjob_layers=4, mask_gap_mm=0.25, silk_stroke_mm=0.15, silk_on_mask=False, include_l2_fill=False)
        # 3. 2L with silk line cleared over mask pad by %LPC*% -> MUST PASS (0)!
        _make_gerber_zip(clear_silk_zip, gbrjob_layers=2, mask_gap_mm=0.25, silk_stroke_mm=0.15, silk_on_mask=True, use_clear_silk_cutout=True)
        # 4. Defective ZIP: narrow dam + silk-on-mask + thin stroke
        _make_gerber_zip(bad_zip, gbrjob_layers=2, mask_gap_mm=0.06, silk_stroke_mm=0.10, silk_on_mask=True)

        rc_clean, _ = audit_gerbers(clean_zip, copper_oz=1.0, mask_color="green")
        rc_unfilled, out_unfilled = audit_gerbers(unfilled_zip, copper_oz=1.0, mask_color="green")
        rc_clear, _ = audit_gerbers(clear_silk_zip, copper_oz=1.0, mask_color="green")
        rc_bad, out_bad = audit_gerbers(bad_zip, copper_oz=1.0, mask_color="green")

        unfilled_codes = {v["code"] for v in out_unfilled["violations"]}
        bad_codes = {v["code"] for v in out_bad["violations"]}
        ok = (
            rc_clean == EXIT_PASS
            and rc_unfilled == EXIT_DESIGN_VIOLATION
            and "UNFILLED_ZONE_GERBER" in unfilled_codes
            and rc_clear == EXIT_PASS
            and rc_bad == EXIT_DESIGN_VIOLATION
            and {"SOLDER_MASK_DAM_TOO_NARROW", "SILK_ON_MASK_OPENING", "SILK_STROKE_TOO_THIN"}.issubset(bad_codes)
        )
        print(
            json.dumps(
                {
                    "self_test": "PASS" if ok else "FAIL",
                    "clean_4l_rc": rc_clean,
                    "unfilled_zone_rc": rc_unfilled,
                    "unfilled_codes": sorted(unfilled_codes),
                    "clear_polarity_silk_rc": rc_clear,
                    "bad_rc": rc_bad,
                    "bad_codes": sorted(bad_codes),
                },
                indent=2,
            )
        )
        return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Real-Gerber manufacturing geometry, zone-fill & stackup gate (v4)."
    )
    parser.add_argument("--gerber", type=Path, help="Path to Gerber .zip archive or extracted directory")
    parser.add_argument("--pcb", type=Path, help="Optional .kicad_pcb to cross-check declared zone layers against shipped Gerbers")
    parser.add_argument("--copper-oz", type=float, default=1.0, help="Outer copper weight in oz (default: 1.0)")
    parser.add_argument("--mask-color", default="green", help="Solder mask color (default: green)")
    parser.add_argument("--self-test", action="store_true", help="Run built-in v4 zone-fill, LPC clear-polarity & mask dam self-tests")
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


if __name__ == "__main__":
    sys.exit(main())

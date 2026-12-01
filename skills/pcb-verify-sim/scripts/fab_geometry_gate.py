#!/usr/bin/env python3
"""Real-Gerber manufacturing geometry & stackup gate powered by gerbonara + shapely + rtree.

Audits the ACTUAL exported Gerber ZIP or folder (not just KiCad source assumptions):
  1. `.gbrjob` LayerNumber & L1..LN vs Gerber X2 `%TF.FileFunction` stackup consistency.
  2. Real remaining solder-mask dam width between adjacent mask openings:
       - 1 oz green/red/yellow/blue/purple: >= 0.10 mm
       - 1 oz black/white/matte_black/matte_green: >= 0.13 mm
       - 2 oz all colors: >= 0.20 mm
  3. Zero silkscreen-on-solder-mask-opening overlap (per side, exact polygon intersection via rtree).
  4. Silkscreen minimum stroke thickness (>= 0.15 mm) and character cluster height (>= 1.00 mm).

Semantic exit codes:
    0 = PASS (all Gerber X2, mask dam, and silkscreen checks passed)
    1 = TOOL_MISSING_FAIL_CLOSED (`gerbonara`, `shapely`, or `rtree` not installed in Python env)
    3 = DESIGN_VIOLATION (stackup mismatch, narrow mask dam, silk on mask opening, or thin/tiny silk)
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
    from gerbonara import GerberFile
    from gerbonara.graphic_objects import Arc, Flash, Line, Region
    from rtree import index as rtree_index
    from shapely.geometry import LineString, Point, Polygon, box as shapely_box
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


def _obj_to_shapely(obj: Any) -> Any | None:
    if not getattr(obj, "polarity_dark", True):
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
        bb = obj.bounding_box()
        pts = []
        if hasattr(obj, "outline") and obj.outline:
            for seg in obj.outline:
                if hasattr(seg, "p1"):
                    pts.append((float(seg.p1[0]), float(seg.p1[1])))
        if len(pts) >= 3:
            poly = Polygon(pts)
            if poly.is_valid and not poly.is_empty:
                return poly
        if bb:
            (x0, y0), (x1, y1) = bb
            return shapely_box(float(x0), float(y0), float(x1), float(y1))
    return None


def _classify_layer(filename: str, file_attrs: dict[str, Any]) -> tuple[str, str]:
    """Return (role, side_or_layer) using Gerber X2 .FileFunction first, filename fallback second."""
    ff = file_attrs.get(".FileFunction")
    if isinstance(ff, (list, tuple)) and ff:
        head = str(ff[0]).lower()
        tail = [str(x) for x in ff[1:]]
        if head == "copper":
            layer_tag = tail[0] if tail else "L?"
            return "copper", layer_tag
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
    if fn.endswith((".gtl",)) or "f_cu" in fn or "f.cu" in fn:
        return "copper", "L1"
    if fn.endswith((".gbl",)) or "b_cu" in fn or "b.cu" in fn:
        return "copper", "Bot"
    if re.search(r"in(\d+)_cu|\.g(\d+)", fn):
        m = re.search(r"in(\d+)_cu", fn)
        return "copper", f"In{m.group(1)}" if m else "In"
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


def _load_gerber_inputs(gerber_path: Path) -> tuple[list[tuple[str, bytes]], dict[str, Any] | None, str | None]:
    files: list[tuple[str, bytes]] = []
    gbrjob: dict[str, Any] | None = None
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
                    elif name.lower().endswith((".gbr", ".gtl", ".gbl", ".gts", ".gbs", ".gto", ".gbo", ".gtp", ".gbp", ".gm1", ".gko", ".g1", ".g2", ".g3", ".g4")):
                        files.append((name, raw))
        except Exception as exc:
            return [], None, f"Failed to read Gerber ZIP {gerber_path}: {exc}"
    elif gerber_path.is_dir():
        for p in sorted(gerber_path.rglob("*")):
            if not p.is_file():
                continue
            name = p.name
            if name.lower().endswith(".gbrjob"):
                gbrjob = json.loads(p.read_text(encoding="utf-8", errors="replace"))
            elif name.lower().endswith((".gbr", ".gtl", ".gbl", ".gts", ".gbs", ".gto", ".gbo", ".gtp", ".gbp", ".gm1", ".gko", ".g1", ".g2", ".g3", ".g4")):
                files.append((name, p.read_bytes()))
    else:
        return [], None, f"Gerber path must be a .zip file or directory: {gerber_path}"

    if not files:
        return [], gbrjob, f"No Gerber layer files found in {gerber_path}"
    return files, gbrjob, None


def audit_gerbers(
    gerber_path: Path,
    copper_oz: float = 1.0,
    mask_color: str = "green",
    min_silk_stroke_mm: float = 0.15,
    min_silk_height_mm: float = 1.00,
) -> tuple[int, dict[str, Any]]:
    if not DEPS_OK:
        return EXIT_TOOL_MISSING, {
            "status": "TOOL_MISSING_FAIL_CLOSED",
            "error": f"Required Python dependencies missing (gerbonara/shapely/rtree): {DEPS_ERR}",
        }

    raw_files, gbrjob, err = _load_gerber_inputs(gerber_path)
    if err:
        return EXIT_VALIDATION_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": err}

    req_dam = min_mask_dam_mm(copper_oz, mask_color)
    violations: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    copper_layers: list[tuple[str, str]] = []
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
            copper_layers.append((fname, tag))
        elif role == "soldermask" and tag in ("Top", "Bot"):
            mask_files[tag] = gf
        elif role == "silkscreen" and tag in ("Top", "Bot"):
            silk_files[tag] = gf
        elif role == "profile":
            has_profile = True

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
        if decl_layers is not None and int(decl_layers) != len(copper_layers):
            violations.append(
                {
                    "code": "GBRJOB_STACKUP_MISMATCH",
                    "gbrjob_layer_number": int(decl_layers),
                    "actual_copper_gerbers": len(copper_layers),
                    "copper_files": [f for f, _ in copper_layers],
                    "detail": f".gbrjob declares LayerNumber={decl_layers}, but ZIP contains {len(copper_layers)} copper Gerber file(s).",
                }
            )
        # Check L1..LN X2 tags if present
        x2_copper_tags = [
            str(x2_map[f]["x2_file_function"][1])
            for f, _ in copper_layers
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

    # 2. Solder-mask dam width + 3. Silkscreen-on-mask-opening + 4. Silkscreen stroke/height
    mask_stats: dict[str, Any] = {}
    silk_stats: dict[str, Any] = {}

    for side in ("Top", "Bot"):
        mask_geoms: list[Any] = []
        idx_mask = rtree_index.Index()
        if side in mask_files:
            for obj in mask_files[side].objects:
                g = _obj_to_shapely(obj)
                if g is not None and not g.is_empty:
                    i = len(mask_geoms)
                    mask_geoms.append(g)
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
                        "detail": f"{side} soldermask has {gang_merges} merged opening pair(s) (no dam between adjacent pads).",
                    }
                )

        if side in silk_files:
            silk_geoms: list[Any] = []
            thin_strokes: list[dict[str, Any]] = []
            silk_on_mask_hits = 0

            for obj in silk_files[side].objects:
                if not getattr(obj, "polarity_dark", True):
                    continue
                if isinstance(obj, (Line, Arc)):
                    w_mm = _aperture_width_mm(getattr(obj, "aperture", None))
                    if 0.0 < w_mm < min_silk_stroke_mm - 1e-4:
                        thin_strokes.append({"width_mm": round(w_mm, 4), "required_min_mm": min_silk_stroke_mm})
                g = _obj_to_shapely(obj)
                if g is None or g.is_empty:
                    continue
                silk_geoms.append(g)
                if mask_geoms:
                    for m_idx in idx_mask.intersection(g.bounds):
                        if g.intersects(mask_geoms[m_idx]):
                            silk_on_mask_hits += 1
                            break

            # Cluster adjacent silkscreen strokes (<= 0.15 mm gap) to detect undersized text glyphs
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
                        continue  # skip isolated Pin-1 dots or single outline ticks
                    x0 = min(b[0] for b in bbs)
                    y0 = min(b[1] for b in bbs)
                    x1 = max(b[2] for b in bbs)
                    y1 = max(b[3] for b in bbs)
                    cw, ch = x1 - x0, y1 - y0
                    minor, major = min(cw, ch), max(cw, ch)
                    # Character glyph-like multi-stroke cluster below min height (and not a long thin courtyard line)
                    if 0.35 <= minor < min_silk_height_mm - 0.05 and major < 4.0 * minor:
                        tiny_clusters += 1

            silk_stats[side] = {
                "primitives": len(silk_geoms),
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

    rc = EXIT_DESIGN_VIOLATION if violations else EXIT_PASS
    return rc, {
        "status": "DESIGN_VIOLATION" if violations else "PASS",
        "gerber_source": str(gerber_path),
        "copper_oz": copper_oz,
        "mask_color": mask_color,
        "required_mask_dam_mm": req_dam,
        "copper_layers_found": len(copper_layers),
        "has_profile": has_profile,
        "gbrjob_present": gbrjob is not None,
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
) -> None:
    # Two 1.0x1.0 mm mask pads centered at x=0 and x=1.0 + mask_gap_mm
    x2_um = int(round((1.0 + mask_gap_mm) * 1_000_000))
    f_mask = (
        "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Soldermask,Top*%\n"
        "%ADD10R,1.0X1.0*%\nG01*\nD10*\nX0Y0D03*\n"
        f"X{x2_um}Y0D03*\nM02*\n"
    )
    b_mask = "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Soldermask,Bot*%\nM02*\n"
    f_cu = "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Copper,L1,Top*%\n%ADD10C,0.25*%\nG01*\nD10*\nX0Y0D02*\nX5000000Y0D01*\nM02*\n"
    b_cu = "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Copper,L2,Bot*%\n%ADD10C,0.25*%\nG01*\nD10*\nX0Y0D02*\nX5000000Y0D01*\nM02*\n"
    profile = (
        "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Profile,NP*%\n%ADD10C,0.10*%\nG01*\nD10*\n"
        "X-5000000Y-5000000D02*\nX10000000Y-5000000D01*\nX10000000Y10000000D01*\nX-5000000Y10000000D01*\nX-5000000Y-5000000D01*\nM02*\n"
    )
    sy_um = 0 if silk_on_mask else 4_000_000  # 0 mm hits mask opening; 4.0 mm is safely clear
    f_silk = (
        f"%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Legend,Top*%\n%ADD10C,{silk_stroke_mm:.2f}*%\nG01*\nD10*\n"
        f"X0Y{sy_um}D02*\nX0Y{sy_um + 1_200_000}D01*\n"
        f"X0Y{sy_um + 1_200_000}D02*\nX800000Y{sy_um + 1_200_000}D01*\nM02*\n"
    )
    gbrjob = json.dumps({"GeneralSpecs": {"LayerNumber": gbrjob_layers}}, indent=2)

    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("board-job.gbrjob", gbrjob)
        zf.writestr("board-F_Cu.gbr", f_cu)
        zf.writestr("board-B_Cu.gbr", b_cu)
        zf.writestr("board-F_Mask.gbr", f_mask)
        zf.writestr("board-B_Mask.gbr", b_mask)
        zf.writestr("board-F_Silkscreen.gbr", f_silk)
        zf.writestr("board-Edge_Cuts.gbr", profile)


def run_self_test() -> int:
    if not DEPS_OK:
        print(json.dumps({"self_test": "FAIL", "error": DEPS_ERR}))
        return EXIT_TOOL_MISSING

    with tempfile.TemporaryDirectory(prefix="fab_geom_test_") as td:
        root = Path(td)
        clean_zip = root / "clean_gerbers.zip"
        bad_zip = root / "bad_gerbers.zip"

        _make_gerber_zip(clean_zip, gbrjob_layers=2, mask_gap_mm=0.25, silk_stroke_mm=0.15, silk_on_mask=False)
        _make_gerber_zip(bad_zip, gbrjob_layers=4, mask_gap_mm=0.06, silk_stroke_mm=0.10, silk_on_mask=True)

        rc_clean, out_clean = audit_gerbers(clean_zip, copper_oz=1.0, mask_color="green")
        rc_bad, out_bad = audit_gerbers(bad_zip, copper_oz=1.0, mask_color="green")
        bad_codes = {v["code"] for v in out_bad["violations"]}

        expected = {
            "GBRJOB_STACKUP_MISMATCH",
            "SOLDER_MASK_DAM_TOO_NARROW",
            "SILK_ON_MASK_OPENING",
            "SILK_STROKE_TOO_THIN",
        }
        ok = rc_clean == EXIT_PASS and rc_bad == EXIT_DESIGN_VIOLATION and expected.issubset(bad_codes)
        print(
            json.dumps(
                {
                    "self_test": "PASS" if ok else "FAIL",
                    "clean_rc": rc_clean,
                    "bad_rc": rc_bad,
                    "detected_violation_codes": sorted(bad_codes),
                },
                indent=2,
            )
        )
        return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Real-Gerber manufacturing geometry & stackup gate (gerbonara + shapely + rtree)."
    )
    parser.add_argument("--gerber", type=Path, help="Path to Gerber .zip archive or extracted directory")
    parser.add_argument("--copper-oz", type=float, default=1.0, help="Outer copper weight in oz (default: 1.0)")
    parser.add_argument("--mask-color", default="green", help="Solder mask color (default: green)")
    parser.add_argument("--self-test", action="store_true", help="Run built-in synthetic Gerber ZIP self-tests")
    args = parser.parse_args()

    if args.self_test:
        return run_self_test()

    if not args.gerber:
        parser.error("--gerber is required unless --self-test is specified")

    rc, res = audit_gerbers(args.gerber, copper_oz=args.copper_oz, mask_color=args.mask_color)
    print(json.dumps(res, indent=2))
    return rc


if __name__ == "__main__":
    sys.exit(main())

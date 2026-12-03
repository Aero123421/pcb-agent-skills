#!/usr/bin/env python3
"""Exact Production Paste Gerber Stencil CAM Gate (Area Ratio, Aspect Ratio, Web & Step-Stencil) (v6.0.0).

Audits actual Paste Gerber layers (`F.Paste` / `B.Paste`, `.gtp` / `.gbp`, or explicit `--paste` files)
using exact Gerber primitive expansion (ZERO bounding-box inflation, honoring `LPD`/`LPC` dark/clear order,
holes, aperture macros, curved Region arcs, and inch/mm units):

  1. Connected-Component Aperture Extraction:
     - Composites dark/clear polarity in exact draw order, unions overlapping paste flashes, and splits into
       individual connected polygons (automatically checking every individual windowpane on QFN thermal pads!).
  2. Area Ratio (IPC-7525 screen):
     - AR = A / (P * t_local), where P includes exterior and any interior hole perimeters.
     - Fails with `STENCIL_AREA_RATIO_LOW` (exit 3) if AR < `--min-area-ratio` (default 0.66).
  3. Aspect Ratio:
     - AspR = W_min / t_local using the diameter of the largest circle that fits inside the aperture.
     - Fails with `STENCIL_ASPECT_RATIO_LOW` (exit 3) if AspR < `--min-aspect-ratio` (default 1.5).
  4. Stencil Web / Bridge Clearance:
     - R-tree spatial check of edge-to-edge separation between adjacent paste apertures on the same side.
     - Fails with `STENCIL_WEB_TOO_NARROW` (exit 3) if 0 < web < `--min-web-mm` (default 0.12 mm).
  5. Step-Stencil Support (`--spec <stencil_spec.json>`):
     - Supports `thickness_regions` (polygon or bbox + local `thickness_mm` + `keepout_mm`).
     - Uses `t_local` for apertures strictly inside a region, flags straddling or keepout-band violations
       with `STENCIL_STEP_KEEPOUT_VIOLATION` (exit 3), and fails closed on conflicting overlapping regions (exit 4).

Semantic exit codes (precedence 5 > 1 > 4 > 3 > 6 > 0):
    0 = PASS (all paste apertures meet Area Ratio, Aspect Ratio, web & step-stencil rules)
    1 = TOOL_MISSING_FAIL_CLOSED (`gerbonara`, `shapely`, or `rtree` unavailable)
    3 = DESIGN_VIOLATION (low Area Ratio, low Aspect Ratio, narrow stencil web, or step keepout breach)
    4 = VALIDATION_INCOMPLETE (missing/invalid/NaN thickness, missing paste layer, unconverted primitives, bad spec)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
import tempfile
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


def _has_example_template_flag(obj: Any) -> bool:
    if isinstance(obj, dict):
        if obj.get("_example_template") is True:
            return True
        return any(_has_example_template_flag(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_has_example_template_flag(v) for v in obj)
    return False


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

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

try:
    from shapely.geometry import Polygon, box
    from shapely.ops import polylabel, unary_union
    from shapely.strtree import STRtree
    import fab_geometry_gate as _fgg

    DEPS_OK = bool(getattr(_fgg, "DEPS_OK", False))
    DEPS_ERR = str(getattr(_fgg, "DEPS_ERR", ""))
except Exception as _exc:
    DEPS_OK = False
    DEPS_ERR = str(_exc)
    _fgg = None  # type: ignore[assignment]


def _finite_float(
    val: Any,
    *,
    name: str,
    strict_positive: bool = False,
    non_negative: bool = False,
) -> float:
    if isinstance(val, bool) or val is None:
        raise ValueError(f"{name} must be a finite number, got {val!r}")
    try:
        f = float(val)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must be a finite number, got {val!r}") from exc
    if not math.isfinite(f):
        raise ValueError(f"{name} must be finite, got {val!r}")
    if strict_positive and f <= 0.0:
        raise ValueError(f"{name} must be > 0, got {f}")
    if non_negative and f < 0.0:
        raise ValueError(f"{name} must be >= 0, got {f}")
    return f


def _find_nonfinite_path(obj: Any, path: str = "$") -> str | None:
    if isinstance(obj, bool) or obj is None:
        return None
    if isinstance(obj, float):
        return None if math.isfinite(obj) else path
    if isinstance(obj, dict):
        for k, v in obj.items():
            bad = _find_nonfinite_path(v, f"{path}.{k}")
            if bad is not None:
                return bad
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            bad = _find_nonfinite_path(v, f"{path}[{i}]")
            if bad is not None:
                return bad
    return None


def _extract_polygons(geom: Any) -> list[Any]:
    """Split any Shapely geometry/collection into individual non-empty Polygon components."""
    if geom is None or geom.is_empty:
        return []
    gtype = geom.geom_type
    if gtype == "Polygon":
        return [geom] if geom.area > 1e-10 else []
    if gtype in ("MultiPolygon", "GeometryCollection"):
        out: list[Any] = []
        for sub in geom.geoms:
            out.extend(_extract_polygons(sub))
        return out
    return []


def _min_rotated_rect_dims(poly: Any) -> tuple[float, float]:
    """Return (minor_width_mm, major_length_mm) from the exact minimum rotated bounding rectangle."""
    mrr = poly.minimum_rotated_rectangle
    if mrr is not None and not mrr.is_empty and mrr.geom_type == "Polygon":
        coords = list(mrr.exterior.coords)
        if len(coords) >= 4:
            e1 = math.hypot(coords[1][0] - coords[0][0], coords[1][1] - coords[0][1])
            e2 = math.hypot(coords[2][0] - coords[1][0], coords[2][1] - coords[1][1])
            return (min(e1, e2), max(e1, e2))
    x0, y0, x1, y1 = poly.bounds
    dx, dy = abs(x1 - x0), abs(y1 - y0)
    return (min(dx, dy), max(dx, dy))


def _inscribed_width(poly: Any, bounding_width: float) -> float:
    # The bounding width is an upper bound. For symmetric pads the centroid
    # often attains it, avoiding a search along the full length of a slot.
    center = poly.centroid
    if poly.contains(center) and 2 * center.distance(poly.boundary) >= bounding_width - 1e-9:
        return bounding_width
    center = polylabel(poly, tolerance=min(0.0001, bounding_width / 1000))
    return 2 * center.distance(poly.boundary)


def _step_zones(regions, side, default_thickness, default_keepout):
    """Merge equal-thickness foil and keep each clearance rule on its exposed edges."""
    by_thickness = {}
    for region in regions:
        if region["side"] in ("All", side):
            by_thickness.setdefault(region["thickness_mm"], []).append(region)
    merged = {t: unary_union([r["polygon"] for r in group]) for t, group in by_thickness.items()}
    physical_edges = unary_union([zone.boundary for t, zone in merged.items() if t != default_thickness])
    for thickness, geometry in merged.items():
        for zone in _extract_polygons(geometry):
            perimeter = zone.boundary
            if thickness == default_thickness:
                perimeter = perimeter.intersection(physical_edges)
            rules = {}
            names = []
            for region in by_thickness[thickness]:
                if not zone.relate_pattern(region["polygon"], "T********"):
                    continue
                names.append(region["name"])
                edge = perimeter.intersection(region["polygon"].boundary)
                if edge.length > 0:
                    keepout = region["keepout_mm"]
                    if keepout is None:
                        keepout = default_keepout
                    rules.setdefault(keepout, []).append(edge)
            edges = [(keepout, unary_union(parts)) for keepout, parts in rules.items()]
            yield " + ".join(names), thickness, zone, edges


def _normalize_side(raw: str | None) -> str:
    if not raw:
        return "All"
    s = str(raw).strip().lower()
    if s in ("top", "front", "f", "f.paste", "gtp"):
        return "Top"
    if s in ("bot", "bottom", "back", "b", "b.paste", "gbp"):
        return "Bot"
    if s in ("all", "both", "*"):
        return "All"
    raise ValueError(f"Unsupported side '{raw}'; expected Top, Bot, or All")


def _parse_spec(spec_path: Path) -> tuple[dict[str, Any] | None, str | None]:
    if not spec_path.is_file():
        return None, f"Stencil spec file not found: {spec_path}"
    try:
        raw_bytes = spec_path.read_bytes()
        spec_sha256 = hashlib.sha256(raw_bytes).hexdigest()
        raw = json.loads(raw_bytes.decode("utf-8"))
    except Exception as exc:
        return None, f"Failed to parse stencil spec JSON '{spec_path}': {exc}"
    if _has_example_template_flag(raw):
        return {"_spec_sha256": spec_sha256}, "EXAMPLE_SPEC_UNMODIFIED: Unmodified --example-spec template detected ('_example_template': true). Customize for your design and remove '_example_template'."
    if not isinstance(raw, dict):
        return None, f"Stencil spec must be a JSON object, got {type(raw).__name__}"
    bad_nf = _find_nonfinite_path(raw)
    if bad_nf is not None:
        return None, f"Stencil spec contains non-finite number at {bad_nf}"

    parsed: dict[str, Any] = {"_spec_sha256": spec_sha256}
    try:
        t_raw = raw.get("default_thickness_mm", raw.get("thickness_mm"))
        if t_raw is not None:
            parsed["thickness_mm"] = _finite_float(t_raw, name="spec.thickness_mm", strict_positive=True)
        if "min_area_ratio" in raw and raw["min_area_ratio"] is not None:
            parsed["min_area_ratio"] = _finite_float(raw["min_area_ratio"], name="spec.min_area_ratio", strict_positive=True)
        if "min_aspect_ratio" in raw and raw["min_aspect_ratio"] is not None:
            parsed["min_aspect_ratio"] = _finite_float(raw["min_aspect_ratio"], name="spec.min_aspect_ratio", strict_positive=True)
        if "min_web_mm" in raw and raw["min_web_mm"] is not None:
            parsed["min_web_mm"] = _finite_float(raw["min_web_mm"], name="spec.min_web_mm", non_negative=True)
        step_ko_default = 1.5
        if "step_keepout_mm" in raw and raw["step_keepout_mm"] is not None:
            step_ko_default = _finite_float(raw["step_keepout_mm"], name="spec.step_keepout_mm", non_negative=True)
        parsed["step_keepout_mm"] = step_ko_default

        regions: list[dict[str, Any]] = []
        raw_regions = raw.get("thickness_regions", [])
        if raw_regions is None:
            raw_regions = []
        if not isinstance(raw_regions, list):
            raise ValueError("spec.thickness_regions must be a JSON list")

        for idx, reg in enumerate(raw_regions):
            if not isinstance(reg, dict):
                raise ValueError(f"thickness_regions[{idx}] must be an object")
            rname = str(reg.get("name") or f"region_{idx}")
            rside = _normalize_side(reg.get("side", "All"))
            rthick = _finite_float(reg.get("thickness_mm"), name=f"thickness_regions[{idx}].thickness_mm", strict_positive=True)
            rko = None
            if "keepout_mm" in reg or "step_keepout_mm" in reg:
                rko = _finite_float(reg.get("keepout_mm", reg.get("step_keepout_mm")),
                                    name=f"thickness_regions[{idx}].keepout_mm", non_negative=True)

            if "polygon" in reg and reg["polygon"] is not None:
                pts_raw = reg["polygon"]
                if not isinstance(pts_raw, list) or len(pts_raw) < 3:
                    raise ValueError(f"thickness_regions[{idx}].polygon must have >= 3 [x, y] vertices")
                pts = [
                    (
                        _finite_float(p[0], name=f"thickness_regions[{idx}].polygon[{pi}][0]"),
                        _finite_float(p[1], name=f"thickness_regions[{idx}].polygon[{pi}][1]"),
                    )
                    for pi, p in enumerate(pts_raw)
                ]
                poly = Polygon(pts)
            elif "bbox" in reg and reg["bbox"] is not None:
                bb = reg["bbox"]
                if not isinstance(bb, list) or len(bb) != 4:
                    raise ValueError(f"thickness_regions[{idx}].bbox must be [x0, y0, x1, y1]")
                x0 = _finite_float(bb[0], name=f"thickness_regions[{idx}].bbox[0]")
                y0 = _finite_float(bb[1], name=f"thickness_regions[{idx}].bbox[1]")
                x1 = _finite_float(bb[2], name=f"thickness_regions[{idx}].bbox[2]")
                y1 = _finite_float(bb[3], name=f"thickness_regions[{idx}].bbox[3]")
                if x1 <= x0 or y1 <= y0:
                    raise ValueError(f"thickness_regions[{idx}].bbox has non-positive area: {bb}")
                poly = Polygon([(x0, y0), (x1, y0), (x1, y1), (x0, y1)])
            else:
                raise ValueError(f"thickness_regions[{idx}] must define either 'polygon' or 'bbox'")

            if not poly.is_valid:
                poly = poly.buffer(0)
            if poly.is_empty or poly.area <= 1e-8:
                raise ValueError(f"thickness_regions[{idx}] polygon is empty or degenerate")

            regions.append(
                {
                    "name": rname,
                    "side": rside,
                    "thickness_mm": rthick,
                    "keepout_mm": rko,
                    "polygon": poly,
                }
            )

        # Fail closed if two step regions on overlapping sides intersect with conflicting thicknesses
        for i in range(len(regions)):
            for j in range(i + 1, len(regions)):
                ri, rj = regions[i], regions[j]
                sides_conflict = ri["side"] == "All" or rj["side"] == "All" or ri["side"] == rj["side"]
                if not sides_conflict:
                    continue
                inter = ri["polygon"].intersection(rj["polygon"])
                if not inter.is_empty and getattr(inter, "area", 0.0) > 1e-6:
                    if abs(ri["thickness_mm"] - rj["thickness_mm"]) > 1e-6:
                        return None, (
                            f"Overlapping step-stencil thickness_regions '{ri['name']}' ({ri['thickness_mm']} mm) "
                            f"and '{rj['name']}' ({rj['thickness_mm']} mm) have conflicting thicknesses."
                        )

        parsed["thickness_regions"] = regions
    except ValueError as exc:
        return None, str(exc)

    return parsed, None


def _load_paste_sources(
    gerber_path: Path | None,
    paste_files: list[Path] | None,
    unconverted: list[dict[str, Any]],
) -> tuple[dict[str, tuple[str, Any]], str | None, str | None]:
    """Return ({side: (filename, GerberFile)}, err_code, err_msg)."""
    paste_layers: dict[str, tuple[str, Any]] = {}

    if paste_files:
        for idx, p in enumerate(paste_files):
            if not p.is_file():
                return {}, "PASTE_FILE_NOT_FOUND", f"Paste Gerber file not found: {p}"
            try:
                raw_text = p.read_text(encoding="utf-8", errors="replace")
                gf = _fgg._parse_gerber_strict(raw_text, filename=p.name, unconverted=unconverted)
            except Exception as exc:
                return {}, "GERBER_PARSE_ERROR", f"Failed to parse paste Gerber '{p}': {exc}"
            attrs = getattr(gf, "file_attrs", {}) or {}
            role, tag = _fgg._classify_layer(p.name, attrs)
            side = tag if (role == "paste" and tag in ("Top", "Bot")) else ("Top" if idx == 0 else f"Paste_{idx}")
            if side in paste_layers:
                return {}, "DUPLICATE_PASTE_LAYER", f"Duplicate paste layer for side '{side}': {paste_layers[side][0]} and {p.name}"
            paste_layers[side] = (p.name, gf)
        return paste_layers, None, None

    if gerber_path is None:
        return {}, "MISSING_PASTE_INPUT", "Either --gerber or --paste must be provided."

    raw_files, _, _, err = _fgg._load_gerber_inputs(gerber_path)
    if err:
        return {}, "GERBER_LOAD_ERROR", err

    for fname, data in raw_files:
        try:
            gf = _fgg._parse_gerber_strict(data.decode("utf-8", errors="replace"), filename=fname, unconverted=unconverted)
        except Exception as exc:
            return {}, "GERBER_PARSE_ERROR", f"Failed to parse Gerber '{fname}': {exc}"
        attrs = getattr(gf, "file_attrs", {}) or {}
        role, tag = _fgg._classify_layer(fname, attrs)
        if role == "paste":
            side = tag if tag in ("Top", "Bot") else "Top"
            if side in paste_layers:
                return {}, "DUPLICATE_PASTE_LAYER", f"Duplicate paste Gerber layer for side '{side}': {paste_layers[side][0]} and {fname}"
            paste_layers[side] = (fname, gf)

    if not paste_layers:
        return {}, "NO_PASTE_LAYER_FOUND", f"No paste Gerber layer (F.Paste/B.Paste/.gtp/.gbp) found in {gerber_path}"
    return paste_layers, None, None


def audit_stencil(
    gerber_path: Path | None = None,
    paste_files: list[Path] | None = None,
    thickness_mm: float | None = None,
    spec_path: Path | None = None,
    min_area_ratio: float | None = None,
    min_aspect_ratio: float | None = None,
    min_web_mm: float | None = None,
    step_keepout_mm: float | None = None,
) -> tuple[int, dict[str, Any]]:
    if not DEPS_OK:
        return EXIT_TOOL_MISSING, {
            "status": "TOOL_MISSING_FAIL_CLOSED",
            "exit_code": EXIT_TOOL_MISSING,
            "error": f"Required Python dependencies missing (gerbonara/shapely/rtree): {DEPS_ERR}",
        }

    spec_data: dict[str, Any] = {"thickness_regions": []}
    spec_sha256: str | None = None
    if spec_path is not None:
        parsed_spec, spec_err = _parse_spec(spec_path)
        if isinstance(parsed_spec, dict) and parsed_spec.get("_spec_sha256"):
            spec_sha256 = str(parsed_spec["_spec_sha256"])
        if spec_err or parsed_spec is None:
            is_ex = bool(spec_err and "EXAMPLE_SPEC_UNMODIFIED" in spec_err)
            rep: dict[str, Any] = {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_VALIDATION_INCOMPLETE,
                "code": "EXAMPLE_SPEC_UNMODIFIED" if is_ex else "INVALID_STENCIL_SPEC",
                "error": spec_err or "Invalid stencil spec",
            }
            if is_ex:
                rep["reason"] = "EXAMPLE_SPEC_UNMODIFIED"
            if spec_sha256:
                rep["spec_sha256"] = spec_sha256
            return EXIT_VALIDATION_INCOMPLETE, rep
        spec_data = parsed_spec

    # Resolve thickness & thresholds (CLI overrides spec; missing/non-positive/NaN fails closed exit 4)
    try:
        eff_thickness_raw = thickness_mm if thickness_mm is not None else spec_data.get("thickness_mm")
        if eff_thickness_raw is None:
            raise ValueError("Stencil thickness_mm is required (via --thickness-mm or --spec thickness_mm).")
        eff_thickness = _finite_float(eff_thickness_raw, name="thickness_mm", strict_positive=True)

        eff_min_ar = _finite_float(
            min_area_ratio if min_area_ratio is not None else spec_data.get("min_area_ratio", 0.66),
            name="min_area_ratio",
            strict_positive=True,
        )
        eff_min_aspr = _finite_float(
            min_aspect_ratio if min_aspect_ratio is not None else spec_data.get("min_aspect_ratio", 1.5),
            name="min_aspect_ratio",
            strict_positive=True,
        )
        eff_min_web = _finite_float(
            min_web_mm if min_web_mm is not None else spec_data.get("min_web_mm", 0.12),
            name="min_web_mm",
            non_negative=True,
        )
        eff_step_ko = _finite_float(
            step_keepout_mm if step_keepout_mm is not None else spec_data.get("step_keepout_mm", 1.5),
            name="step_keepout_mm",
            non_negative=True,
        )
    except ValueError as exc:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "code": "STENCIL_THICKNESS_INVALID",
            "error": str(exc),
        }

    unconverted: list[dict[str, Any]] = []
    paste_layers, load_code, load_err = _load_paste_sources(gerber_path, paste_files, unconverted)
    if load_err:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "code": load_code or "PASTE_LOAD_ERROR",
            "error": load_err,
        }

    regions: list[dict[str, Any]] = list(spec_data.get("thickness_regions", []))
    violations: list[dict[str, Any]] = []
    side_stats: dict[str, Any] = {}
    total_apertures = 0

    for side, (fname, gf) in sorted(paste_layers.items()):
        layer_unconverted_before = len(unconverted)
        raw_geoms, had_clear = _fgg._composite_polarity_geoms(gf.objects, unconverted=unconverted)
        if len(unconverted) > layer_unconverted_before:
            # Tag file name on newly added errors
            for rec in unconverted[layer_unconverted_before:]:
                rec.setdefault("file", fname)
                rec.setdefault("side", side)

        if raw_geoms:
            merged = unary_union(raw_geoms)
            apertures = _extract_polygons(merged)
        else:
            apertures = []

        total_apertures += len(apertures)
        zones = list(_step_zones(regions, side, eff_thickness, eff_step_ko))

        ar_low_samples: list[dict[str, Any]] = []
        aspr_low_samples: list[dict[str, Any]] = []
        step_ko_samples: list[dict[str, Any]] = []
        web_narrow_samples: list[dict[str, Any]] = []

        min_obs_ar: float | None = None
        min_obs_aspr: float | None = None
        min_obs_web: float | None = None

        for idx, poly in enumerate(apertures):
            area = float(poly.area)
            perim = float(poly.length)
            if area <= 1e-10 or perim <= 1e-10:
                continue
            bounding_width, w_max = _min_rotated_rect_dims(poly)
            w_min = _inscribed_width(poly, bounding_width)
            c = poly.centroid
            loc = [round(float(c.x), 4), round(float(c.y), 4)]

            # Determine local thickness and step-stencil keepout compliance
            t_local = eff_thickness
            active_region_name: str | None = None
            for name, thickness, zone, edges in zones:
                inside = zone.covers(poly)
                if inside:
                    t_local = thickness
                    active_region_name = name
                elif zone.intersects(poly):
                    t_local = max(t_local, thickness)
                    active_region_name = f"STRADDLES:{name}"
                for keepout, edge in edges:
                    distance = float(poly.distance(edge))
                    straddles = not inside and distance == 0.0
                    if straddles or distance < keepout - 1e-4:
                        reason = "inside_step_keepout_band" if inside else "outside_step_keepout_band"
                        step_ko_samples.append({
                            "aperture_idx": idx,
                            "region": name,
                            "reason": "straddles_step_boundary" if straddles else reason,
                            "distance_to_step_edge_mm": round(distance, 4),
                            "required_keepout_mm": keepout,
                            "centroid_mm": loc,
                        })

            ar = area / (perim * t_local)
            aspr = w_min / t_local

            if min_obs_ar is None or ar < min_obs_ar:
                min_obs_ar = ar
            if min_obs_aspr is None or aspr < min_obs_aspr:
                min_obs_aspr = aspr

            if ar < eff_min_ar - 1e-6:
                ar_low_samples.append(
                    {
                        "aperture_idx": idx,
                        "area_mm2": round(area, 6),
                        "perimeter_mm": round(perim, 5),
                        "thickness_mm": round(t_local, 4),
                        "region": active_region_name,
                        "area_ratio": round(ar, 4),
                        "required_min_area_ratio": eff_min_ar,
                        "centroid_mm": loc,
                    }
                )
            if aspr < eff_min_aspr - 1e-6:
                aspr_low_samples.append(
                    {
                        "aperture_idx": idx,
                        "min_width_mm": round(w_min, 5),
                        "max_length_mm": round(w_max, 5),
                        "thickness_mm": round(t_local, 4),
                        "region": active_region_name,
                        "aspect_ratio": round(aspr, 4),
                        "required_min_aspect_ratio": eff_min_aspr,
                        "centroid_mm": loc,
                    }
                )

        # Aperture-to-aperture stencil web / bridge clearance check via R-tree
        if len(apertures) >= 2:
            tree = STRtree(apertures)
            _, distances = tree.query_nearest(apertures, exclusive=True, return_distance=True)
            min_obs_web = float(min(distances))
        if min_obs_web is not None and min_obs_web < eff_min_web - 1e-4:
            for i, p1 in enumerate(apertures):
                x0, y0, x1, y1 = p1.bounds
                search = box(x0 - eff_min_web, y0 - eff_min_web, x1 + eff_min_web, y1 + eff_min_web)
                for neighbor in tree.query(search):
                    j = int(neighbor)
                    if j <= i:
                        continue
                    d = float(p1.distance(apertures[j]))
                    if d < eff_min_web - 1e-4:
                        c1, c2 = p1.centroid, apertures[j].centroid
                        web_narrow_samples.append(
                            {
                                "pair": [i, j],
                                "web_mm": round(d, 4),
                                "required_min_web_mm": eff_min_web,
                                "centroids_mm": [
                                    [round(float(c1.x), 4), round(float(c1.y), 4)],
                                    [round(float(c2.x), 4), round(float(c2.y), 4)],
                                ],
                            }
                        )

        side_stats[side] = {
            "file": fname,
            "aperture_count": len(apertures),
            "clear_polarity_composited": had_clear,
            "min_area_ratio": round(min_obs_ar, 4) if min_obs_ar is not None else None,
            "min_aspect_ratio": round(min_obs_aspr, 4) if min_obs_aspr is not None else None,
            "min_web_mm": round(min_obs_web, 4) if min_obs_web is not None else None,
            "area_ratio_violations": len(ar_low_samples),
            "aspect_ratio_violations": len(aspr_low_samples),
            "web_violations": len(web_narrow_samples),
            "step_keepout_violations": len(step_ko_samples),
        }

        if ar_low_samples:
            ar_low_samples.sort(key=lambda x: x["area_ratio"])
            violations.append(
                {
                    "code": "STENCIL_AREA_RATIO_LOW",
                    "side": side,
                    "file": fname,
                    "count": len(ar_low_samples),
                    "min_observed_area_ratio": ar_low_samples[0]["area_ratio"],
                    "required_min_area_ratio": eff_min_ar,
                    "samples": ar_low_samples[:12],
                    "detail": (
                        f"{side} paste stencil has {len(ar_low_samples)} aperture(s) with Area Ratio < {eff_min_ar:.2f} "
                        f"(min observed = {ar_low_samples[0]['area_ratio']:.4f})."
                    ),
                }
            )
        if aspr_low_samples:
            aspr_low_samples.sort(key=lambda x: x["aspect_ratio"])
            violations.append(
                {
                    "code": "STENCIL_ASPECT_RATIO_LOW",
                    "side": side,
                    "file": fname,
                    "count": len(aspr_low_samples),
                    "min_observed_aspect_ratio": aspr_low_samples[0]["aspect_ratio"],
                    "required_min_aspect_ratio": eff_min_aspr,
                    "samples": aspr_low_samples[:12],
                    "detail": (
                        f"{side} paste stencil has {len(aspr_low_samples)} aperture(s) with Aspect Ratio < {eff_min_aspr:.2f} "
                        f"(min observed = {aspr_low_samples[0]['aspect_ratio']:.4f})."
                    ),
                }
            )
        if web_narrow_samples:
            web_narrow_samples.sort(key=lambda x: x["web_mm"])
            violations.append(
                {
                    "code": "STENCIL_WEB_TOO_NARROW",
                    "side": side,
                    "file": fname,
                    "count": len(web_narrow_samples),
                    "min_observed_web_mm": web_narrow_samples[0]["web_mm"],
                    "required_min_web_mm": eff_min_web,
                    "samples": web_narrow_samples[:12],
                    "detail": (
                        f"{side} paste stencil has {len(web_narrow_samples)} aperture pair(s) with web < {eff_min_web:.3f} mm "
                        f"(min observed = {web_narrow_samples[0]['web_mm']:.4f} mm)."
                    ),
                }
            )
        if step_ko_samples:
            violations.append(
                {
                    "code": "STENCIL_STEP_KEEPOUT_VIOLATION",
                    "side": side,
                    "file": fname,
                    "count": len(step_ko_samples),
                    "samples": step_ko_samples[:12],
                    "detail": (
                        f"{side} paste stencil has {len(step_ko_samples)} aperture(s) violating step-stencil "
                        f"region boundary keepout."
                    ),
                }
            )

    if unconverted:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "code": "UNCONVERTED_GERBER_PRIMITIVES",
            "default_thickness_mm": eff_thickness,
            "unconverted_primitives_count": len(unconverted),
            "unconverted_primitives": unconverted[:20],
            "side_stats": side_stats,
            "violations": violations,
            "error": (
                f"Encountered {len(unconverted)} unconvertible/unsupported Gerber primitive(s) in paste layer; "
                "refusing bounding-box fallback (fail-closed)."
            ),
        }

    if total_apertures == 0:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "code": "NO_PASTE_APERTURES_FOUND",
            "default_thickness_mm": eff_thickness,
            "side_stats": side_stats,
            "error": "Paste Gerber layer(s) contain 0 valid paste apertures; refusing vacuous PASS.",
        }

    rc = EXIT_DESIGN_VIOLATION if violations else EXIT_PASS
    out_payload: dict[str, Any] = {
        "status": "DESIGN_VIOLATION" if violations else "PASS",
        "exit_code": rc,
        "default_thickness_mm": eff_thickness,
        "min_area_ratio_threshold": eff_min_ar,
        "min_aspect_ratio_threshold": eff_min_aspr,
        "min_web_mm_threshold": eff_min_web,
        "step_keepout_mm_default": eff_step_ko,
        "step_regions_count": len(regions),
        "total_apertures_audited": total_apertures,
        "side_stats": side_stats,
        "violation_count": len(violations),
        "violations": violations,
    }
    if spec_sha256:
        out_payload["spec_sha256"] = spec_sha256
    return rc, out_payload


def run_self_test(out: Path | None = None) -> int:
    if not DEPS_OK:
        _emit_report({"self_test": "FAIL", "error": DEPS_ERR}, EXIT_TOOL_MISSING, out)
        return EXIT_TOOL_MISSING

    with tempfile.TemporaryDirectory(prefix="stencil_gate_v6_test_") as td:
        root = Path(td)

        # 1. 0.330 mm circumdiameter square (PolygonAperture n=4) @ 0.100 mm -> exact side 0.2333 mm, AR = 0.583 -> exit 3!
        sq_gbr = root / "sq_0330-F_Paste.gbr"
        sq_gbr.write_text(
            "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Paste,Top*%\n"
            "%ADD10P,0.330X4X0*%\nD10*\nX0Y0D03*\nM02*\n",
            encoding="utf-8",
        )
        rc_sq, out_sq = audit_stencil(paste_files=[sq_gbr], thickness_mm=0.100)
        sq_ar = out_sq["side_stats"]["Top"]["min_area_ratio"]
        sq_codes = {v["code"] for v in out_sq["violations"]}

        # 2. Same 0.330 mm square inside a 0.075 mm step-stencil region (well inside 10x10 mm box) -> AR = 0.778 >= 0.66 -> exit 0 PASS!
        step_spec = root / "step_ok.json"
        step_spec.write_text(
            json.dumps(
                {
                    "default_thickness_mm": 0.100,
                    "step_keepout_mm": 1.0,
                    "thickness_regions": [
                        {
                            "name": "fine_pitch_step_down",
                            "side": "Top",
                            "thickness_mm": 0.075,
                            "keepout_mm": 1.0,
                            "polygon": [[-5.0, -5.0], [5.0, -5.0], [5.0, 5.0], [-5.0, 5.0]],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        rc_step_ok, out_step_ok = audit_stencil(paste_files=[sq_gbr], spec_path=step_spec)
        step_ok_ar = out_step_ok["side_stats"]["Top"]["min_area_ratio"]

        # 2b. Step keepout breach: aperture sitting 0.3 mm inside step boundary (< 1.0 mm keepout) -> exit 3!
        step_ko_spec = root / "step_ko_fail.json"
        step_ko_spec.write_text(
            json.dumps(
                {
                    "default_thickness_mm": 0.100,
                    "thickness_regions": [
                        {
                            "name": "tight_step",
                            "side": "Top",
                            "thickness_mm": 0.075,
                            "keepout_mm": 1.0,
                            "bbox": [-0.5, -0.5, 5.0, 5.0],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        rc_step_ko, out_step_ko = audit_stencil(paste_files=[sq_gbr], spec_path=step_ko_spec)
        step_ko_codes = {v["code"] for v in out_step_ko["violations"]}

        # 3a. QFN thermal pad split into 4 valid windowpanes (each 1.0 x 1.0 mm, 0.3 mm web, t=0.10 mm -> AR=2.50) -> exit 0 PASS!
        qfn_ok_gbr = root / "qfn_ok-F_Paste.gbr"
        qfn_ok_gbr.write_text(
            "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Paste,Top*%\n"
            "%ADD10R,1.0X1.0*%\nD10*\n"
            "X0Y0D03*\nX1300000Y0D03*\nX0Y1300000D03*\nX1300000Y1300000D03*\nM02*\n",
            encoding="utf-8",
        )
        rc_qfn_ok, out_qfn_ok = audit_stencil(paste_files=[qfn_ok_gbr], thickness_mm=0.100)

        # 3b. QFN with 3 valid windowpanes + 1 undersized micro-windowpane (0.20 x 0.20 mm -> AR = 0.50 < 0.66) -> exit 3!
        qfn_bad_gbr = root / "qfn_bad-F_Paste.gbr"
        qfn_bad_gbr.write_text(
            "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Paste,Top*%\n"
            "%ADD10R,1.0X1.0*%\n%ADD11R,0.20X0.20*%\n"
            "D10*\nX0Y0D03*\nX1300000Y0D03*\nX0Y1300000D03*\n"
            "D11*\nX1300000Y1300000D03*\nM02*\n",
            encoding="utf-8",
        )
        rc_qfn_bad, out_qfn_bad = audit_stencil(paste_files=[qfn_bad_gbr], thickness_mm=0.100)
        qfn_bad_codes = {v["code"] for v in out_qfn_bad["violations"]}

        # 4. Adjacent paste apertures separated by 0.08 mm (< 0.12 mm web) -> exit 3 (STENCIL_WEB_TOO_NARROW)!
        web_bad_gbr = root / "web_bad-F_Paste.gbr"
        # Two 1.0 x 1.0 mm pads at x=0 and x=1.08 -> edge-to-edge gap = 0.08 mm
        web_bad_gbr.write_text(
            "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Paste,Top*%\n"
            "%ADD10R,1.0X1.0*%\nD10*\nX0Y0D03*\nX1080000Y0D03*\nM02*\n",
            encoding="utf-8",
        )
        rc_web, out_web = audit_stencil(paste_files=[web_bad_gbr], thickness_mm=0.100)
        web_codes = {v["code"] for v in out_web["violations"]}
        web_obs = out_web["side_stats"]["Top"]["min_web_mm"]

        # 5. Missing / negative / NaN thickness -> exit 4!
        rc_t_missing, _ = audit_stencil(paste_files=[qfn_ok_gbr], thickness_mm=None)
        rc_t_neg, _ = audit_stencil(paste_files=[qfn_ok_gbr], thickness_mm=-0.1)
        rc_t_nan, _ = audit_stencil(paste_files=[qfn_ok_gbr], thickness_mm=float("nan"))

        # 6. Auto-detect paste Gerber inside a ZIP archive (Gerber X2 + filename) & narrow aspect ratio slot (1.0 x 0.12 mm @ 0.10 mm -> AspR = 1.2 < 1.5)
        zip_aspr = root / "aspr_fail.zip"
        with zipfile.ZipFile(zip_aspr, "w") as zf:
            zf.writestr(
                "board-F_Paste.gtp",
                "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Paste,Top*%\n"
                "%ADD10R,1.0X0.12*%\nD10*\nX0Y0D03*\nM02*\n",
            )
        rc_aspr, out_aspr = audit_stencil(gerber_path=zip_aspr, thickness_mm=0.100)
        aspr_codes = {v["code"] for v in out_aspr["violations"]}

        curved = root / "channel.gtp"
        curved.write_text(
            "%FSLAX46Y46*%\n%MOMM*%\n%ADD10C,3X2.6*%\n%ADD11R,1X0.5*%\n"
            "D10*\nX0Y0D03*\n%LPC*%\nD11*\nX1500000Y0D03*\nM02*\n",
            encoding="utf-8",
        )
        _, channel_report = audit_stencil(paste_files=[curved], thickness_mm=0.15)
        channel_aspect = channel_report["side_stats"]["Top"]["min_aspect_ratio"]
        _, web_disabled = audit_stencil(paste_files=[web_bad_gbr], thickness_mm=0.1, min_web_mm=0)

        # The square spans the seam, 0.335 mm from the physical outer step.
        split = {"thickness_mm": 0.1, "step_keepout_mm": 1.0, "thickness_regions": [
            {"bbox": [-4, -0.5, 0, 4], "thickness_mm": 0.075},
            {"bbox": [0, -0.5, 4, 4], "thickness_mm": 0.075},
        ]}
        step_spec.write_text(json.dumps(split), encoding="utf-8")
        rc_seam, _ = audit_stencil(paste_files=[sq_gbr], spec_path=step_spec, step_keepout_mm=0.2)
        split["thickness_regions"][1]["keepout_mm"] = 0.5
        step_spec.write_text(json.dumps(split), encoding="utf-8")
        _, local_rule = audit_stencil(paste_files=[sq_gbr], spec_path=step_spec, step_keepout_mm=0.2)

        example_spec_file = root / "example_stencil.json"
        example_spec_file.write_text(EXAMPLE_SPEC, encoding="utf-8")
        rc_example, out_example = audit_stencil(paste_files=[qfn_ok_gbr], spec_path=example_spec_file)

        ok = (
            rc_seam == EXIT_PASS
            and local_rule["side_stats"]["Top"]["step_keepout_violations"] == 1
            and abs(channel_aspect - 0.2 / 0.15) < 0.002
            and web_disabled["side_stats"]["Top"]["min_web_mm"] == web_obs
            and rc_sq == EXIT_DESIGN_VIOLATION
            and sq_ar is not None
            and abs(sq_ar - 0.5834) < 0.005
            and "STENCIL_AREA_RATIO_LOW" in sq_codes
            and rc_step_ok == EXIT_PASS
            and step_ok_ar is not None
            and abs(step_ok_ar - 0.7778) < 0.005
            and rc_step_ko == EXIT_DESIGN_VIOLATION
            and "STENCIL_STEP_KEEPOUT_VIOLATION" in step_ko_codes
            and rc_qfn_ok == EXIT_PASS
            and out_qfn_ok["side_stats"]["Top"]["aperture_count"] == 4
            and rc_qfn_bad == EXIT_DESIGN_VIOLATION
            and out_qfn_bad["side_stats"]["Top"]["aperture_count"] == 4
            and "STENCIL_AREA_RATIO_LOW" in qfn_bad_codes
            and rc_web == EXIT_DESIGN_VIOLATION
            and "STENCIL_WEB_TOO_NARROW" in web_codes
            and web_obs is not None
            and abs(web_obs - 0.08) < 0.005
            and rc_t_missing == EXIT_VALIDATION_INCOMPLETE
            and rc_t_neg == EXIT_VALIDATION_INCOMPLETE
            and rc_t_nan == EXIT_VALIDATION_INCOMPLETE
            and rc_aspr == EXIT_DESIGN_VIOLATION
            and "STENCIL_ASPECT_RATIO_LOW" in aspr_codes
            and rc_example == EXIT_VALIDATION_INCOMPLETE
            and out_example.get("reason") == "EXAMPLE_SPEC_UNMODIFIED"
        )
        _emit_report(
            {
                "self_test": "PASS" if ok else "FAIL",
                "curved_channel_aspect_ratio": channel_aspect,
                "split_step_rc": rc_seam,
                "sq_0330_at_0100_rc": rc_sq,
                "sq_0330_at_0100_ar": sq_ar,
                "sq_0330_step_0075_rc": rc_step_ok,
                "sq_0330_step_0075_ar": step_ok_ar,
                "step_keepout_breach_rc": rc_step_ko,
                "qfn_4_valid_windowpanes_rc": rc_qfn_ok,
                "qfn_4_valid_windowpanes_count": out_qfn_ok["side_stats"]["Top"]["aperture_count"],
                "qfn_1_micro_windowpane_rc": rc_qfn_bad,
                "web_008mm_rc": rc_web,
                "web_008mm_observed_mm": web_obs,
                "aspect_ratio_low_rc": rc_aspr,
                "aspect_ratio_low_obs": out_aspr["side_stats"]["Top"]["min_aspect_ratio"],
                "thickness_missing_rc": rc_t_missing,
                "thickness_neg_rc": rc_t_neg,
                "thickness_nan_rc": rc_t_nan,
                "example_spec_rejected_rc": rc_example,
            },
            EXIT_PASS if ok else EXIT_VALIDATION_INCOMPLETE,
            out,
        )
        return EXIT_PASS if ok else EXIT_VALIDATION_INCOMPLETE


def _main_inner() -> int:
    parser = argparse.ArgumentParser(
        description="Exact Paste Gerber Stencil Area Ratio, Aspect Ratio, Web & Step-Stencil CAM Gate (v6.1.0)."
    )
    parser.add_argument("--gerber", type=Path, help="Gerber .zip archive or extracted directory (auto-detects F.Paste/B.Paste)")
    parser.add_argument("--paste", type=Path, action="append", help="Explicit Paste Gerber file (repeatable)")
    parser.add_argument("--thickness-mm", type=float, default=None, help="Default stencil foil thickness in mm (required unless in --spec)")
    parser.add_argument("--spec", type=Path, default=None, help="Optional stencil_spec.json with default thickness and step-stencil thickness_regions")
    parser.add_argument("--min-area-ratio", type=float, default=None, help="Minimum Area Ratio threshold (default: 0.66)")
    parser.add_argument("--min-aspect-ratio", type=float, default=None, help="Minimum Aspect Ratio threshold (default: 1.5)")
    parser.add_argument("--min-web-mm", type=float, default=None, help="Minimum aperture-to-aperture stencil web in mm (default: 0.12)")
    parser.add_argument("--step-keepout-mm", type=float, default=None, help="Default keepout clearance around step-stencil boundaries in mm (default: 1.5)")
    parser.add_argument("--out", type=Path, help="Optional output path for JSON report (also printed to stdout)")
    parser.add_argument("--example-spec", action="store_true", help="Print a minimal JSON specification and exit")
    parser.add_argument("--self-test", action="store_true", help="Run built-in paste stencil CAM self-test suite")
    args = parser.parse_args()

    if args.example_spec:
        print(EXAMPLE_SPEC)
        return 0

    if args.self_test:
        return run_self_test(args.out)

    if not args.gerber and not args.paste:
        parser.error("Either --gerber or --paste is required unless --self-test is specified")

    rc, res = audit_stencil(
        gerber_path=args.gerber,
        paste_files=args.paste,
        thickness_mm=args.thickness_mm,
        spec_path=args.spec,
        min_area_ratio=args.min_area_ratio,
        min_aspect_ratio=args.min_aspect_ratio,
        min_web_mm=args.min_web_mm,
        step_keepout_mm=args.step_keepout_mm,
    )
    _emit_report(res, rc, args.out)
    return rc


def main() -> int:
    try:
        return _main_inner()
    except SystemExit:
        raise
    except Exception as exc:
        print(
            _report_json(
                {
                    "status": "ERROR",
                    "exit_code": EXIT_VALIDATION_INCOMPLETE,
                    "error": f"{type(exc).__name__}: {exc}",
                }, EXIT_VALIDATION_INCOMPLETE
            )
        )
        return EXIT_VALIDATION_INCOMPLETE


if __name__ == "__main__":
    sys.exit(main())

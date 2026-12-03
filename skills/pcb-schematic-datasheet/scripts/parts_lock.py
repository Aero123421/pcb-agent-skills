#!/usr/bin/env python3
"""Single-source-of-truth parts lock validator (`parts.lock.json`) for 0->1 PCB authoring.

Validates component lock entries BEFORE schematic/PCB generation to prevent the most expensive
0->1 hardware failures:
  1. Symbol vs footprint pin-number & pin-count mismatch (e.g. 8-pin IC mapped to 16-pin footprint).
  2. Unverified LCSC/JLCPCB part numbers, Economic-incompatible 0201/01005 passives, and stale
     offline catalog metadata (>30 days old).
  3. Capacitor voltage derating violations (< 1.5x rated/working error; < 2.0x warning) and lossy
     dielectrics (Y5V/Z5U).
  4. Optional KiCad 10 `.kicad_symdir/` -> project-local packed `.kicad_sym` normalization via
     `kicad-sym-pack`.

Semantic exit codes:
    0 = PASS (all lock entries valid, pin-matched, and derated)
    1 = TOOL_MISSING_FAIL_CLOSED (requested `--pack-symbols` without `kicad-sym-pack`)
    3 = DESIGN_VIOLATION (pin/pad mismatch, under-derated cap, forbidden package/dielectric)
    4 = VALIDATION_INCOMPLETE (malformed lock JSON, missing symbol/footprint file, parse error)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


EXAMPLE_SPEC = r"""{
  "_example_template": true,
  "parts": [{
    "ref": "C1",
    "mpn": "MLCC-100N-16V",
    "package": "0603",
    "category": "capacitor",
    "working_voltage_v": 3.3,
    "rated_voltage_v": 16,
    "dielectric": "X7R"
  }]
}"""


def _has_example_template_flag(obj: Any) -> bool:
    if isinstance(obj, dict):
        if obj.get("_example_template") is True:
            return True
        return any(_has_example_template_flag(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_has_example_template_flag(v) for v in obj)
    return False


def _report_json(report: dict[str, Any], exit_code: int) -> str:
    """Serialize a CLI report, preserving the gate's native result fields."""
    report = dict(report)
    report["tool_sha256"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    report["exit_code"] = exit_code
    report.setdefault("status", report.get("self_test", "ERROR" if exit_code else "PASS"))
    findings = report.setdefault("findings", report.get("violations", []) + report.get("incomplete", []))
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

FORBIDDEN_ECONOMIC_PACKAGES = {"0201", "01005", "008004"}
LOSSY_DIELECTRICS = {"Y5V", "Z5U", "Y5U"}
PRECISION_CAP_ROLES = {"timing", "oscillator", "rf", "filter", "pll", "crystal"}


# ---------------------------------------------------------------------------
# Minimal iterative S-expression parser for KiCad .kicad_sym & .kicad_mod
# ---------------------------------------------------------------------------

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
            if tok.startswith('"') and tok.endswith('"') and len(tok) >= 2:
                stack[-1].append(tok[1:-1])
            else:
                stack[-1].append(tok)
    return root


def _collect_pins_from_symbol_node(sym_node: list[Any]) -> dict[str, str]:
    """Return {pin_number: pin_name} across all units in a symbol node."""
    pins: dict[str, str] = {}
    stack = list(sym_node[2:])
    while stack:
        item = stack.pop()
        if not isinstance(item, list) or not item:
            continue
        head = item[0]
        if head == "pin":
            pnum = ""
            pname = ""
            for child in item[1:]:
                if isinstance(child, list) and len(child) >= 2:
                    if child[0] == "number":
                        pnum = str(child[1]).strip()
                    elif child[0] == "name":
                        pname = str(child[1]).strip()
            if pnum:
                pins[pnum] = pname
        elif head == "symbol":
            stack.extend(item[2:])
    return pins


def extract_symbol_pin_map(sym_file: Path, symbol_name: str) -> tuple[dict[str, str] | None, str | None]:
    """Extract {pin_number: pin_name} for `symbol_name` in `.kicad_sym`, resolving `(extends ...)`."""
    if not sym_file.is_file():
        return None, f"Symbol library file not found: {sym_file}"
    try:
        tree = parse_sexpr(sym_file.read_text(encoding="utf-8", errors="replace"))
    except Exception as exc:
        return None, f"Failed to parse symbol file {sym_file}: {exc}"

    sym_nodes: dict[str, list[Any]] = {}
    extends_map: dict[str, str] = {}
    for top in tree:
        if not isinstance(top, list) or not top or top[0] != "kicad_symbol_lib":
            continue
        for child in top[1:]:
            if isinstance(child, list) and len(child) >= 2 and child[0] == "symbol":
                sname = str(child[1])
                sym_nodes[sname] = child
                for sub in child[2:]:
                    if isinstance(sub, list) and len(sub) >= 2 and sub[0] == "extends":
                        extends_map[sname] = str(sub[1])

    target = symbol_name
    if target not in sym_nodes and ":" in target:
        short = target.split(":", 1)[1]
        if short in sym_nodes:
            target = short
    if target not in sym_nodes:
        for k in sym_nodes:
            if k.endswith(":" + target):
                target = k
                break
    if target not in sym_nodes:
        return None, f"Symbol '{symbol_name}' not found in {sym_file}"

    visited: set[str] = set()
    cur: str | None = target
    chain: list[str] = []
    while cur is not None:
        if cur in visited:
            return None, f"Cyclic (extends ...) chain detected for symbol '{symbol_name}'"
        visited.add(cur)
        if cur not in sym_nodes:
            return None, f"Parent symbol '{cur}' referenced by (extends ...) not found in {sym_file}"
        chain.append(cur)
        cur = extends_map.get(cur)

    pins: dict[str, str] = {}
    for sname in reversed(chain):
        pins.update(_collect_pins_from_symbol_node(sym_nodes[sname]))
    return pins, None


def extract_symbol_pins(sym_file: Path, symbol_name: str) -> tuple[set[str] | None, str | None]:
    pmap, err = extract_symbol_pin_map(sym_file, symbol_name)
    if err is not None or pmap is None:
        return None, err
    return set(pmap.keys()), None


def extract_footprint_geometry(fp_file: Path) -> tuple[set[str] | None, int, dict[str, float | None], str | None]:
    """Return (unique_numbered_pads, unnumbered_mechanical_pad_count, geom_metrics, error).

    Computes outer pad-to-pad span (pad_span_x_mm, pad_span_y_mm) and Fab body dimensions
    (fab_width_mm, fab_height_mm) to catch same-pin-count width mismatches (e.g. 208 mil vs 150 mil).
    """
    if not fp_file.is_file():
        return None, 0, {}, f"Footprint file not found: {fp_file}"
    try:
        tree = parse_sexpr(fp_file.read_text(encoding="utf-8", errors="replace"))
    except Exception as exc:
        return None, 0, {}, f"Failed to parse footprint {fp_file}: {exc}"

    numbered: set[str] = set()
    unnumbered = 0
    pad_xs: list[float] = []
    pad_ys: list[float] = []
    fab_xs: list[float] = []
    fab_ys: list[float] = []

    for top in tree:
        if not isinstance(top, list) or not top or top[0] not in ("footprint", "module"):
            continue
        for child in top[1:]:
            if not isinstance(child, list) or not child:
                continue
            tag = child[0]
            if tag == "pad" and len(child) >= 2:
                pnum = str(child[1]).strip()
                if pnum:
                    numbered.add(pnum)
                else:
                    unnumbered += 1
                at_x = at_y = 0.0
                pw = ph = 0.0
                for sub in child[2:]:
                    if isinstance(sub, list) and sub:
                        if sub[0] == "at" and len(sub) >= 3:
                            try:
                                at_x, at_y = float(sub[1]), float(sub[2])
                            except ValueError:
                                pass
                        elif sub[0] == "size" and len(sub) >= 3:
                            try:
                                pw, ph = float(sub[1]), float(sub[2])
                            except ValueError:
                                pass
                if pnum:
                    pad_xs.extend([at_x - pw / 2.0, at_x + pw / 2.0])
                    pad_ys.extend([at_y - ph / 2.0, at_y + ph / 2.0])
            elif tag in ("fp_line", "fp_rect"):
                is_fab = False
                pts: list[tuple[float, float]] = []
                for sub in child[1:]:
                    if isinstance(sub, list) and len(sub) >= 2:
                        if sub[0] == "layer" and str(sub[1]).endswith(".Fab"):
                            is_fab = True
                        elif sub[0] in ("start", "end") and len(sub) >= 3:
                            try:
                                pts.append((float(sub[1]), float(sub[2])))
                            except ValueError:
                                pass
                if is_fab:
                    for x, y in pts:
                        fab_xs.append(x)
                        fab_ys.append(y)

    geom: dict[str, float | None] = {
        "pad_span_x_mm": round(max(pad_xs) - min(pad_xs), 3) if pad_xs else None,
        "pad_span_y_mm": round(max(pad_ys) - min(pad_ys), 3) if pad_ys else None,
        "fab_width_mm": round(max(fab_xs) - min(fab_xs), 3) if fab_xs else None,
        "fab_height_mm": round(max(fab_ys) - min(fab_ys), 3) if fab_ys else None,
    }
    return numbered, unnumbered, geom, None


def extract_footprint_pads(fp_file: Path) -> tuple[set[str] | None, int, str | None]:
    """Return (unique_numbered_pads, unnumbered_mechanical_pad_count, error)."""
    numbered, unnumbered, _, err = extract_footprint_geometry(fp_file)
    return numbered, unnumbered, err


def _canonical_pin_tokens(raw: str) -> set[str]:
    """Split multi-function pin names while STRICTLY preserving polarity (+, -, #, ~) and numeric boundaries.

    Examples:
      'IN-' -> {'IN-'} (does NOT match 'IN+'!)
      'PB10' -> {'PB10'} (does NOT match 'PB1'!)
      'PA1/ADC1_IN1/TIM2_CH2' -> {'PA1', 'ADC1_IN1', 'TIM2_CH2', 'PA1/ADC1_IN1/TIM2_CH2'}
      '~{RESET}' or '/RESET' -> {'~RESET', 'RESET_N'}
    """
    s = raw.strip().upper()
    if not s:
        return set()
    # Convert KiCad overbar syntax ~{NAME} -> ~NAME
    s = re.sub(r"~\{([^}]+)\}", r"~\1", s)
    parts = [p.strip() for p in re.split(r"[/,;\s]+", s) if p.strip()]
    out: set[str] = set()
    for p in ([s] if len(parts) > 1 else []) + parts:
        cleaned = re.sub(r"[^A-Z0-9_+\-#~]", "", p)
        if not cleaned:
            continue
        out.add(cleaned)
        # Canonicalize active-low aliases (~RST, RST#, RST_N) WITHOUT ever confusing + vs -!
        if cleaned.startswith("~") and len(cleaned) > 1:
            base = cleaned[1:]
            out.add(f"{base}_N")
            out.add(f"{base}#")
        elif cleaned.endswith("#") and len(cleaned) > 1:
            base = cleaned[:-1]
            out.add(f"{base}_N")
            out.add(f"~{base}")
        elif cleaned.endswith("_N") and len(cleaned) > 2:
            base = cleaned[:-2]
            out.add(f"~{base}")
            out.add(f"{base}#")
    return out


def _pin_function_matches(expected: str, actual: str) -> bool:
    exp_toks = _canonical_pin_tokens(expected)
    act_toks = _canonical_pin_tokens(actual)
    if not exp_toks or not act_toks:
        return False
    return bool(exp_toks & act_toks)


def _resolve_path(raw_path: str | None, project_dir: Path | None) -> Path | None:
    if not raw_path:
        return None
    p = Path(raw_path)
    if p.is_absolute():
        return p
    if project_dir is not None:
        return project_dir / p
    return p


def _query_jlc_catalog(lcsc_codes: list[str]) -> tuple[dict[str, dict[str, Any]], str | None]:
    if not lcsc_codes:
        return {}, None
    jlc_bin = shutil.which("jlc-catalog")
    if not jlc_bin and (Path.home() / ".local/bin/jlc-catalog").is_file():
        jlc_bin = str(Path.home() / ".local/bin/jlc-catalog")
    if not jlc_bin:
        return {}, "jlc-catalog not installed; offline tier/freshness check skipped"
    try:
        proc = subprocess.run(
            [jlc_bin, "lookup", "--json", *sorted(set(lcsc_codes))],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return {}, f"jlc-catalog lookup error: {exc}"
    if proc.returncode != 0:
        return {}, f"jlc-catalog lookup failed (rc={proc.returncode}): {(proc.stderr or '').strip()[:200]}"
    try:
        data = json.loads(proc.stdout)
    except Exception as exc:
        return {}, f"jlc-catalog returned invalid JSON: {exc}"
    by_code = {str(r.get("lcsc", "")).upper(): r for r in data.get("results", []) if isinstance(r, dict)}
    return by_code, data.get("stale_warning")


def validate_parts_lock(
    lock_data: Any,
    project_dir: Path | None = None,
    use_catalog: bool = True,
    strict_tier: bool = False,
) -> tuple[int, dict[str, Any]]:
    if _has_example_template_flag(lock_data):
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "reason": "EXAMPLE_SPEC_UNMODIFIED",
            "code": "EXAMPLE_SPEC_UNMODIFIED",
            "error": "Unmodified --example-spec template detected ('_example_template': true). Customize for your design and remove '_example_template'.",
        }
    if not isinstance(lock_data, dict) or not isinstance(lock_data.get("parts"), list):
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "error": "parts.lock.json must be a JSON object with a 'parts' array.",
        }

    assembly_tier = str(lock_data.get("assembly_tier", "economic")).strip().lower()
    parts = lock_data["parts"]
    if not parts:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "error": "parts.lock.json 'parts' array is empty.",
        }

    violations: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    incomplete: list[dict[str, Any]] = []
    seen_refs: set[str] = set()

    lcsc_codes = []
    for p in parts:
        if isinstance(p, dict) and p.get("lcsc") and not p.get("dnp"):
            lcsc_codes.append(str(p["lcsc"]).strip().upper())

    catalog_map: dict[str, dict[str, Any]] = {}
    catalog_note: str | None = None
    if use_catalog and lcsc_codes:
        catalog_map, catalog_note = _query_jlc_catalog(lcsc_codes)
        if catalog_note:
            warnings.append({"code": "CATALOG_FRESHNESS_NOTE", "detail": catalog_note})

    part_reports: list[dict[str, Any]] = []

    for idx, entry in enumerate(parts):
        if not isinstance(entry, dict):
            incomplete.append({"index": idx, "code": "INVALID_ENTRY", "detail": "Part entry must be a JSON object"})
            continue

        ref = str(entry.get("ref") or "").strip()
        mpn = str(entry.get("mpn") or "").strip()
        dnp = bool(entry.get("dnp", False))
        pkg = str(entry.get("package") or "").strip()
        lcsc = str(entry.get("lcsc") or "").strip().upper()

        if not ref:
            incomplete.append({"index": idx, "code": "MISSING_REF", "detail": "Part entry missing 'ref'"})
            continue
        if ref in seen_refs:
            violations.append({"ref": ref, "code": "DUPLICATE_REF", "detail": f"Duplicate ref '{ref}' in parts.lock.json"})
        seen_refs.add(ref)

        if not mpn and not dnp:
            incomplete.append({"ref": ref, "code": "MISSING_MPN", "detail": f"Populated part '{ref}' missing 'mpn'"})

        # 1. Package compatibility with JLCPCB Economic PCBA
        pkg_norm = re.sub(r"[^0-9A-Za-z]", "", pkg).upper()
        if not dnp and assembly_tier == "economic" and pkg_norm in FORBIDDEN_ECONOMIC_PACKAGES:
            violations.append(
                {
                    "ref": ref,
                    "code": "ECONOMIC_FORBIDDEN_PACKAGE",
                    "package": pkg,
                    "detail": f"Package '{pkg}' is ineligible for JLCPCB Economic PCBA (use >=0402 or switch to Standard).",
                }
            )

        # 2. LCSC catalog lookup & tier check
        cat_info = None
        if lcsc and not dnp:
            if not re.match(r"^C\d{4,}$", lcsc):
                violations.append(
                    {
                        "ref": ref,
                        "code": "INVALID_LCSC_FORMAT",
                        "lcsc": lcsc,
                        "detail": f"LCSC code '{lcsc}' must match C<digits> (e.g. C25804).",
                    }
                )
            elif use_catalog:
                cat = catalog_map.get(lcsc)
                expected_tier = str(entry.get("expected_tier") or "").strip().lower()
                if cat:
                    cat_info = {
                        "tier": cat.get("tier"),
                        "mfr": cat.get("mfr"),
                        "package": cat.get("package"),
                        "unit_price_min_qty_usd": cat.get("unit_price_min_qty_usd"),
                        "moq": cat.get("moq"),
                        "attrition_qty": cat.get("attrition_qty"),
                        "is_stale_over_30d": bool(cat.get("is_stale_over_30d", False)),
                    }
                    if cat.get("is_stale_over_30d"):
                        warnings.append(
                            {
                                "ref": ref,
                                "code": "CATALOG_STALE_OVER_30D",
                                "lcsc": lcsc,
                                "age_days": cat.get("age_days"),
                                "detail": f"Offline catalog row for {lcsc} is {cat.get('age_days')}d old; re-verify live stock/tier before ordering.",
                            }
                        )
                    if expected_tier and expected_tier != str(cat.get("tier", "")).lower():
                        issue = {
                            "ref": ref,
                            "code": "CATALOG_TIER_MISMATCH",
                            "lcsc": lcsc,
                            "expected_tier": expected_tier,
                            "actual_tier": cat.get("tier"),
                            "detail": f"{lcsc} catalog tier is '{cat.get('tier')}', expected '{expected_tier}'.",
                        }
                        if strict_tier:
                            violations.append(issue)
                        else:
                            warnings.append(issue)
                else:
                    # Absence from Basic+Preferred offline subset means Extended (or out-of-stock/0201)
                    if expected_tier in ("basic", "preferred"):
                        issue = {
                            "ref": ref,
                            "code": "EXPECTED_BASIC_OR_PREFERRED_NOT_IN_CATALOG",
                            "lcsc": lcsc,
                            "expected_tier": expected_tier,
                            "detail": f"{lcsc} not found in offline Basic+Preferred catalog; likely Extended ($3.07 feeder fee) or low stock.",
                        }
                        if strict_tier:
                            violations.append(issue)
                        else:
                            warnings.append(issue)

        # 3. Symbol vs Footprint pin/pad cross-check + optional pin-function map check
        sym_file_raw = entry.get("symbol_file")
        sym_name = str(entry.get("symbol") or "").strip()
        fp_file_raw = entry.get("footprint_file")
        sym_pin_map: dict[str, str] | None = None
        sym_pins: set[str] | None = None
        fp_pads: set[str] | None = None
        fp_geom: dict[str, float | None] = {}
        mech_pads = 0

        if sym_file_raw and sym_name:
            sf = _resolve_path(str(sym_file_raw), project_dir)
            if sf is None:
                incomplete.append({"ref": ref, "code": "MISSING_SYMBOL_FILE", "detail": f"Cannot resolve symbol_file '{sym_file_raw}'"})
            else:
                sym_pin_map, serr = extract_symbol_pin_map(sf, sym_name)
                if serr:
                    incomplete.append({"ref": ref, "code": "SYMBOL_PARSE_ERROR", "detail": serr})
                elif sym_pin_map is not None:
                    sym_pins = set(sym_pin_map.keys())

        if fp_file_raw:
            ff = _resolve_path(str(fp_file_raw), project_dir)
            if ff is None:
                incomplete.append({"ref": ref, "code": "MISSING_FOOTPRINT_FILE", "detail": f"Cannot resolve footprint_file '{fp_file_raw}'"})
            else:
                fp_pads, mech_pads, fp_geom, ferr = extract_footprint_geometry(ff)
                if ferr:
                    incomplete.append({"ref": ref, "code": "FOOTPRINT_PARSE_ERROR", "detail": ferr})

        # Fail closed if a non-DNP part has NO verifiable geometry/catalog/derating data at all
        if (
            not dnp
            and sym_pins is None
            and fp_pads is None
            and not lcsc
            and entry.get("rated_voltage_v") is None
            and entry.get("output_cap_uf_range") is None
        ):
            incomplete.append(
                {
                    "ref": ref,
                    "code": "PART_LOCK_UNVERIFIABLE_ENTRY",
                    "detail": f"Populated part '{ref}' specifies neither symbol/footprint files nor LCSC/derating fields; refusing empty PASS.",
                }
            )

        # Pin-function alignment check (strictly preserves polarity +/-/#/~ & numeric boundaries!)
        exp_pin_funcs = entry.get("pin_functions")
        if isinstance(exp_pin_funcs, dict) and exp_pin_funcs:
            if sym_pin_map is None:
                incomplete.append(
                    {
                        "ref": ref,
                        "code": "PIN_FUNCTIONS_WITHOUT_SYMBOL",
                        "detail": f"Part '{ref}' declares pin_functions but no parsed symbol_file/symbol was provided.",
                    }
                )
            else:
                func_mismatches = []
                for pnum, exp_name in exp_pin_funcs.items():
                    pnum_s = str(pnum).strip()
                    exp_s = str(exp_name).strip()
                    act_s = sym_pin_map.get(pnum_s)
                    if act_s is None or not _pin_function_matches(exp_s, act_s):
                        func_mismatches.append({"pin": pnum_s, "expected": exp_s, "actual": act_s})
                if func_mismatches:
                    violations.append(
                        {
                            "ref": ref,
                            "code": "SYMBOL_PIN_FUNCTION_MISMATCH",
                            "mismatches": func_mismatches[:12],
                            "detail": f"Symbol '{sym_name}' pin names disagree with locked pin_functions on {ref}: {func_mismatches[:4]}",
                        }
                    )

        # Optional mechanical package span / body width check (catches 208-mil vs 150-mil same-pin-count errors!)
        if entry.get("package_span_mm") is not None:
            if fp_pads is None:
                incomplete.append({"ref": ref, "code": "PACKAGE_SPAN_WITHOUT_FOOTPRINT", "detail": f"Part '{ref}' declares package_span_mm without a parsed footprint_file."})
            else:
                try:
                    exp_span = float(entry["package_span_mm"])
                    tol_span = float(entry.get("package_span_tol_mm", 0.60))
                except (TypeError, ValueError, OverflowError):
                    incomplete.append({"ref": ref, "code": "INVALID_NUMERIC_FIELD", "detail": f"Part '{ref}' has non-numeric package_span_mm={entry['package_span_mm']!r}."})
                    exp_span = None
                    tol_span = 0.60
                if exp_span is not None:
                    sx, sy = fp_geom.get("pad_span_x_mm"), fp_geom.get("pad_span_y_mm")
                    cands = [v for v in (sx, sy) if v is not None]
                    if not cands or min(abs(v - exp_span) for v in cands) > tol_span + 1e-6:
                        violations.append(
                            {
                                "ref": ref,
                                "code": "FOOTPRINT_PACKAGE_SPAN_MISMATCH",
                                "expected_package_span_mm": exp_span,
                                "tolerance_mm": tol_span,
                                "actual_pad_span_mm": [sx, sy],
                                "detail": (
                                    f"Footprint pad outer span {sx}x{sy} mm on {ref} disagrees with locked "
                                    f"package_span_mm={exp_span:.2f} +/- {tol_span:.2f} mm (check narrow vs wide package variant!)."
                                ),
                            }
                        )

        if entry.get("body_width_mm") is not None:
            if fp_pads is None:
                incomplete.append({"ref": ref, "code": "BODY_WIDTH_WITHOUT_FOOTPRINT", "detail": f"Part '{ref}' declares body_width_mm without a parsed footprint_file."})
            else:
                try:
                    exp_bw = float(entry["body_width_mm"])
                    tol_bw = float(entry.get("body_width_tol_mm", 0.50))
                except (TypeError, ValueError, OverflowError):
                    incomplete.append({"ref": ref, "code": "INVALID_NUMERIC_FIELD", "detail": f"Part '{ref}' has non-numeric body_width_mm={entry['body_width_mm']!r}."})
                    exp_bw = None
                    tol_bw = 0.50
                if exp_bw is not None:
                    fw, fh = fp_geom.get("fab_width_mm"), fp_geom.get("fab_height_mm")
                    cands = [v for v in (fw, fh) if v is not None]
                    if not cands:
                        incomplete.append({"ref": ref, "code": "FOOTPRINT_MISSING_FAB_OUTLINE", "detail": f"Part '{ref}' declares body_width_mm but footprint lacks *.Fab outline."})
                    elif min(abs(v - exp_bw) for v in cands) > tol_bw + 1e-6:
                        violations.append(
                            {
                                "ref": ref,
                                "code": "FOOTPRINT_PACKAGE_SPAN_MISMATCH",
                                "expected_body_width_mm": exp_bw,
                                "tolerance_mm": tol_bw,
                                "actual_fab_mm": [fw, fh],
                                "detail": (
                                    f"Footprint *.Fab body {fw}x{fh} mm on {ref} disagrees with locked "
                                    f"body_width_mm={exp_bw:.2f} +/- {tol_bw:.2f} mm."
                                ),
                            }
                        )

        if entry.get("expected_pin_count") is not None and sym_pins is not None:
            try:
                exp_cnt = int(entry["expected_pin_count"])
            except (TypeError, ValueError, OverflowError):
                incomplete.append({"ref": ref, "code": "INVALID_NUMERIC_FIELD", "detail": f"Part '{ref}' has invalid expected_pin_count={entry['expected_pin_count']!r}."})
                exp_cnt = None
            if exp_cnt is not None and len(sym_pins) != exp_cnt:
                violations.append(
                    {
                        "ref": ref,
                        "code": "SYMBOL_PIN_COUNT_MISMATCH",
                        "expected": exp_cnt,
                        "actual": len(sym_pins),
                        "detail": f"Symbol '{sym_name}' has {len(sym_pins)} unique pins, expected {exp_cnt}.",
                    }
                )

        if sym_pins is not None and fp_pads is not None:
            # Explicit allowed NC / mechanical numbered pads (must be documented in lock)
            allowed_extra = {str(x).strip() for x in entry.get("allowed_extra_pads", []) or []}
            pin_map = {str(k).strip(): str(v).strip() for k, v in (entry.get("pin_map") or {}).items()}
            mapped_sym_pins = {pin_map.get(p, p) for p in sym_pins}

            missing_in_fp = sorted(mapped_sym_pins - fp_pads)
            extra_in_fp = sorted(fp_pads - mapped_sym_pins - allowed_extra)

            if missing_in_fp or extra_in_fp:
                violations.append(
                    {
                        "ref": ref,
                        "code": "FOOTPRINT_PIN_MISMATCH",
                        "symbol_pin_count": len(mapped_sym_pins),
                        "footprint_pad_count": len(fp_pads),
                        "missing_in_footprint": missing_in_fp,
                        "extra_in_footprint": extra_in_fp,
                        "detail": (
                            f"Symbol/footprint mismatch on {ref}: symbol has {len(mapped_sym_pins)} pins, "
                            f"footprint has {len(fp_pads)} numbered pads (missing={missing_in_fp}, extra={extra_in_fp})."
                        ),
                    }
                )

        # 4. Capacitor voltage derating & dielectric discipline
        is_cap = (str(entry.get("category") or "").lower() == "capacitor") or bool(re.match(r"^C\d+", ref))
        if is_cap and not dnp:
            wv = entry.get("working_voltage_v")
            rv = entry.get("rated_voltage_v")
            diel = str(entry.get("dielectric") or "").strip().upper()
            role = str(entry.get("role") or "").strip().lower()
            if wv is not None and rv is not None:
                try:
                    wv_f, rv_f = float(wv), float(rv)
                except (TypeError, ValueError, OverflowError):
                    incomplete.append({"ref": ref, "code": "INVALID_NUMERIC_FIELD", "detail": f"Capacitor '{ref}' has non-numeric voltage rating ({wv!r}, {rv!r})."})
                    wv_f, rv_f = 0.0, 0.0
                if wv_f > 0:
                    ratio = rv_f / wv_f
                    if ratio < 1.5 - 1e-9:
                        violations.append(
                            {
                                "ref": ref,
                                "code": "CAP_VOLTAGE_DERATING_INSUFFICIENT",
                                "working_voltage_v": wv_f,
                                "rated_voltage_v": rv_f,
                                "ratio": round(ratio, 3),
                                "detail": f"Capacitor {ref} rated {rv_f}V on {wv_f}V rail ({ratio:.2f}x < 1.5x minimum derating).",
                            }
                        )
                    elif ratio < 2.0 - 1e-9:
                        warnings.append(
                            {
                                "ref": ref,
                                "code": "CAP_VOLTAGE_DERATING_MARGINAL",
                                "working_voltage_v": wv_f,
                                "rated_voltage_v": rv_f,
                                "ratio": round(ratio, 3),
                                "detail": f"Capacitor {ref} derating is {ratio:.2f}x; >=2.0x recommended to limit MLCC DC-bias loss.",
                            }
                        )
            if diel in LOSSY_DIELECTRICS and not bool(entry.get("allow_lossy_dielectric", False)):
                violations.append(
                    {
                        "ref": ref,
                        "code": "LOSSY_CAP_DIELECTRIC",
                        "dielectric": diel,
                        "detail": f"Capacitor {ref} uses lossy dielectric '{diel}'; use C0G/NP0 or X7R/X5R.",
                    }
                )
            if role in PRECISION_CAP_ROLES and diel and diel not in ("C0G", "NP0", "COG"):
                warnings.append(
                    {
                        "ref": ref,
                        "code": "PRECISION_CAP_NOT_C0G",
                        "role": role,
                        "dielectric": diel,
                        "detail": f"Capacitor {ref} has precision role '{role}' with dielectric '{diel}'; C0G/NP0 strongly recommended.",
                    }
                )

        # 5. Output stability capacitance range check (e.g. LDOs / voltage references)
        raw_cap_range = entry.get("output_cap_uf_range")
        raw_net_cap = entry.get("net_total_cap_uf")
        if not dnp and raw_cap_range is not None:
            if (
                not isinstance(raw_cap_range, (list, tuple))
                or len(raw_cap_range) != 2
                or any(isinstance(v, bool) for v in raw_cap_range)
            ):
                incomplete.append(
                    {
                        "ref": ref,
                        "code": "INVALID_NUMERIC_FIELD",
                        "detail": f"Part '{ref}' output_cap_uf_range must be a 2-element [min_uf, max_uf] array, got {raw_cap_range!r}.",
                    }
                )
            else:
                try:
                    c_min = float(raw_cap_range[0])
                    c_max = float(raw_cap_range[1])
                    range_valid = math.isfinite(c_min) and math.isfinite(c_max) and c_min >= 0.0 and c_max > 0.0 and c_min <= c_max
                except (TypeError, ValueError, OverflowError):
                    range_valid = False
                    c_min, c_max = 0.0, 0.0
                if not range_valid:
                    incomplete.append(
                        {
                            "ref": ref,
                            "code": "INVALID_NUMERIC_FIELD",
                            "detail": f"Part '{ref}' has invalid output_cap_uf_range={raw_cap_range!r} (require 0 <= min_uf <= max_uf, max_uf > 0).",
                        }
                    )
                elif raw_net_cap is None:
                    warnings.append(
                        {
                            "ref": ref,
                            "code": "OUTPUT_CAP_NET_TOTAL_UNSPECIFIED",
                            "output_cap_uf_range": [c_min, c_max],
                            "detail": f"Part '{ref}' declares output_cap_uf_range=[{c_min:g}, {c_max:g}] uF without net_total_cap_uf.",
                        }
                    )
                else:
                    try:
                        if isinstance(raw_net_cap, bool):
                            raise ValueError("bool not allowed")
                        net_cap = float(raw_net_cap)
                        cap_valid = math.isfinite(net_cap) and net_cap >= 0.0
                    except (TypeError, ValueError, OverflowError):
                        cap_valid = False
                        net_cap = 0.0
                    if not cap_valid:
                        incomplete.append(
                            {
                                "ref": ref,
                                "code": "INVALID_NUMERIC_FIELD",
                                "detail": f"Part '{ref}' has invalid net_total_cap_uf={raw_net_cap!r}.",
                            }
                        )
                    elif net_cap < c_min - 1e-9 or net_cap > c_max + 1e-9:
                        violations.append(
                            {
                                "ref": ref,
                                "code": "OUTPUT_CAP_OUT_OF_RANGE",
                                "output_cap_uf_range": [c_min, c_max],
                                "net_total_cap_uf": net_cap,
                                "detail": (
                                    f"Part {ref} output net total capacitance {net_cap:g} uF is outside "
                                    f"stable range [{c_min:g}, {c_max:g}] uF."
                                ),
                            }
                        )

        part_reports.append(
            {
                "ref": ref,
                "mpn": mpn,
                "lcsc": lcsc or None,
                "dnp": dnp,
                "symbol_pins": len(sym_pins) if sym_pins is not None else None,
                "footprint_pads": len(fp_pads) if fp_pads is not None else None,
                "mechanical_pads": mech_pads,
                "catalog": cat_info,
            }
        )

    if incomplete:
        rc = EXIT_VALIDATION_INCOMPLETE
        status = "VALIDATION_INCOMPLETE"
    elif violations:
        rc = EXIT_DESIGN_VIOLATION
        status = "DESIGN_VIOLATION"
    else:
        rc = EXIT_PASS
        status = "PASS"

    return rc, {
        "status": status,
        "assembly_tier": assembly_tier,
        "parts_checked": len(parts),
        "violation_count": len(violations),
        "incomplete_count": len(incomplete),
        "warning_count": len(warnings),
        "violations": violations,
        "incomplete": incomplete,
        "warnings": warnings,
        "parts": part_reports,
    }


def _pack_symbols_via_cli(sources: list[Path], symbols: list[str], output: Path) -> tuple[int, dict[str, Any]]:
    packer = shutil.which("kicad-sym-pack")
    if not packer and (Path.home() / ".local/bin/kicad-sym-pack").is_file():
        packer = str(Path.home() / ".local/bin/kicad-sym-pack")
    if not packer:
        return EXIT_TOOL_MISSING, {"status": "TOOL_MISSING_FAIL_CLOSED", "error": "kicad-sym-pack not found in PATH"}
    cmd = [packer, "--output", str(output)]
    for s in sources:
        cmd.extend(["--source", str(s)])
    for sym in symbols:
        cmd.extend(["--symbol", sym])
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=60)
    if proc.returncode != 0:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "error": f"kicad-sym-pack failed: {(proc.stderr or proc.stdout).strip()[:400]}",
        }
    return EXIT_PASS, {"status": "PASS", "packed_symbol_lib": str(output), "stdout": proc.stdout.strip()}


def _write_test_sym(path: Path) -> None:
    path.write_text(
        """(kicad_symbol_lib (version 20231120)
  (symbol "Base8Pin"
    (symbol "Base8Pin_1_1"
      (pin input line (at 0 0 0) (length 2.54) (name "P1") (number "1"))
      (pin input line (at 0 -2.54 0) (length 2.54) (name "P2") (number "2"))
      (pin input line (at 0 -5.08 0) (length 2.54) (name "P3") (number "3"))
      (pin power_in line (at 0 -7.62 0) (length 2.54) (name "GND") (number "4"))
      (pin output line (at 10 0 180) (length 2.54) (name "P5") (number "5"))
      (pin output line (at 10 -2.54 180) (length 2.54) (name "P6") (number "6"))
      (pin output line (at 10 -5.08 180) (length 2.54) (name "P7") (number "7"))
      (pin power_in line (at 10 -7.62 180) (length 2.54) (name "VDD") (number "8"))
    )
  )
  (symbol "Derived8Pin"
    (extends "Base8Pin")
  )
  (symbol "Cap2Pin"
    (symbol "Cap2Pin_1_1"
      (pin passive line (at 0 2.54 270) (length 1.27) (name "~") (number "1"))
      (pin passive line (at 0 -2.54 90) (length 1.27) (name "~") (number "2"))
    )
  )
)
""",
        encoding="utf-8",
    )


def _write_test_fp(path: Path, n_pads: int) -> None:
    pads = "\n".join(
        f'  (pad "{i}" smd rect (at {i * 1.27:.2f} 0) (size 0.6 1.5) (layers "F.Cu" "F.Paste" "F.Mask"))'
        for i in range(1, n_pads + 1)
    )
    path.write_text(f'(footprint "TestFP_{n_pads}" (layer "F.Cu")\n{pads}\n)\n', encoding="utf-8")


def _emit_report(report: dict[str, Any], out: Path | None, exit_code: int) -> None:
    data = _report_json(report, exit_code)
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(data + "\n", encoding="utf-8")
    print(data)


def run_self_test(out: Path | None = None) -> int:
    with tempfile.TemporaryDirectory(prefix="parts_lock_test_") as td:
        root = Path(td)
        sym_lib = root / "local.kicad_sym"
        fp8 = root / "SOIC8.kicad_mod"
        fp16 = root / "SOIC16.kicad_mod"
        fp2 = root / "C_0603.kicad_mod"
        _write_test_sym(sym_lib)
        _write_test_fp(fp8, 8)
        _write_test_fp(fp16, 16)
        _write_test_fp(fp2, 2)

        # Case 1: Clean 8-pin inherited symbol + 8-pin footprint + properly derated X7R cap
        clean_lock = {
            "assembly_tier": "economic",
            "parts": [
                {
                    "ref": "U1",
                    "mpn": "GENERIC-AMP-8",
                    "package": "SOIC-8",
                    "symbol": "Derived8Pin",
                    "symbol_file": str(sym_lib),
                    "footprint_file": str(fp8),
                    "expected_pin_count": 8,
                },
                {
                    "ref": "C1",
                    "mpn": "GENERIC-100N-25V-X7R",
                    "package": "0603",
                    "category": "capacitor",
                    "working_voltage_v": 5.0,
                    "rated_voltage_v": 25.0,
                    "dielectric": "X7R",
                    "symbol": "Cap2Pin",
                    "symbol_file": str(sym_lib),
                    "footprint_file": str(fp2),
                },
            ],
        }
        rc_clean, out_clean = validate_parts_lock(clean_lock, project_dir=root, use_catalog=False)

        # Case 2: 8-pin symbol mapped to 16-pin footprint -> MUST exit 3
        mismatch_lock = {
            "assembly_tier": "economic",
            "parts": [
                {
                    "ref": "U1",
                    "mpn": "GENERIC-AMP-8",
                    "package": "SOIC-16",
                    "symbol": "Derived8Pin",
                    "symbol_file": str(sym_lib),
                    "footprint_file": str(fp16),
                }
            ],
        }
        rc_mismatch, out_mismatch = validate_parts_lock(mismatch_lock, project_dir=root, use_catalog=False)

        # Case 3: Under-derated 6.3V Y5V 0201 capacitor on 5V rail -> MUST exit 3 with 3 violations
        bad_cap_lock = {
            "assembly_tier": "economic",
            "parts": [
                {
                    "ref": "C2",
                    "mpn": "BAD-CAP",
                    "package": "0201",
                    "category": "capacitor",
                    "working_voltage_v": 5.0,
                    "rated_voltage_v": 6.3,
                    "dielectric": "Y5V",
                }
            ],
        }
        rc_cap, out_cap = validate_parts_lock(bad_cap_lock, project_dir=root, use_catalog=False)

        # Case 4: Missing footprint file -> MUST exit 4
        missing_lock = {
            "assembly_tier": "economic",
            "parts": [
                {
                    "ref": "U2",
                    "mpn": "GENERIC-IC",
                    "symbol": "Derived8Pin",
                    "symbol_file": str(sym_lib),
                    "footprint_file": str(root / "does_not_exist.kicad_mod"),
                }
            ],
        }
        rc_missing, _ = validate_parts_lock(missing_lock, project_dir=root, use_catalog=False)

        # Case 5: Pin-function column shift (pin 4 is GND in symbol, locked as GPIO_OUT -> MUST exit 3!)
        colshift_lock = {
            "assembly_tier": "economic",
            "parts": [
                {
                    "ref": "U3",
                    "mpn": "GENERIC-AMP-8",
                    "package": "SOIC-8",
                    "symbol": "Derived8Pin",
                    "symbol_file": str(sym_lib),
                    "footprint_file": str(fp8),
                    "pin_functions": {"4": "GPIO_OUT", "8": "VDD"},
                }
            ],
        }
        rc_colshift, out_colshift = validate_parts_lock(colshift_lock, project_dir=root, use_catalog=False)

        # Case 6: Unverifiable empty part entry (no symbol, no footprint, no LCSC, no cap rating) -> MUST exit 4!
        empty_entry_lock = {"assembly_tier": "economic", "parts": [{"ref": "U9", "mpn": "MYSTERY-IC"}]}
        rc_unverif, _ = validate_parts_lock(empty_entry_lock, project_dir=root, use_catalog=False)

        # Case 7: Unmodified --example-spec template -> MUST exit 4 (EXAMPLE_SPEC_UNMODIFIED)!
        rc_example, out_example = validate_parts_lock(json.loads(EXAMPLE_SPEC), project_dir=root, use_catalog=False)

        # Case 8: Output capacitance range check (in-range PASS vs out-of-range OUTPUT_CAP_OUT_OF_RANGE exit 3)
        cap_range_ok_lock = {
            "assembly_tier": "economic",
            "parts": [
                {
                    "ref": "U_REF_OK",
                    "mpn": "GENERIC-VREF-2V5",
                    "package": "SOT-23-5",
                    "output_cap_uf_range": [0.1, 10.0],
                    "net_total_cap_uf": 2.2,
                }
            ],
        }
        cap_range_bad_lock = {
            "assembly_tier": "economic",
            "parts": [
                {
                    "ref": "U_REF_BAD",
                    "mpn": "GENERIC-VREF-2V5",
                    "package": "SOT-23-5",
                    "output_cap_uf_range": [0.1, 10.0],
                    "net_total_cap_uf": 22.0,
                }
            ],
        }
        rc_caprng_ok, _ = validate_parts_lock(cap_range_ok_lock, project_dir=root, use_catalog=False)
        rc_caprng_bad, out_caprng_bad = validate_parts_lock(cap_range_bad_lock, project_dir=root, use_catalog=False)

        cap_codes = {v["code"] for v in out_cap["violations"]}
        ok = (
            rc_clean == EXIT_PASS
            and rc_mismatch == EXIT_DESIGN_VIOLATION
            and any(v["code"] == "FOOTPRINT_PIN_MISMATCH" for v in out_mismatch["violations"])
            and rc_cap == EXIT_DESIGN_VIOLATION
            and {"ECONOMIC_FORBIDDEN_PACKAGE", "CAP_VOLTAGE_DERATING_INSUFFICIENT", "LOSSY_CAP_DIELECTRIC"}.issubset(cap_codes)
            and rc_missing == EXIT_VALIDATION_INCOMPLETE
            and rc_colshift == EXIT_DESIGN_VIOLATION
            and any(v["code"] == "SYMBOL_PIN_FUNCTION_MISMATCH" for v in out_colshift["violations"])
            and rc_unverif == EXIT_VALIDATION_INCOMPLETE
            and rc_example == EXIT_VALIDATION_INCOMPLETE
            and out_example.get("reason") == "EXAMPLE_SPEC_UNMODIFIED"
            and rc_caprng_ok == EXIT_PASS
            and rc_caprng_bad == EXIT_DESIGN_VIOLATION
            and any(v["code"] == "OUTPUT_CAP_OUT_OF_RANGE" for v in out_caprng_bad["violations"])
        )
        _emit_report(
            {
                "self_test": "PASS" if ok else "FAIL",
                "clean_rc": rc_clean,
                "pin_mismatch_rc": rc_mismatch,
                "bad_cap_rc": rc_cap,
                "bad_cap_codes": sorted(cap_codes),
                "missing_file_rc": rc_missing,
                "pin_function_colshift_rc": rc_colshift,
                "unverifiable_entry_rc": rc_unverif,
                "example_spec_rejected_rc": rc_example,
            },
            out,
            0 if ok else 1,
        )
        return 0 if ok else 1


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Validate parts.lock.json (symbol-footprint pin match, LCSC catalog, cap derating)."
    )
    parser.add_argument("--lock", type=Path, help="Path to parts.lock.json")
    parser.add_argument("--project-dir", type=Path, help="Project directory for resolving relative library paths")
    parser.add_argument("--no-catalog", action="store_true", help="Skip offline jlc-catalog lookup")
    parser.add_argument("--strict-tier", action="store_true", help="Fail (exit 3) if expected_tier mismatches offline catalog")
    parser.add_argument("--pack-symbols", type=Path, help="Optional output packed .kicad_sym built via kicad-sym-pack")
    parser.add_argument("--sym-source", type=Path, action="append", default=[], help="Source .kicad_symdir or .kicad_sym for --pack-symbols")
    parser.add_argument("--sym-name", action="append", default=[], help="Symbol name to pack (repeatable)")
    parser.add_argument("--example-spec", action="store_true", help="Print a minimal JSON specification and exit")
    parser.add_argument("--self-test", action="store_true", help="Run built-in pin-mismatch & derating self-tests")
    parser.add_argument("--out", type=Path, help="Write the JSON report to this path as well as stdout")
    return parser.parse_args()


def _main_inner(args: argparse.Namespace) -> int:

    if args.example_spec:
        print(EXAMPLE_SPEC)
        return 0

    if args.self_test:
        return run_self_test(args.out)

    pack_out: dict[str, Any] | None = None
    if args.pack_symbols:
        rc, pack_out = _pack_symbols_via_cli(args.sym_source, args.sym_name, args.pack_symbols)
        if rc != EXIT_PASS or not args.lock:
            _emit_report(pack_out, args.out, rc)
            return rc

    if not args.lock:
        _emit_report({"status": "VALIDATION_INCOMPLETE", "error": "Missing --lock or --pack-symbols"},
                     args.out, EXIT_VALIDATION_INCOMPLETE)
        return EXIT_VALIDATION_INCOMPLETE

    try:
        lock_raw = args.lock.read_bytes()
        spec_sha256 = hashlib.sha256(lock_raw).hexdigest()
        lock_data = json.loads(lock_raw.decode("utf-8"))
    except Exception as exc:
        _emit_report({"status": "VALIDATION_INCOMPLETE", "error": f"Failed to read lock JSON: {exc}"}, args.out, EXIT_VALIDATION_INCOMPLETE)
        return EXIT_VALIDATION_INCOMPLETE

    pdir = args.project_dir or args.lock.parent
    rc, result = validate_parts_lock(
        lock_data,
        project_dir=pdir,
        use_catalog=not args.no_catalog,
        strict_tier=args.strict_tier,
    )
    result["spec_sha256"] = spec_sha256
    if pack_out is not None:
        result["symbol_pack"] = pack_out
    _emit_report(result, args.out, rc)
    return rc


def main() -> int:
    args = _parse_args()
    try:
        return _main_inner(args)
    except Exception as exc:
        report = {"status": "ERROR", "exit_code": EXIT_VALIDATION_INCOMPLETE, "error": f"{type(exc).__name__}: {exc}"}
        try:
            _emit_report(report, args.out, EXIT_VALIDATION_INCOMPLETE)
        except OSError:
            print(_report_json(report, EXIT_VALIDATION_INCOMPLETE))
        return EXIT_VALIDATION_INCOMPLETE


if __name__ == "__main__":
    sys.exit(main())

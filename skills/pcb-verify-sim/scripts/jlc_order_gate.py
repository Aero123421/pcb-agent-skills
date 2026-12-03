#!/usr/bin/env python3
"""JLCPCB PCBA orderability, 11-row Economic matrix, exact Decimal fee estimator & BOM/CPL gate (v4.1.0).

Implements verified 2026-10-22 / 2026-12-01 JLCPCB PCBA rules (strict fail-closed):
  1. NO silent physical defaults: empty `{}` or missing required order fields (`layers`, `thickness_mm`,
     `solder_mask_color`, `surface_finish`, `qty`, `assembly_sides`, `copper_oz`, `board_width_mm`,
     `board_height_mm`) exit 4 (`VALIDATION_INCOMPLETE`). Strict integer & finite-Decimal validation.
  2. Official 11-row Economic PCBA matrix (row-wise exact match ONLY; NO Cartesian product).
  3. Exact `Decimal` fee breakdown (2026-10-22):
       - Economic (1-side): setup $8.18 + stencil $1.53 = $9.71; Extended feeder $3.07/SKU, Basic/Preferred $0.00
       - Standard (1-side): setup $25.56 + stencil $8.21 = $33.77; ALL feeders $1.53/SKU
       - Standard (2-side): setup $51.12 + stencil $16.42 = $67.54; ALL feeders $1.53/SKU
       - Standard handling floor (when eligible for both): H = max(0, E_comp + 14.93 - S_before)
       - X-ray inspection: 1-10:$1.64, 11-50:$0.82, 51-200:$0.49, 201-500:$0.33, >500:$0.25/component
       - 4L VIPPO -> fee_usd=null, quote_required=true (exit 6: EXTERNAL_CONFIRMATION)
  4. Strict BOM == CPL == populated multiset equality (catches duplicate Refs, missing XY/rotation,
     unknown CPL `side` -> exit 4, and side mismatches against `assembly_sides`).
  5. `--tier release` enforcement:
       - Forbids `bom_refs` / `cpl_refs` inline list substitution; requires real non-empty `bom_csv` + `cpl_csv`.
       - Requires structured `cpl_rotation_evidence` (`reviewer`/`source` + `cpl_sha256` matching actual `cpl_csv`)
         rather than a bare self-declared `cpl_rotation_approved: true` boolean!

Semantic exit codes:
    0 = PASS (orderable as requested, BOM==CPL, rotations verified, no quote pending)
    3 = DESIGN_VIOLATION (Economic matrix violation, disqualifier, duplicate Ref, or BOM/CPL mismatch)
    4 = VALIDATION_INCOMPLETE (empty/missing required spec fields, invalid types, unknown CPL side, missing release CSVs)
    6 = EXTERNAL_CONFIRMATION (4L VIPPO manual quote or CPL 3D rotation signoff/evidence pending)
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import re
import sys
import tempfile
from collections import Counter
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any


EXAMPLE_SPEC = r"""{
  "_example_template": true,
  "layers": 2,
  "thickness_mm": 1.6,
  "copper_oz": 1,
  "solder_mask_color": "green",
  "surface_finish": "ENIG",
  "board_width_mm": 40,
  "board_height_mm": 30,
  "qty": 5,
  "assembly_sides": 1,
  "unique_basic_skus": 1,
  "bom_refs": ["R1"],
  "cpl_refs": ["R1"]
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
    # Do NOT mirror confirmations_required (exit 6) into blocking findings (preserves exit 6 in quarantine_review!)
    findings = report.setdefault("findings", list(report.get("violations", [])))
    if not findings and (exit_code not in (0, EXIT_EXTERNAL_CONFIRMATION) or report.get("error")):
        findings = [{
            "code": report.get("reason", report.get("code", report["status"])),
            "detail": report.get("error") or report.get("detail") or report["status"],
        }]
        report["findings"] = findings
    report.setdefault("summary", {"finding_count": len(findings)})
    return json.dumps(report, indent=2)


def _emit_report(report: dict[str, Any], exit_code: int, out: Path | None = None) -> None:
    payload = _report_json(report, exit_code)
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(payload + "\n", encoding="utf-8")
    print(payload)


EXIT_PASS = 0
EXIT_DESIGN_VIOLATION = 3
EXIT_VALIDATION_INCOMPLETE = 4
EXIT_EXTERNAL_CONFIRMATION = 6

PRICING_TABLE_DATE = "2026-10-22"

REQUIRED_ORDER_FIELDS = (
    "layers",
    "thickness_mm",
    "solder_mask_color",
    "surface_finish",
    "qty",
    "assembly_sides",
    "copper_oz",
    "board_width_mm",
    "board_height_mm",
)

ECONOMIC_11_ROWS: list[dict[str, Any]] = [
    {"row": 1, "layers": 2, "thickness_mm": Decimal("0.8"), "colors": {"green"}, "finishes": {"HASL_leaded", "HASL_lead_free"}, "qty_min": 2, "qty_max": 30},
    {"row": 2, "layers": 2, "thickness_mm": Decimal("1.0"), "colors": {"green", "black"}, "finishes": {"HASL_leaded", "HASL_lead_free"}, "qty_min": 2, "qty_max": 30},
    {"row": 3, "layers": 2, "thickness_mm": Decimal("1.2"), "colors": {"green", "black"}, "finishes": {"HASL_leaded", "HASL_lead_free"}, "qty_min": 2, "qty_max": 30},
    {"row": 4, "layers": 2, "thickness_mm": Decimal("1.6"), "colors": {"green"}, "finishes": {"HASL_leaded", "HASL_lead_free", "ENIG"}, "qty_min": 2, "qty_max": 50},
    {"row": 5, "layers": 2, "thickness_mm": Decimal("1.6"), "colors": {"black"}, "finishes": {"HASL_leaded", "HASL_lead_free"}, "qty_min": 2, "qty_max": 50},
    {"row": 6, "layers": 2, "thickness_mm": Decimal("1.6"), "colors": {"blue", "purple"}, "finishes": {"HASL_leaded", "HASL_lead_free"}, "qty_min": 5, "qty_max": 30},
    {"row": 7, "layers": 2, "thickness_mm": Decimal("1.6"), "colors": {"red", "white"}, "finishes": {"HASL_leaded"}, "qty_min": 5, "qty_max": 30},
    {"row": 8, "layers": 4, "thickness_mm": Decimal("1.0"), "colors": {"green"}, "finishes": {"HASL_leaded", "HASL_lead_free"}, "qty_min": 2, "qty_max": 30},
    {"row": 9, "layers": 4, "thickness_mm": Decimal("1.2"), "colors": {"green"}, "finishes": {"HASL_leaded", "HASL_lead_free"}, "qty_min": 2, "qty_max": 50},
    {"row": 10, "layers": 4, "thickness_mm": Decimal("1.6"), "colors": {"green"}, "finishes": {"HASL_leaded", "HASL_lead_free", "ENIG"}, "qty_min": 2, "qty_max": 50},
    {"row": 11, "layers": 6, "thickness_mm": Decimal("1.6"), "colors": {"green"}, "finishes": {"ENIG"}, "qty_min": 2, "qty_max": 30},
]

ECONOMIC_EXCLUDED_COLORS = {"matte_black", "matte_green", "yellow"}
ECONOMIC_EXCLUDED_FINISHES = {"OSP"}

ECON_SETUP = Decimal("8.18")
ECON_STENCIL = Decimal("1.53")
ECON_EXTENDED_FEEDER = Decimal("3.07")

STD_SETUP_1SIDE = Decimal("25.56")
STD_STENCIL_1SIDE = Decimal("8.21")
STD_SETUP_2SIDE = Decimal("51.12")
STD_STENCIL_2SIDE = Decimal("16.42")
STD_FEEDER_ALL = Decimal("1.53")
STD_HANDLING_DELTA = Decimal("14.93")

HAND_SOLDER_BASE = Decimal("3.58")
LARGE_AREA_CM2_THRESHOLD = Decimal("650")
LARGE_AREA_SURCHARGE = Decimal("57.46")


def _q2(val: Decimal) -> Decimal:
    return val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _strict_int(val: Any, name: str, min_val: int = 0) -> int:
    if isinstance(val, bool):
        raise ValueError(f"{name} must be an integer, got boolean {val!r}")
    if isinstance(val, int):
        res = val
    elif isinstance(val, str) and re.fullmatch(r"[+-]?\d+", val.strip()):
        res = int(val.strip())
    else:
        raise ValueError(f"{name} must be an exact integer (no float truncation), got {val!r}")
    if res < min_val:
        raise ValueError(f"{name} must be >= {min_val}, got {res}")
    return res


def _strict_pos_decimal(val: Any, name: str) -> Decimal:
    if isinstance(val, bool):
        raise ValueError(f"{name} must be a positive number, got boolean {val!r}")
    try:
        d = Decimal(str(val).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{name} is not a valid decimal: {val!r}") from exc
    if not d.is_finite() or d <= 0:
        raise ValueError(f"{name} must be finite and > 0, got {val!r}")
    return d


def _norm_color(raw: str) -> str:
    return re.sub(r"[\s\-]+", "_", raw.strip().lower())


def _norm_finish(raw: str) -> str:
    s = re.sub(r"[\s\-]+", "_", raw.strip().lower())
    mapping = {
        "hasl": "HASL_leaded",
        "hasl_leaded": "HASL_leaded",
        "hasl_with_lead": "HASL_leaded",
        "hasl_lead_free": "HASL_lead_free",
        "leadfree_hasl": "HASL_lead_free",
        "lead_free_hasl": "HASL_lead_free",
        "enig": "ENIG",
        "osp": "OSP",
    }
    return mapping.get(s, raw.strip())


def _xray_fee(total_components: int) -> Decimal:
    if total_components <= 0:
        return Decimal("0.00")
    if total_components <= 10:
        unit = Decimal("1.64")
    elif total_components <= 50:
        unit = Decimal("0.82")
    elif total_components <= 200:
        unit = Decimal("0.49")
    elif total_components <= 500:
        unit = Decimal("0.33")
    else:
        unit = Decimal("0.25")
    return _q2(unit * Decimal(total_components))


def _hand_solder_fee(total_tht_joints: int) -> Decimal:
    if total_tht_joints <= 0:
        return Decimal("0.00")
    if total_tht_joints <= 200:
        extra = Decimal("0.00")
    elif total_tht_joints <= 1000:
        extra = Decimal("0.0175") * Decimal(total_tht_joints - 200)
    else:
        extra = Decimal("0.0175") * Decimal(800) + Decimal("0.0145") * Decimal(total_tht_joints - 1000)
    return _q2(HAND_SOLDER_BASE + extra)


def _parse_bom_csv(csv_path: Path) -> tuple[list[str] | None, list[str], str | None]:
    """Return (refs, missing_lcsc_refs, error)."""
    if not csv_path.is_file():
        return None, [], f"BOM CSV file not found: {csv_path}"
    try:
        refs: list[str] = []
        missing_lcsc: list[str] = []
        with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            if not reader.fieldnames:
                return None, [], f"BOM CSV has no header row: {csv_path}"
            fmap = {c.strip().lower(): c for c in reader.fieldnames}
            des_col = next(
                (fmap[k] for k in ("designator", "reference", "references", "ref", "refdes") if k in fmap),
                None,
            )
            lcsc_col = next(
                (fmap[k] for k in ("lcsc part #", "lcsc", "lcsc part", "jlcpcb part #", "supplier part") if k in fmap),
                None,
            )
            if des_col is None:
                return None, [], f"BOM CSV missing Designator/Reference column in {csv_path}"
            for row in reader:
                raw_val = (row.get(des_col) or "").strip()
                row_refs = [t.strip() for t in re.split(r"[\s,;]+", raw_val) if t.strip()]
                refs.extend(row_refs)
                if lcsc_col is not None and row_refs:
                    lcsc_val = (row.get(lcsc_col) or "").strip()
                    if not lcsc_val:
                        missing_lcsc.extend(row_refs)
        return refs, missing_lcsc, None
    except Exception as exc:
        return None, [], f"Failed to parse BOM CSV {csv_path}: {exc}"


def _parse_cpl_csv(csv_path: Path) -> tuple[list[dict[str, Any]] | None, str | None]:
    if not csv_path.is_file():
        return None, f"CPL CSV file not found: {csv_path}"
    try:
        rows: list[dict[str, Any]] = []
        with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            if not reader.fieldnames:
                return None, f"CPL CSV has no header row: {csv_path}"
            fmap = {c.strip().lower(): c for c in reader.fieldnames}
            des_col = next((fmap[k] for k in ("designator", "reference", "ref", "refdes") if k in fmap), None)
            x_col = next((fmap[k] for k in ("mid x", "pos x", "x", "posx") if k in fmap), None)
            y_col = next((fmap[k] for k in ("mid y", "pos y", "y", "posy") if k in fmap), None)
            lay_col = next((fmap[k] for k in ("layer", "side") if k in fmap), None)
            rot_col = next((fmap[k] for k in ("rotation", "rot") if k in fmap), None)
            if des_col is None:
                return None, f"CPL CSV missing Designator column in {csv_path}"
            for idx, row in enumerate(reader, start=2):
                ref = (row.get(des_col) or "").strip()
                if not ref:
                    continue

                def _num(col: str | None) -> float | None:
                    if not col:
                        return None
                    s = re.sub(r"(?:mm|deg|°)$", "", (row.get(col) or "").strip(), flags=re.IGNORECASE).strip()
                    try:
                        v = float(s)
                        return v if math.isfinite(v) else None
                    except ValueError:
                        return None

                side_raw = (row.get(lay_col) or "").strip().lower() if lay_col else ""
                if side_raw in ("top", "f.cu", "front", "t"):
                    side = "top"
                elif side_raw in ("bottom", "bot", "b.cu", "back", "b"):
                    side = "bottom"
                else:
                    side = f"UNKNOWN:{side_raw}" if side_raw else "UNKNOWN:"
                rows.append(
                    {
                        "line": idx,
                        "ref": ref,
                        "x": _num(x_col),
                        "y": _num(y_col),
                        "rot": _num(rot_col),
                        "side": side,
                    }
                )
        return rows, None
    except Exception as exc:
        return None, f"Failed to parse CPL CSV {csv_path}: {exc}"


def check_economic_eligibility(spec: dict[str, Any]) -> tuple[bool, int | None, list[str]]:
    reasons: list[str] = []
    layers = _strict_int(spec["layers"], "layers", min_val=1)
    thickness = _strict_pos_decimal(spec["thickness_mm"], "thickness_mm")
    color = _norm_color(str(spec["solder_mask_color"]))
    finish = _norm_finish(str(spec["surface_finish"]))
    qty = _strict_int(spec["qty"], "qty", min_val=1)
    sides = _strict_int(spec["assembly_sides"], "assembly_sides", min_val=1)
    copper_oz = _strict_pos_decimal(spec["copper_oz"], "copper_oz")
    v_cut = bool(spec.get("v_cut", False))
    has_0201 = bool(spec.get("has_0201_or_01005", False))
    min_ic_pitch = spec.get("min_ic_pitch_mm")
    min_bga_pitch = spec.get("min_bga_pitch_mm")
    reflow_c = spec.get("reflow_temp_c")
    std_only_parts = bool(spec.get("has_standard_only_parts", False))
    has_vippo = bool(spec.get("has_vippo", False))

    if sides > 1:
        reasons.append(f"Double-sided assembly ({sides} sides) is excluded from Economic PCBA.")
    if copper_oz != Decimal("1"):
        reasons.append(f"Copper weight {copper_oz} oz is excluded from Economic PCBA (1 oz required).")
    if v_cut:
        reasons.append("V-cut panelization is excluded from Economic PCBA.")
    if color in ECONOMIC_EXCLUDED_COLORS:
        reasons.append(f"Solder mask color '{color}' is excluded from Economic PCBA.")
    if finish in ECONOMIC_EXCLUDED_FINISHES:
        reasons.append(f"Surface finish '{finish}' is excluded from Economic PCBA.")
    if has_0201:
        reasons.append("0201/01005 passives are excluded from Economic PCBA.")
    if min_ic_pitch is not None and _strict_pos_decimal(min_ic_pitch, "min_ic_pitch_mm") < Decimal("0.4"):
        reasons.append(f"IC pin pitch {min_ic_pitch} mm < 0.40 mm Economic minimum.")
    if min_bga_pitch is not None and _strict_pos_decimal(min_bga_pitch, "min_bga_pitch_mm") < Decimal("0.5"):
        reasons.append(f"BGA pitch {min_bga_pitch} mm < 0.50 mm Economic minimum.")
    if reflow_c is not None and _strict_pos_decimal(reflow_c, "reflow_temp_c") < Decimal("260"):
        reasons.append(f"Reflow temperature rating {reflow_c} C < 260 C Economic minimum.")
    if std_only_parts:
        reasons.append("BOM contains Standard-Only parts ineligible for Economic PCBA.")
    if has_vippo and layers == 4:
        reasons.append("4-layer VIPPO requires Standard PCBA + manual engineering quote.")

    matched_row: int | None = None
    for r in ECONOMIC_11_ROWS:
        if (
            r["layers"] == layers
            and r["thickness_mm"] == thickness
            and color in r["colors"]
            and finish in r["finishes"]
            and r["qty_min"] <= qty <= r["qty_max"]
        ):
            matched_row = r["row"]
            break

    if matched_row is None:
        reasons.append(
            f"Combination (layers={layers}, thickness={thickness}mm, color={color}, finish={finish}, qty={qty}) "
            "does NOT match any row in the official 11-row JLCPCB Economic PCBA matrix."
        )

    return (len(reasons) == 0), matched_row, reasons


def evaluate_jlc_order(
    spec: Any,
    base_dir: Path | None = None,
    gate_tier: str = "estimate",
) -> tuple[int, dict[str, Any]]:
    if _has_example_template_flag(spec):
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "reason": "EXAMPLE_SPEC_UNMODIFIED",
            "code": "EXAMPLE_SPEC_UNMODIFIED",
            "error": "Unmodified --example-spec template detected ('_example_template': true). Customize for your design and remove '_example_template'.",
        }
    if not isinstance(spec, dict) or not spec:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "error": "Order spec must be a non-empty JSON object.",
        }

    eff_tier = str(gate_tier or spec.get("gate_tier") or "estimate").strip().lower()
    if eff_tier not in ("estimate", "release"):
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "error": f"Invalid gate tier '{eff_tier}' (expected estimate|release).",
        }

    missing_fields = [k for k in REQUIRED_ORDER_FIELDS if k not in spec or spec[k] is None or spec[k] == ""]
    if missing_fields:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "missing_required_fields": missing_fields,
            "error": f"Order spec missing required field(s): {missing_fields} (silent physical defaults are forbidden).",
        }

    try:
        requested_tier = str(spec.get("requested_tier", "economic")).strip().lower()
        if requested_tier not in ("economic", "standard", "auto"):
            return EXIT_VALIDATION_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "error": f"requested_tier must be 'economic', 'standard', or 'auto', got '{requested_tier}'",
            }
        layers = _strict_int(spec["layers"], "layers", min_val=1)
        qty = _strict_int(spec["qty"], "qty", min_val=1)
        sides = _strict_int(spec["assembly_sides"], "assembly_sides", min_val=1)
        if sides not in (1, 2):
            raise ValueError(f"assembly_sides must be 1 or 2, got {sides}")
        _strict_pos_decimal(spec["thickness_mm"], "thickness_mm")
        _strict_pos_decimal(spec["copper_oz"], "copper_oz")
        board_w = _strict_pos_decimal(spec["board_width_mm"], "board_width_mm")
        board_h = _strict_pos_decimal(spec["board_height_mm"], "board_height_mm")
        basic_skus = _strict_int(spec.get("unique_basic_skus", 0), "unique_basic_skus", min_val=0)
        pref_skus = _strict_int(spec.get("unique_preferred_skus", 0), "unique_preferred_skus", min_val=0)
        ext_skus = _strict_int(spec.get("unique_extended_skus", 0), "unique_extended_skus", min_val=0)
        total_smt_skus = basic_skus + pref_skus + ext_skus
        tht_joints_per_board = _strict_int(spec.get("tht_joints_per_board", 0), "tht_joints_per_board", min_val=0)
        xray_parts_per_board = _strict_int(spec.get("xray_components_per_board", 0), "xray_components_per_board", min_val=0)
        for bkey in ("v_cut", "has_0201_or_01005", "has_standard_only_parts", "has_vippo"):
            if bkey in spec and not isinstance(spec[bkey], bool):
                raise ValueError(f"{bkey} must be a boolean, got {spec[bkey]!r}")
        has_vippo = bool(spec.get("has_vippo", False))
    except Exception as exc:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "error": f"Invalid field in order spec: {exc}",
        }

    violations: list[dict[str, Any]] = []
    confirmations: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    try:
        econ_ok, matched_row, econ_reasons = check_economic_eligibility(spec)
    except Exception as exc:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "error": f"Invalid physical field in order spec: {exc}",
        }

    if requested_tier == "economic" and not econ_ok:
        violations.append(
            {
                "code": "ECONOMIC_MATRIX_OR_RULE_VIOLATION",
                "reasons": econ_reasons,
                "detail": "Requested Economic PCBA is ineligible under official 11-row matrix/rules.",
            }
        )

    area_cm2 = (board_w * board_h) / Decimal("100")
    large_area_fee = LARGE_AREA_SURCHARGE if area_cm2 > LARGE_AREA_CM2_THRESHOLD else Decimal("0.00")
    hand_fee = _hand_solder_fee(tht_joints_per_board * qty)
    xray_fee = _xray_fee(xray_parts_per_board * qty)

    quote_required = False
    vippo_fee: Decimal | None = Decimal("0.00")
    if has_vippo:
        if layers == 4:
            vippo_fee = None
            quote_required = True
            confirmations.append(
                {
                    "code": "VIPPO_4L_MANUAL_QUOTE_REQUIRED",
                    "detail": "4-layer VIPPO has no fixed automated fee (fee_usd=null); manual JLCPCB engineering quote required.",
                }
            )
        elif layers >= 6:
            vippo_fee = Decimal("0.00")
            warnings.append(
                {
                    "code": "VIPPO_6L_CONDITIONAL_FREE_POFV",
                    "detail": "6L+ standard resin-filled + copper-capped POFV is $0.00 conditionally; verify drill/pad limits on live quote.",
                }
            )
        else:
            violations.append(
                {
                    "code": "VIPPO_UNSUPPORTED_ON_2L",
                    "detail": f"VIPPO/POFV is not supported on {layers}-layer standard JLCPCB flow.",
                }
            )

    econ_fee_obj: dict[str, Any] | None = None
    econ_comp_total: Decimal | None = None
    if econ_ok:
        e_feeder = _q2(ECON_EXTENDED_FEEDER * Decimal(ext_skus))
        e_base = ECON_SETUP + ECON_STENCIL + e_feeder + hand_fee + large_area_fee + xray_fee
        econ_comp_total = _q2(e_base)
        econ_fee_obj = {
            "setup_usd": str(ECON_SETUP),
            "stencil_usd": str(ECON_STENCIL),
            "feeder_usd": str(e_feeder),
            "hand_solder_usd": str(hand_fee),
            "large_area_usd": str(large_area_fee),
            "xray_usd": str(xray_fee),
            "vippo_usd": "0.00",
            "total_assembly_service_usd": str(econ_comp_total),
        }

    s_setup = STD_SETUP_2SIDE if sides >= 2 else STD_SETUP_1SIDE
    s_stencil = STD_STENCIL_2SIDE if sides >= 2 else STD_STENCIL_1SIDE
    s_feeder = _q2(STD_FEEDER_ALL * Decimal(total_smt_skus))
    s_before = _q2(s_setup + s_stencil + s_feeder + hand_fee + large_area_fee + xray_fee)
    handling_floor = Decimal("0.00")
    if econ_ok and econ_comp_total is not None:
        handling_floor = max(Decimal("0.00"), _q2(econ_comp_total + STD_HANDLING_DELTA - s_before))
    s_total_val: Decimal | None = None if quote_required else _q2(s_before + handling_floor + (vippo_fee or Decimal("0.00")))
    std_fee_obj = {
        "setup_usd": str(s_setup),
        "stencil_usd": str(s_stencil),
        "feeder_usd": str(s_feeder),
        "hand_solder_usd": str(hand_fee),
        "large_area_usd": str(large_area_fee),
        "xray_usd": str(xray_fee),
        "handling_floor_usd": str(handling_floor),
        "vippo_usd": None if quote_required else str(vippo_fee),
        "quote_required": quote_required,
        "total_assembly_service_usd": None if s_total_val is None else str(s_total_val),
    }

    if econ_ok and not quote_required and econ_comp_total is not None and s_total_val is not None:
        recommended_tier = "economic" if econ_comp_total <= s_total_val else "standard"
    else:
        recommended_tier = "standard"

    # P0-5: Strict BOM == CPL == populated multiset & release-tier CSV requirement
    bom_list: list[str] | None = None
    bom_missing_lcsc: list[str] = []
    cpl_list: list[str] | None = None
    cpl_rows: list[dict[str, Any]] | None = None
    cpl_csv_path: Path | None = None
    pop_list: list[str] | None = None

    if eff_tier == "release" and (not spec.get("bom_csv") or not spec.get("cpl_csv")):
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "gate_tier": eff_tier,
            "code": "RELEASE_REQUIRES_REAL_BOM_CPL_CSV",
            "error": "Release tier forbids bom_refs/cpl_refs inline lists; real bom_csv and cpl_csv files are required.",
        }

    if spec.get("bom_csv"):
        p = Path(spec["bom_csv"])
        if not p.is_absolute() and base_dir is not None:
            p = base_dir / p
        bom_list, bom_missing_lcsc, err = _parse_bom_csv(p)
        if err:
            return EXIT_VALIDATION_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": err}
    elif isinstance(spec.get("bom_refs"), list):
        bom_list = [str(r).strip() for r in spec["bom_refs"] if str(r).strip()]

    if spec.get("cpl_csv"):
        p = Path(spec["cpl_csv"])
        if not p.is_absolute() and base_dir is not None:
            p = base_dir / p
        cpl_csv_path = p
        cpl_rows, err = _parse_cpl_csv(p)
        if err:
            return EXIT_VALIDATION_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": err}
        assert cpl_rows is not None
        cpl_list = [r["ref"] for r in cpl_rows]
    elif isinstance(spec.get("cpl_refs"), list):
        cpl_list = [str(r).strip() for r in spec["cpl_refs"] if str(r).strip()]

    if isinstance(spec.get("populated_refs"), list):
        pop_list = [str(r).strip() for r in spec["populated_refs"] if str(r).strip()]

    ref_sync: dict[str, Any] = {"checked": False}
    if bom_list is not None and cpl_list is not None:
        if not bom_list or not cpl_list:
            return EXIT_VALIDATION_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "code": "EMPTY_BOM_OR_CPL",
                "error": f"BOM and CPL must both be non-empty (bom_count={len(bom_list)}, cpl_count={len(cpl_list)}).",
            }
        ref_sync["checked"] = True
        bom_counts = Counter(bom_list)
        cpl_counts = Counter(cpl_list)
        dup_bom = sorted(r for r, c in bom_counts.items() if c > 1)
        dup_cpl = sorted(r for r, c in cpl_counts.items() if c > 1)
        if dup_bom:
            violations.append({"code": "DUPLICATE_REF_IN_BOM", "refs": dup_bom, "detail": f"Duplicate Ref(s) in BOM: {dup_bom}"})
        if dup_cpl:
            violations.append({"code": "DUPLICATE_REF_IN_CPL", "refs": dup_cpl, "detail": f"Duplicate Ref(s) in CPL: {dup_cpl}"})
        if bom_missing_lcsc:
            violations.append(
                {
                    "code": "BOM_MISSING_LCSC_PART",
                    "refs": sorted(set(bom_missing_lcsc))[:20],
                    "detail": f"BOM CSV rows missing LCSC Part # for {sorted(set(bom_missing_lcsc))[:10]}.",
                }
            )

        bom_refs, cpl_refs = set(bom_counts), set(cpl_counts)
        in_bom_not_cpl = sorted(bom_refs - cpl_refs)
        in_cpl_not_bom = sorted(cpl_refs - bom_refs)
        ref_sync["bom_count"] = len(bom_list)
        ref_sync["cpl_count"] = len(cpl_list)
        if in_bom_not_cpl or in_cpl_not_bom:
            violations.append(
                {
                    "code": "BOM_CPL_REF_MISMATCH",
                    "in_bom_not_cpl": in_bom_not_cpl,
                    "in_cpl_not_bom": in_cpl_not_bom,
                    "detail": f"BOM and CPL reference sets disagree (missing in CPL={in_bom_not_cpl}, extra in CPL={in_cpl_not_bom}).",
                }
            )
        if pop_list is not None:
            pop_refs = set(pop_list)
            missing_pop = sorted(pop_refs - bom_refs)
            extra_bom = sorted(bom_refs - pop_refs)
            if missing_pop or extra_bom:
                violations.append(
                    {
                        "code": "BOM_POPULATED_REF_MISMATCH",
                        "missing_in_bom": missing_pop,
                        "extra_in_bom": extra_bom,
                        "detail": "BOM reference set does not equal populated PCB footprint reference set.",
                    }
                )
        if cpl_rows is not None:
            # P0-5: Reject unknown/unrecognized CPL side values with exit 4 (never silently drop!)
            unknown_side_rows = [
                {"ref": r["ref"], "line": r["line"], "raw_side": r["side"].split(":", 1)[1]}
                for r in cpl_rows
                if r["side"].startswith("UNKNOWN:")
            ]
            if unknown_side_rows:
                return EXIT_VALIDATION_INCOMPLETE, {
                    "status": "VALIDATION_INCOMPLETE",
                    "code": "CPL_UNKNOWN_SIDE",
                    "unknown_side_rows": unknown_side_rows[:10],
                    "error": f"CPL contains unrecognized Layer/Side value(s) on {len(unknown_side_rows)} row(s): {unknown_side_rows[:5]}",
                }

            cpl_sides = {r["side"] for r in cpl_rows if r["side"] in ("top", "bottom")}
            if len(cpl_sides) > sides:
                violations.append(
                    {
                        "code": "CPL_SIDE_MISMATCH",
                        "declared_sides": sides,
                        "cpl_sides": sorted(cpl_sides),
                        "detail": f"CPL contains components on {sorted(cpl_sides)}, exceeding assembly_sides={sides}.",
                    }
                )
            bad_rows = [r["ref"] for r in cpl_rows if r["x"] is None or r["y"] is None or r["rot"] is None]
            if bad_rows:
                violations.append(
                    {
                        "code": "CPL_INVALID_COORDS_OR_ROTATION",
                        "refs": bad_rows[:10],
                        "detail": f"CPL has missing/non-numeric Mid X, Mid Y, or Rotation on {bad_rows[:10]}.",
                    }
                )
    else:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "error": "Order spec must provide BOM & CPL (`bom_csv`+`cpl_csv`, or `bom_refs`+`cpl_refs` in estimate tier).",
        }

    # P0-5: CPL rotation approval defaults to FALSE; under release tier, requires bound cpl_rotation_evidence!
    rot_approved_flag = spec.get("cpl_rotation_approved") is True
    rot_ev = spec.get("cpl_rotation_evidence")
    cpl_actual_sha = _sha256_file(cpl_csv_path) if (cpl_csv_path is not None and cpl_csv_path.is_file()) else None

    if not rot_approved_flag:
        confirmations.append(
            {
                "code": "CPL_ROTATION_SIGNOFF_PENDING",
                "detail": "CPL component rotations/pin-1 orientations require explicit verification in JLCPCB 3D DFM viewer.",
            }
        )
    elif eff_tier == "release":
        ev_ok = False
        ev_reason = "missing cpl_rotation_evidence object"
        if isinstance(rot_ev, dict):
            reviewer = str(rot_ev.get("reviewer") or rot_ev.get("source") or "").strip()
            ev_sha = str(rot_ev.get("cpl_sha256") or "").strip().lower()
            if not reviewer:
                ev_reason = "cpl_rotation_evidence missing non-empty 'reviewer' or 'source'"
            elif not ev_sha or (cpl_actual_sha and ev_sha != cpl_actual_sha):
                ev_reason = (
                    f"cpl_rotation_evidence.cpl_sha256 ({ev_sha or 'missing'}) does not match "
                    f"current cpl_csv SHA-256 ({cpl_actual_sha})"
                )
            else:
                ev_ok = True
        if not ev_ok:
            confirmations.append(
                {
                    "code": "CPL_ROTATION_EVIDENCE_REQUIRED",
                    "detail": f"Release tier requires bound cpl_rotation_evidence matching current cpl_csv ({ev_reason}).",
                }
            )

    if violations:
        rc = EXIT_DESIGN_VIOLATION
        status = "DESIGN_VIOLATION"
    elif confirmations:
        rc = EXIT_EXTERNAL_CONFIRMATION
        status = "EXTERNAL_CONFIRMATION"
    else:
        rc = EXIT_PASS
        status = "PASS"

    return rc, {
        "status": status,
        "gate_tier": eff_tier,
        "pricing_table_date": PRICING_TABLE_DATE,
        "requested_tier": requested_tier,
        "recommended_tier": recommended_tier,
        "economic_eligible": econ_ok,
        "economic_matched_row": matched_row,
        "economic_ineligibility_reasons": econ_reasons,
        "board_area_cm2": str(_q2(area_cm2)),
        "cpl_csv_sha256": cpl_actual_sha,
        "fees": {
            "economic": econ_fee_obj,
            "standard": std_fee_obj,
        },
        "bom_cpl_sync": ref_sync,
        "violations": violations,
        "confirmations_required": confirmations,
        "warnings": warnings,
    }


def run_self_test(out: Path | None = None) -> int:
    with tempfile.TemporaryDirectory(prefix="jlc_order_v41_test_") as td:
        root = Path(td)
        bom_p = root / "bom.csv"
        cpl_p = root / "cpl.csv"
        cpl_bad_side = root / "cpl_bad_side.csv"
        bom_p.write_text("Comment,Designator,Footprint,LCSC Part #\n10k,\"R1, R2\",0603,C25804\n100nF,C1,0603,C14663\n", encoding="utf-8")
        cpl_p.write_text("Designator,Mid X,Mid Y,Layer,Rotation\nR1,10,10,top,0\nR2,15,10,top,90\nC1,20,10,top,0\n", encoding="utf-8")
        cpl_bad_side.write_text("Designator,Mid X,Mid Y,Layer,Rotation\nR1,10,10,inner1,0\nR2,15,10,top,90\nC1,20,10,top,0\n", encoding="utf-8")
        cpl_sha = _sha256_file(cpl_p)

        rc0, _ = evaluate_jlc_order({})

        s1 = {
            "requested_tier": "economic",
            "layers": 4,
            "thickness_mm": 1.6,
            "solder_mask_color": "green",
            "surface_finish": "ENIG",
            "qty": 5,
            "assembly_sides": 1,
            "copper_oz": 1,
            "board_width_mm": 60,
            "board_height_mm": 40,
            "unique_basic_skus": 8,
            "unique_preferred_skus": 2,
            "unique_extended_skus": 1,
            "bom_csv": str(bom_p),
            "cpl_csv": str(cpl_p),
            "populated_refs": ["R1", "R2", "C1"],
            "cpl_rotation_approved": True,
        }
        rc1, out1 = evaluate_jlc_order(s1, gate_tier="estimate")

        # Release tier: bare boolean without bound evidence -> exit 6; with matching cpl_sha256 -> exit 0
        rc_rel_bare, _ = evaluate_jlc_order(s1, gate_tier="release")
        s1_ev = dict(s1, cpl_rotation_evidence={"reviewer": "JLCDFM-3D-preview", "cpl_sha256": cpl_sha})
        rc_rel_ok, _ = evaluate_jlc_order(s1_ev, gate_tier="release")

        # Release tier with inline bom_refs/cpl_refs -> MUST exit 4!
        s_inline = dict(s1_ev, bom_csv=None, cpl_csv=None, bom_refs=["R1", "R2", "C1"], cpl_refs=["R1", "R2", "C1"])
        rc_rel_inline, _ = evaluate_jlc_order(s_inline, gate_tier="release")

        # Unknown CPL side -> MUST exit 4!
        rc_bad_side, out_bad_side = evaluate_jlc_order(dict(s1, cpl_csv=str(cpl_bad_side)), gate_tier="estimate")

        # Omitted cpl_rotation_approved -> exit 6
        s_unapp = dict(s1)
        s_unapp.pop("cpl_rotation_approved")
        rc_unapp, _ = evaluate_jlc_order(s_unapp)

        # X-ray 600 components -> $150.00
        _, out_xray = evaluate_jlc_order(dict(s1, xray_components_per_board=120))

        # Duplicate Ref in CPL -> exit 3
        s_dup = dict(s1, bom_csv=None, cpl_csv=None, bom_refs=["R1", "R2"], cpl_refs=["R1", "R1", "R2"])
        rc_dup, out_dup = evaluate_jlc_order(s_dup)

        # Cartesian trap & 4L VIPPO
        rc_blk, _ = evaluate_jlc_order(dict(s1, solder_mask_color="black"))
        rc_vippo, out_vippo = evaluate_jlc_order(dict(s1, requested_tier="standard", has_vippo=True))
        # Unmodified --example-spec poison guard -> exit 4 (EXAMPLE_SPEC_UNMODIFIED)
        rc_example, out_example = evaluate_jlc_order(json.loads(EXAMPLE_SPEC))
        # Confirmations (exit 6) MUST NOT be mirrored into blocking findings
        conf_payload = json.loads(_report_json(out_vippo, rc_vippo))
        conf_findings_clean = conf_payload["findings"] == [] and len(conf_payload["confirmations_required"]) >= 1

        ok = (
            rc0 == EXIT_VALIDATION_INCOMPLETE
            and rc1 == EXIT_PASS
            and out1["fees"]["economic"]["total_assembly_service_usd"] == "12.78"
            and rc_rel_bare == EXIT_EXTERNAL_CONFIRMATION
            and rc_rel_ok == EXIT_PASS
            and rc_rel_inline == EXIT_VALIDATION_INCOMPLETE
            and rc_bad_side == EXIT_VALIDATION_INCOMPLETE
            and out_bad_side.get("code") == "CPL_UNKNOWN_SIDE"
            and rc_unapp == EXIT_EXTERNAL_CONFIRMATION
            and out_xray["fees"]["economic"]["xray_usd"] == "150.00"
            and rc_dup == EXIT_DESIGN_VIOLATION
            and any(v["code"] == "DUPLICATE_REF_IN_CPL" for v in out_dup["violations"])
            and rc_blk == EXIT_DESIGN_VIOLATION
            and rc_vippo == EXIT_EXTERNAL_CONFIRMATION
            and out_vippo["fees"]["standard"]["vippo_usd"] is None
            and rc_example == EXIT_VALIDATION_INCOMPLETE
            and out_example.get("reason") == "EXAMPLE_SPEC_UNMODIFIED"
            and conf_findings_clean
        )
        _emit_report(
            {
                "self_test": "PASS" if ok else "FAIL",
                "empty_json_rc": rc0,
                "econ_row10_rc": rc1,
                "release_bare_rot_rc": rc_rel_bare,
                "release_evidenced_rot_rc": rc_rel_ok,
                "release_inline_refs_rc": rc_rel_inline,
                "unknown_cpl_side_rc": rc_bad_side,
                "omitted_rot_approval_rc": rc_unapp,
                "xray_600_usd": out_xray["fees"]["economic"]["xray_usd"],
                "dup_cpl_rc": rc_dup,
                "4l_black_enig_rc": rc_blk,
                "4l_vippo_rc": rc_vippo,
                "example_spec_rejected_rc": rc_example,
                "confirmations_not_mirrored_into_findings": conf_findings_clean,
            },
            0 if ok else 1,
            out,
        )
        return 0 if ok else 1


def _main_inner() -> int:
    parser = argparse.ArgumentParser(
        description="JLCPCB 11-row Economic matrix, Decimal fee calculator & BOM/CPL gate (v6.1)."
    )
    parser.add_argument("--input", type=Path, help="Path to jlc_order_spec.json")
    parser.add_argument("--tier", choices=("estimate", "release"), default="estimate", help="Gate strictness tier (default: estimate)")
    parser.add_argument("--out", type=Path, help="Optional output path for JSON report (also printed to stdout)")
    parser.add_argument("--example-spec", action="store_true", help="Print a minimal JSON specification and exit")
    parser.add_argument("--self-test", action="store_true", help="Run built-in fail-closed orderability self-tests")
    args = parser.parse_args()

    if args.example_spec:
        print(EXAMPLE_SPEC)
        return 0

    if args.self_test:
        return run_self_test(args.out)

    if not args.input:
        parser.error("--input is required unless --self-test is specified")

    try:
        spec_raw = args.input.read_bytes()
        spec_sha256 = hashlib.sha256(spec_raw).hexdigest()
        spec = json.loads(spec_raw.decode("utf-8"))
    except Exception as exc:
        _emit_report({"status": "VALIDATION_INCOMPLETE", "error": f"Failed to read order spec JSON: {exc}"}, EXIT_VALIDATION_INCOMPLETE, args.out)
        return EXIT_VALIDATION_INCOMPLETE

    rc, res = evaluate_jlc_order(spec, base_dir=args.input.parent, gate_tier=args.tier)
    res["spec_sha256"] = spec_sha256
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

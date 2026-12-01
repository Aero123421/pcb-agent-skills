#!/usr/bin/env python3
"""JLCPCB PCBA orderability, 11-row Economic matrix, exact Decimal fee estimator & BOM/CPL gate.

Implements verified 2026-10-22 / 2026-12-01 JLCPCB PCBA rules:
  1. Official 11-row Economic PCBA matrix (row-wise exact match ONLY; NO Cartesian product).
  2. Hard Economic disqualifiers (double-sided, 2oz, V-cut, matte/yellow mask, OSP, 0201/01005,
     IC pitch <0.4mm, BGA pitch <0.5mm, reflow <260C, Standard-only parts, 4L VIPPO).
  3. Exact `Decimal` fee breakdown:
       - Economic (1-side): setup $8.18 + stencil $1.53 = $9.71; Extended feeder $3.07/SKU, Basic/Preferred $0.00
       - Standard (1-side): setup $25.56 + stencil $8.21 = $33.77; ALL feeders $1.53/SKU
       - Standard (2-side): setup $51.12 + stencil $16.42 = $67.54; ALL feeders $1.53/SKU
       - Standard handling floor (when eligible for both): H = max(0, E_comp + 14.93 - S_before)
       - Hand soldering ($3.58 base + joint tier), large area >650 cm^2 ($57.46), X-ray tiers
       - 4L VIPPO -> fee_usd=null, quote_required=true (exit 6: EXTERNAL_CONFIRMATION)
       - 6L+ standard resin+cap POFV -> $0.00 conditional
  4. BOM == CPL == populated Ref-set equality + CPL rotation approval check.

Semantic exit codes:
    0 = PASS (orderable as requested, BOM==CPL, rotations approved, no manual quote pending)
    3 = DESIGN_VIOLATION (Economic matrix violation, disqualifier, or BOM/CPL mismatch)
    4 = VALIDATION_INCOMPLETE (malformed spec or unreadable BOM/CPL CSV)
    6 = EXTERNAL_CONFIRMATION (4L VIPPO requires manual quote or CPL 3D rotation signoff pending)
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import tempfile
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any


EXIT_PASS = 0
EXIT_DESIGN_VIOLATION = 3
EXIT_VALIDATION_INCOMPLETE = 4
EXIT_EXTERNAL_CONFIRMATION = 6

# Official 11-row JLCPCB Economic PCBA eligibility matrix (strict row-wise match ONLY!)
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

# 2026-10-22 Fee Constants (exact Decimal USD)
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
    elif total_components <= 1000:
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


def _parse_refs_from_csv(csv_path: Path) -> tuple[set[str] | None, str | None]:
    if not csv_path.is_file():
        return None, f"CSV file not found: {csv_path}"
    try:
        refs: set[str] = set()
        with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            if not reader.fieldnames:
                return None, f"CSV has no header row: {csv_path}"
            des_col = None
            for col in reader.fieldnames:
                if col.strip().lower() in ("designator", "reference", "references", "ref", "refdes"):
                    des_col = col
                    break
            if des_col is None:
                return None, f"CSV missing Designator/Reference column in {csv_path} (cols={reader.fieldnames})"
            for row in reader:
                raw_val = (row.get(des_col) or "").strip()
                if not raw_val:
                    continue
                for tok in re.split(r"[\s,;]+", raw_val):
                    t = tok.strip()
                    if t:
                        refs.add(t)
        return refs, None
    except Exception as exc:
        return None, f"Failed to parse CSV {csv_path}: {exc}"


def check_economic_eligibility(spec: dict[str, Any]) -> tuple[bool, int | None, list[str]]:
    reasons: list[str] = []
    layers = int(spec.get("layers", 2))
    thickness = Decimal(str(spec.get("thickness_mm", "1.6")))
    color = _norm_color(str(spec.get("solder_mask_color", "green")))
    finish = _norm_finish(str(spec.get("surface_finish", "HASL_lead_free")))
    qty = int(spec.get("qty", 5))
    sides = int(spec.get("assembly_sides", 1))
    copper_oz = Decimal(str(spec.get("copper_oz", "1")))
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
    if min_ic_pitch is not None and Decimal(str(min_ic_pitch)) < Decimal("0.4"):
        reasons.append(f"IC pin pitch {min_ic_pitch} mm < 0.40 mm Economic minimum.")
    if min_bga_pitch is not None and Decimal(str(min_bga_pitch)) < Decimal("0.5"):
        reasons.append(f"BGA pitch {min_bga_pitch} mm < 0.50 mm Economic minimum.")
    if reflow_c is not None and Decimal(str(reflow_c)) < Decimal("260"):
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


def evaluate_jlc_order(spec: Any, base_dir: Path | None = None) -> tuple[int, dict[str, Any]]:
    if not isinstance(spec, dict):
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "error": "Order spec must be a JSON object.",
        }

    try:
        requested_tier = str(spec.get("requested_tier", "economic")).strip().lower()
        if requested_tier not in ("economic", "standard", "auto"):
            return EXIT_VALIDATION_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "error": f"requested_tier must be 'economic', 'standard', or 'auto', got '{requested_tier}'",
            }
        layers = int(spec.get("layers", 2))
        qty = int(spec.get("qty", 5))
        sides = int(spec.get("assembly_sides", 1))
        board_w = Decimal(str(spec.get("board_width_mm", "50")))
        board_h = Decimal(str(spec.get("board_height_mm", "50")))
        basic_skus = int(spec.get("unique_basic_skus", 0))
        pref_skus = int(spec.get("unique_preferred_skus", 0))
        ext_skus = int(spec.get("unique_extended_skus", 0))
        total_smt_skus = basic_skus + pref_skus + ext_skus
        tht_joints_per_board = int(spec.get("tht_joints_per_board", 0))
        xray_parts_per_board = int(spec.get("xray_components_per_board", 0))
        has_vippo = bool(spec.get("has_vippo", False))
    except Exception as exc:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "error": f"Invalid numeric field in order spec: {exc}",
        }

    violations: list[dict[str, Any]] = []
    confirmations: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    econ_ok, matched_row, econ_reasons = check_economic_eligibility(spec)

    if requested_tier == "economic" and not econ_ok:
        violations.append(
            {
                "code": "ECONOMIC_MATRIX_OR_RULE_VIOLATION",
                "reasons": econ_reasons,
                "detail": "Requested Economic PCBA is ineligible under official 11-row matrix/rules.",
            }
        )

    # Area surcharge & common adders
    area_cm2 = (board_w * board_h) / Decimal("100")
    large_area_fee = LARGE_AREA_SURCHARGE if area_cm2 > LARGE_AREA_CM2_THRESHOLD else Decimal("0.00")
    hand_fee = _hand_solder_fee(tht_joints_per_board * qty)
    xray_fee = _xray_fee(xray_parts_per_board * qty)

    # VIPPO pricing / external quote rule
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

    # Economic estimate (if eligible)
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

    # Standard estimate (1-side or 2-side)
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

    # Recommend optimal tier
    if econ_ok and not quote_required and econ_comp_total is not None and s_total_val is not None:
        recommended_tier = "economic" if econ_comp_total <= s_total_val else "standard"
    else:
        recommended_tier = "standard"

    # BOM == CPL == Populated Ref-set equality check
    bom_refs: set[str] | None = None
    cpl_refs: set[str] | None = None
    pop_refs: set[str] | None = None

    if "bom_csv" in spec and spec["bom_csv"]:
        p = Path(spec["bom_csv"])
        if not p.is_absolute() and base_dir is not None:
            p = base_dir / p
        bom_refs, err = _parse_refs_from_csv(p)
        if err:
            return EXIT_VALIDATION_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": err}
    elif "bom_refs" in spec and isinstance(spec["bom_refs"], list):
        bom_refs = {str(r).strip() for r in spec["bom_refs"] if str(r).strip()}

    if "cpl_csv" in spec and spec["cpl_csv"]:
        p = Path(spec["cpl_csv"])
        if not p.is_absolute() and base_dir is not None:
            p = base_dir / p
        cpl_refs, err = _parse_refs_from_csv(p)
        if err:
            return EXIT_VALIDATION_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": err}
    elif "cpl_refs" in spec and isinstance(spec["cpl_refs"], list):
        cpl_refs = {str(r).strip() for r in spec["cpl_refs"] if str(r).strip()}

    if "populated_refs" in spec and isinstance(spec["populated_refs"], list):
        pop_refs = {str(r).strip() for r in spec["populated_refs"] if str(r).strip()}

    ref_sync = {"checked": False}
    if bom_refs is not None and cpl_refs is not None:
        ref_sync["checked"] = True
        in_bom_not_cpl = sorted(bom_refs - cpl_refs)
        in_cpl_not_bom = sorted(cpl_refs - bom_refs)
        ref_sync["bom_count"] = len(bom_refs)
        ref_sync["cpl_count"] = len(cpl_refs)
        if in_bom_not_cpl or in_cpl_not_bom:
            violations.append(
                {
                    "code": "BOM_CPL_REF_MISMATCH",
                    "in_bom_not_cpl": in_bom_not_cpl,
                    "in_cpl_not_bom": in_cpl_not_bom,
                    "detail": f"BOM and CPL reference sets disagree (missing in CPL={in_bom_not_cpl}, extra in CPL={in_cpl_not_bom}).",
                }
            )
        if pop_refs is not None:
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

    # CPL rotation approval check
    if spec.get("cpl_rotation_approved") is False:
        confirmations.append(
            {
                "code": "CPL_ROTATION_SIGNOFF_PENDING",
                "detail": "CPL component rotations/pin-1 orientations not yet verified in JLCPCB 3D DFM viewer.",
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
        "requested_tier": requested_tier,
        "recommended_tier": recommended_tier,
        "economic_eligible": econ_ok,
        "economic_matched_row": matched_row,
        "economic_ineligibility_reasons": econ_reasons,
        "board_area_cm2": str(_q2(area_cm2)),
        "fees": {
            "economic": econ_fee_obj,
            "standard": std_fee_obj,
        },
        "bom_cpl_sync": ref_sync,
        "violations": violations,
        "confirmations_required": confirmations,
        "warnings": warnings,
    }


def run_self_test() -> int:
    with tempfile.TemporaryDirectory(prefix="jlc_order_test_") as td:
        root = Path(td)
        bom_p = root / "bom.csv"
        cpl_p = root / "cpl.csv"
        bom_p.write_text("Comment,Designator,Footprint,LCSC Part #\n10k,\"R1, R2\",0603,C25804\n100nF,C1,0603,C14663\n", encoding="utf-8")
        cpl_p.write_text("Designator,Mid X,Mid Y,Layer,Rotation\nR1,10,10,top,0\nR2,15,10,top,90\nC1,20,10,top,0\n", encoding="utf-8")

        # 1. Valid 4L 1.6mm Green ENIG Economic order (Row 10) + exact BOM/CPL match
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
        rc1, out1 = evaluate_jlc_order(s1)

        # 2. Cartesian-product trap: 4L 1.6mm BLACK ENIG -> NOT in 11-row Economic matrix! MUST exit 3
        s2 = dict(s1, solder_mask_color="black")
        rc2, out2 = evaluate_jlc_order(s2)

        # 3. Cartesian-product trap: 2L 1.6mm Red HASL_lead_free -> Row 7 allows HASL_leaded ONLY! MUST exit 3
        s3 = dict(s1, layers=2, solder_mask_color="red", surface_finish="HASL_lead_free", qty=5)
        rc3, out3 = evaluate_jlc_order(s3)

        # 4. 4L VIPPO -> Standard + manual quote (fee=null, quote_required=true) -> MUST exit 6
        s4 = dict(s1, requested_tier="standard", has_vippo=True)
        rc4, out4 = evaluate_jlc_order(s4)

        # 5. BOM != CPL mismatch -> MUST exit 3
        s5 = dict(s1, bom_csv=None, cpl_csv=None, bom_refs=["R1", "R2", "U1"], cpl_refs=["R1", "R2"])
        rc5, out5 = evaluate_jlc_order(s5)

        ok = (
            rc1 == EXIT_PASS
            and out1["economic_matched_row"] == 10
            and out1["fees"]["economic"]["total_assembly_service_usd"] == "12.78"  # 9.71 + 3.07
            and rc2 == EXIT_DESIGN_VIOLATION
            and not out2["economic_eligible"]
            and rc3 == EXIT_DESIGN_VIOLATION
            and not out3["economic_eligible"]
            and rc4 == EXIT_EXTERNAL_CONFIRMATION
            and out4["fees"]["standard"]["quote_required"] is True
            and out4["fees"]["standard"]["vippo_usd"] is None
            and rc5 == EXIT_DESIGN_VIOLATION
            and any(v["code"] == "BOM_CPL_REF_MISMATCH" for v in out5["violations"])
        )
        print(
            json.dumps(
                {
                    "self_test": "PASS" if ok else "FAIL",
                    "econ_row10_rc": rc1,
                    "econ_row10_total_usd": out1["fees"]["economic"]["total_assembly_service_usd"],
                    "4l_black_enig_rc": rc2,
                    "2l_red_leadfree_rc": rc3,
                    "4l_vippo_quote_rc": rc4,
                    "bom_cpl_mismatch_rc": rc5,
                },
                indent=2,
            )
        )
        return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(
        description="JLCPCB 11-row Economic matrix, Decimal fee calculator & BOM/CPL gate."
    )
    parser.add_argument("--input", type=Path, help="Path to jlc_order_spec.json")
    parser.add_argument("--self-test", action="store_true", help="Run built-in 11-row matrix, Decimal fee & BOM/CPL self-tests")
    args = parser.parse_args()

    if args.self_test:
        return run_self_test()

    if not args.input:
        parser.error("--input is required unless --self-test is specified")

    try:
        spec = json.loads(args.input.read_text(encoding="utf-8"))
    except Exception as exc:
        print(json.dumps({"status": "VALIDATION_INCOMPLETE", "error": f"Failed to read order spec JSON: {exc}"}))
        return EXIT_VALIDATION_INCOMPLETE

    rc, res = evaluate_jlc_order(spec, base_dir=args.input.parent)
    print(json.dumps(res, indent=2))
    return rc


if __name__ == "__main__":
    sys.exit(main())

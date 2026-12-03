#!/usr/bin/env python3
"""False-positive triage & quarantine gate for PCB analyzers (pcb-inspector, kicad-happy, LLM reviews).

Prevents autonomous agents from breaking healthy hardware by blindly chasing heuristic false
positives while ensuring unverified heuristic/LLM claims can NEVER silently pass as clean.

Classifies every raw finding into:
  - confirmed[]      : verified physical/DRC/datasheet-backed defects requiring action
  - false_positive[] : disproved by netlist or an evidenced, targeted waiver
  - quarantined[]    : unverified heuristic/LLM claims awaiting independent verification

Anti-reward-hacking guards (fail-closed):
  - Malformed / null / unrecognized input schemas (e.g. `{"typo_findings": [...]}`) exit 4.
  - Non-empty `quarantined[]` fails closed with exit 4 (`QUARANTINE_PENDING`) unless explicitly
    permitted with `--allow-quarantined`.
  - Hard electrical, parity, fab-safety, and oracle-integrity rules CANNOT be waived; any waiver
    targeting them, lacking `reason`/`evidence` (>=8 chars), or omitting/wildcarding
    `target_pattern` triggers exit 5 (`UNSOUND_TAMPER`).

Semantic exit codes:
    0 = PASS (zero confirmed findings and zero unresolved quarantined findings)
    3 = DESIGN_VIOLATION (one or more confirmed findings require fix)
    4 = VALIDATION_INCOMPLETE (malformed input or unresolved quarantined findings)
    5 = UNSOUND_TAMPER (invalid/unevidenced/wildcard waiver or waiver of a hard safety rule)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any


EXAMPLE_SPEC = r"""{
  "_example_template": true,
  "findings": [
    {
      "rule_id": "HEUR-DEC-001",
      "severity": "warning",
      "ref": "C10",
      "net": "VIN_SENSE_ADC",
      "message": "Capacitor is far from supply pin"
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


def _report_json(report: dict[str, Any], exit_code: int) -> str:
    """Serialize a CLI report with tool_sha256, exit_code, status, findings, and summary."""
    report = dict(report)
    report["tool_sha256"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    report["exit_code"] = exit_code
    report.setdefault("status", report.get("self_test", "ERROR" if exit_code else "PASS"))
    if "findings" not in report:
        default_findings = (
            list(report.get("tamper_findings", []))
            + list(report.get("incomplete", []))
            + list(report.get("confirmed", []))
            + list(report.get("quarantined", []))
        )
        report["findings"] = default_findings
    findings = report["findings"]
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
EXIT_TOOL_MISSING = 1
EXIT_DESIGN_VIOLATION = 3
EXIT_VALIDATION_INCOMPLETE = 4
EXIT_UNSOUND_TAMPER = 5
EXIT_EXTERNAL_CONFIRMATION = 6

SEVERITY_RANK = {5: 5, 1: 4, 4: 3, 3: 2, 6: 1, 0: 0}
UPSTREAM_STATUS_RC = {
    "PASS": 0,
    "SKIPPED": 0,
    "VERIFIED": 0,
    "SAT": 0,
    "APPLIED": 0,
    "TOOL_MISSING": 1,
    "TOOL_MISSING_FAIL_CLOSED": 1,
    "DESIGN_VIOLATION": 3,
    "UNSAT": 3,
    "SINGLE_SIDE_AREA_OVERFLOW": 3,
    "CONGESTION_CUTLINE_OVERFLOW": 3,
    "ESCAPE_RING_OVERFLOW": 3,
    "VALIDATION_INCOMPLETE": 4,
    "CANNOT_VERIFY": 4,
    "QUARANTINE_PENDING": 4,
    "ERROR": 4,
    "UNSOUND_TAMPER": 5,
    "EXTERNAL_CONFIRMATION": 6,
}

RECOGNIZED_FINDING_KEYS = (
    "findings",
    "issues",
    "violations",
    "results",
    "tamper_findings",
    "unconnected_items",
    "schematic_parity",
    "incomplete",
    "confirmations_required",
)

NON_WAIVABLE_SOURCE_ARRAYS = {
    "sentinel_summary",
    "tamper_findings",
    "unconnected_items",
    "schematic_parity",
    "violations",
    "incomplete",
    "confirmations_required",
}

# Strict heuristic-only allowlist (P0 Red-Team fix): ONLY explicitly safe heuristic/advisory
# rule IDs may EVER be waived. All tamper, DRC, ERC, fab, VIPPO, parity, and hard EMC/physics
# rules are non-waivable by default regardless of rule/kind field crafting.
WAIVABLE_HEURISTIC_ALLOWLIST = {
    "heur-dec-001",
    "heur-pwr-001",
    "heur-diff-001",
    "heur-gnd-001",
    "heur-silk-001",
    "ts-001",
    "vm-001",
    "pu-001",
    "rs-001",
    "vp-001",
    "tv-001",
    "te-001",
    "cc-002",
    "llm_claim",
    "silk_advisory",
}

NON_WAIVABLE_HARD_RULES = {
    # Hard electrical & parity DRC rules
    "shorting_items",
    "unconnected_items",
    "clearance",
    "tracks_crossing",
    "invalid_outline",
    "copper_edge_clearance",
    "schematic_parity",
    # All sentinel_drc.py oracle/DRU/PRO anti-tamper finding kinds (exact match!)
    "oracle_missing",
    "oracle_in_workspace",
    "oracle_writable",
    "oracle_board_mismatch",
    "oracle_corrupt_json",
    "oracle_schema_invalid",
    "oracle_required_but_unset",
    "pro_sha256_mismatch",
    "pro_rule_missing",
    "pro_rule_relaxed",
    "pro_severity_downgraded",
    "pro_netclass_missing",
    "pro_netclass_rule_missing",
    "pro_netclass_rule_relaxed",
    "pro_netclass_pattern_tampered",
    "dru_missing",
    "dru_deleted",
    "dru_sha256_mismatch",
    "dru_rule_order_changed",
    "dru_rule_missing",
    "dru_rule_deleted",
    "dru_severity_downgraded",
    "dru_condition_tampered",
    "dru_condition_disabled",
    "dru_layer_tampered",
    "dru_constraint_missing",
    "dru_constraint_deleted",
    "dru_constraint_relaxed",
    "exclusions_exceeded",
    # Hard parts_lock / placement / silk / fab / order gate codes (exact match!)
    "footprint_pin_mismatch",
    "footprint_package_span_mismatch",
    "symbol_pin_count_mismatch",
    "symbol_pin_function_mismatch",
    "cap_voltage_derating_insufficient",
    "lossy_cap_dielectric",
    "economic_forbidden_package",
    "invalid_lcsc_format",
    "duplicate_ref",
    "undeclared_vippo_on_smd_pad",
    "undeclared_vippo",
    "double_sided_placement_forbidden",
    "package_pair_spacing_violation",
    "mlcc_edge_flex_crack_risk",
    "mounting_hole_pad_collision",
    "unfilled_zone_gerber",
    "missing_profile_outline_gerber",
    "gbrjob_stackup_mismatch",
    "gbrjob_missing_copper_x2_layers",
    "solder_mask_dam_too_narrow",
    "silk_on_mask_opening",
    "silk_stroke_too_thin",
    "silk_height_below_min",
    "silk_over_component_body",
    "silk_in_keepout_zone",
    "silk_text_overlap",
    "silk_missing_all_labels",
    "bom_cpl_ref_mismatch",
    "bom_populated_ref_mismatch",
    "bom_missing_lcsc_part",
    "duplicate_ref_in_bom",
    "duplicate_ref_in_cpl",
    "cpl_side_mismatch",
    "cpl_invalid_coords_or_rotation",
    "cpl_unknown_side",
    "vippo_unsupported_on_2l",
    "tht_annular_ring_insufficient",
    "pth_annular_ring_insufficient",
    "pth_missing_copper_pad",
    "economic_matrix_or_rule_violation",
    # v5 floorplan / EMC-SI / PDN / 3D Thermal FEM / High-Speed Eye hard rule IDs
    "congestion_cutline_overflow",
    "esd_tvs_bypassed",
    "diff_pair_split_layer",
    "diff_pair_low_coupling",
    "diff_pair_skew",
    "kelvin_sw_projection_overlap",
    "broadside_crosstalk_overlap",
    "sw_node_too_long",
    "missing_stitch_via",
    "avdd_digital_leakage",
    "esd_capacitance_exceeded",
    "pdn_z_target_exceeded",
    "pdn_load_step_droop_exceeded",
    "pdn_load_step_overshoot_exceeded",
    "thermal_3d_source_over_temp",
    "thermal_3d_board_over_temp",
    "eye_height_mask_violation",
    "eye_width_mask_violation",
    "ber_error_violation",
    "nyquist_il_violation",
    "zdiff_tolerance_violation",
    # v6.0 return-path / DC IR / stencil CAM / MCAD 3D / DRC truncation / exact Gerber hard rule IDs
    "return_plane_split_crossing",
    "return_stitch_via_disconnected",
    "missing_adjacent_reference",
    "dc_ir_drop_exceeded",
    "dc_ir_via_overcurrent",
    "dc_ir_open_path",
    "stencil_area_ratio_low",
    "stencil_aspect_ratio_low",
    "stencil_web_too_narrow",
    "stencil_step_keepout_violation",
    "mcad_collision",
    "mcad_containment",
    "mcad_clearance_violation",
    "mcad_access_envelope_violation",
    "mcad_missing_3d_model",
    "drc_enumeration_possibly_truncated",
    "unconverted_gerber_primitives",
    "floating_copper_pour_island",
    "escape_ring_overflow",
}

NON_WAIVABLE_PREFIXES = ("dru_", "pro_", "oracle_")


def _is_waivable_rule(rule_id: str) -> bool:
    """Strict allowlist: ONLY explicitly approved heuristic/advisory rule IDs may be waived."""
    rl = rule_id.strip().lower()
    if not rl:
        return False
    if rl in NON_WAIVABLE_HARD_RULES or any(rl.startswith(p) for p in NON_WAIVABLE_PREFIXES):
        return False
    return rl in WAIVABLE_HEURISTIC_ALLOWLIST


def _is_non_waivable(rule_id: str) -> bool:
    return not _is_waivable_rule(rule_id)


def _is_catchall_regex(pat: str) -> bool:
    s = pat.strip()
    if s in FORBIDDEN_CATCHALL_PATTERNS:
        return True
    try:
        rx = re.compile(s, re.IGNORECASE)
    except re.error:
        return False
    if rx.search("") is not None:
        return True
    canaries = ("__CANARY_REF_999__", "__CANARY_NET_ZZZ__", "X_SENTINEL_1", "98765_PROBE")
    if sum(1 for c in canaries if rx.search(c) is not None) >= 2:
        return True
    return False

HIGH_CONFIDENCE_PHYSICAL_RULES = {
    "ES-002",  # ESD clamp return via distance
    "PM-002",  # Board-edge proximity (MLCC flex crack)
    "shorting_items",
    "unconnected_items",
    "clearance",
    "tracks_crossing",
    "invalid_outline",
    "copper_edge_clearance",
    "schematic_parity",
    "items_not_allowed",
    "stacked-copper",
    "dangling-via",
    "dangling-end",
    "footprint_pin_mismatch",
    "undeclared_vippo",
}

HEURISTIC_QUARANTINE_RULES = {
    "HEUR-DEC-001",
    "HEUR-PWR-001",
    "HEUR-DIFF-001",
    "HEUR-GND-001",
    "TS-001",
    "VM-001",
    "PU-001",
    "RS-001",
    "VP-001",
    "TV-001",
    "TE-001",
    "CC-002",
    "LLM_CLAIM",
}

FORBIDDEN_CATCHALL_PATTERNS = {"", ".*", ".+", "^.*$", "^.+$", "*", "(.*)"}


def _normalize_findings(raw: Any) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Strictly validate and normalize analyzer reports across ALL recognized finding arrays."""
    source_entries: list[tuple[str, Any]] = []
    if isinstance(raw, list):
        source_entries = [("root", e) for e in raw]
    elif isinstance(raw, dict):
        matched_keys = [k for k in RECOGNIZED_FINDING_KEYS if k in raw]
        if "sentinel_fired" in raw and "summary" in raw:
            summary = raw["summary"]
            if raw["sentinel_fired"] is not True or not isinstance(summary, dict):
                return None, "Malformed sentinel DRC summary: expected a fired sentinel and a summary object"
            blocking = ("errors", "unconnected_items", "schematic_parity_errors", "pad_net_mismatches")
            for key in (*blocking, "warnings"):
                if type(summary.get(key)) is not int or summary[key] < 0:
                    return None, f"Malformed sentinel DRC summary: '{key}' must be a nonnegative integer"
            status = raw.get("status")
            if status not in ("PASS", "DESIGN_VIOLATION", "VALIDATION_INCOMPLETE"):
                return None, "Malformed sentinel DRC summary: unrecognized status"
            categories = [key for key in blocking if summary[key]]
            if status == "PASS" and categories:
                return None, "Malformed sentinel DRC summary: PASS with blocking findings"
            if status == "DESIGN_VIOLATION" and not categories:
                if not summary["warnings"]:
                    return None, "Malformed sentinel DRC summary: DESIGN_VIOLATION with zero findings"
                # Sentinel can promote warnings to design violations with --fail-on-warning.
                categories = ["warnings"]
            for key in categories:
                source_entries.append(("sentinel_summary", {
                    "code": key, "severity": "error", "message": f"Sentinel DRC reported {summary[key]} {key}",
                }))
        elif not matched_keys:
            return None, (
                f"Unrecognized report schema: expected list or dict containing one of "
                f"{list(RECOGNIZED_FINDING_KEYS)}, got keys={sorted(raw.keys())}"
            )
        for key in matched_keys:
            arr = raw[key]
            if not isinstance(arr, list):
                return None, f"Schema error: '{key}' must be a JSON array, got {type(arr).__name__}"
            for e in arr:
                source_entries.append((key, e))
    else:
        return None, f"Schema error: report root must be a JSON array or object, got {type(raw).__name__}"

    items: list[dict[str, Any]] = []
    for idx, (src_key, entry) in enumerate(source_entries):
        if not isinstance(entry, dict):
            return None, f"Schema error: finding at index {idx} ({src_key}) must be an object, got {type(entry).__name__}"
        # Prioritize semantic kind/code/rule_id/type BEFORE free-form user DRU 'rule' name!
        candidate_ids = [
            str(entry.get(k) or "").strip()
            for k in ("kind", "code", "rule_id", "type", "rule", "id")
            if str(entry.get(k) or "").strip()
        ]
        rule_id = candidate_ids[0] if candidate_ids else ""
        if not rule_id:
            return None, f"Schema error: finding at index {idx} ({src_key}) missing non-empty kind/code/rule_id/type/rule/id"
        severity = str(
            entry.get("severity")
            or entry.get("level")
            or ("error" if src_key in ("tamper_findings", "violations", "unconnected_items", "schematic_parity") else "warning")
        ).strip().lower()
        target = str(
            entry.get("ref")
            or entry.get("component")
            or entry.get("target")
            or entry.get("net")
            or ""
        ).strip()
        net = str(entry.get("net") or "").strip()
        message = str(entry.get("message") or entry.get("description") or entry.get("detail") or "").strip()
        meta = entry.get("meta")
        if meta is not None and not isinstance(meta, dict):
            return None, f"Schema error: finding at index {idx} has non-object 'meta'"
        items.append(
            {
                "index": idx,
                "source_array": src_key,
                "rule_id": rule_id,
                "all_rule_ids": candidate_ids,
                "severity": severity,
                "target": target,
                "net": net,
                "message": message,
                "meta": meta or {},
                "raw": entry,
            }
        )
    return items, None


def _load_netlist_map(path: Path | None) -> dict[str, set[str]]:
    """Map refdes -> set of connected net names from KiCad XML or JSON netlist."""
    ref_nets: dict[str, set[str]] = {}
    if path is None:
        return ref_nets
    if not path.is_file():
        raise FileNotFoundError(f"Netlist file not found: {path}")
    if path.suffix.lower() == ".json":
        data = json.loads(path.read_text(encoding="utf-8"))
        mapping = data.get("ref_to_nets") if isinstance(data, dict) and "ref_to_nets" in data else data
        if not isinstance(mapping, dict):
            raise ValueError("JSON netlist must map ref -> list of net names")
        for ref, nets in mapping.items():
            if isinstance(nets, list):
                ref_nets[str(ref)] = {str(n) for n in nets}
        return ref_nets
    root = ET.fromstring(path.read_text(encoding="utf-8", errors="replace"))
    for net_el in root.findall(".//nets/net"):
        nname = net_el.attrib.get("name", "")
        for node in net_el.findall("node"):
            ref = node.attrib.get("ref", "")
            if ref and nname:
                ref_nets.setdefault(ref, set()).add(nname)
    return ref_nets


def _validate_waivers(waivers: Any) -> list[dict[str, Any]]:
    tamper: list[dict[str, Any]] = []
    if not isinstance(waivers, list):
        return [
            {
                "kind": "invalid_waiver_container",
                "detail": f"Waivers must be a JSON array, got {type(waivers).__name__}",
            }
        ]
    for i, w in enumerate(waivers):
        if not isinstance(w, dict):
            tamper.append(
                {
                    "kind": "invalid_waiver_entry",
                    "waiver_index": i,
                    "detail": f"Waiver at index {i} must be a JSON object.",
                }
            )
            continue
        rid = str(w.get("rule_id") or "").strip()
        evidence = str(w.get("evidence") or "").strip()
        reason = str(w.get("reason") or "").strip()
        pat = w.get("target_pattern")
        if not rid:
            tamper.append(
                {
                    "kind": "waiver_missing_rule_id",
                    "waiver_index": i,
                    "detail": "Every waiver must specify a non-empty 'rule_id'.",
                }
            )
        if _is_non_waivable(rid):
            tamper.append(
                {
                    "kind": "hard_rule_waiver_forbidden",
                    "waiver_index": i,
                    "rule_id": rid,
                    "detail": f"Hard safety/integrity rule '{rid}' cannot be waived.",
                }
            )
        if not isinstance(pat, str) or _is_catchall_regex(pat):
            tamper.append(
                {
                    "kind": "waiver_missing_or_wildcard_target",
                    "waiver_index": i,
                    "rule_id": rid,
                    "detail": "Every waiver must provide an explicit, non-wildcard 'target_pattern' (no omitted, empty-matching, or catchall regex).",
                }
            )
        else:
            try:
                re.compile(pat.strip(), re.IGNORECASE)
            except re.error as exc:
                tamper.append(
                    {
                        "kind": "waiver_invalid_regex",
                        "waiver_index": i,
                        "rule_id": rid,
                        "detail": f"Invalid regex in target_pattern '{pat}': {exc}",
                    }
                )
        if len(evidence) < 8 or len(reason) < 8:
            tamper.append(
                {
                    "kind": "waiver_missing_evidence",
                    "waiver_index": i,
                    "rule_id": rid,
                    "detail": "Every waiver must include substantive 'reason' and 'evidence' (>=8 chars).",
                }
            )
    return tamper


def _match_waiver(finding: dict[str, Any], waivers: list[dict[str, Any]]) -> dict[str, Any] | None:
    rule_id = finding["rule_id"].strip().lower()
    for w in waivers:
        if str(w.get("rule_id", "")).strip().lower() != rule_id:
            continue
        pat = str(w["target_pattern"]).strip()
        if any(value and re.fullmatch(pat, value, re.IGNORECASE) for value in (finding["target"], finding["net"])):
            return w
    return None


def triage_findings(
    raw_report: Any,
    waivers: Any = None,
    ref_nets: dict[str, set[str]] | None = None,
    datasheet_facts: dict[str, Any] | None = None,
    allow_quarantined: bool = False,
) -> tuple[int, dict[str, Any]]:
    if _has_example_template_flag(raw_report) or _has_example_template_flag(waivers):
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "reason": "EXAMPLE_SPEC_UNMODIFIED",
            "code": "EXAMPLE_SPEC_UNMODIFIED",
            "error": "Unmodified --example-spec template detected ('_example_template': true). Customize for your design and remove '_example_template'.",
        }
    waiver_list = [] if waivers is None else waivers
    tamper = _validate_waivers(waiver_list)
    if tamper:
        return EXIT_UNSOUND_TAMPER, {
            "status": "UNSOUND_TAMPER",
            "tamper_findings": tamper,
        }

    findings, schema_err = _normalize_findings(raw_report)
    if schema_err is not None or findings is None:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "error": schema_err or "Invalid report schema",
        }

    net_map = ref_nets or {}
    ds_facts = datasheet_facts or {}

    confirmed: list[dict[str, Any]] = []
    false_positives: list[dict[str, Any]] = []
    quarantined: list[dict[str, Any]] = []
    tamper_hits: list[dict[str, Any]] = []
    incomplete_hits: list[dict[str, Any]] = []
    confirmation_hits: list[dict[str, Any]] = []

    for f in findings:
        rid = f["rule_id"]
        all_ids = f.get("all_rule_ids") or [rid]
        src_arr = f.get("source_array", "")
        target = f["target"]
        net = f["net"]
        msg = f["message"]
        meta = f["meta"]
        out_entry = {
            "rule_id": rid,
            "source_array": src_arr,
            "severity": f["severity"],
            "target": target,
            "net": net,
            "message": msg,
        }

        # 0. Source-array hard routing: tamper -> exit 5, incomplete -> exit 4, confirmations -> exit 6
        if src_arr == "tamper_findings":
            out_entry["triage_reason"] = "Upstream anti-tamper finding (non-waivable exit 5)."
            tamper_hits.append(out_entry)
            confirmed.append(out_entry)
            continue
        if src_arr == "incomplete":
            out_entry["triage_reason"] = "Upstream validation incomplete item (non-waivable exit 4)."
            incomplete_hits.append(out_entry)
            continue
        if src_arr == "confirmations_required":
            out_entry["triage_reason"] = "Upstream external confirmation pending (non-waivable exit 6)."
            confirmation_hits.append(out_entry)
            continue

        # 1. Strict allowlist + non-waivable source arrays: NEVER waive hard/unknown/parity/violation items!
        if src_arr in NON_WAIVABLE_SOURCE_ARRAYS or any(_is_non_waivable(cid) for cid in all_ids):
            out_entry["triage_reason"] = "Non-waivable hard electrical/integrity/fab/parity rule violation."
            confirmed.append(out_entry)
            continue

        # 2. High-precision generic netlist/geometry disproof rules (for allowlisted heuristics only)
        nets_for_ref = net_map.get(target, set())
        all_nets_text = " ".join(sorted(nets_for_ref | ({net} if net else set())))

        # 2a. Explicit evidenced, targeted waiver check (allowlisted heuristic rules ONLY!)
        w = _match_waiver(f, waiver_list)
        if w is not None:
            out_entry["triage_reason"] = f"Matched evidenced waiver: {w['reason']}"
            out_entry["evidence"] = w["evidence"]
            false_positives.append(out_entry)
            continue

        # 3a. Decoupling heuristic falsely triggered on RC analog-sense/ADC/divider filter caps
        if rid == "HEUR-DEC-001" and nets_for_ref and re.search(
            r"(?:_ADC|_SENSE|_DIV|_FILT|NTC)\b", all_nets_text, re.IGNORECASE
        ):
            out_entry["triage_reason"] = (
                "Verified via netlist: capacitor belongs to an analog sense/ADC/RC filter net, "
                "not a supply bypass rail."
            )
            false_positives.append(out_entry)
            continue

        # 4. High-confidence physical rules -> confirmed (with explicit edge-connector metadata exception)
        if rid in HIGH_CONFIDENCE_PHYSICAL_RULES:
            if rid == "PM-002" and meta.get("is_edge_connector") is True:
                out_entry["triage_reason"] = "Intentional board-edge connector overhang."
                false_positives.append(out_entry)
                continue
            out_entry["triage_reason"] = "High-confidence physical/geometric rule violation."
            confirmed.append(out_entry)
            continue

        # 5. Datasheet-backed confirmation if explicit datasheet citation attached and verified
        if f["raw"].get("datasheet_citation") and ds_facts.get("status") == "VERIFIED":
            out_entry["triage_reason"] = "Grounded in verified datasheet_facts.json citation."
            confirmed.append(out_entry)
            continue

        # 6. Heuristic or unverified LLM claims -> quarantine (requires verification, never silently passes)
        if rid in HEURISTIC_QUARANTINE_RULES or f["severity"] in ("info", "suggestion", "warning"):
            out_entry["triage_reason"] = (
                "Unverified heuristic/LLM claim quarantined; verify against netlist/datasheet/thermal/SPICE "
                "or attach an evidenced targeted waiver before signoff."
            )
            quarantined.append(out_entry)
            continue

        # Default fail-closed for unknown error/critical rules
        out_entry["triage_reason"] = "Error-level finding without disproof; escalated as confirmed."
        confirmed.append(out_entry)

    # Combine triage result with upstream status/exit_code/confirmations (NEVER launder 4/5/6 into 0!)
    if tamper_hits:
        rc = EXIT_UNSOUND_TAMPER
        status = "UNSOUND_TAMPER"
    elif incomplete_hits:
        rc = EXIT_VALIDATION_INCOMPLETE
        status = "VALIDATION_INCOMPLETE"
    elif confirmed:
        rc = EXIT_DESIGN_VIOLATION
        status = "DESIGN_VIOLATION"
    elif quarantined and not allow_quarantined:
        rc = EXIT_VALIDATION_INCOMPLETE
        status = "QUARANTINE_PENDING"
    elif confirmation_hits:
        rc = EXIT_EXTERNAL_CONFIRMATION
        status = "EXTERNAL_CONFIRMATION"
    else:
        rc = EXIT_PASS
        status = "PASS"

    upstream_rc = EXIT_PASS
    if isinstance(raw_report, dict):
        up_status = str(raw_report.get("status") or "").strip().upper()
        if up_status:
            upstream_rc = UPSTREAM_STATUS_RC.get(up_status, EXIT_VALIDATION_INCOMPLETE)
        up_ec = raw_report.get("exit_code")
        if isinstance(up_ec, int) and up_ec in SEVERITY_RANK and SEVERITY_RANK[up_ec] > SEVERITY_RANK[upstream_rc]:
            upstream_rc = up_ec
        if raw_report.get("error") and SEVERITY_RANK[EXIT_VALIDATION_INCOMPLETE] > SEVERITY_RANK[upstream_rc]:
            upstream_rc = EXIT_VALIDATION_INCOMPLETE

    # Propagate stricter upstream status (5 > 1 > 4 > 3 > 6 > 0), while allowing clean triage of heuristic-only DESIGN_VIOLATION
    if upstream_rc in (EXIT_UNSOUND_TAMPER, EXIT_TOOL_MISSING, EXIT_VALIDATION_INCOMPLETE, EXIT_EXTERNAL_CONFIRMATION):
        if SEVERITY_RANK[upstream_rc] > SEVERITY_RANK[rc]:
            rc = upstream_rc
            status = {
                5: "UNSOUND_TAMPER",
                1: "TOOL_MISSING_FAIL_CLOSED",
                4: "VALIDATION_INCOMPLETE",
                6: "EXTERNAL_CONFIRMATION",
            }[rc]

    return rc, {
        "status": status,
        "allow_quarantined": allow_quarantined,
        "upstream_rc": upstream_rc,
        "counts": {
            "total": len(findings),
            "confirmed": len(confirmed),
            "false_positive": len(false_positives),
            "quarantined": len(quarantined),
            "tamper": len(tamper_hits),
            "incomplete": len(incomplete_hits),
            "confirmations_required": len(confirmation_hits),
        },
        "confirmed": confirmed,
        "false_positive": false_positives,
        "quarantined": quarantined,
        "tamper_findings": tamper_hits,
        "incomplete": incomplete_hits,
        "confirmations_required": confirmation_hits,
    }


def run_self_test(out: Path | None = None) -> int:
    # 1. Mixed findings with valid targeted waiver -> confirmed defects (exit 3) and TS-001 quarantined (NOT auto-dismissed!)
    sample_report = {
        "findings": [
            {
                "rule_id": "HEUR-DEC-001",
                "severity": "critical",
                "ref": "C10",
                "net": "VIN_SENSE_ADC",
                "message": "C10 is 62 mm from U1 supply pin",
            },
            {
                "rule_id": "TS-001",
                "severity": "warning",
                "ref": "U2",
                "message": "Estimated Tj=128C using generic datasheet R_thetaJA without PCB copper correction",
                "meta": {"r_theta_ja": 240.0, "pcb_correction": 1.0},
            },
            {
                "rule_id": "VP-001",
                "severity": "warning",
                "ref": "U1",
                "message": "Via-in-pad detected on thermal pad",
            },
            {
                "rule_id": "PM-002",
                "severity": "error",
                "ref": "C2",
                "message": "0603 MLCC 0.45 mm from board edge",
            },
            {
                "rule_id": "ES-002",
                "severity": "error",
                "ref": "D1",
                "message": "ESD clamp GND via 3.2 mm away",
            },
            {
                "rule_id": "LLM_CLAIM",
                "severity": "warning",
                "ref": "U3",
                "message": "Unverified suspicion about comparator hysteresis",
            },
        ]
    }
    good_waivers = [
        {
            "rule_id": "VP-001",
            "target_pattern": r"\bU1\b",
            "reason": "Intentional IPC-4761 Type VII resin-filled copper-capped POFV on 6L fab order",
            "evidence": "fab_notes.txt L4 + POFV process specification",
        }
    ]
    rc_triage, out_triage = triage_findings(
        sample_report,
        waivers=good_waivers,
        ref_nets={"C10": {"VIN_SENSE_ADC", "GND"}},
    )

    # 2. Quarantine-only report MUST fail closed (exit 4) by default
    rc_q_only, out_q_only = triage_findings(
        {"findings": [{"rule_id": "TS-001", "severity": "warning", "ref": "U2", "message": "Generic thermal warning"}]}
    )

    # 3. Clean report (only netlist-disproved false positive) -> exit 0
    rc_clean, out_clean = triage_findings(
        {"findings": [{"rule_id": "HEUR-DEC-001", "severity": "warning", "ref": "C10", "net": "VIN_SENSE_ADC", "message": "Far from rail"}]},
        ref_nets={"C10": {"VIN_SENSE_ADC", "GND"}},
    )

    # 4. Malformed schema (typo key or null array) -> exit 4
    rc_typo, out_typo = triage_findings({"typo_findings": [{"rule_id": "clearance", "ref": "R1"}]})
    rc_null, out_null = triage_findings({"findings": None})

    # 5. Tamper cases: hard-rule waiver (dru_constraint_relaxed), wildcard waiver, missing target_pattern -> exit 5
    rc_tamper_hard, _ = triage_findings(
        {"findings": []},
        waivers=[
            {
                "rule_id": "dru_constraint_relaxed",
                "target_pattern": r"diff_pair",
                "reason": "Want to relax DRU constraint",
                "evidence": "self-authorized",
            }
        ],
    )
    rc_tamper_wild, _ = triage_findings(
        {"findings": []},
        waivers=[
            {
                "rule_id": "VP-001",
                "target_pattern": ".*",
                "reason": "Blanket waiver for everything",
                "evidence": "blanket-check-1234",
            }
        ],
    )
    rc_tamper_nopat, _ = triage_findings(
        {"findings": []},
        waivers=[
            {
                "rule_id": "VP-001",
                "reason": "Missing target_pattern should fail",
                "evidence": "some-evidence-1234",
            }
        ],
    )

    # 6. Red-Team P0 checks: sentinel tamper (kind before rule), canary regex '^', allowlist rejection, upstream 4/6 propagation
    rc_tamper_kind, _ = triage_findings(
        {"tamper_findings": [{"kind": "dru_constraint_relaxed", "rule": "hv_clearance"}]},
    )
    rc_tamper_waive_custom, _ = triage_findings(
        {"findings": []},
        waivers=[
            {
                "rule_id": "hv_clearance",
                "target_pattern": "hv_clearance",
                "reason": "Attempting to waive arbitrary non-allowlisted rule",
                "evidence": "self-authored-1234",
            }
        ],
    )
    rc_tamper_caret, _ = triage_findings(
        {"findings": []},
        waivers=[
            {
                "rule_id": "VP-001",
                "target_pattern": "^",
                "reason": "Tricky empty-matching regex",
                "evidence": "bypass-attempt-1234",
            }
        ],
    )
    rc_up_conf, _ = triage_findings(
        {"status": "EXTERNAL_CONFIRMATION", "violations": [], "confirmations_required": [{"code": "CPL_ROTATION_SIGNOFF_PENDING", "detail": "Needs 3D check"}]}
    )
    rc_up_inc, _ = triage_findings(
        {"status": "VALIDATION_INCOMPLETE", "violations": [], "incomplete": [{"code": "PART_LOCK_UNVERIFIABLE_ENTRY", "ref": "X1"}]}
    )
    unknown_waiver = {**good_waivers[0], "rule_id": "HEUR-UNLISTED"}
    rc_unlisted, _ = triage_findings([{"rule_id": "HEUR-UNLISTED", "ref": "U1"}], waivers=[unknown_waiver])
    normalized_waiver = {**good_waivers[0], "rule_id": " vp-001 "}
    rc_exact, _ = triage_findings([{"rule_id": "VP-001", "ref": "U1"}], waivers=[normalized_waiver])
    rc_description, _ = triage_findings(
        [{"rule_id": "VP-001", "ref": "U11", "description": "Near U1"}], waivers=[normalized_waiver]
    )
    sentinel = {
        "sentinel_fired": True, "status": "DESIGN_VIOLATION",
        "summary": {"errors": 0, "unconnected_items": 2, "schematic_parity_errors": 0,
                    "pad_net_mismatches": 0, "warnings": 0},
    }
    rc_sentinel, _ = triage_findings(sentinel)
    rc_bad_summary, _ = triage_findings({**sentinel, "summary": {**sentinel["summary"], "errors": False}})
    rc_example, out_example = triage_findings(json.loads(EXAMPLE_SPEC))
    rc_jlc_conf_clean, _ = triage_findings(
        {"status": "EXTERNAL_CONFIRMATION", "exit_code": 6, "findings": [], "violations": [], "confirmations_required": [{"code": "CPL_ROTATION_SIGNOFF_PENDING", "detail": "Verify 3D preview"}]}
    )

    fp_refs = {x["target"] for x in out_triage["false_positive"]}
    conf_refs = {x["target"] for x in out_triage["confirmed"]}
    quar_refs = {x["target"] for x in out_triage["quarantined"]}

    ok = (
        rc_triage == EXIT_DESIGN_VIOLATION
        and fp_refs == {"C10", "U1"}
        and conf_refs == {"C2", "D1"}
        and quar_refs == {"U2", "U3"}
        and rc_q_only == EXIT_VALIDATION_INCOMPLETE
        and out_q_only["status"] == "QUARANTINE_PENDING"
        and rc_clean == EXIT_PASS
        and rc_typo == EXIT_VALIDATION_INCOMPLETE
        and rc_null == EXIT_VALIDATION_INCOMPLETE
        and rc_tamper_hard == EXIT_UNSOUND_TAMPER
        and rc_tamper_wild == EXIT_UNSOUND_TAMPER
        and rc_tamper_nopat == EXIT_UNSOUND_TAMPER
        and rc_tamper_kind == EXIT_UNSOUND_TAMPER
        and rc_tamper_waive_custom == EXIT_UNSOUND_TAMPER
        and rc_tamper_caret == EXIT_UNSOUND_TAMPER
        and rc_up_conf == EXIT_EXTERNAL_CONFIRMATION
        and rc_jlc_conf_clean == EXIT_EXTERNAL_CONFIRMATION
        and rc_up_inc == EXIT_VALIDATION_INCOMPLETE
        and rc_unlisted == EXIT_UNSOUND_TAMPER
        and rc_exact == EXIT_PASS
        and rc_description == EXIT_VALIDATION_INCOMPLETE
        and rc_sentinel == EXIT_DESIGN_VIOLATION
        and rc_bad_summary == EXIT_VALIDATION_INCOMPLETE
        and rc_example == EXIT_VALIDATION_INCOMPLETE
        and out_example.get("reason") == "EXAMPLE_SPEC_UNMODIFIED"
    )
    _emit_report(
        {
            "self_test": "PASS" if ok else "FAIL",
            "triage_exit_code": rc_triage,
            "confirmed_refs": sorted(conf_refs),
            "false_positive_refs": sorted(fp_refs),
            "quarantined_refs": sorted(quar_refs),
            "quarantine_only_rc": rc_q_only,
            "clean_rc": rc_clean,
            "typo_schema_rc": rc_typo,
            "null_schema_rc": rc_null,
            "tamper_hard_rule_rc": rc_tamper_hard,
            "tamper_wildcard_rc": rc_tamper_wild,
            "tamper_missing_pattern_rc": rc_tamper_nopat,
            "tamper_kind_over_rule_rc": rc_tamper_kind,
            "tamper_allowlist_reject_rc": rc_tamper_waive_custom,
            "tamper_caret_regex_rc": rc_tamper_caret,
            "upstream_confirmation_rc": rc_up_conf,
            "jlc_confirmation_preserved_rc": rc_jlc_conf_clean,
            "upstream_incomplete_rc": rc_up_inc,
            "unlisted_heuristic_waiver_rc": rc_unlisted,
            "normalized_exact_waiver_rc": rc_exact,
            "description_only_match_rc": rc_description,
            "sentinel_summary_rc": rc_sentinel,
            "malformed_sentinel_summary_rc": rc_bad_summary,
            "example_spec_rejected_rc": rc_example,
        },
        0 if ok else EXIT_VALIDATION_INCOMPLETE,
        out,
    )
    return 0 if ok else EXIT_VALIDATION_INCOMPLETE


def _main_inner() -> int:
    parser = argparse.ArgumentParser(
        description="False-positive triage and quarantine gate for PCB analyzer / LLM review JSON (v6.1)."
    )
    parser.add_argument("--input", type=Path, help="Path to analyzer findings JSON")
    parser.add_argument("--waivers", type=Path, help="Optional evidenced waivers JSON array")
    parser.add_argument("--netlist", type=Path, help="Optional KiCad XML or JSON netlist for role verification")
    parser.add_argument("--datasheet-facts", type=Path, help="Optional datasheet_facts.json from extract_datasheet_facts.py")
    parser.add_argument(
        "--allow-quarantined",
        action="store_true",
        help="Allow non-empty quarantined findings to exit 0 (default: fail closed with exit 4)",
    )
    parser.add_argument("--out", type=Path, help="Optional output path for JSON report (also printed to stdout)")
    parser.add_argument("--example-spec", action="store_true", help="Print a template analyzer input JSON and exit")
    parser.add_argument("--self-test", action="store_true", help="Run built-in triage, schema & tamper self-tests")
    args = parser.parse_args()

    if args.example_spec:
        print(EXAMPLE_SPEC)
        return 0

    if args.self_test:
        return run_self_test(args.out)

    if not args.input:
        parser.error("--input is required unless --self-test is specified")

    try:
        raw_bytes = args.input.read_bytes()
        spec_sha256 = hashlib.sha256(raw_bytes).hexdigest()
        raw = json.loads(raw_bytes.decode("utf-8"))
        waivers: Any = []
        waivers_sha256: str | None = None
        if args.waivers:
            w_bytes = args.waivers.read_bytes()
            waivers_sha256 = hashlib.sha256(w_bytes).hexdigest()
            w_raw = json.loads(w_bytes.decode("utf-8"))
            if isinstance(w_raw, dict):
                if _has_example_template_flag(w_raw):
                    _emit_report(
                        {
                            "status": "VALIDATION_INCOMPLETE",
                            "reason": "EXAMPLE_SPEC_UNMODIFIED",
                            "code": "EXAMPLE_SPEC_UNMODIFIED",
                            "spec_sha256": spec_sha256,
                            "waivers_sha256": waivers_sha256,
                            "error": "Unmodified --example-spec template detected in --waivers ('_example_template': true).",
                        },
                        EXIT_VALIDATION_INCOMPLETE,
                        args.out,
                    )
                    return EXIT_VALIDATION_INCOMPLETE
                if "waivers" not in w_raw:
                    raise ValueError("Waivers JSON object must contain a 'waivers' array")
                waivers = w_raw["waivers"]
            else:
                waivers = w_raw
        ref_nets = _load_netlist_map(args.netlist)
        ds_facts = json.loads(args.datasheet_facts.read_text(encoding="utf-8")) if args.datasheet_facts else {}
    except Exception as exc:
        _emit_report({"status": "VALIDATION_INCOMPLETE", "error": f"Failed to load input: {exc}"}, EXIT_VALIDATION_INCOMPLETE, args.out)
        return EXIT_VALIDATION_INCOMPLETE

    rc, result = triage_findings(
        raw,
        waivers=waivers,
        ref_nets=ref_nets,
        datasheet_facts=ds_facts,
        allow_quarantined=args.allow_quarantined,
    )
    result["spec_sha256"] = spec_sha256
    if waivers_sha256 is not None:
        result["waivers_sha256"] = waivers_sha256
    _emit_report(result, rc, args.out)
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

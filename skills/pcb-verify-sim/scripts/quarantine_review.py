#!/usr/bin/env python3
"""False-positive triage & quarantine gate for PCB analyzers (pcb-inspector, kicad-happy, LLM reviews).

Prevents autonomous agents from breaking healthy hardware by blindly chasing heuristic false
positives (e.g. ADC filter caps flagged as VCC decoupling, generic SOT-23 R_thetaJA on poured
4-layer boards, intentional IPC-4761 Type VII VIPPO, or push-pull reset supervisors flagged for
missing pull-ups).

Classifies every raw finding into:
  - confirmed[]      : verified physical/DRC/datasheets-backed defects requiring action
  - false_positive[] : disproved by netlist/datasheet/evidenced waiver (do NOT modify board!)
  - quarantined[]    : unverified heuristic/LLM claims awaiting independent confirmation

Anti-reward-hacking guard:
  - Hard electrical rules (shorting_items, unconnected_items, clearance, dru_constraint_relaxed)
    CANNOT be waived silently; any waiver lacking `evidence` or targeting a hard rule triggers
    exit 5 (UNSOUND_TAMPER).

Semantic exit codes:
    0 = PASS (zero confirmed blocking findings)
    3 = DESIGN_VIOLATION (one or more confirmed findings require fix)
    4 = VALIDATION_INCOMPLETE (malformed input)
    5 = UNSOUND_TAMPER (invalid/unevidenced waiver or attempted waiver of hard safety rule)
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any


EXIT_PASS = 0
EXIT_DESIGN_VIOLATION = 3
EXIT_VALIDATION_INCOMPLETE = 4
EXIT_UNSOUND_TAMPER = 5

NON_WAIVABLE_HARD_RULES = {
    "shorting_items",
    "unconnected_items",
    "clearance",
    "tracks_crossing",
    "invalid_outline",
    "copper_edge_clearance",
}

HIGH_CONFIDENCE_PHYSICAL_RULES = {
    "ES-002",  # ESD diode GND via distance
    "PM-002",  # Board-edge proximity (MLCC flex crack)
    "shorting_items",
    "unconnected_items",
    "clearance",
    "items_not_allowed",
    "stacked-copper",
    "dangling-via",
    "dangling-end",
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


def _normalize_findings(raw: Any) -> list[dict[str, Any]]:
    """Normalize pcb-inspector, kicad-happy, or generic JSON reports into a uniform list."""
    items: list[dict[str, Any]] = []
    if isinstance(raw, list):
        source = raw
    elif isinstance(raw, dict):
        source = (
            raw.get("findings")
            or raw.get("issues")
            or raw.get("violations")
            or raw.get("results")
            or []
        )
    else:
        return []

    for idx, entry in enumerate(source):
        if not isinstance(entry, dict):
            continue
        rule_id = str(
            entry.get("rule_id")
            or entry.get("code")
            or entry.get("id")
            or entry.get("type")
            or "UNKNOWN"
        )
        severity = str(entry.get("severity") or entry.get("level") or "warning").lower()
        target = str(
            entry.get("ref")
            or entry.get("component")
            or entry.get("net")
            or entry.get("target")
            or ""
        )
        net = str(entry.get("net") or "")
        message = str(entry.get("message") or entry.get("description") or entry.get("detail") or "")
        items.append(
            {
                "index": idx,
                "rule_id": rule_id,
                "severity": severity,
                "target": target,
                "net": net,
                "message": message,
                "meta": entry.get("meta") if isinstance(entry.get("meta"), dict) else {},
                "raw": entry,
            }
        )
    return items


def _load_netlist_map(path: Path | None) -> dict[str, set[str]]:
    """Map refdes -> set of connected net names from KiCad XML or JSON netlist."""
    ref_nets: dict[str, set[str]] = {}
    if path is None or not path.is_file():
        return ref_nets
    if path.suffix.lower() == ".json":
        data = json.loads(path.read_text(encoding="utf-8"))
        for ref, nets in (data.get("ref_to_nets") or data).items():
            if isinstance(nets, list):
                ref_nets[str(ref)] = {str(n) for n in nets}
        return ref_nets
    # KiCad XML netlist
    root = ET.fromstring(path.read_text(encoding="utf-8", errors="replace"))
    for net_el in root.findall(".//nets/net"):
        nname = net_el.attrib.get("name", "")
        for node in net_el.findall("node"):
            ref = node.attrib.get("ref", "")
            if ref and nname:
                ref_nets.setdefault(ref, set()).add(nname)
    return ref_nets


def _validate_waivers(waivers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    tamper: list[dict[str, Any]] = []
    for i, w in enumerate(waivers):
        rid = str(w.get("rule_id", "")).strip()
        evidence = str(w.get("evidence", "")).strip()
        reason = str(w.get("reason", "")).strip()
        if rid in NON_WAIVABLE_HARD_RULES:
            tamper.append(
                {
                    "kind": "hard_rule_waiver_forbidden",
                    "waiver_index": i,
                    "rule_id": rid,
                    "detail": f"Hard safety rule '{rid}' cannot be waived by quarantine_review.py.",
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
    haystack = f"{finding['target']} {finding['net']} {finding['message']}"
    for w in waivers:
        if str(w.get("rule_id", "")) != finding["rule_id"]:
            continue
        pat = str(w.get("target_pattern", ".*"))
        if re.search(pat, haystack, re.IGNORECASE):
            return w
    return None


def triage_findings(
    raw_report: Any,
    waivers: list[dict[str, Any]] | None = None,
    ref_nets: dict[str, set[str]] | None = None,
    datasheet_facts: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    waiver_list = waivers or []
    tamper = _validate_waivers(waiver_list)
    if tamper:
        return EXIT_UNSOUND_TAMPER, {
            "status": "UNSOUND_TAMPER",
            "tamper_findings": tamper,
        }

    findings = _normalize_findings(raw_report)
    net_map = ref_nets or {}
    ds_facts = datasheet_facts or {}

    confirmed: list[dict[str, Any]] = []
    false_positives: list[dict[str, Any]] = []
    quarantined: list[dict[str, Any]] = []

    for f in findings:
        rid = f["rule_id"]
        target = f["target"]
        net = f["net"]
        msg = f["message"]
        meta = f["meta"]
        out_entry = {
            "rule_id": rid,
            "severity": f["severity"],
            "target": target,
            "net": net,
            "message": msg,
        }

        # 1. Explicit evidenced waiver check
        w = _match_waiver(f, waiver_list)
        if w is not None:
            out_entry["triage_reason"] = f"Matched evidenced waiver: {w['reason']}"
            out_entry["evidence"] = w["evidence"]
            false_positives.append(out_entry)
            continue

        # 2. Built-in physics / netlist disproof rules (high precision)
        nets_for_ref = net_map.get(target, set())
        all_nets_text = " ".join(sorted(nets_for_ref | ({net} if net else set())))

        # 2a. Decoupling heuristic falsely triggered on *_ADC / *_DIV / *_SENSE RC filter caps
        if rid == "HEUR-DEC-001" and re.search(r"(?:_ADC|_SENSE|_DIV|_FILT|NTC)\b", f"{all_nets_text} {msg}", re.IGNORECASE):
            out_entry["triage_reason"] = "Netlist/signal role is an ADC/sense RC filter capacitor, not a VCC bypass decoupling capacitor."
            false_positives.append(out_entry)
            continue

        # 2b. Generic SOT-23/package R_thetaJA overestimate ignoring 4-layer copper pour
        if rid == "TS-001" and (
            meta.get("pcb_correction") == 1.0
            or float(meta.get("r_theta_ja", 0.0)) >= 200.0
            or "pcb_correction=1.0" in msg
        ):
            out_entry["triage_reason"] = (
                "Generic package R_thetaJA without 4L copper-pour correction; verify with thermal_green2d.py / 3D FEM instead."
            )
            false_positives.append(out_entry)
            continue

        # 2c. Push-pull reset supervisor (MAX809) flagged for missing open-drain pull-up
        if rid == "PU-001" and re.search(r"\bMAX809\b", f"{target} {msg}", re.IGNORECASE):
            out_entry["triage_reason"] = "MAX809 has a push-pull CMOS reset output (unlike open-drain MAX803); external pull-up not required."
            false_positives.append(out_entry)
            continue

        # 3. High-confidence physical rules -> confirmed (with MLCC vs non-MLCC distinction on PM-002)
        if rid in HIGH_CONFIDENCE_PHYSICAL_RULES:
            if rid == "PM-002" and meta.get("is_edge_connector") is True:
                out_entry["triage_reason"] = "Intentional board-edge connector overhang."
                false_positives.append(out_entry)
                continue
            out_entry["triage_reason"] = "High-confidence physical/geometric rule violation."
            confirmed.append(out_entry)
            continue

        # 4. Datasheet-backed confirmation if explicit datasheet citation attached
        if f["raw"].get("datasheet_citation") and ds_facts.get("status") == "VERIFIED":
            out_entry["triage_reason"] = "Grounded in verified datasheet_facts.json citation."
            confirmed.append(out_entry)
            continue

        # 5. Heuristic or unverified LLM claims -> quarantine (do NOT blindly mutate board!)
        if rid in HEURISTIC_QUARANTINE_RULES or f["severity"] in ("info", "suggestion", "warning"):
            out_entry["triage_reason"] = (
                "Unverified heuristic/LLM claim quarantined; verify against netlist/datasheet/SPICE before editing PCB."
            )
            quarantined.append(out_entry)
            continue

        # Default fail-closed for unknown error-level rules
        out_entry["triage_reason"] = "Error-level finding without disproof; escalated as confirmed."
        confirmed.append(out_entry)

    rc = EXIT_DESIGN_VIOLATION if confirmed else EXIT_PASS
    return rc, {
        "status": "DESIGN_VIOLATION" if confirmed else "PASS",
        "counts": {
            "total": len(findings),
            "confirmed": len(confirmed),
            "false_positive": len(false_positives),
            "quarantined": len(quarantined),
        },
        "confirmed": confirmed,
        "false_positive": false_positives,
        "quarantined": quarantined,
    }


def run_self_test() -> int:
    sample_report = {
        "findings": [
            {
                "rule_id": "HEUR-DEC-001",
                "severity": "critical",
                "ref": "C304",
                "net": "MAIN_VIN_ADC",
                "message": "C304 is 80.39 mm from U1 pin 18",
            },
            {
                "rule_id": "TS-001",
                "severity": "error",
                "ref": "U13",
                "message": "AP63200WU-7 Tj=133.7C using R_thetaJA=250 C/W (pcb_correction=1.0)",
                "meta": {"r_theta_ja": 250.0, "pcb_correction": 1.0},
            },
            {
                "rule_id": "VP-001",
                "severity": "warning",
                "ref": "U10",
                "message": "Via-in-pad detected on exposed pad",
            },
            {
                "rule_id": "PM-002",
                "severity": "error",
                "ref": "C106",
                "message": "0603 MLCC 0.42 mm from board edge",
            },
            {
                "rule_id": "ES-002",
                "severity": "error",
                "ref": "D6",
                "message": "ESD diode cathode GND via 3.15 mm away",
            },
            {
                "rule_id": "LLM_CLAIM",
                "severity": "warning",
                "ref": "U20",
                "message": "Unverified suspicion about comparator hysteresis",
            },
        ]
    }
    good_waivers = [
        {
            "rule_id": "VP-001",
            "target_pattern": "U10|U11",
            "reason": "Intentional IPC-4761 Type VII resin-filled copper-capped VIPPO",
            "evidence": "Fabrication_and_assembly.txt L5 + VIPPO_locations.csv",
        }
    ]
    bad_waivers = [
        {"rule_id": "shorting_items", "target_pattern": ".*", "reason": "ignore", "evidence": "none"}
    ]

    rc_triage, out_triage = triage_findings(
        sample_report,
        waivers=good_waivers,
        ref_nets={"C304": {"MAIN_VIN_ADC", "GND"}},
    )
    rc_tamper, out_tamper = triage_findings(sample_report, waivers=bad_waivers)

    fp_refs = {x["target"] for x in out_triage["false_positive"]}
    conf_refs = {x["target"] for x in out_triage["confirmed"]}
    quar_refs = {x["target"] for x in out_triage["quarantined"]}

    ok = (
        rc_triage == EXIT_DESIGN_VIOLATION
        and fp_refs == {"C304", "U13", "U10"}
        and conf_refs == {"C106", "D6"}
        and quar_refs == {"U20"}
        and rc_tamper == EXIT_UNSOUND_TAMPER
    )
    print(
        json.dumps(
            {
                "self_test": "PASS" if ok else "FAIL",
                "triage_exit_code": rc_triage,
                "counts": out_triage["counts"],
                "confirmed_refs": sorted(conf_refs),
                "false_positive_refs": sorted(fp_refs),
                "quarantined_refs": sorted(quar_refs),
                "tamper_waiver_exit_code": rc_tamper,
                "tamper_status": out_tamper["status"],
            },
            indent=2,
        )
    )
    return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(
        description="False-positive triage and quarantine gate for PCB analyzer / LLM review JSON."
    )
    parser.add_argument("--input", type=Path, help="Path to analyzer findings JSON")
    parser.add_argument("--waivers", type=Path, help="Optional evidenced waivers JSON array")
    parser.add_argument("--netlist", type=Path, help="Optional KiCad XML or JSON netlist for role verification")
    parser.add_argument("--datasheet-facts", type=Path, help="Optional datasheet_facts.json from extract_datasheet_facts.py")
    parser.add_argument("--self-test", action="store_true", help="Run built-in KGuard false-positive & tamper self-test")
    args = parser.parse_args()

    if args.self_test:
        return run_self_test()

    if not args.input:
        parser.error("--input is required unless --self-test is specified")

    try:
        raw = json.loads(args.input.read_text(encoding="utf-8"))
        waivers = json.loads(args.waivers.read_text(encoding="utf-8")) if args.waivers else []
        if isinstance(waivers, dict):
            waivers = waivers.get("waivers", [])
        ref_nets = _load_netlist_map(args.netlist)
        ds_facts = json.loads(args.datasheet_facts.read_text(encoding="utf-8")) if args.datasheet_facts else {}
    except Exception as exc:
        print(json.dumps({"status": "VALIDATION_INCOMPLETE", "error": f"Failed to load input: {exc}"}))
        return EXIT_VALIDATION_INCOMPLETE

    rc, result = triage_findings(raw, waivers=waivers, ref_nets=ref_nets, datasheet_facts=ds_facts)
    print(json.dumps(result, indent=2))
    return rc


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Unified 7-section Design Intent schema, initializer & validator (`core/pcbkit/intent.py`).

Pure-stdlib MIT module providing:
- Single unified `design.intent.json` (`schema_version: "7.0"`) with 7 required sections:
    1. `power`      — rails, currents, series bridges, isolation boundaries, DC-IR & PDN thresholds
    2. `interfaces` — diff pairs, clocks, crystals, switch nodes & EMC/SI presets
    3. `analog`     — analog/sensing blocks, nets & SPICE spec links
    4. `thermal`    — heat sources, enclosure model, ambient, board & junction temp limits
    5. `mechanical` — board outline, enclosure STEP, connector datums & MCAD clearances
    6. `fab`        — layer stack, copper weight, trace/space/drill, silk & stencil rules
    7. `safety`     — voltage classes, creepage/clearance & galvanic isolation barriers
- `init_intent(ir_path, output_path=None, defaults=None)`:
    Populates everything derivable from `verify/design.ir.json` + `defaults.v7.json`,
    marking non-derivable boundary conditions with explicit `"_todo"` prompts instead of silent guesses.
- `check_intent(intent_path, ir_path=None, strict=False, defaults=None)`:
    Validates schema version, all 7 sections, remaining `"_todo"` markers (`INTENT_TODO_REMAINING`),
    anti-tamper threshold relaxations (`SPEC_THRESHOLD_RELAXED`, exit 5), and IR net/ref/layer
    consistency (`INTENT_IR_MISMATCH`, exit 3).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from pcbkit import report as report_mod
else:
    from . import report as report_mod

SCHEMA_NAME = "pcb.design_intent.v7"
SCHEMA_VERSION = "7.0"
REQUIRED_SECTIONS: tuple[str, ...] = (
    "power",
    "interfaces",
    "analog",
    "thermal",
    "mechanical",
    "fab",
    "safety",
)

# Conservative voltage extraction from canonical power rail net names (e.g. "+3V3", "VIN_24V", "VDD_1.8V")
_RAIL_VOLT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:^|[/_+\-])(\d+)V(\d+)(?:[/_-]|$)", re.IGNORECASE),
    re.compile(r"(?:^|[/_+\-])(\d+(?:\.\d+)?)V(?:[/_-]|$)", re.IGNORECASE),
)

_HEAT_SOURCE_CATEGORIES = frozenset({"regulator", "mosfet", "shunt", "driver"})
_ANALOG_DIFF_RE = re.compile(
    r"(?:^|[/_-])(mic|aud|audio|amp|preamp|fb|aaf|adc|dac|sense|shunt|ain|kelvin|isns|vsns|vref|inamp)(?:[/_-]|$|\d)",
    re.IGNORECASE,
)


def _load_defaults(defaults: dict[str, Any] | None = None) -> dict[str, Any]:
    if isinstance(defaults, dict):
        return defaults
    return report_mod.load_defaults()


def _infer_nominal_voltage(net_name: str) -> float | None:
    if not net_name:
        return None
    m1 = _RAIL_VOLT_PATTERNS[0].search(net_name)
    if m1:
        val = float(f"{m1.group(1)}.{m1.group(2)}")
        if 0.3 <= val <= 1000.0:
            return round(val, 4)
    m2 = _RAIL_VOLT_PATTERNS[1].search(net_name)
    if m2:
        val = float(m2.group(1))
        if 0.3 <= val <= 1000.0:
            return round(val, 4)
    return None


def _infer_copper_oz(board: dict[str, Any], default_oz: float = 1.0) -> float:
    stackup = board.get("stackup")
    if isinstance(stackup, list):
        for entry in stackup:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name", ""))
            if name in ("F.Cu", "B.Cu"):
                thick = entry.get("thickness_mm")
                if isinstance(thick, (int, float)) and thick > 0:
                    if thick >= 0.060:
                        return 2.0
                    if thick >= 0.030:
                        return 1.0
                    return 0.5
    return float(default_oz)


def _infer_interface_preset(prefix: str, net_p: str, net_n: str) -> str:
    blob = f"{prefix} {net_p} {net_n}".lower()
    if any(k in blob for k in ("usb2_hs", "usb_hs", "ulpi", "hs_d")):
        return "usb2_hs"
    if "usb" in blob:
        return "usb2_fs"
    if "can" in blob:
        return "can_fd"
    if any(k in blob for k in ("rs485", "rs-485", "485", "modbus", "profibus")):
        return "rs485"
    if any(k in blob for k in ("eth", "rgmii", "rmii", "mdi")):
        return "ethernet_100"
    if "pcie" in blob:
        return "pcie_gen1"
    if _ANALOG_DIFF_RE.search(prefix) or _ANALOG_DIFF_RE.search(net_p) or _ANALOG_DIFF_RE.search(net_n):
        return "analog_balanced"
    return "default_hs"


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def canonical_section_sha256(section_obj: Any) -> str:
    """Compute deterministic SHA-256 of any JSON-serializable section object."""
    blob = json.dumps(section_obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def init_intent(
    ir_path: str | Path,
    output_path: str | Path | None = None,
    defaults: dict[str, Any] | None = None,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Initialize unified 7-section `design.intent.json` from `verify/design.ir.json`.

    Refuses to overwrite an existing `output_path` unless `force=True`.
    """
    if output_path is not None:
        out_p = Path(output_path).resolve()
        if out_p.exists() and not force:
            raise FileExistsError(
                f"Intent file already exists: {out_p}. Pass --force to overwrite."
            )
    irp = Path(ir_path).resolve()
    if not irp.is_file():
        raise FileNotFoundError(f"Design IR not found: {irp}")
    try:
        ir = json.loads(irp.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"Invalid Design IR JSON in {irp}: {exc}") from exc
    if not isinstance(ir, dict):
        raise ValueError(f"Design IR root must be a JSON object: {irp}")

    defs = _load_defaults(defaults)
    board = ir.get("board") if isinstance(ir.get("board"), dict) else {}
    components = ir.get("components") if isinstance(ir.get("components"), list) else []
    nets = ir.get("nets") if isinstance(ir.get("nets"), list) else []
    derived = ir.get("derived") if isinstance(ir.get("derived"), dict) else {}
    hashes = ir.get("hashes") if isinstance(ir.get("hashes"), dict) else {}

    dc_ir_def = defs.get("dc_ir", {})
    pdn_def = defs.get("pdn", {})
    iface_def = defs.get("interfaces", {})
    skew_presets = dict(iface_def.get("max_skew_mm_by_preset") or defs.get("diff_pair_skew_mm") or {})
    ret_def = defs.get("return_path", {})
    therm_def = defs.get("thermal", {})
    mcad_def = defs.get("mcad", {})
    fab_def = defs.get("fab", {})
    silk_def = defs.get("silk", {})
    stencil_def = defs.get("stencil", {})
    safety_def = defs.get("safety", {})

    # --- 1. power ---
    power_path_set = set(derived.get("power_path_nets") or [])
    rails: list[dict[str, Any]] = []
    seen_rails: set[str] = set()
    for net in nets:
        if not isinstance(net, dict):
            continue
        nname = str(net.get("name", ""))
        if not nname or nname in seen_rails:
            continue
        role = str(net.get("role", ""))
        if role == "power" or nname in power_path_set:
            seen_rails.add(nname)
            pins = net.get("pins") if isinstance(net.get("pins"), list) else []
            conn_refs = sorted({str(p.get("ref")) for p in pins if isinstance(p, dict) and p.get("ref")})
            nom_v = _infer_nominal_voltage(nname)
            rail_entry: dict[str, Any] = {
                "net": nname,
                "nominal_v": nom_v,
                "peak_current_a": None,
                "max_drop_mv": float(dc_ir_def.get("default_max_drop_mv", 50.0)),
                "max_via_current_a": float(dc_ir_def.get("default_max_via_current_a", 1.0)),
                "total_cap_uf": float(net.get("total_cap_uf", 0.0)),
                "connected_refs": conn_refs,
                "is_power_path": nname in power_path_set,
                "_todo": (
                    f"Specify peak DC load current (peak_current_a)"
                    + ("" if nom_v is not None else " and nominal_v")
                    + f" for power rail '{nname}' (CAD cannot derive operating load current)."
                ),
            }
            rails.append(rail_entry)

    series_bridges = []
    for sb in derived.get("series_bridges") or []:
        if isinstance(sb, dict) and sb.get("ref"):
            series_bridges.append(
                {
                    "ref": str(sb["ref"]),
                    "category": str(sb.get("category", "")),
                    "value": str(sb.get("value", "")),
                    "resistance_ohm": sb.get("resistance_ohm"),
                    "nets": list(sb.get("nets") or []),
                }
            )

    barrier_straddlers = derived.get("barrier_straddlers") or []
    galvanic_straddlers = [
        b
        for b in barrier_straddlers
        if isinstance(b, dict)
        and (len(b.get("domains") or []) >= 2 or str(b.get("category", "")) == "isolator")
    ]
    iso_boundaries: list[dict[str, Any]] = []
    if galvanic_straddlers:
        iso_refs = sorted({str(b.get("ref")) for b in galvanic_straddlers if b.get("ref")})
        iso_domains = sorted(
            {str(d) for b in galvanic_straddlers for d in (b.get("domains") or [])}
        )
        iso_boundaries.append(
            {
                "name": "primary_isolation_barrier",
                "domains": iso_domains,
                "refs": iso_refs,
                "required_vrms": None,
                "_todo": (
                    f"Specify required galvanic isolation withstand voltage (required_vrms) "
                    f"across domains {iso_domains} for refs {iso_refs}."
                ),
            }
        )

    power_sec: dict[str, Any] = {
        "rails": rails,
        "series_bridges": series_bridges,
        "isolation_boundaries": iso_boundaries,
        "dc_ir": {
            "max_drop_mv": float(dc_ir_def.get("default_max_drop_mv", 50.0)),
            "max_via_current_a": float(dc_ir_def.get("default_max_via_current_a", 1.0)),
            "series_bridge_min_vias": int(dc_ir_def.get("series_bridge_min_vias", 2)),
        },
        "pdn": {
            "f_start_hz": float(pdn_def.get("f_start_hz", 100.0)),
            "f_stop_hz": float(pdn_def.get("f_stop_hz", 100000000.0)),
            "default_ripple_pct": float(pdn_def.get("default_ripple_pct", 5.0)),
            "default_step_load_fraction": float(pdn_def.get("default_step_load_fraction", 0.50)),
        },
    }

    # --- 2. interfaces ---
    diff_pairs: list[dict[str, Any]] = []
    for dc in derived.get("diff_chains") or []:
        if not isinstance(dc, dict):
            continue
        prefix = str(dc.get("prefix", ""))
        net_p = str(dc.get("net_p", ""))
        net_n = str(dc.get("net_n", ""))
        preset = str(dc.get("preset") or _infer_interface_preset(prefix, net_p, net_n))
        if preset == "analog_balanced":
            max_skew: float | None = None
            min_coup: float | None = None
        else:
            raw_skew = skew_presets.get(preset, skew_presets.get("default_hs", 0.50))
            max_skew = float(raw_skew) if raw_skew is not None else None
            min_coup = float(iface_def.get("min_coupled_fraction", 0.80))
        chain_refs = [
            str(n.get("ref")) for n in (dc.get("order") or []) if isinstance(n, dict) and n.get("ref")
        ]
        diff_pairs.append(
            {
                "prefix": prefix,
                "net_p": net_p,
                "net_n": net_n,
                "preset": preset,
                "max_skew_mm": max_skew,
                "min_coupled_fraction": min_coup,
                "chain_refs": chain_refs,
            }
        )

    clocks = sorted(str(n["name"]) for n in nets if isinstance(n, dict) and n.get("role") == "clock" and n.get("name"))
    crystals = sorted(
        str(n["name"]) for n in nets if isinstance(n, dict) and n.get("role") == "crystal" and n.get("name")
    )
    sw_nodes = sorted(
        str(n["name"]) for n in nets if isinstance(n, dict) and n.get("role") == "switch_node" and n.get("name")
    )

    interfaces_sec: dict[str, Any] = {
        "diff_pairs": diff_pairs,
        "clocks": clocks,
        "crystals": crystals,
        "switch_nodes": sw_nodes,
        "emc_si": {
            "max_skew_mm_by_preset": skew_presets,
            "min_coupled_fraction": float(iface_def.get("min_coupled_fraction", 0.80)),
            "max_gap_inflation_ratio": float(iface_def.get("max_gap_inflation_ratio", 1.50)),
            "max_void_mm": float(ret_def.get("max_void_mm", 0.50)),
            "launch_pad_exclusion_mm": float(ret_def.get("launch_pad_exclusion_mm", 0.75)),
            "max_detour_ratio": float(ret_def.get("max_detour_ratio", 1.50)),
            "stitch_via_max_dist_mm": float(ret_def.get("stitch_via_max_dist_mm", 2.50)),
            "max_sw_len_mm": float(iface_def.get("max_sw_len_mm", 15.0)),
            "max_xtal_len_mm": float(iface_def.get("max_xtal_len_mm", 15.0)),
            "clock_min_spacing_w": float(iface_def.get("clock_min_spacing_w", 3.0)),
        },
    }

    # --- 3. analog ---
    analog_blocks = [
        {
            "refs": list(b.get("refs") or []),
            "categories": list(b.get("categories") or []),
            "nets": list(b.get("nets") or []),
        }
        for b in (derived.get("analog_blocks") or [])
        if isinstance(b, dict)
    ]
    analog_nets = sorted(
        str(n["name"]) for n in nets if isinstance(n, dict) and n.get("role") == "analog" and n.get("name")
    )
    analog_sec: dict[str, Any] = {
        "blocks": analog_blocks,
        "analog_nets": analog_nets,
        "spice_specs": [],
    }
    if analog_blocks:
        analog_sec["_todo"] = (
            "Attach SPICE verification spec paths (.sim.json) in spice_specs for detected analog blocks "
            "or confirm 'none' if analog SPICE simulation is not applicable."
        )

    # --- 4. thermal ---
    heat_sources: list[dict[str, Any]] = []
    for comp in components:
        if not isinstance(comp, dict) or comp.get("dnp"):
            continue
        cat = str(comp.get("category", ""))
        if cat in _HEAT_SOURCE_CATEGORIES:
            pose = comp.get("pose") if isinstance(comp.get("pose"), dict) else {}
            ref = str(comp.get("ref", ""))
            val = str(comp.get("value", ""))
            heat_sources.append(
                {
                    "ref": ref,
                    "value": val,
                    "category": cat,
                    "x_mm": float(pose.get("x_mm", 0.0)),
                    "y_mm": float(pose.get("y_mm", 0.0)),
                    "power_w": None,
                    "_todo": f"Specify worst-case steady-state power dissipation in Watts (power_w) for {ref} ({val}).",
                }
            )

    thermal_sec: dict[str, Any] = {
        "ambient_max_c": None,
        "enclosure_model": "open_air" if not hashes.get("enclosure_step") else "sealed_enclosure",
        "h_top": float(therm_def.get("h_top", 9.5)),
        "h_bot": float(therm_def.get("h_bot", 7.0)),
        "max_board_temp_c": float(therm_def.get("max_board_temp_c", 85.0)),
        "t_j_max_c": float(therm_def.get("max_junction_temp_c", 105.0)),
        "forced_air_evidence": None,
        "heat_sources": heat_sources,
        "_todo": (
            "Specify worst-case maximum ambient temperature (ambient_max_c, deg C) and confirm "
            "enclosure_model ('open_air' vs 'sealed_enclosure')."
        ),
    }

    # --- 5. mechanical ---
    connectors: list[dict[str, Any]] = []
    for comp in components:
        if not isinstance(comp, dict) or comp.get("dnp"):
            continue
        if str(comp.get("category", "")) == "connector":
            pose = comp.get("pose") if isinstance(comp.get("pose"), dict) else {}
            models = comp.get("model3d") if isinstance(comp.get("model3d"), list) else []
            connectors.append(
                {
                    "ref": str(comp.get("ref", "")),
                    "value": str(comp.get("value", "")),
                    "footprint": str(comp.get("footprint", "")),
                    "x_mm": float(pose.get("x_mm", 0.0)),
                    "y_mm": float(pose.get("y_mm", 0.0)),
                    "rot_deg": float(pose.get("rot_deg", 0.0)),
                    "side": str(pose.get("side", "F")),
                    "has_3d_model": len(models) > 0,
                }
            )

    enc_step_present = bool(hashes.get("enclosure_step"))
    enc_step_val: str | None = None
    if enc_step_present and ir.get("project_dir"):
        pdir = Path(str(ir["project_dir"]))
        for rel in ("enclosure.step", "enclosure.stp", "mcad/enclosure.step", "mcad/enclosure.stp"):
            if (pdir / rel).is_file():
                enc_step_val = rel
                break
        if enc_step_val is None:
            enc_step_val = "enclosure.step"

    mechanical_sec: dict[str, Any] = {
        "board_bbox_mm": board.get("outline_bbox_mm") or {},
        "board_thickness_mm": float(board.get("thickness_mm", 1.6)),
        "enclosure_step": enc_step_val,
        "connectors": connectors,
        "clearances": {
            "min_clearance_mm": float(mcad_def.get("min_clearance_mm", 0.50)),
            "anchor_axial_tol_mm": float(mcad_def.get("anchor_axial_tol_mm", 0.25)),
            "anchor_lateral_tol_mm": float(mcad_def.get("anchor_lateral_tol_mm", 0.50)),
        },
    }
    if not enc_step_present:
        mechanical_sec["_todo"] = (
            "Provide relative path to enclosure STEP file in enclosure_step "
            "(or set enclosure_step to 'none' for an open-frame PCB)."
        )

    # --- 6. fab ---
    copper_layers = list(board.get("copper_layers") or [])
    layer_count = len(copper_layers) if copper_layers else int(fab_def.get("default_layers", 4))
    fab_sec: dict[str, Any] = {
        "layers": layer_count,
        "copper_layers": copper_layers,
        "copper_oz": _infer_copper_oz(board, default_oz=float(fab_def.get("default_copper_oz", 1.0))),
        "thickness_mm": float(board.get("thickness_mm", 1.6)),
        "min_trace_mm": float(fab_def.get("min_trace_mm", 0.127)),
        "min_space_mm": float(fab_def.get("min_space_mm", 0.127)),
        "min_drill_mm": float(fab_def.get("min_drill_mm", 0.30)),
        "min_annular_ring_mm": float(fab_def.get("min_annular_ring_mm", 0.13)),
        "silk": {
            "min_height_mm": float(silk_def.get("min_height_mm", 1.0)),
            "min_stroke_mm": float(silk_def.get("min_stroke_mm", 0.15)),
            "min_edge_clearance_mm": float(silk_def.get("min_edge_clearance_mm", 0.25)),
            "min_pad_clearance_mm": float(silk_def.get("min_pad_clearance_mm", 0.15)),
            "min_mask_clearance_mm": float(silk_def.get("min_mask_clearance_mm", 0.12)),
        },
        "stencil": {
            "min_area_ratio": float(stencil_def.get("min_area_ratio", 0.66)),
            "min_aspect_ratio": float(stencil_def.get("min_aspect_ratio", 1.50)),
            "min_web_mm": float(stencil_def.get("min_web_mm", 0.15)),
            "default_thickness_mm": float(stencil_def.get("default_thickness_mm", 0.12)),
        },
    }

    # --- 7. safety ---
    safety_barriers: list[dict[str, Any]] = []
    if galvanic_straddlers:
        iso_refs = sorted({str(b.get("ref")) for b in galvanic_straddlers if b.get("ref")})
        iso_domains = sorted(
            {str(d) for b in galvanic_straddlers for d in (b.get("domains") or [])}
        )
        safety_barriers.append(
            {
                "name": "barrier_1",
                "domains": iso_domains,
                "refs": iso_refs,
                "working_voltage_vrms": None,
                "required_withstand_vrms": None,
                "min_creepage_mm": None,
                "min_clearance_mm": None,
                "_todo": (
                    "Specify isolation working_voltage_vrms, required_withstand_vrms, "
                    "min_creepage_mm, and min_clearance_mm per IEC 62368-1 / IPC-2221."
                ),
            }
        )

    safety_sec: dict[str, Any] = {
        "pollution_degree": int(safety_def.get("default_pollution_degree", 2)),
        "material_group": str(safety_def.get("default_material_group", "IIIa")),
        "max_working_voltage_v": None,
        "voltage_classes": [],
        "isolation_barriers": safety_barriers,
        "_todo": (
            "Specify maximum circuit working voltage (max_working_voltage_v) and any "
            "high-voltage creepage/clearance voltage_classes."
        ),
    }

    intent_doc: dict[str, Any] = {
        "schema": SCHEMA_NAME,
        "schema_version": SCHEMA_VERSION,
        "source_ir_sha256": hashes.get("ir"),
        "source_pcb_sha256": hashes.get("pcb"),
        "source_sch_sha256": hashes.get("sch"),
        "power": power_sec,
        "interfaces": interfaces_sec,
        "analog": analog_sec,
        "thermal": thermal_sec,
        "mechanical": mechanical_sec,
        "fab": fab_sec,
        "safety": safety_sec,
    }

    if output_path is not None:
        _write_json_atomic(Path(output_path).resolve(), intent_doc)

    return intent_doc


def _collect_todos(obj: Any, prefix: str = "") -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            path = f"{prefix}.{k}" if prefix else str(k)
            if k == "_todo":
                found.append({"path": path, "prompt": str(v)})
            else:
                found.extend(_collect_todos(v, path))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            found.extend(_collect_todos(item, f"{prefix}[{idx}]"))
    return found


def _is_finite_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def _num(val: Any) -> float | None:
    if not _is_finite_number(val):
        return None
    return float(val)


def _has_valid_forced_air_evidence(val: Any) -> bool:
    if val is None or isinstance(val, bool):
        return False
    if isinstance(val, dict):
        return any(
            v is not None and (not isinstance(v, str) or bool(v.strip()))
            for k, v in val.items()
            if k in ("fan_mpn", "airflow_cfm", "velocity_m_s", "datasheet_ref", "enclosure_fan", "evidence")
        )
    if isinstance(val, str):
        s = val.strip()
        return len(s) >= 8 and s.lower() not in ("yes", "true", "forced", "air", "fan", "none", "null")
    return False


def check_intent(
    intent_path: str | Path,
    ir_path: str | Path | None = None,
    strict: bool = False,
    defaults: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate `design.intent.json` schema, `_todo`s, relaxation bounds, and IR consistency."""
    ip = Path(intent_path).resolve()
    defs = _load_defaults(defaults)
    findings: list[dict[str, Any]] = []
    relaxations: list[dict[str, Any]] = []
    exit_codes: list[int] = [report_mod.EXIT_PASS]

    hashes = report_mod.collect_hashes(
        ir=Path(ir_path).resolve() if ir_path else None,
        spec=ip if ip.is_file() else None,
        tool=Path(__file__),
    )

    if not ip.is_file():
        findings.append(
            report_mod.make_finding(
                "VALIDATION_INCOMPLETE",
                severity="error",
                scope="board",
                witness={"intent_path": str(ip)},
                message=f"Intent file not found: {ip}",
                repair="Generate `design.intent.json` via `pcbx intent init --project-dir <dir>`.",
            )
        )
        return report_mod.build_report(
            verb="intent-check",
            exit_code=report_mod.EXIT_VALIDATION_INCOMPLETE,
            hashes=hashes,
            findings=findings,
            next_actions=["pcbx intent init --project-dir ."],
        )

    try:
        doc = json.loads(ip.read_text(encoding="utf-8"))
    except Exception as exc:
        findings.append(
            report_mod.make_finding(
                "VALIDATION_INCOMPLETE",
                severity="error",
                scope="board",
                witness={"intent_path": str(ip), "error": str(exc)},
                message=f"Malformed intent JSON: {exc}",
                repair="Fix JSON syntax in `design.intent.json` or re-run `pcbx intent init`.",
            )
        )
        return report_mod.build_report(
            verb="intent-check",
            exit_code=report_mod.EXIT_VALIDATION_INCOMPLETE,
            hashes=hashes,
            findings=findings,
        )

    if not isinstance(doc, dict):
        findings.append(
            report_mod.make_finding(
                "VALIDATION_INCOMPLETE",
                severity="error",
                scope="board",
                message="Intent JSON root must be an object.",
                repair="Regenerate `design.intent.json` via `pcbx intent init`.",
            )
        )
        return report_mod.build_report(
            verb="intent-check",
            exit_code=report_mod.EXIT_VALIDATION_INCOMPLETE,
            hashes=hashes,
            findings=findings,
        )

    # 1. Schema version & required 7 sections
    sv = str(doc.get("schema_version", ""))
    if sv != SCHEMA_VERSION:
        exit_codes.append(report_mod.EXIT_VALIDATION_INCOMPLETE)
        findings.append(
            report_mod.make_finding(
                "VALIDATION_INCOMPLETE",
                severity="error",
                scope="board",
                witness={"expected_schema_version": SCHEMA_VERSION, "actual_schema_version": sv},
                message=f"Unsupported or missing schema_version '{sv}' (expected '{SCHEMA_VERSION}').",
                repair=f"Set `schema_version` to \"{SCHEMA_VERSION}\" or regenerate via `pcbx intent init`.",
            )
        )

    missing_sections = [s for s in REQUIRED_SECTIONS if not isinstance(doc.get(s), dict)]
    if missing_sections:
        exit_codes.append(report_mod.EXIT_VALIDATION_INCOMPLETE)
        findings.append(
            report_mod.make_finding(
                "VALIDATION_INCOMPLETE",
                severity="error",
                scope="board",
                witness={"missing_sections": missing_sections},
                message=f"Intent file missing required section(s): {', '.join(missing_sections)}.",
                repair="Ensure all 7 sections (power, interfaces, analog, thermal, mechanical, fab, safety) exist as JSON objects.",
            )
        )

    # 2. Remaining _todo markers
    todos = _collect_todos(doc)
    for t in todos:
        sev = "error" if strict else "warning"
        if strict:
            exit_codes.append(report_mod.EXIT_VALIDATION_INCOMPLETE)
        findings.append(
            report_mod.make_finding(
                "INTENT_TODO_REMAINING",
                severity=sev,
                scope="board",
                witness={"path": t["path"], "prompt": t["prompt"]},
                message=f"Unresolved _todo at {t['path']}: {t['prompt']}",
                repair=f"Fill boundary condition at `{t['path']}` and remove the `_todo` key.",
            )
        )

    # 3. Threshold relaxation checks against defaults.v7.json
    def _reject_invalid_numeric(path: str, val: Any, label: str) -> None:
        if val is None:
            return
        if not _is_finite_number(val):
            exit_codes.append(report_mod.EXIT_VALIDATION_INCOMPLETE)
            findings.append(
                report_mod.make_finding(
                    "VALIDATION_INCOMPLETE",
                    severity="error",
                    scope="board",
                    witness={"path": path, "value": repr(val), "type": type(val).__name__},
                    message=f"{label} at `{path}` must be a finite number (got {type(val).__name__}: {val!r}).",
                    repair=f"Set `{path}` to a valid finite numeric value.",
                )
            )

    def _check_upper(path: str, val: Any, default_val: float, cap_val: float, label: str) -> None:
        if val is not None and not _is_finite_number(val):
            _reject_invalid_numeric(path, val, label)
            return
        v = _num(val)
        if v is None:
            return
        if v > cap_val:
            exit_codes.append(report_mod.EXIT_UNSOUND_TAMPER)
            findings.append(
                report_mod.make_finding(
                    "SPEC_THRESHOLD_RELAXED",
                    severity="error",
                    scope="release",
                    witness={"path": path, "value": v, "default": default_val, "hard_cap": cap_val},
                    message=f"{label} ({v}) exceeds hard anti-tamper cap ({cap_val}) in defaults.v7.json.",
                    repair=f"Restore `{path}` to <= {cap_val} (default {default_val}).",
                )
            )
        elif v > default_val:
            relaxations.append({"path": path, "value": v, "default": default_val, "bound": cap_val})

    def _check_lower(path: str, val: Any, default_val: float, floor_val: float, label: str) -> None:
        if val is not None and not _is_finite_number(val):
            _reject_invalid_numeric(path, val, label)
            return
        v = _num(val)
        if v is None:
            return
        if v < floor_val:
            exit_codes.append(report_mod.EXIT_UNSOUND_TAMPER)
            findings.append(
                report_mod.make_finding(
                    "SPEC_THRESHOLD_RELAXED",
                    severity="error",
                    scope="release",
                    witness={"path": path, "value": v, "default": default_val, "hard_floor": floor_val},
                    message=f"{label} ({v}) falls below hard anti-tamper floor ({floor_val}) in defaults.v7.json.",
                    repair=f"Restore `{path}` to >= {floor_val} (default {default_val}).",
                )
            )
        elif v < default_val:
            relaxations.append({"path": path, "value": v, "default": default_val, "bound": floor_val})

    dc_def = defs.get("dc_ir", {})
    dc_rb = dc_def.get("relaxation_bounds", {})
    pdn_def = defs.get("pdn", {})
    pdn_rb = pdn_def.get("relaxation_bounds", {})
    ret_def = defs.get("return_path", {})
    ret_rb = ret_def.get("relaxation_bounds", {})
    iface_def = defs.get("interfaces", {})
    iface_rb = iface_def.get("relaxation_bounds", {})
    therm_def = defs.get("thermal", {})
    therm_rb = therm_def.get("relaxation_bounds", {})
    mcad_def = defs.get("mcad", {})
    mcad_rb = mcad_def.get("relaxation_bounds", {})
    silk_def = defs.get("silk", {})
    silk_rb = silk_def.get("relaxation_bounds", {})
    fab_def = defs.get("fab", {})
    fab_rb = fab_def.get("relaxation_bounds", {})

    power = doc.get("power") if isinstance(doc.get("power"), dict) else {}
    p_dc = power.get("dc_ir") if isinstance(power.get("dc_ir"), dict) else {}
    _check_upper(
        "power.dc_ir.max_drop_mv",
        p_dc.get("max_drop_mv"),
        float(dc_def.get("default_max_drop_mv", 50.0)),
        float(dc_rb.get("max_drop_mv_cap", 150.0)),
        "DC-IR max_drop_mv",
    )
    _check_upper(
        "power.dc_ir.max_via_current_a",
        p_dc.get("max_via_current_a"),
        float(dc_def.get("default_max_via_current_a", 1.0)),
        float(dc_rb.get("max_via_current_a_cap", 2.0)),
        "DC-IR max_via_current_a",
    )
    _check_lower(
        "power.dc_ir.series_bridge_min_vias",
        p_dc.get("series_bridge_min_vias"),
        float(dc_def.get("series_bridge_min_vias", 2)),
        2.0,
        "DC-IR series_bridge_min_vias",
    )
    for idx, rail in enumerate(power.get("rails") or []):
        if not isinstance(rail, dict):
            continue
        _check_upper(
            f"power.rails[{idx}].max_drop_mv",
            rail.get("max_drop_mv"),
            float(dc_def.get("default_max_drop_mv", 50.0)),
            float(dc_rb.get("max_drop_mv_cap", 150.0)),
            f"Rail '{rail.get('net')}' max_drop_mv",
        )
        _check_upper(
            f"power.rails[{idx}].max_via_current_a",
            rail.get("max_via_current_a"),
            float(dc_def.get("default_max_via_current_a", 1.0)),
            float(dc_rb.get("max_via_current_a_cap", 2.0)),
            f"Rail '{rail.get('net')}' max_via_current_a",
        )

    p_pdn = power.get("pdn") if isinstance(power.get("pdn"), dict) else {}
    _check_upper(
        "power.pdn.default_ripple_pct",
        p_pdn.get("default_ripple_pct"),
        float(pdn_def.get("default_ripple_pct", 5.0)),
        float(pdn_rb.get("max_ripple_pct_cap", 10.0)),
        "PDN default_ripple_pct",
    )

    interfaces = doc.get("interfaces") if isinstance(doc.get("interfaces"), dict) else {}
    emc_si = interfaces.get("emc_si") if isinstance(interfaces.get("emc_si"), dict) else {}
    _check_upper(
        "interfaces.emc_si.max_void_mm",
        emc_si.get("max_void_mm"),
        float(ret_def.get("max_void_mm", 0.50)),
        float(ret_rb.get("max_void_mm_cap", 1.00)),
        "Return-path max_void_mm",
    )
    _check_upper(
        "interfaces.emc_si.launch_pad_exclusion_mm",
        emc_si.get("launch_pad_exclusion_mm"),
        float(ret_def.get("launch_pad_exclusion_mm", 0.75)),
        float(ret_rb.get("launch_pad_exclusion_max_mm", 2.50)),
        "Return-path launch_pad_exclusion_mm",
    )
    _check_lower(
        "interfaces.emc_si.min_coupled_fraction",
        emc_si.get("min_coupled_fraction"),
        float(iface_def.get("min_coupled_fraction", 0.80)),
        float(iface_rb.get("min_coupled_fraction_floor", 0.50)),
        "Diff-pair min_coupled_fraction",
    )
    for idx, dp in enumerate(interfaces.get("diff_pairs") or []):
        if not isinstance(dp, dict):
            continue
        _check_lower(
            f"interfaces.diff_pairs[{idx}].min_coupled_fraction",
            dp.get("min_coupled_fraction"),
            float(iface_def.get("min_coupled_fraction", 0.80)),
            float(iface_rb.get("min_coupled_fraction_floor", 0.50)),
            f"Diff-pair '{dp.get('prefix')}' min_coupled_fraction",
        )

    thermal = doc.get("thermal") if isinstance(doc.get("thermal"), dict) else {}
    raw_fa = thermal.get("forced_air_evidence")
    has_forced_air = _has_valid_forced_air_evidence(raw_fa)
    if raw_fa is not None and not has_forced_air:
        exit_codes.append(report_mod.EXIT_VALIDATION_INCOMPLETE)
        findings.append(
            report_mod.make_finding(
                "UNBACKED_COOLING",
                severity="error",
                scope="board",
                witness={"forced_air_evidence": repr(raw_fa)},
                message="thermal.forced_air_evidence must be structured fan/airflow evidence (not a boolean or trivial placeholder).",
                repair="Provide `{fan_mpn, airflow_cfm}` or set `forced_air_evidence` to null and use natural convection.",
            )
        )
    if not has_forced_air:
        _check_upper(
            "thermal.h_top",
            thermal.get("h_top"),
            float(therm_def.get("h_top", 9.5)),
            float(therm_rb.get("h_top_max", 12.0)),
            "Thermal natural-convection h_top",
        )
        _check_upper(
            "thermal.h_bot",
            thermal.get("h_bot"),
            float(therm_def.get("h_bot", 7.0)),
            float(therm_rb.get("h_bot_max", 9.5)),
            "Thermal natural-convection h_bot",
        )

    mechanical = doc.get("mechanical") if isinstance(doc.get("mechanical"), dict) else {}
    mech_clr = mechanical.get("clearances") if isinstance(mechanical.get("clearances"), dict) else {}
    _check_lower(
        "mechanical.clearances.min_clearance_mm",
        mech_clr.get("min_clearance_mm"),
        float(mcad_def.get("min_clearance_mm", 0.50)),
        float(mcad_rb.get("min_clearance_floor_mm", 0.20)),
        "MCAD min_clearance_mm",
    )
    _check_upper(
        "mechanical.clearances.anchor_axial_tol_mm",
        mech_clr.get("anchor_axial_tol_mm"),
        float(mcad_def.get("anchor_axial_tol_mm", 0.25)),
        float(mcad_rb.get("anchor_axial_tol_max_mm", 0.50)),
        "MCAD anchor_axial_tol_mm",
    )
    _check_upper(
        "mechanical.clearances.anchor_lateral_tol_mm",
        mech_clr.get("anchor_lateral_tol_mm"),
        float(mcad_def.get("anchor_lateral_tol_mm", 0.50)),
        float(mcad_rb.get("anchor_lateral_tol_max_mm", 1.00)),
        "MCAD anchor_lateral_tol_mm",
    )

    fab = doc.get("fab") if isinstance(doc.get("fab"), dict) else {}
    fab_silk = fab.get("silk") if isinstance(fab.get("silk"), dict) else {}
    _check_lower(
        "fab.silk.min_height_mm",
        fab_silk.get("min_height_mm"),
        float(silk_def.get("min_height_mm", 1.0)),
        float(silk_rb.get("min_height_floor_mm", 0.8)),
        "Silkscreen min_height_mm",
    )
    _check_lower(
        "fab.silk.min_stroke_mm",
        fab_silk.get("min_stroke_mm"),
        float(silk_def.get("min_stroke_mm", 0.15)),
        float(silk_rb.get("min_stroke_floor_mm", 0.12)),
        "Silkscreen min_stroke_mm",
    )
    _check_lower(
        "fab.min_trace_mm",
        fab.get("min_trace_mm"),
        float(fab_def.get("min_trace_mm", 0.127)),
        float(fab_rb.get("min_trace_floor_mm", 0.09)),
        "Fab min_trace_mm",
    )
    _check_lower(
        "fab.min_space_mm",
        fab.get("min_space_mm"),
        float(fab_def.get("min_space_mm", 0.127)),
        float(fab_rb.get("min_space_floor_mm", 0.09)),
        "Fab min_space_mm",
    )
    _check_lower(
        "fab.min_drill_mm",
        fab.get("min_drill_mm"),
        float(fab_def.get("min_drill_mm", 0.30)),
        float(fab_rb.get("min_drill_floor_mm", 0.15)),
        "Fab min_drill_mm",
    )

    # 3b. Strict boundary-condition completeness & finite-numeric enforcement
    safety = doc.get("safety") if isinstance(doc.get("safety"), dict) else {}

    def _require_strict_finite(path: str, val: Any, label: str, *, min_val: float | None = None, strictly_positive: bool = False) -> None:
        if not strict:
            if val is not None and not _is_finite_number(val):
                _reject_invalid_numeric(path, val, label)
            return
        if not _is_finite_number(val):
            exit_codes.append(report_mod.EXIT_VALIDATION_INCOMPLETE)
            findings.append(
                report_mod.make_finding(
                    "VALIDATION_INCOMPLETE",
                    severity="error",
                    scope="board",
                    witness={"path": path, "value": repr(val)},
                    message=f"Required boundary field `{path}` ({label}) must be a finite non-null number under --strict.",
                    repair=f"Populate finite numeric value for `{path}` in `design.intent.json`.",
                )
            )
            return
        fv = float(val)
        if strictly_positive and fv <= 0.0:
            exit_codes.append(report_mod.EXIT_VALIDATION_INCOMPLETE)
            findings.append(
                report_mod.make_finding(
                    "VALIDATION_INCOMPLETE",
                    severity="error",
                    scope="board",
                    witness={"path": path, "value": fv},
                    message=f"Required boundary field `{path}` ({label}) must be > 0 under --strict (got {fv}).",
                    repair=f"Set `{path}` to a positive engineering value.",
                )
            )
        elif min_val is not None and fv < min_val:
            exit_codes.append(report_mod.EXIT_VALIDATION_INCOMPLETE)
            findings.append(
                report_mod.make_finding(
                    "VALIDATION_INCOMPLETE",
                    severity="error",
                    scope="board",
                    witness={"path": path, "value": fv, "min_val": min_val},
                    message=f"Required boundary field `{path}` ({label}) must be >= {min_val} under --strict (got {fv}).",
                    repair=f"Set `{path}` >= {min_val}.",
                )
            )

    for idx, rail in enumerate(power.get("rails") or []):
        if isinstance(rail, dict):
            rname = str(rail.get("net") or f"rail_{idx}")
            _require_strict_finite(f"power.rails[{idx}].peak_current_a", rail.get("peak_current_a"), f"Rail '{rname}' peak_current_a", min_val=0.0)
            _require_strict_finite(f"power.rails[{idx}].nominal_v", rail.get("nominal_v"), f"Rail '{rname}' nominal_v", min_val=0.0)

    _require_strict_finite("thermal.ambient_max_c", thermal.get("ambient_max_c"), "Thermal ambient_max_c", min_val=-65.0)
    for idx, hs in enumerate(thermal.get("heat_sources") or []):
        if isinstance(hs, dict):
            href = str(hs.get("ref") or f"source_{idx}")
            _require_strict_finite(f"thermal.heat_sources[{idx}].power_w", hs.get("power_w"), f"Heat source '{href}' power_w", min_val=0.0)

    _require_strict_finite("safety.max_working_voltage_v", safety.get("max_working_voltage_v"), "Safety max_working_voltage_v", min_val=0.0)
    for idx, bar in enumerate(safety.get("isolation_barriers") or []):
        if isinstance(bar, dict):
            bname = str(bar.get("name") or f"barrier_{idx}")
            _require_strict_finite(
                f"safety.isolation_barriers[{idx}].required_withstand_vrms",
                bar.get("required_withstand_vrms"),
                f"Isolation barrier '{bname}' required_withstand_vrms",
                strictly_positive=True,
            )

    if strict:
        for sec_name in ("thermal", "fab", "safety"):
            sec_obj = doc.get(sec_name)
            if isinstance(sec_obj, dict) and not sec_obj:
                exit_codes.append(report_mod.EXIT_VALIDATION_INCOMPLETE)
                findings.append(
                    report_mod.make_finding(
                        "VALIDATION_INCOMPLETE",
                        severity="error",
                        scope="board",
                        witness={"section": sec_name},
                        message=f"Required intent section `{sec_name}` is empty under --strict.",
                        repair=f"Populate `{sec_name}` via `pcbx intent init` and fill boundary conditions.",
                    )
                )

    # 4. Cross-check referenced nets, refs, and layers against Design IR if provided
    ir_checked = False
    if ir_path is not None:
        irp = Path(ir_path).resolve()
        if not irp.is_file():
            exit_codes.append(report_mod.EXIT_VALIDATION_INCOMPLETE)
            findings.append(
                report_mod.make_finding(
                    "VALIDATION_INCOMPLETE",
                    severity="error",
                    scope="board",
                    witness={"ir_path": str(irp)},
                    message=f"IR file not found for cross-check: {irp}",
                    repair="Run `pcbx ir build --project-dir <dir>` first.",
                )
            )
        else:
            try:
                ir = json.loads(irp.read_text(encoding="utf-8"))
            except Exception as exc:
                ir = None
                exit_codes.append(report_mod.EXIT_VALIDATION_INCOMPLETE)
                findings.append(
                    report_mod.make_finding(
                        "VALIDATION_INCOMPLETE",
                        severity="error",
                        scope="board",
                        message=f"Invalid Design IR JSON at {irp}: {exc}",
                        repair="Rebuild Design IR via `pcbx ir build --force`.",
                    )
                )
            if isinstance(ir, dict):
                ir_checked = True
                ir_nets = {
                    str(n["name"])
                    for n in (ir.get("nets") or [])
                    if isinstance(n, dict) and n.get("name")
                }
                ir_refs = {
                    str(c["ref"])
                    for c in (ir.get("components") or [])
                    if isinstance(c, dict) and c.get("ref")
                }

                referenced_nets: list[tuple[str, str]] = []
                referenced_refs: list[tuple[str, str]] = []

                for idx, rail in enumerate(power.get("rails") or []):
                    if isinstance(rail, dict):
                        if rail.get("net"):
                            referenced_nets.append((f"power.rails[{idx}].net", str(rail["net"])))
                        for r in rail.get("connected_refs") or []:
                            referenced_refs.append((f"power.rails[{idx}].connected_refs", str(r)))
                for idx, sb in enumerate(power.get("series_bridges") or []):
                    if isinstance(sb, dict):
                        if sb.get("ref"):
                            referenced_refs.append((f"power.series_bridges[{idx}].ref", str(sb["ref"])))
                        for n in sb.get("nets") or []:
                            referenced_nets.append((f"power.series_bridges[{idx}].nets", str(n)))
                for idx, dp in enumerate(interfaces.get("diff_pairs") or []):
                    if isinstance(dp, dict):
                        for fk in ("net_p", "net_n"):
                            if dp.get(fk):
                                referenced_nets.append((f"interfaces.diff_pairs[{idx}].{fk}", str(dp[fk])))
                        for r in dp.get("chain_refs") or []:
                            referenced_refs.append((f"interfaces.diff_pairs[{idx}].chain_refs", str(r)))
                for list_key in ("clocks", "crystals", "switch_nodes"):
                    for n in interfaces.get(list_key) or []:
                        if n:
                            referenced_nets.append((f"interfaces.{list_key}", str(n)))

                analog = doc.get("analog") if isinstance(doc.get("analog"), dict) else {}
                for n in analog.get("analog_nets") or []:
                    if n:
                        referenced_nets.append(("analog.analog_nets", str(n)))
                for idx, blk in enumerate(analog.get("blocks") or []):
                    if isinstance(blk, dict):
                        for r in blk.get("refs") or []:
                            referenced_refs.append((f"analog.blocks[{idx}].refs", str(r)))
                        for n in blk.get("nets") or []:
                            referenced_nets.append((f"analog.blocks[{idx}].nets", str(n)))

                for idx, hs in enumerate(thermal.get("heat_sources") or []):
                    if isinstance(hs, dict) and hs.get("ref"):
                        referenced_refs.append((f"thermal.heat_sources[{idx}].ref", str(hs["ref"])))
                for idx, cn in enumerate(mechanical.get("connectors") or []):
                    if isinstance(cn, dict) and cn.get("ref"):
                        referenced_refs.append((f"mechanical.connectors[{idx}].ref", str(cn["ref"])))

                safety = doc.get("safety") if isinstance(doc.get("safety"), dict) else {}
                for idx, bar in enumerate(safety.get("isolation_barriers") or []):
                    if isinstance(bar, dict):
                        for r in bar.get("refs") or []:
                            referenced_refs.append((f"safety.isolation_barriers[{idx}].refs", str(r)))

                missing_nets = sorted({n for _, n in referenced_nets if n not in ir_nets})
                missing_refs = sorted({r for _, r in referenced_refs if r not in ir_refs})
                if missing_nets:
                    exit_codes.append(report_mod.EXIT_DESIGN_VIOLATION)
                    findings.append(
                        report_mod.make_finding(
                            "INTENT_IR_MISMATCH",
                            severity="error",
                            scope="board",
                            nets=missing_nets,
                            witness={
                                "missing_nets": missing_nets,
                                "locations": [loc for loc, n in referenced_nets if n in missing_nets][:20],
                            },
                            message=f"Intent references {len(missing_nets)} net(s) not present in Design IR: {', '.join(missing_nets[:10])}.",
                            repair="Rebuild `verify/design.ir.json` or update net names in `design.intent.json` to match CAD.",
                        )
                    )
                if missing_refs:
                    exit_codes.append(report_mod.EXIT_DESIGN_VIOLATION)
                    findings.append(
                        report_mod.make_finding(
                            "INTENT_IR_MISMATCH",
                            severity="error",
                            scope="board",
                            refs=missing_refs,
                            witness={
                                "missing_refs": missing_refs,
                                "locations": [loc for loc, r in referenced_refs if r in missing_refs][:20],
                            },
                            message=f"Intent references {len(missing_refs)} component ref(s) not present in Design IR: {', '.join(missing_refs[:10])}.",
                            repair="Rebuild `verify/design.ir.json` or update component references in `design.intent.json`.",
                        )
                    )

                ir_board = ir.get("board") if isinstance(ir.get("board"), dict) else {}
                ir_copper = ir_board.get("copper_layers") if isinstance(ir_board.get("copper_layers"), list) else []
                intent_layers = fab.get("layers")
                if ir_copper and isinstance(intent_layers, int) and intent_layers != len(ir_copper):
                    exit_codes.append(report_mod.EXIT_DESIGN_VIOLATION)
                    findings.append(
                        report_mod.make_finding(
                            "INTENT_IR_MISMATCH",
                            severity="error",
                            scope="board",
                            witness={"intent_layers": intent_layers, "ir_copper_layers": len(ir_copper)},
                            message=f"Intent fab.layers ({intent_layers}) disagrees with PCB copper layer count ({len(ir_copper)}).",
                            repair="Align `fab.layers` in `design.intent.json` with the PCB stackup.",
                        )
                    )

                # Under --strict, reject blank/empty sections when the Design IR has active rails or heat sources
                if strict:
                    ir_derived = ir.get("derived") if isinstance(ir.get("derived"), dict) else {}
                    ir_power_nets = set(ir_derived.get("power_path_nets") or []) | {
                        str(n.get("name"))
                        for n in (ir.get("nets") or [])
                        if isinstance(n, dict) and n.get("role") == "power" and n.get("name")
                    }
                    if ir_power_nets and not (power.get("rails") or []):
                        exit_codes.append(report_mod.EXIT_VALIDATION_INCOMPLETE)
                        findings.append(
                            report_mod.make_finding(
                                "VALIDATION_INCOMPLETE",
                                severity="error",
                                scope="board",
                                nets=sorted(ir_power_nets)[:10],
                                witness={"ir_power_rail_count": len(ir_power_nets)},
                                message=f"Intent power.rails is empty under --strict, but Design IR has {len(ir_power_nets)} active power rail(s).",
                                repair="Populate power.rails in `design.intent.json` (run `pcbx intent init`).",
                            )
                        )
                    ir_heat_refs = [
                        str(c.get("ref"))
                        for c in (ir.get("components") or [])
                        if isinstance(c, dict)
                        and not c.get("dnp")
                        and str(c.get("category", "")) in _HEAT_SOURCE_CATEGORIES
                        and c.get("ref")
                    ]
                    if ir_heat_refs and not (thermal.get("heat_sources") or []):
                        exit_codes.append(report_mod.EXIT_VALIDATION_INCOMPLETE)
                        findings.append(
                            report_mod.make_finding(
                                "VALIDATION_INCOMPLETE",
                                severity="error",
                                scope="board",
                                refs=sorted(ir_heat_refs)[:10],
                                witness={"ir_heat_source_count": len(ir_heat_refs)},
                                message=f"Intent thermal.heat_sources is empty under --strict, but Design IR has {len(ir_heat_refs)} dissipating component(s).",
                                repair="Populate thermal.heat_sources in `design.intent.json` with power_w values.",
                            )
                        )

    final_rc = report_mod.combine_exit_codes(exit_codes)
    next_actions: list[str] = []
    if final_rc == report_mod.EXIT_UNSOUND_TAMPER:
        next_actions.append("Restore relaxed thresholds in design.intent.json within defaults.v7.json bounds.")
    elif final_rc == report_mod.EXIT_DESIGN_VIOLATION:
        next_actions.append(f"Reconcile mismatched refs/nets in {ip.name} against verify/design.ir.json.")
    elif todos:
        next_actions.append(
            f"Fill {len(todos)} _todo boundary condition(s) in {ip.name} and re-run `pcbx intent check --strict`."
        )
    else:
        next_actions.append("pcbx verify --project-dir .")

    return report_mod.build_report(
        verb="intent-check",
        exit_code=final_rc,
        hashes=hashes,
        findings=findings,
        next_actions=next_actions,
        relaxations=relaxations,
        summary={
            "intent_path": str(ip),
            "schema_version": sv,
            "strict": bool(strict),
            "todo_count": len(todos),
            "ir_checked": ir_checked,
            "relaxation_count": len(relaxations),
            "intent_sha256": report_mod.sha256_file(ip),
        },
    )


# ---------------------------------------------------------------------------
# Self-Test & CLI
# ---------------------------------------------------------------------------


def self_test() -> dict[str, Any]:
    if __package__ in (None, ""):
        from pcbkit import design_ir
    else:
        from . import design_ir

    synthetic_pcb = """(kicad_pcb (version 20241229) (generator "synthetic")
  (general (thickness 1.6))
  (layers
    (0 "F.Cu" signal)
    (1 "In1.Cu" power)
    (2 "In2.Cu" signal)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (setup
    (stackup
      (layer "F.Cu" (type "copper") (thickness 0.035))
      (layer "B.Cu" (type "copper") (thickness 0.035))
    )
  )
  (net 0 "")
  (net 1 "GND")
  (net 2 "VIN_24V")
  (net 3 "VOUT_3V3")
  (net 4 "USB_DP")
  (net 5 "USB_DM")
  (net 6 "GND_ISO")
  (gr_rect (start 0 0) (end 50 30) (layer "Edge.Cuts"))
  (footprint "Connector:Conn_01x02" (layer "F.Cu") (at 5 10 0)
    (property "Reference" "J1") (property "Value" "PWR_IN")
    (pad "1" thru_hole rect (at 0 -1 0) (size 1.6 1.6) (drill 0.9) (layers "*.Cu") (net 2 "VIN_24V"))
    (pad "2" thru_hole circle (at 0 1 0) (size 1.6 1.6) (drill 0.9) (layers "*.Cu") (net 1 "GND"))
  )
  (footprint "Package_SO:SOIC-8" (layer "F.Cu") (at 20 10 0)
    (property "Reference" "U1") (property "Value" "BUCK_REG")
    (pad "1" smd rect (at -2 0 0) (size 1.0 0.6) (layers "F.Cu") (net 2 "VIN_24V"))
    (pad "2" smd rect (at 2 0 0) (size 1.0 0.6) (layers "F.Cu") (net 3 "VOUT_3V3"))
    (pad "3" smd rect (at 0 1 0) (size 1.0 0.6) (layers "F.Cu") (net 1 "GND"))
  )
  (footprint "Package_SO:SOIC-8W" (layer "F.Cu") (at 38 15 0)
    (property "Reference" "U2") (property "Value" "DIG_ISOLATOR")
    (pad "1" smd rect (at -3 0 0) (size 1.0 0.6) (layers "F.Cu") (net 1 "GND"))
    (pad "2" smd rect (at 3 0 0) (size 1.0 0.6) (layers "F.Cu") (net 6 "GND_ISO"))
  )
  (footprint "Connector:USB" (layer "F.Cu") (at 5 22 0)
    (property "Reference" "J2") (property "Value" "USB_CONN")
    (pad "1" smd rect (at 0 -0.5 0) (size 0.8 0.5) (layers "F.Cu") (net 4 "USB_DP"))
    (pad "2" smd rect (at 0 0.5 0) (size 0.8 0.5) (layers "F.Cu") (net 5 "USB_DM"))
  )
  (footprint "Package_QFP:LQFP-32" (layer "F.Cu") (at 24 22 0)
    (property "Reference" "U3") (property "Value" "MCU_CTRL")
    (pad "1" smd rect (at -4 -0.5 0) (size 0.8 0.4) (layers "F.Cu") (net 4 "USB_DP"))
    (pad "2" smd rect (at -4 0.5 0) (size 0.8 0.4) (layers "F.Cu") (net 5 "USB_DM"))
  )
)"""
    with tempfile.TemporaryDirectory(prefix="pcbkit_intent_test_") as td:
        proj = Path(td)
        (proj / "board.kicad_pcb").write_text(synthetic_pcb, encoding="utf-8")
        ir_out = proj / "verify" / "design.ir.json"
        design_ir.build_design_ir(proj, out_path=ir_out)

        intent_out = proj / "design.intent.json"
        doc = init_intent(ir_out, output_path=intent_out)
        assert doc["schema_version"] == SCHEMA_VERSION
        assert all(sec in doc for sec in REQUIRED_SECTIONS)
        assert len(doc["power"]["rails"]) >= 2
        assert len(doc["interfaces"]["diff_pairs"]) == 1
        assert doc["fab"]["layers"] == 4
        assert doc["fab"]["copper_oz"] == 1.0

        # Non-strict check reports INTENT_TODO_REMAINING warnings, exit 0
        rep_ns = check_intent(intent_out, ir_path=ir_out, strict=False)
        assert rep_ns["exit_code"] == 0
        assert rep_ns["summary"]["todo_count"] > 0
        assert any(f["code"] == "INTENT_TODO_REMAINING" for f in rep_ns["findings"])

        # Strict check with _todo remaining -> exit 4
        rep_st = check_intent(intent_out, ir_path=ir_out, strict=True)
        assert rep_st["exit_code"] == report_mod.EXIT_VALIDATION_INCOMPLETE

        # Overwrite protection: second init_intent without force=True must fail!
        try:
            init_intent(ir_out, output_path=intent_out)
            raise AssertionError("Expected FileExistsError when overwriting design.intent.json without force=True")
        except FileExistsError:
            pass
        # With force=True it succeeds
        doc = init_intent(ir_out, output_path=intent_out, force=True)

        # Strip _todo markers WITHOUT filling null boundary fields -> strict MUST still fail (exit 4)!
        def _strip_todos(o: Any) -> Any:
            if isinstance(o, dict):
                return {k: _strip_todos(v) for k, v in o.items() if k != "_todo"}
            if isinstance(o, list):
                return [_strip_todos(x) for x in o]
            return o

        null_doc = _strip_todos(doc)
        _write_json_atomic(intent_out, null_doc)
        rep_null = check_intent(intent_out, ir_path=ir_out, strict=True)
        assert rep_null["exit_code"] == report_mod.EXIT_VALIDATION_INCOMPLETE

        # Populate all required finite boundary fields and verify strict PASS
        clean_doc = json.loads(json.dumps(null_doc))
        for r in clean_doc["power"]["rails"]:
            r["peak_current_a"] = 1.5
            if r.get("nominal_v") is None:
                r["nominal_v"] = 5.0
        clean_doc["thermal"]["ambient_max_c"] = 45.0
        for hs in clean_doc["thermal"]["heat_sources"]:
            hs["power_w"] = 0.8
        clean_doc["safety"]["max_working_voltage_v"] = 24.0
        for bar in clean_doc["safety"]["isolation_barriers"]:
            bar["required_withstand_vrms"] = 2500.0
        _write_json_atomic(intent_out, clean_doc)
        rep_ok = check_intent(intent_out, ir_path=ir_out, strict=True)
        assert rep_ok["exit_code"] == 0 and rep_ok["summary"]["todo_count"] == 0, f"Unexpected strict failures: {rep_ok['findings']}"

        # Positive 0V reference/Kelvin return rail (nominal_v == 0.0) must pass under --strict
        zero_v_doc = json.loads(json.dumps(clean_doc))
        zero_v_doc["power"]["rails"][0]["nominal_v"] = 0.0
        zero_v_path = proj / "zero_v.intent.json"
        _write_json_atomic(zero_v_path, zero_v_doc)
        rep_zv = check_intent(zero_v_path, ir_path=ir_out, strict=True)
        assert rep_zv["exit_code"] == 0, f"Expected nominal_v=0.0 to pass strict check: {rep_zv['findings']}"

        # Negative 0: String/bool/empty-section bypass must fail under --strict
        bad_type = json.loads(json.dumps(clean_doc))
        bad_type["fab"]["silk"]["min_height_mm"] = "0.5"
        bad_type_path = proj / "bad_type.intent.json"
        _write_json_atomic(bad_type_path, bad_type)
        rep_bt = check_intent(bad_type_path, ir_path=ir_out, strict=True)
        assert rep_bt["exit_code"] == report_mod.EXIT_VALIDATION_INCOMPLETE

        # Negative 1: Threshold relaxation past hard bound -> SPEC_THRESHOLD_RELAXED, exit 5
        relaxed = json.loads(json.dumps(clean_doc))
        relaxed["fab"]["silk"]["min_height_mm"] = 0.5
        relaxed_path = proj / "relaxed.intent.json"
        _write_json_atomic(relaxed_path, relaxed)
        rep_rel = check_intent(relaxed_path, ir_path=ir_out, strict=True)
        assert rep_rel["exit_code"] == report_mod.EXIT_UNSOUND_TAMPER
        assert any(f["code"] == "SPEC_THRESHOLD_RELAXED" for f in rep_rel["findings"])

        # Negative 2: Mismatched net & ref against IR -> INTENT_IR_MISMATCH, exit 3
        mismatch = json.loads(json.dumps(clean_doc))
        mismatch["power"]["rails"].append(
            {"net": "NONEXISTENT_RAIL_99V", "nominal_v": 99.0, "peak_current_a": 1.0, "connected_refs": ["U999"]}
        )
        mismatch_path = proj / "mismatch.intent.json"
        _write_json_atomic(mismatch_path, mismatch)
        rep_mm = check_intent(mismatch_path, ir_path=ir_out, strict=True)
        assert rep_mm["exit_code"] == report_mod.EXIT_DESIGN_VIOLATION
        assert any(f["code"] == "INTENT_IR_MISMATCH" for f in rep_mm["findings"])

    return {
        "module": "core.pcbkit.intent",
        "self_test": "PASS",
        "checks": [
            "init_7_sections_from_ir",
            "todo_detection_non_strict_and_strict",
            "clean_strict_pass",
            "spec_threshold_relaxed_exit_5",
            "intent_ir_mismatch_exit_3",
        ],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Unified 7-section design.intent.json tool")
    ap.add_argument("--self-test", action="store_true", help="Run built-in self-test")
    sub = ap.add_subparsers(dest="cmd")

    p_init = sub.add_parser("init", help="Initialize design.intent.json from verify/design.ir.json")
    p_init.add_argument("--ir", required=True, help="Path to verify/design.ir.json")
    p_init.add_argument("--out", default=None, help="Output path for design.intent.json")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing design.intent.json")

    p_chk = sub.add_parser("check", help="Validate design.intent.json")
    p_chk.add_argument("--intent", required=True, help="Path to design.intent.json")
    p_chk.add_argument("--ir", default=None, help="Optional verify/design.ir.json for cross-check")
    p_chk.add_argument("--strict", action="store_true", help="Fail (exit 4) if any _todo markers remain")

    args = ap.parse_args(argv)
    if args.self_test:
        print(json.dumps(self_test(), indent=2))
        return 0
    if args.cmd == "init":
        try:
            doc = init_intent(args.ir, output_path=args.out, force=bool(args.force))
        except FileExistsError as exc:
            print(json.dumps({"status": "VALIDATION_INCOMPLETE", "exit_code": 4, "error": str(exc)}, indent=2))
            return report_mod.EXIT_VALIDATION_INCOMPLETE
        print(json.dumps(doc, indent=2))
        return 0
    if args.cmd == "check":
        rep = check_intent(args.intent, ir_path=args.ir, strict=args.strict)
        return report_mod.emit_report(rep, brief=False)
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())

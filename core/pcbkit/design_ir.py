#!/usr/bin/env python3
"""Pure-stdlib unified Design IR builder (`pcb.design_ir.v1`) (`core/pcbkit/design_ir.py`).

Reads KiCad 9/10 project sources (`.kicad_pcb`, `.kicad_sch` / KiCad XML netlist,
`.kicad_pro`, `.kicad_dru`, `parts.lock.json`, and optional `enclosure.step` hash)
using ONLY Python stdlib + `core.pcbkit.sexpr`, producing a deterministic,
incremental hash-checked `verify/design.ir.json`.

Extracts:
  - `hashes`: `ir`, `pcb`, `sch`, `pro`, `dru`, `lock`, `enclosure_step`, `tool`
  - `board`: `outline_bbox_mm`, `thickness_mm`, `layers`, `copper_layers`, `stackup`
  - `components[]`: `ref`, `value`, `footprint`, `mpn`, `lib_id`, `dnp`, `category`,
    `class`, `pose` (`{x_mm, y_mm, rot_deg, side, locked}`), `courtyard_asym_mm`
    (for 0/90/180/270 deg), `pads[]`, `model3d[]`
  - `nets[]`: `id`, `name`, `role`, `pins[]`, `total_cap_uf` (summed over non-DNP
    capacitors between net and GND)
  - `derived`: `power_path_nets`, `series_bridges`, `diff_chains`, `analog_blocks`,
    `barrier_straddlers`, `plane_layers`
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
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from pcbkit import report as report_mod
    from pcbkit import sexpr
else:
    from . import report as report_mod
    from . import sexpr

SCHEMA_VERSION = "pcb.design_ir.v1"

# ---------------------------------------------------------------------------
# Generic Value Parsers (Zero Part-Specific Overfitting)
# ---------------------------------------------------------------------------

_CAP_UNIT_TO_UF = {
    "f": 1e6,
    "mf": 1e3,
    "uf": 1.0,
    "u": 1.0,
    "µf": 1.0,
    "µ": 1.0,
    "μf": 1.0,
    "μ": 1.0,
    "nf": 1e-3,
    "n": 1e-3,
    "pf": 1e-6,
    "p": 1e-6,
}

_CAP_RE = re.compile(
    r"(?<![A-Za-z0-9.,])((?:\d+(?:[.,]\d+)?|[.,]\d+))\s*(mf|uf|nf|pf|µf|μf|u|n|p|µ|μ|f)(?![A-Za-z])",
    re.IGNORECASE,
)
_CAP_IEC_RE = re.compile(r"(?<![A-Za-z0-9.,])(\d+)(u|n|p|µ|μ)(\d+)(?![A-Za-z0-9])", re.IGNORECASE)

_RES_UNIT_TO_OHM: dict[str, float] = {
    # milliohm (lowercase 'm')
    "mR": 1e-3,
    "mr": 1e-3,
    "mOhm": 1e-3,
    "mohm": 1e-3,
    "mOhms": 1e-3,
    "mohms": 1e-3,
    "mΩ": 1e-3,
    "mΩ": 1e-3,
    # ohm
    "R": 1.0,
    "r": 1.0,
    "Ohm": 1.0,
    "ohm": 1.0,
    "Ohms": 1.0,
    "ohms": 1.0,
    "Ω": 1.0,
    "Ω": 1.0,
    # kiloohm
    "k": 1e3,
    "K": 1e3,
    "kR": 1e3,
    "KR": 1e3,
    "kr": 1e3,
    "kOhm": 1e3,
    "KOhm": 1e3,
    "kohm": 1e3,
    "kOhms": 1e3,
    "KOhms": 1e3,
    "kohms": 1e3,
    "kΩ": 1e3,
    "KΩ": 1e3,
    "kΩ": 1e3,
    "KΩ": 1e3,
    # megaohm (uppercase 'M' or 'Meg'/'meg'/'MEG')
    "M": 1e6,
    "MR": 1e6,
    "MOhm": 1e6,
    "MOhms": 1e6,
    "MOHM": 1e6,
    "MOHMS": 1e6,
    "MΩ": 1e6,
    "MΩ": 1e6,
    "Meg": 1e6,
    "meg": 1e6,
    "MEG": 1e6,
    "MegOhm": 1e6,
    "MegOhms": 1e6,
    "megohm": 1e6,
    "megohms": 1e6,
    "MegΩ": 1e6,
    "MegΩ": 1e6,
}

_RES_UNIT_PATTERN = "|".join(re.escape(u) for u in sorted(_RES_UNIT_TO_OHM.keys(), key=len, reverse=True))
_RES_RE = re.compile(
    rf"(?<![A-Za-z0-9.,])((?:\d+(?:[.,]\d+)?|[.,]\d+))\s*({_RES_UNIT_PATTERN})(?![A-Za-z])",
)
_RES_IEC_RE = re.compile(r"(?<![A-Za-z0-9.,])(\d+)(mR|R|k|K|M)(\d+)(?![A-Za-z0-9])")


def parse_capacitance_uf(value: str) -> float | None:
    """Parse generic capacitor value strings (`100nF`, `4.7uF`, `.1uF`, `0,1uF`, `2u2`, `22pF`) into uF."""
    if not value:
        return None
    s = value.strip()
    m_iec = _CAP_IEC_RE.search(s)
    if m_iec:
        whole, unit, frac = m_iec.group(1), m_iec.group(2).lower(), m_iec.group(3)
        num = float(f"{whole}.{frac}")
        mult = _CAP_UNIT_TO_UF.get(unit)
        if mult is not None:
            return num * mult
    m = _CAP_RE.search(s)
    if m:
        num = float(m.group(1).replace(",", "."))
        unit = m.group(2).lower()
        mult = _CAP_UNIT_TO_UF.get(unit)
        if mult is not None:
            return num * mult
    return None


def parse_resistance_ohm(value: str) -> float | None:
    """Parse generic resistance strings (`5mR`, `10mOhm`, `1MOhm`, `10kΩ`, `0.01R`, `4k7`, `10k`) into Ohms."""
    if not value:
        return None
    s = value.strip()
    m_iec = _RES_IEC_RE.search(s)
    if m_iec:
        whole, unit, frac = m_iec.group(1), m_iec.group(2), m_iec.group(3)
        num = float(f"{whole}.{frac}")
        if unit == "mR":
            return num * 1e-3
        if unit.lower() == "r":
            return num
        if unit.lower() == "k":
            return num * 1e3
        if unit == "M":
            return num * 1e6
    m = _RES_RE.search(s)
    if m:
        num = float(m.group(1).replace(",", "."))
        unit_raw = m.group(2)
        mult = _RES_UNIT_TO_OHM.get(unit_raw)
        if mult is not None:
            return num * mult
    # Bare decimal for explicit shunts (e.g. "0.005" or "0,005" or ".005")
    if re.fullmatch(r"0?[.,]\d+", s):
        return float(s.replace(",", "."))
    return None


# ---------------------------------------------------------------------------
# Generic Classification & Geometry Helpers
# ---------------------------------------------------------------------------

_GND_NET_RE = re.compile(
    r"(^|[/_-])(gnd|gnda|agnd|dgnd|pgnd|gndd|vss|vssa|vssd|avss|dvss|pvss|com|rtn|return)([/_-]|$|\d)",
    re.IGNORECASE,
)
_ISO_TOKEN_RE = re.compile(
    r"(^|[/_-])(iso(?:lated)?\d*|hv|pri|primary|sec|secondary|field|can_gnd|earth|chassis|pe)([/_-]|$)",
    re.IGNORECASE,
)
_PWR_NET_RE = re.compile(
    r"(^|[/_-])("
    r"vcc|avcc|dvcc|pvcc|vccio|"
    r"vdd|vdda|vddd|avdd|dvdd|pvdd|vddio|vddcore|"
    r"vbus|vin|vout|vbat|vsys|vref|vcore|pwr|"
    r"[+-]?\d+(?:\.\d+)?v(?:\d+)?|v\d+(?:v\d+)?"
    r")([/_-]|$)",
    re.IGNORECASE,
)
_CLK_NET_RE = re.compile(r"(^|[/_-])(clk|clock|sclk|mclk|bclk|lrclk|pclk|refclk|sck)([/_-]|$|\d)", re.IGNORECASE)
_XTAL_NET_RE = re.compile(r"(^|[/_-])(xtal|osc|x1|x2|xin|xout|hse|lse)([/_-]|$|\d)", re.IGNORECASE)
_SW_NET_RE = re.compile(r"(^|[/_-])(sw|switch|ph|phase|lx|vsw|buck_sw|boost_sw)([/_-]|$|\d)", re.IGNORECASE)
_ANALOG_NET_RE = re.compile(
    r"(^|[/_-])(ain|adc|dac|vref|sense|shunt|isns|vsns|tia|amp|opamp|ina|filt|analog)([/_-]|$|\d)",
    re.IGNORECASE,
)

_DIFF_SUFFIX_PAIRS = (
    ("_P", "_N"),
    ("_DP", "_DM"),
    ("_D+", "_D-"),
    ("D+", "D-"),
    ("+", "-"),
    ("_TXP", "_TXN"),
    ("_RXP", "_RXN"),
    ("_HI", "_LO"),
)
_RS485_AB_PREFIX_RE = re.compile(r"(^|[/_-])(rs485|rs-485|485|modbus|dmx|profibus)([/_-]|$|\d)", re.IGNORECASE)
_CAN_HL_PREFIX_RE = re.compile(r"(^|[/_-])can(?:fd|_fd|-fd)?\d*$", re.IGNORECASE)
_CAN_COMPACT_RE = re.compile(r"^(.*(?:^|[/_-])can(?:fd|_fd|-fd)?\d*)([HL])$", re.IGNORECASE)


def is_gnd_net(name: str) -> bool:
    return bool(name and _GND_NET_RE.search(name))


def _match_diff_suffix(name: str) -> tuple[str, str, str] | None:
    """Return `(side, prefix, mate_suffix)` if `name` has a differential pair suffix, else None."""
    up = name.upper()
    for sp, sn in _DIFF_SUFFIX_PAIRS:
        if len(name) > len(sp) and up.endswith(sp):
            return ("p", name[: len(name) - len(sp)], sn)
        if len(name) > len(sn) and up.endswith(sn):
            return ("n", name[: len(name) - len(sn)], sp)
    # Restrict _H/_L strictly to CAN bus nets (e.g. CAN_H/CAN_L, CAN1_H/CAN1_L, CANH/CANL — NEVER gate drives A1_H/A1_L!)
    if len(name) > 2 and (up.endswith("_H") or up.endswith("_L")):
        prefix = name[:-2]
        if _CAN_HL_PREFIX_RE.search(prefix):
            return ("p", prefix, "_L") if up.endswith("_H") else ("n", prefix, "_H")
    m_can = _CAN_COMPACT_RE.match(name)
    if m_can:
        prefix, side_ch = m_can.group(1), m_can.group(2).upper()
        return ("p", prefix, "L") if side_ch == "H" else ("n", prefix, "H")
    # Only treat _A/_B as differential for explicit RS-485 / industrial serial bus prefixes (never ENC_A/ENC_B!)
    if len(name) > 2 and (up.endswith("_A") or up.endswith("_B")):
        prefix = name[:-2]
        if _RS485_AB_PREFIX_RE.search(prefix):
            return ("p", prefix, "_B") if up.endswith("_A") else ("n", prefix, "_A")
    return None


def infer_net_role(name: str) -> str:
    if not name or name.startswith("unconnected-"):
        return "unconnected"
    if is_gnd_net(name):
        return "gnd"
    if _PWR_NET_RE.search(name):
        return "power"
    if _XTAL_NET_RE.search(name):
        return "crystal"
    if _CLK_NET_RE.search(name):
        return "clock"
    if _SW_NET_RE.search(name):
        return "switch_node"
    diff_hit = _match_diff_suffix(name)
    if diff_hit is not None:
        return "diff_p" if diff_hit[0] == "p" else "diff_n"
    if _ANALOG_NET_RE.search(name):
        return "analog"
    return "signal"


def infer_isolation_domain(net_name: str) -> str:
    """Group nets into coarse galvanic isolation domains from anchored standard naming tokens."""
    if not net_name:
        return "default"
    low = net_name.lower()
    m_iso = re.search(r"(?:^|[/_-])(iso(?:lated)?\d*)(?:[/_-]|$)", low)
    if m_iso:
        return m_iso.group(1)
    for tok in ("hv", "primary", "pri", "secondary", "sec", "earth", "chassis", "field"):
        if re.search(rf"(^|[/_-]){tok}([/_-]|$|\d)", low):
            return tok
    return "default"


_IC_ISOLATOR_RE = re.compile(r"(?:^|[^a-z0-9])(isolator|optocoupler|opto|digital_iso|galvanic|adum\d|isow?\d|si86\d|pc817)", re.IGNORECASE)
_IC_OPAMP_RE = re.compile(r"(?:^|[^a-z0-9])(opamp|op-amp|op_amp|inamp|instrumentation|tia|amplifier|preamp|opa\d|ina\d|mcp6\d|ad8\d|tlv(?:0|2|3|9)\d|lm358|lm324|ne553|tl07|tl08)", re.IGNORECASE)
_IC_ADC_RE = re.compile(r"(?:^|[^a-z0-9])(adc|pcm18\d|ads1\d|ads8\d|ad7\d\d)", re.IGNORECASE)
_IC_DAC_RE = re.compile(r"(?:^|[^a-z0-9])(dac|pcm5\d|mcp4\d\d)", re.IGNORECASE)
_IC_VREF_RE = re.compile(r"(?:^|[^a-z0-9])(vref|voltage_ref|ref[235]\d|adr4\d|lm404\d)", re.IGNORECASE)
_IC_DRIVER_RE = re.compile(r"(?:^|[^a-z0-9])(drv8\d|gate_drv|gatedrv|half_bridge|hbridge|ucc27|ir21\d)", re.IGNORECASE)
_IC_REG_RE = re.compile(r"(?:^|[^a-z0-9])(ldo|buck|boost|dcdc|dc-dc|regulator|vreg|pmic|lt30\d|tps7\w*|tps5\w*|tps6\w*|tlv7\w*|ap21\d|lm5\d|lm25\d|lmr\d|lm1117|ams1117|tcpp\d)", re.IGNORECASE)
_IC_MCU_RE = re.compile(r"(?:^|[^a-z0-9])(mcu|microcontroller|stm32\w*|espressif|xtensa|nrf5\w*|atmega\w*|attiny\w*|samd\w*|msp430\w*|ch32\w*|gd32\w*|pic\d+\w*|lpc\d+\w*)", re.IGNORECASE)
_TVS_KW_RE = re.compile(r"(?:^|[^a-z0-9])(tvs|esd|varistor|mov|smbj|smaj|smcj|pesd|usblc|prtr|tpd\d)", re.IGNORECASE)
_SHUNT_KW_RE = re.compile(r"(?:^|[^a-z0-9])(shunt|current_sense|kelvin|cs_res)", re.IGNORECASE)
_ANALOG_DIFF_RE = re.compile(r"(?:^|[/_-])(mic|aud|audio|amp|preamp|fb|aaf|adc|dac|sense|shunt|ain|kelvin|isns|vsns|vref|inamp)(?:[/_-]|$|\d)", re.IGNORECASE)


def infer_diff_preset(prefix: str, net_p: str, net_n: str) -> str:
    """Infer generic differential pair preset from net naming."""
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


def infer_component_category(
    ref: str,
    value: str,
    footprint: str,
    lib_id: str,
    lock_entry: dict[str, Any] | None = None,
) -> str:
    """Classify a component generically from lock metadata, authoritative RefDes prefix, value, and stripped names."""
    if lock_entry and lock_entry.get("category"):
        return str(lock_entry["category"]).strip().lower()

    ref_up = re.sub(r"\d+$", "", ref.strip().upper())
    # Strip KiCad library nickname prefixes so custom library names (e.g. `CustomPwr:...`,
    # `Connector_Generic_MountingPin:...`) NEVER contaminate component classification!
    fp_name = footprint.split(":", 1)[-1] if ":" in footprint else footprint
    lib_name = lib_id.split(":", 1)[-1] if ":" in lib_id else lib_id
    blob = f"{value} {fp_name} {lib_name}".lower()

    # 1. Authoritative RefDes prefixes FIRST (passives, connectors, mounting holes, discretes)
    if ref_up == "C":
        return "capacitor"
    if ref_up in ("L", "FB"):
        return "inductor"
    if ref_up in ("F", "PTC"):
        return "fuse"
    if ref_up in ("J", "P", "CN", "CON"):
        return "connector"
    if ref_up in ("H", "MH", "MTG"):
        return "mounting_hole"
    if ref_up == "TP":
        return "testpoint"
    if ref_up in ("Q", "M"):
        return "mosfet"
    if ref_up in ("D", "CR", "TVS"):
        if ref_up == "TVS" or _TVS_KW_RE.search(blob):
            return "tvs"
        return "diode"
    if ref_up in ("RS", "SH"):
        return "shunt"
    if ref_up == "R":
        r_ohm = parse_resistance_ohm(value)
        if _SHUNT_KW_RE.search(blob) or (r_ohm is not None and 0.0 < r_ohm <= 0.5):
            return "shunt"
        return "resistor"
    if ref_up == "RN":
        return "resistor"
    if ref_up in ("X", "Y"):
        return "crystal"
    if ref_up in ("SW", "S"):
        return "switch"
    if ref_up == "T":
        return "transformer"
    if ref_up == "K":
        return "relay"

    # 2. IC family & keyword matching strictly restricted to IC prefixes (U/IC/VR) or unknown ref prefix
    if ref_up in ("U", "IC", "VR", ""):
        if _IC_ISOLATOR_RE.search(blob):
            return "isolator"
        if _IC_OPAMP_RE.search(blob):
            return "opamp"
        if _IC_ADC_RE.search(blob):
            return "adc"
        if _IC_DAC_RE.search(blob):
            return "dac"
        if _IC_VREF_RE.search(blob):
            return "vref"
        if _IC_DRIVER_RE.search(blob):
            return "driver"
        if _IC_REG_RE.search(blob) or ref_up == "VR":
            return "regulator"
        if _IC_MCU_RE.search(blob):
            return "mcu"
        if _TVS_KW_RE.search(blob):
            return "tvs"
        if ref_up in ("U", "IC"):
            return "ic"

    # 3. Fallback keyword matching only for unrecognized RefDes prefixes
    if "mounting" in blob:
        return "mounting_hole"
    if "testpoint" in blob:
        return "testpoint"
    if any(k in blob for k in ("mosfet", "nfet", "pfet", "pmos", "nmos")):
        return "mosfet"
    return "other"


def _rotate_pt(x: float, y: float, deg: float) -> tuple[float, float]:
    """Rotate local footprint coordinates to KiCad board coordinates (CCW in Y-down screen frame)."""
    rad = math.radians(deg)
    c, s = math.cos(rad), math.sin(rad)
    return (x * c + y * s, -x * s + y * c)


def _bbox_from_points(pts: list[tuple[float, float]]) -> dict[str, float] | None:
    if not pts:
        return None
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return {
        "min_x": round(min(xs), 4),
        "min_y": round(min(ys), 4),
        "max_x": round(max(xs), 4),
        "max_y": round(max(ys), 4),
    }


def _compute_courtyard_asym(local_pts: list[tuple[float, float]]) -> dict[str, dict[str, float]]:
    """Compute asymmetric courtyard bounding boxes for 0, 90, 180, 270 degree rotations."""
    if not local_pts:
        zero = {"min_x": 0.0, "min_y": 0.0, "max_x": 0.0, "max_y": 0.0}
        return {"0": dict(zero), "90": dict(zero), "180": dict(zero), "270": dict(zero)}
    out: dict[str, dict[str, float]] = {}
    for deg in (0, 90, 180, 270):
        rpts = [_rotate_pt(x, y, float(deg)) for x, y in local_pts]
        out[str(deg)] = _bbox_from_points(rpts) or {"min_x": 0.0, "min_y": 0.0, "max_x": 0.0, "max_y": 0.0}
    return out


def _extract_graphic_pts(node: list[Any]) -> list[tuple[float, float]]:
    """Extract 2D sample points from KiCad fp_line/fp_rect/fp_poly/fp_circle/fp_arc/gr_* nodes."""
    tag = sexpr.atom_str(node[0]) if node else ""
    pts: list[tuple[float, float]] = []
    if tag in ("fp_line", "gr_line"):
        for k in ("start", "end"):
            c = sexpr.find_child(node, k)
            if c and len(c) >= 3:
                pts.append((sexpr.atom_float(c[1]), sexpr.atom_float(c[2])))
    elif tag in ("fp_rect", "gr_rect"):
        st = sexpr.find_child(node, "start")
        en = sexpr.find_child(node, "end")
        if st and en and len(st) >= 3 and len(en) >= 3:
            x1, y1 = sexpr.atom_float(st[1]), sexpr.atom_float(st[2])
            x2, y2 = sexpr.atom_float(en[1]), sexpr.atom_float(en[2])
            pts.extend([(x1, y1), (x1, y2), (x2, y1), (x2, y2)])
    elif tag in ("fp_poly", "gr_poly", "polygon"):
        pnode = sexpr.find_child(node, "pts")
        if pnode:
            for xy in sexpr.find_children(pnode, "xy"):
                if len(xy) >= 3:
                    pts.append((sexpr.atom_float(xy[1]), sexpr.atom_float(xy[2])))
    elif tag in ("fp_circle", "gr_circle"):
        ctr = sexpr.find_child(node, "center")
        end = sexpr.find_child(node, "end")
        if ctr and end and len(ctr) >= 3 and len(end) >= 3:
            cx, cy = sexpr.atom_float(ctr[1]), sexpr.atom_float(ctr[2])
            ex, ey = sexpr.atom_float(end[1]), sexpr.atom_float(end[2])
            r = math.hypot(ex - cx, ey - cy)
            pts.extend([(cx - r, cy - r), (cx + r, cy + r)])
    elif tag in ("fp_arc", "gr_arc"):
        for k in ("start", "mid", "end"):
            c = sexpr.find_child(node, k)
            if c and len(c) >= 3:
                pts.append((sexpr.atom_float(c[1]), sexpr.atom_float(c[2])))
    return pts


def _is_dnp_node(node: list[Any]) -> bool:
    for child in sexpr.find_children(node, "attr"):
        for atom in child[1:]:
            if sexpr.atom_str(atom).lower() == "dnp":
                return True
    dnp_c = sexpr.find_child(node, "dnp")
    if dnp_c and len(dnp_c) >= 2 and sexpr.atom_str(dnp_c[1]).lower() in ("yes", "true", "1"):
        return True
    prop = sexpr.find_property(node, "DNP")
    if prop.strip().lower() in ("yes", "true", "1", "dnp"):
        return True
    return False


# ---------------------------------------------------------------------------
# Project Source Readers
# ---------------------------------------------------------------------------


def _discover_schematic_tree(project_dir: Path, pro_path: Path | None, pcb_path: Path | None) -> list[Path]:
    """Discover project `.kicad_sch` files by traversing `Sheetfile` hierarchy from root schematic."""
    pdir = project_dir.resolve()
    roots: list[Path] = []
    for anchor in (pro_path, pcb_path):
        if anchor is not None:
            cand = pdir / f"{anchor.stem}.kicad_sch"
            if cand.is_file() and not report_mod.is_ignored_kicad_filename(cand.name):
                roots = [cand]
                break
    if not roots:
        roots = sorted(
            p for p in pdir.glob("*.kicad_sch") if p.is_file() and not report_mod.is_ignored_kicad_filename(p.name)
        )

    discovered: list[Path] = []
    seen: set[Path] = set()
    queue = list(roots)
    while queue:
        sf = queue.pop(0).resolve()
        if sf in seen or not sf.is_file():
            continue
        seen.add(sf)
        discovered.append(sf)
        try:
            tree = sexpr.parse_sexpr(sf.read_text(encoding="utf-8", errors="replace"), strict=True)
        except Exception:
            continue
        for sh_node in sexpr.find_children(tree, "sheet"):
            sheetfile = sexpr.find_property(sh_node, "Sheetfile") or sexpr.find_property(sh_node, "Sheet file")
            if not sheetfile:
                continue
            sub = (sf.parent / sheetfile).resolve()
            if not sub.is_relative_to(pdir):
                raise ValueError(f"Schematic sub-sheet '{sheetfile}' resolves outside project directory: {sub}")
            if sub.is_file() and sub not in seen:
                queue.append(sub)
    return discovered


def _extract_symbol_instance_refs(sym: list[Any]) -> list[str]:
    """Extract all annotated reference designators from KiCad 7/8/9/10 `(instances ...)` or fallback `Reference`."""
    refs: list[str] = []
    inst_node = sexpr.find_child(sym, "instances")
    if inst_node is not None:
        for proj in sexpr.find_children(inst_node, "project"):
            for path_node in sexpr.find_children(proj, "path"):
                r = sexpr.child_str(path_node, "reference")
                if r and not r.startswith("#") and r not in refs:
                    refs.append(r)
    if not refs:
        ref = sexpr.find_property(sym, "Reference")
        if ref and not ref.startswith("#"):
            refs.append(ref)
    return refs


def _read_schematic_meta(sch_files: list[Path]) -> dict[str, dict[str, Any]]:
    """Extract per-ref metadata (mpn, lib_id, value, footprint, dnp) from `.kicad_sch` files."""
    meta: dict[str, dict[str, Any]] = {}
    for sf in sch_files:
        tree = sexpr.parse_sexpr(sf.read_text(encoding="utf-8", errors="replace"), strict=True)
        if not sexpr.is_node(tree, "kicad_sch"):
            raise ValueError(f"Not a valid KiCad schematic root in {sf}")
        for sym in sexpr.find_children(tree, "symbol"):
            lib_id = sexpr.child_str(sym, "lib_id")
            if not lib_id:
                continue
            refs = _extract_symbol_instance_refs(sym)
            if not refs:
                continue
            mpn = (
                sexpr.find_property(sym, "MPN")
                or sexpr.find_property(sym, "Mfr_Part")
                or sexpr.find_property(sym, "PartNumber")
                or sexpr.find_property(sym, "Manufacturer_Part_Number")
            )
            val = sexpr.find_property(sym, "Value")
            fp = sexpr.find_property(sym, "Footprint")
            dnp = _is_dnp_node(sym)
            for ref in refs:
                meta[ref] = {
                    "ref": ref,
                    "lib_id": lib_id,
                    "value": val,
                    "footprint": fp,
                    "mpn": mpn,
                    "dnp": dnp,
                }
    return meta


def _read_kicadxml_meta(xml_files: list[Path]) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, str]]]]:
    """Extract optional component metadata and net pinlists from KiCad XML netlist (`*.xml`)."""
    comp_meta: dict[str, dict[str, Any]] = {}
    net_pins: dict[str, list[dict[str, str]]] = {}
    for xf in xml_files:
        try:
            root = ET.parse(xf).getroot()
        except Exception:
            continue
        if root.tag != "export":
            continue
        for comp in root.findall("./components/comp"):
            ref = comp.attrib.get("ref", "")
            if not ref:
                continue
            val = (comp.findtext("value") or "").strip()
            fp = (comp.findtext("footprint") or "").strip()
            ls = comp.find("libsource")
            lib_id = ""
            if ls is not None:
                lib = ls.attrib.get("lib", "")
                part = ls.attrib.get("part", "")
                lib_id = f"{lib}:{part}" if lib and part else part
            mpn = ""
            dnp = False
            for fld in comp.findall("./fields/field"):
                fname = fld.attrib.get("name", "").lower()
                ftxt = (fld.text or "").strip()
                if fname in ("mpn", "mfr_part", "partnumber", "manufacturer_part_number"):
                    mpn = ftxt
                if fname == "dnp" and ftxt.lower() in ("yes", "true", "1", "dnp"):
                    dnp = True
            comp_meta[ref] = {"ref": ref, "value": val, "footprint": fp, "lib_id": lib_id, "mpn": mpn, "dnp": dnp}
        for net in root.findall("./nets/net"):
            nname = net.attrib.get("name", "")
            if not nname:
                continue
            pins = [
                {"ref": n.attrib.get("ref", ""), "pad": n.attrib.get("pin", "")}
                for n in net.findall("node")
                if n.attrib.get("ref")
            ]
            net_pins[nname] = pins
    return comp_meta, net_pins


def _read_parts_lock(project_dir: Path) -> tuple[Path | None, dict[str, dict[str, Any]]]:
    for cand in (project_dir / "parts.lock.json", project_dir / "verify" / "parts.lock.json"):
        if cand.is_file():
            try:
                raw = json.loads(cand.read_text(encoding="utf-8"))
                parts = raw.get("parts", []) if isinstance(raw, dict) else []
                by_ref = {str(p["ref"]): p for p in parts if isinstance(p, dict) and p.get("ref")}
                return cand, by_ref
            except Exception:
                return cand, {}
    return None, {}


def _discover_enclosure_step(project_dir: Path) -> Path | None:
    for rel in ("enclosure.step", "enclosure.stp", "mcad/enclosure.step", "mcad/enclosure.stp"):
        p = project_dir / rel
        if p.is_file():
            return p
    for pat in ("*enclosure*.step", "*enclosure*.stp", "mcad/*.step", "mcad/*.stp"):
        matches = sorted(project_dir.glob(pat))
        if matches:
            return matches[0]
    return None


# ---------------------------------------------------------------------------
# PCB Extraction & Derived Engineering Views
# ---------------------------------------------------------------------------


def _parse_pcb(pcb_path: Path) -> dict[str, Any]:
    tree = sexpr.parse_sexpr(pcb_path.read_text(encoding="utf-8", errors="replace"), strict=True)
    if not sexpr.is_node(tree, "kicad_pcb"):
        raise ValueError(f"Not a valid KiCad PCB root in {pcb_path}")

    # 1. General thickness
    gen = sexpr.find_child(tree, "general")
    thickness_mm = sexpr.child_float(gen, "thickness", default=1.6) if gen else 1.6

    # 2. Layers
    layers: list[dict[str, Any]] = []
    copper_layers: list[str] = []
    layers_node = sexpr.find_child(tree, "layers")
    if layers_node:
        for entry in layers_node[1:]:
            if isinstance(entry, list) and len(entry) >= 3:
                lid = sexpr.atom_int(entry[0])
                lname = sexpr.atom_str(entry[1])
                ltype = sexpr.atom_str(entry[2])
                layers.append({"id": lid, "name": lname, "type": ltype})
                if lname.endswith(".Cu"):
                    copper_layers.append(lname)

    # 3. Stackup
    stackup: list[dict[str, Any]] = []
    setup = sexpr.find_child(tree, "setup")
    if setup:
        su = sexpr.find_child(setup, "stackup")
        if su:
            for lyr in sexpr.find_children(su, "layer"):
                sname = sexpr.atom_str(lyr[1]) if len(lyr) >= 2 else ""
                stype = sexpr.child_str(lyr, "type")
                sthick = sexpr.child_float(lyr, "thickness", default=0.0)
                eps = sexpr.child_float(lyr, "epsilon_r", default=0.0)
                row: dict[str, Any] = {"name": sname, "type": stype, "thickness_mm": sthick}
                if eps > 0:
                    row["epsilon_r"] = eps
                stackup.append(row)

    # 4. Outline bbox from Edge.Cuts
    edge_pts: list[tuple[float, float]] = []
    for tag in ("gr_line", "gr_rect", "gr_poly", "gr_circle", "gr_arc"):
        for g in sexpr.find_children(tree, tag):
            if sexpr.child_str(g, "layer") == "Edge.Cuts":
                edge_pts.extend(_extract_graphic_pts(g))
    ob = _bbox_from_points(edge_pts)
    if ob:
        outline_bbox_mm = {
            **ob,
            "width_mm": round(ob["max_x"] - ob["min_x"], 4),
            "height_mm": round(ob["max_y"] - ob["min_y"], 4),
        }
    else:
        outline_bbox_mm = {"min_x": 0.0, "min_y": 0.0, "max_x": 0.0, "max_y": 0.0, "width_mm": 0.0, "height_mm": 0.0}

    # 5. Board-level nets table
    net_id_to_name: dict[int, str] = {}
    net_name_to_id: dict[str, int] = {}
    for nnode in sexpr.find_children(tree, "net"):
        nid, nname = sexpr.parse_net_node(nnode)
        if nid is not None:
            net_id_to_name[nid] = nname
            if nname:
                net_name_to_id[nname] = nid

    # 6. Footprints
    footprints: list[dict[str, Any]] = []
    for fp in sexpr.find_children(tree, "footprint"):
        fp_lib = sexpr.atom_str(fp[1]) if len(fp) >= 2 else ""
        layer = sexpr.child_str(fp, "layer", default="F.Cu")
        side = "B" if layer.startswith("B.") else "F"
        fx, fy, frot = sexpr.parse_at_node(sexpr.find_child(fp, "at"))
        locked = (sexpr.find_child(fp, "locked") is not None) or any(
            not isinstance(x, list) and sexpr.atom_str(x) == "locked" for x in fp[1:]
        )

        ref = sexpr.find_property(fp, "Reference")
        val = sexpr.find_property(fp, "Value")
        mpn = (
            sexpr.find_property(fp, "MPN")
            or sexpr.find_property(fp, "Mfr_Part")
            or sexpr.find_property(fp, "Manufacturer_Part_Number")
        )
        dnp = _is_dnp_node(fp)

        # Courtyard local points
        crtyd_pts: list[tuple[float, float]] = []
        for gtag in ("fp_line", "fp_rect", "fp_poly", "fp_circle", "fp_arc"):
            for g in sexpr.find_children(fp, gtag):
                gl = sexpr.child_str(g, "layer")
                if gl in ("F.CrtYd", "B.CrtYd"):
                    crtyd_pts.extend(_extract_graphic_pts(g))

        # Pads
        pads: list[dict[str, Any]] = []
        pad_local_pts: list[tuple[float, float]] = []
        for pnode in sexpr.find_children(fp, "pad"):
            pnum = sexpr.atom_str(pnode[1]) if len(pnode) >= 2 else ""
            ptype = sexpr.atom_str(pnode[2]) if len(pnode) >= 3 else ""
            pshape = sexpr.atom_str(pnode[3]) if len(pnode) >= 4 else ""
            px, py, _ = sexpr.parse_at_node(sexpr.find_child(pnode, "at"))
            # Pad orientation in KiCad S-expression is absolute board angle
            prot = sexpr.pad_abs_angle_deg(pnode)
            snode = sexpr.find_child(pnode, "size")
            sx = sexpr.atom_float(snode[1]) if snode and len(snode) >= 2 else 0.0
            sy = sexpr.atom_float(snode[2]) if snode and len(snode) >= 3 else sx
            dnode = sexpr.find_child(pnode, "drill")
            drill_mm = 0.0
            if dnode and len(dnode) >= 2:
                # Handle (drill 0.8) or (drill oval 0.8 1.2)
                if sexpr.atom_str(dnode[1]) == "oval" and len(dnode) >= 3:
                    drill_mm = sexpr.atom_float(dnode[2])
                else:
                    drill_mm = sexpr.atom_float(dnode[1])
            lnode = sexpr.find_child(pnode, "layers")
            players = [sexpr.atom_str(x) for x in lnode[1:]] if lnode else []
            pnid, pnname = sexpr.parse_net_node(sexpr.find_child(pnode, "net"))
            if pnid is not None and not pnname:
                pnname = net_id_to_name.get(pnid, "")
            elif pnid is None and pnname:
                pnid = net_name_to_id.get(pnname)

            # Transform local pad coordinates to board coordinates
            # KiCad footprint rotation is CCW in Y-down screen coordinates -> (x*cos + y*sin, -x*sin + y*cos)
            rad = math.radians(frot)
            c, s = math.cos(rad), math.sin(rad)
            abs_x = round(fx + px * c + py * s, 4)
            abs_y = round(fy - px * s + py * c, 4)

            pad_local_pts.extend([(px - sx / 2.0, py - sy / 2.0), (px + sx / 2.0, py + sy / 2.0)])
            pads.append(
                {
                    "num": pnum,
                    "type": ptype,
                    "shape": pshape,
                    "x_mm": round(px, 4),
                    "y_mm": round(py, 4),
                    "abs_x_mm": abs_x,
                    "abs_y_mm": abs_y,
                    "rot_deg": round(prot, 3),
                    "size_x_mm": round(sx, 4),
                    "size_y_mm": round(sy, 4),
                    "drill_mm": round(drill_mm, 4),
                    "layers": players,
                    "net_id": pnid,
                    "net_name": pnname,
                }
            )

        courtyard_asym_mm = _compute_courtyard_asym(crtyd_pts if crtyd_pts else pad_local_pts)

        # 3D models
        models: list[dict[str, Any]] = []
        for mnode in sexpr.find_children(fp, "model"):
            mpath = sexpr.atom_str(mnode[1]) if len(mnode) >= 2 else ""

            def _xyz(tag: str, default: list[float]) -> list[float]:
                sub = sexpr.find_child(mnode, tag)
                xyz = sexpr.find_child(sub, "xyz") if sub else None
                if xyz and len(xyz) >= 4:
                    return [round(sexpr.atom_float(xyz[1]), 4), round(sexpr.atom_float(xyz[2]), 4), round(sexpr.atom_float(xyz[3]), 4)]
                return list(default)

            models.append(
                {
                    "path": mpath,
                    "offset_mm": _xyz("offset", [0.0, 0.0, 0.0]),
                    "scale": _xyz("scale", [1.0, 1.0, 1.0]),
                    "rotate_deg": _xyz("rotate", [0.0, 0.0, 0.0]),
                }
            )

        footprints.append(
            {
                "ref": ref,
                "value": val,
                "footprint": fp_lib,
                "mpn": mpn,
                "dnp": dnp,
                "pose": {
                    "x_mm": round(fx, 4),
                    "y_mm": round(fy, 4),
                    "rot_deg": round(frot, 3),
                    "side": side,
                    "locked": bool(locked),
                },
                "courtyard_asym_mm": courtyard_asym_mm,
                "pads": pads,
                "model3d": models,
            }
        )

    # 7. Zones (for plane_layers and keepout barriers)
    zones: list[dict[str, Any]] = []
    keepout_bboxes: list[dict[str, Any]] = []
    for znode in sexpr.find_children(tree, "zone"):
        znid_int, znname_from_net = sexpr.parse_net_node(sexpr.find_child(znode, "net"))
        znname = sexpr.child_str(znode, "net_name") or znname_from_net
        if not znname and znid_int is not None:
            znname = net_id_to_name.get(znid_int, "")
        zlayers: list[str] = []
        l1 = sexpr.find_child(znode, "layer")
        if l1 and len(l1) >= 2:
            zlayers.append(sexpr.atom_str(l1[1]))
        lmulti = sexpr.find_child(znode, "layers")
        if lmulti:
            zlayers.extend(sexpr.atom_str(x) for x in lmulti[1:])
        ko_node = sexpr.find_child(znode, "keepout")
        is_keepout_zone = ko_node is not None
        is_copper_keepout_barrier = False
        if ko_node is not None:
            tracks_rule = sexpr.child_str(ko_node, "tracks").lower()
            vias_rule = sexpr.child_str(ko_node, "vias").lower()
            pads_rule = sexpr.child_str(ko_node, "pads").lower()
            pour_rule = sexpr.child_str(ko_node, "copperpour").lower()
            # Treat only explicit `not_allowed` copper keepouts as isolation barriers
            # (never all-allowed DRC rule areas, footprint-only keepouts, or pour-only keepouts where tracks are allowed).
            any_copper_forbidden = "not_allowed" in (tracks_rule, vias_rule, pads_rule, pour_rule)
            is_copper_keepout_barrier = (
                any_copper_forbidden and tracks_rule != "allowed" and pour_rule != "allowed"
            )
        zpts: list[tuple[float, float]] = []
        poly = sexpr.find_child(znode, "polygon")
        if poly:
            zpts.extend(_extract_graphic_pts(poly))
        zbbox = _bbox_from_points(zpts)
        area_est = 0.0
        if zbbox:
            area_est = max(0.0, (zbbox["max_x"] - zbbox["min_x"]) * (zbbox["max_y"] - zbbox["min_y"]))
        if is_keepout_zone:
            if is_copper_keepout_barrier and zbbox:
                keepout_bboxes.append({"layers": zlayers, "bbox_mm": zbbox})
        else:
            for zl in zlayers:
                zones.append({"layer": zl, "net_name": znname, "area_bbox_mm2": round(area_est, 3)})

    return {
        "board": {
            "outline_bbox_mm": outline_bbox_mm,
            "thickness_mm": round(thickness_mm, 4),
            "layers": layers,
            "copper_layers": copper_layers,
            "stackup": stackup,
        },
        "net_id_to_name": net_id_to_name,
        "footprints": footprints,
        "zones": zones,
        "keepouts": keepout_bboxes,
    }


def _derive_views(
    components: list[dict[str, Any]],
    nets: list[dict[str, Any]],
    board: dict[str, Any],
    zones: list[dict[str, Any]],
    keepouts: list[dict[str, Any]],
) -> dict[str, Any]:
    comp_by_ref = {c["ref"]: c for c in components if c.get("ref")}
    net_by_name = {n["name"]: n for n in nets if n.get("name")}

    power_cats = {"mosfet", "shunt", "inductor", "connector", "fuse", "regulator", "diode", "driver"}
    series_cats = {"mosfet", "shunt", "inductor", "fuse"}
    analog_cats = {"opamp", "adc", "dac", "vref"}

    # 1. power_path_nets: non-GND nets connecting >= 2 power component terminals
    power_path_nets: list[str] = []
    for net in nets:
        nname = net["name"]
        if not nname or is_gnd_net(nname) or net["role"] == "unconnected":
            continue
        pwr_refs = {p["ref"] for p in net["pins"] if p["ref"] in comp_by_ref and comp_by_ref[p["ref"]]["category"] in power_cats}
        if len(pwr_refs) >= 2:
            power_path_nets.append(nname)

    # 2. series_bridges: candidate series power components with force pads & parseable resistance
    series_bridges: list[dict[str, Any]] = []
    for comp in components:
        if comp.get("dnp"):
            continue
        if comp["category"] not in series_cats:
            continue
        non_gnd_pads: dict[str, list[str]] = defaultdict(list)
        for p in comp["pads"]:
            nn = p.get("net_name", "")
            if nn and not is_gnd_net(nn) and not nn.startswith("unconnected-"):
                non_gnd_pads[nn].append(p["num"])
        if len(non_gnd_pads) >= 2:
            res_ohm = parse_resistance_ohm(comp.get("value", "")) if comp["category"] in ("shunt", "resistor", "fuse") else None
            series_bridges.append(
                {
                    "ref": comp["ref"],
                    "category": comp["category"],
                    "value": comp["value"],
                    "resistance_ohm": res_ohm,
                    "nets": sorted(non_gnd_pads.keys()),
                    "force_pads": {k: sorted(v) for k, v in sorted(non_gnd_pads.items())},
                }
            )

    # 3. diff_chains: differential net pairs + spatial pass-through component ordering
    diff_chains: list[dict[str, Any]] = []
    used_pairs: set[tuple[str, str]] = set()
    net_names = sorted(net_by_name.keys())
    net_name_set = set(net_names)

    for nname in net_names:
        diff_hit = _match_diff_suffix(nname)
        if diff_hit is None or diff_hit[0] != "p":
            continue
        _, prefix, sn = diff_hit
        # Match case-preserving counterpart
        mate_candidates = [prefix + sn, prefix + sn.lower()]
        mate = next((m for m in mate_candidates if m in net_name_set and m != nname), None)
        if mate:
            key = (nname, mate)
            if key not in used_pairs:
                used_pairs.add(key)
                refs_p = {p["ref"] for p in net_by_name[nname]["pins"] if p["ref"] in comp_by_ref}
                refs_n = {p["ref"] for p in net_by_name[mate]["pins"] if p["ref"] in comp_by_ref}
                shared_refs = sorted(refs_p | refs_n)
                # Order spatially from Connector -> TVS -> Series -> IC
                connectors = [r for r in shared_refs if comp_by_ref[r]["category"] == "connector"]
                if connectors:
                    anchor = comp_by_ref[connectors[0]]["pose"]
                    ax, ay = anchor["x_mm"], anchor["y_mm"]
                else:
                    ax, ay = 0.0, 0.0

                role_order = {"connector": 0, "tvs": 1, "resistor": 2, "inductor": 2, "capacitor": 2, "shunt": 2, "ic": 3}

                def _chain_sort(ref: str) -> tuple[float, int, str]:
                    c = comp_by_ref[ref]
                    dist = math.hypot(c["pose"]["x_mm"] - ax, c["pose"]["y_mm"] - ay)
                    return (round(dist, 3), role_order.get(c["category"], 2), ref)

                ordered_refs = sorted(shared_refs, key=_chain_sort)
                chain_nodes = [
                    {
                        "ref": r,
                        "role": comp_by_ref[r]["category"],
                        "x_mm": comp_by_ref[r]["pose"]["x_mm"],
                        "y_mm": comp_by_ref[r]["pose"]["y_mm"],
                    }
                    for r in ordered_refs
                ]
                diff_chains.append(
                    {
                        "prefix": prefix.rstrip("_-"),
                        "net_p": nname,
                        "net_n": mate,
                        "preset": infer_diff_preset(prefix.rstrip("_-"), nname, mate),
                        "order": chain_nodes,
                    }
                )

    # 4. analog_blocks: connected clusters of op-amp/ADC/VREF components
    analog_refs = sorted(r for r, c in comp_by_ref.items() if c["category"] in analog_cats and not c.get("dnp"))
    adj: dict[str, set[str]] = {r: set() for r in analog_refs}
    analog_net_map: dict[str, set[str]] = defaultdict(set)
    for net in nets:
        if net["role"] in ("gnd", "power", "unconnected"):
            continue
        touched_analog = [p["ref"] for p in net["pins"] if p["ref"] in adj]
        if touched_analog:
            for r in touched_analog:
                analog_net_map[r].add(net["name"])
            for i in range(len(touched_analog)):
                for j in range(i + 1, len(touched_analog)):
                    adj[touched_analog[i]].add(touched_analog[j])
                    adj[touched_analog[j]].add(touched_analog[i])

    visited: set[str] = set()
    analog_blocks: list[dict[str, Any]] = []
    for r in analog_refs:
        if r in visited:
            continue
        cluster: list[str] = []
        queue = [r]
        visited.add(r)
        while queue:
            cur = queue.pop(0)
            cluster.append(cur)
            for nb in sorted(adj[cur]):
                if nb not in visited:
                    visited.add(nb)
                    queue.append(nb)
        cluster_nets = sorted({n for cr in cluster for n in analog_net_map.get(cr, set())})
        analog_blocks.append(
            {
                "refs": sorted(cluster),
                "categories": sorted({comp_by_ref[cr]["category"] for cr in cluster}),
                "nets": cluster_nets,
            }
        )

    # 5. barrier_straddlers: components spanning >= 2 galvanic isolation domains or keepout barriers
    barrier_straddlers: list[dict[str, Any]] = []
    for comp in components:
        domains = sorted(
            {
                infer_isolation_domain(p["net_name"])
                for p in comp["pads"]
                if p.get("net_name") and not p["net_name"].startswith("unconnected-")
            }
        )
        straddles_keepout = False
        pose = comp["pose"]
        rot_deg = float(pose.get("rot_deg", 0.0)) % 360.0
        rot_key = str(int(round(rot_deg)) % 360)
        if abs((rot_deg % 90.0)) < 1e-3 and rot_key in comp["courtyard_asym_mm"]:
            cb = comp["courtyard_asym_mm"][rot_key]
        else:
            cb0 = comp["courtyard_asym_mm"].get("0", {"min_x": 0.0, "min_y": 0.0, "max_x": 0.0, "max_y": 0.0})
            corners = [
                (cb0["min_x"], cb0["min_y"]),
                (cb0["min_x"], cb0["max_y"]),
                (cb0["max_x"], cb0["min_y"]),
                (cb0["max_x"], cb0["max_y"]),
            ]
            cb = _bbox_from_points([_rotate_pt(x, y, rot_deg) for x, y in corners]) or cb0
        fx0, fy0 = pose["x_mm"] + cb["min_x"], pose["y_mm"] + cb["min_y"]
        fx1, fy1 = pose["x_mm"] + cb["max_x"], pose["y_mm"] + cb["max_y"]
        for ko in keepouts:
            kb = ko["bbox_mm"]
            if fx0 < kb["max_x"] and fx1 > kb["min_x"] and fy0 < kb["max_y"] and fy1 > kb["min_y"]:
                straddles_keepout = True
                break
        if len(domains) >= 2 or straddles_keepout or comp["category"] == "isolator":
            reasons = []
            if len(domains) >= 2:
                reasons.append("multi_isolation_domain")
            if straddles_keepout:
                reasons.append("keepout_barrier_crossing")
            if comp["category"] == "isolator":
                reasons.append("isolator_component")
            barrier_straddlers.append(
                {
                    "ref": comp["ref"],
                    "category": comp["category"],
                    "domains": domains,
                    "galvanic": bool(len(domains) >= 2 or comp["category"] == "isolator"),
                    "reasons": reasons,
                }
            )

    # 6. plane_layers: inner copper layers dominated by single-net ground/power zones
    copper_layers = board.get("copper_layers", [])
    inner_layers = [l for l in copper_layers if l not in ("F.Cu", "B.Cu")]
    plane_layers: list[dict[str, Any]] = []
    for lyr in inner_layers:
        l_zones = [z for z in zones if z["layer"] == lyr and z.get("net_name")]
        if not l_zones:
            continue
        area_by_net: dict[str, float] = defaultdict(float)
        count_by_net: dict[str, int] = defaultdict(int)
        for z in l_zones:
            area_by_net[z["net_name"]] += max(z.get("area_bbox_mm2", 0.0), 1.0)
            count_by_net[z["net_name"]] += 1
        total_area = sum(area_by_net.values())
        dom_net, dom_area = max(area_by_net.items(), key=lambda kv: kv[1])
        frac = dom_area / total_area if total_area > 0 else 0.0
        role = infer_net_role(dom_net)
        if frac >= 0.50 and role in ("gnd", "power"):
            plane_layers.append(
                {
                    "layer": lyr,
                    "dominant_net": dom_net,
                    "role": role,
                    "dominance_fraction": round(frac, 4),
                    "zone_count": count_by_net[dom_net],
                }
            )

    return {
        "power_path_nets": sorted(power_path_nets),
        "series_bridges": series_bridges,
        "diff_chains": diff_chains,
        "analog_blocks": analog_blocks,
        "barrier_straddlers": barrier_straddlers,
        "plane_layers": plane_layers,
    }


# ---------------------------------------------------------------------------
# Builder & Incremental Hash-Checked Cache
# ---------------------------------------------------------------------------


def _discover_project_inputs(project_dir: Path, *, explicit_pcb: str | Path | None = None) -> dict[str, Any]:
    pro = sorted(
        p for p in project_dir.glob("*.kicad_pro") if p.is_file() and not report_mod.is_ignored_kicad_filename(p.name)
    )
    dru = sorted(
        p for p in project_dir.glob("*.kicad_dru") if p.is_file() and not report_mod.is_ignored_kicad_filename(p.name)
    )
    xml = sorted(
        p for p in project_dir.glob("*.xml") if p.is_file() and not report_mod.is_ignored_kicad_filename(p.name)
    )
    pcb_path = report_mod.discover_pcb(project_dir, explicit_pcb=explicit_pcb, strict=True)
    pro_path = pro[0] if pro else None
    sch = _discover_schematic_tree(project_dir, pro_path, pcb_path)
    lock_path, lock_by_ref = _read_parts_lock(project_dir)
    enc_step = _discover_enclosure_step(project_dir)
    return {
        "pcb": pcb_path,
        "sch": sch,
        "xml": xml,
        "pro": pro_path,
        "dru": dru[0] if dru else None,
        "lock_path": lock_path,
        "lock_by_ref": lock_by_ref,
        "enclosure_step": enc_step,
    }


def _compute_input_hashes(inputs: dict[str, Any]) -> dict[str, str | None]:
    if inputs["pcb"] is not None:
        sch_sources = inputs["sch"]
    else:
        sch_sources = list(inputs["sch"]) + list(inputs["xml"])
    return {
        "pcb": report_mod.sha256_file(inputs["pcb"]),
        "sch": report_mod.sha256_files_combined(sch_sources) if sch_sources else None,
        "pro": report_mod.sha256_file(inputs["pro"]),
        "dru": report_mod.sha256_file(inputs["dru"]),
        "lock": report_mod.sha256_file(inputs["lock_path"]),
        "enclosure_step": report_mod.sha256_file(inputs["enclosure_step"]),
        "tool": report_mod.sha256_files_combined([Path(__file__), Path(sexpr.__file__)]),
    }


def _compute_ir_digest(ir_dict: dict[str, Any]) -> str:
    """Compute canonical SHA-256 over IR contents excluding `project_dir`, `hashes.ir`, and private `_` keys."""
    body = {k: v for k, v in ir_dict.items() if not str(k).startswith("_") and k != "project_dir"}
    hashes_copy = dict(body.get("hashes") or {})
    hashes_copy["ir"] = None
    body["hashes"] = hashes_copy
    canonical_bytes = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(canonical_bytes).hexdigest()


def load_design_ir(
    ir_path: str | Path,
    project_dir: str | Path | None = None,
    *,
    pcb_path: str | Path | None = None,
) -> dict[str, Any] | None:
    """Load cached `design.ir.json`; verifies internal `hashes.ir` integrity and (if given) `project_dir` input hashes."""
    p = Path(ir_path)
    if not p.is_file():
        return None
    try:
        cached = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(cached, dict) or cached.get("schema") != SCHEMA_VERSION:
        return None
    cached_h = cached.get("hashes")
    if not isinstance(cached_h, dict):
        return None
    stored_ir_hash = cached_h.get("ir")
    if not isinstance(stored_ir_hash, str) or stored_ir_hash != _compute_ir_digest(cached):
        return None
    if project_dir is not None:
        try:
            inputs = _discover_project_inputs(Path(project_dir).resolve(), explicit_pcb=pcb_path)
        except Exception:
            return None
        curr_h = _compute_input_hashes(inputs)
        for k, v in curr_h.items():
            if cached_h.get(k) != v:
                return None
    return cached


def build_design_ir(
    project_dir: str | Path,
    *,
    out_path: str | Path | None = None,
    force: bool = False,
    pcb_path: str | Path | None = None,
) -> dict[str, Any]:
    """Build (or incrementally reuse) `pcb.design_ir.v1` for `project_dir`."""
    pdir = Path(project_dir).resolve()
    target_out = Path(out_path).resolve() if out_path else (pdir / "verify" / "design.ir.json")

    if not force:
        cached = load_design_ir(target_out, project_dir=pdir, pcb_path=pcb_path)
        if cached is not None:
            cached_copy = dict(cached)
            cached_copy["_cache_hit"] = True
            return cached_copy

    inputs = _discover_project_inputs(pdir, explicit_pcb=pcb_path)
    if inputs["pcb"] is None and not inputs["sch"] and not inputs["xml"]:
        raise ValueError(f"No KiCad project inputs (.kicad_pcb, .kicad_sch, or XML netlist) found in {pdir}")

    hashes = _compute_input_hashes(inputs)

    sch_meta = _read_schematic_meta(inputs["sch"])
    # Only merge KiCad XML netlists when no .kicad_pcb is present (avoid stale XML overriding PCB truth)
    if inputs["pcb"] is None:
        xml_meta, xml_net_pins = _read_kicadxml_meta(inputs["xml"])
    else:
        xml_meta, xml_net_pins = {}, {}
    lock_by_ref: dict[str, dict[str, Any]] = inputs["lock_by_ref"]

    if inputs["pcb"] is not None:
        pcb_data = _parse_pcb(inputs["pcb"])
    else:
        pcb_data = {
            "board": {
                "outline_bbox_mm": {"min_x": 0.0, "min_y": 0.0, "max_x": 0.0, "max_y": 0.0, "width_mm": 0.0, "height_mm": 0.0},
                "thickness_mm": 1.6,
                "layers": [],
                "copper_layers": [],
                "stackup": [],
            },
            "net_id_to_name": {},
            "footprints": [],
            "zones": [],
            "keepouts": [],
        }

    # Merge components from PCB footprints + schematic/XML/lock metadata
    components: list[dict[str, Any]] = []
    seen_refs: set[str] = set()
    net_pins_acc: dict[str, list[dict[str, str]]] = defaultdict(list)
    dnp_conflicts: list[dict[str, Any]] = []

    def _lock_dnp(lm: dict[str, Any]) -> bool | None:
        if "dnp" not in lm:
            return None
        v = lm["dnp"]
        if isinstance(v, bool):
            return v
        return None

    for fp in pcb_data["footprints"]:
        ref = fp["ref"]
        if ref:
            seen_refs.add(ref)
        sm = sch_meta.get(ref, {})
        lm = lock_by_ref.get(ref, {})
        value = fp["value"] or sm.get("value") or str(lm.get("value", ""))
        footprint = fp["footprint"] or sm.get("footprint") or str(lm.get("footprint", ""))
        mpn = fp["mpn"] or sm.get("mpn") or str(lm.get("mpn", ""))
        lib_id = sm.get("lib_id") or str(lm.get("symbol", ""))
        # PCB is authoritative when present; record any sch/lock disagreement in dnp_conflicts
        dnp = bool(fp["dnp"])
        src_dnp: dict[str, bool] = {"pcb": dnp}
        if ref in sch_meta:
            src_dnp["sch"] = bool(sm.get("dnp"))
        ld = _lock_dnp(lm)
        if ld is not None:
            src_dnp["lock"] = ld
        if len(set(src_dnp.values())) > 1:
            dnp_conflicts.append(
                {
                    "ref": ref,
                    "authoritative_source": "pcb",
                    "authoritative_dnp": dnp,
                    "sources": src_dnp,
                }
            )
        cat = infer_component_category(ref, value, footprint, lib_id, lm)
        comp = {
            "ref": ref,
            "value": value,
            "footprint": footprint,
            "mpn": mpn,
            "lib_id": lib_id,
            "dnp": dnp,
            "category": cat,
            "class": cat,
            "pose": fp["pose"],
            "courtyard_asym_mm": fp["courtyard_asym_mm"],
            "pads": fp["pads"],
            "model3d": fp["model3d"],
        }
        components.append(comp)
        for p in fp["pads"]:
            nn = p.get("net_name", "")
            if nn:
                net_pins_acc[nn].append({"ref": ref, "pad": p["num"]})

    # Include schematic/XML-only components (e.g., pre-PCB stage)
    for ref in sorted((set(sch_meta.keys()) | set(xml_meta.keys())) - seen_refs):
        sm = sch_meta.get(ref, {})
        xm = xml_meta.get(ref, {})
        lm = lock_by_ref.get(ref, {})
        value = sm.get("value") or xm.get("value") or str(lm.get("value", ""))
        footprint = sm.get("footprint") or xm.get("footprint") or str(lm.get("footprint", ""))
        mpn = sm.get("mpn") or xm.get("mpn") or str(lm.get("mpn", ""))
        lib_id = sm.get("lib_id") or xm.get("lib_id") or str(lm.get("symbol", ""))
        if ref in sch_meta:
            auth_src = "sch"
            dnp = bool(sm.get("dnp"))
        else:
            auth_src = "xml"
            dnp = bool(xm.get("dnp"))
        src_dnp_pre: dict[str, bool] = {}
        if ref in sch_meta:
            src_dnp_pre["sch"] = bool(sm.get("dnp"))
        if ref in xml_meta:
            src_dnp_pre["xml"] = bool(xm.get("dnp"))
        ld = _lock_dnp(lm)
        if ld is not None:
            src_dnp_pre["lock"] = ld
        if len(set(src_dnp_pre.values())) > 1:
            dnp_conflicts.append(
                {
                    "ref": ref,
                    "authoritative_source": auth_src,
                    "authoritative_dnp": dnp,
                    "sources": src_dnp_pre,
                }
            )
        cat = infer_component_category(ref, value, footprint, lib_id, lm)
        components.append(
            {
                "ref": ref,
                "value": value,
                "footprint": footprint,
                "mpn": mpn,
                "lib_id": lib_id,
                "dnp": dnp,
                "category": cat,
                "class": cat,
                "pose": {"x_mm": 0.0, "y_mm": 0.0, "rot_deg": 0.0, "side": "F", "locked": False},
                "courtyard_asym_mm": _compute_courtyard_asym([]),
                "pads": [],
                "model3d": [],
            }
        )

    components.sort(key=lambda c: c["ref"])
    dnp_conflicts.sort(key=lambda x: x["ref"])

    # Merge XML net pinlists only when PCB had none
    if inputs["pcb"] is None:
        for nn, pins in xml_net_pins.items():
            if nn not in net_pins_acc:
                net_pins_acc[nn].extend(pins)

    # Compute total_cap_uf per net over non-DNP capacitors between net and GND
    cap_uf_by_net: dict[str, float] = defaultdict(float)
    for comp in components:
        if comp["dnp"] or comp["category"] != "capacitor":
            continue
        cap_uf = parse_capacitance_uf(comp["value"])
        if cap_uf is None or cap_uf <= 0:
            continue
        pad_nets = sorted({p["net_name"] for p in comp["pads"] if p.get("net_name")})
        if not pad_nets:
            # Fallback to net_pins_acc (schematic/XML-only stage)
            pad_nets = sorted({nn for nn, pins in net_pins_acc.items() if any(p["ref"] == comp["ref"] for p in pins)})
        gnd_sides = [n for n in pad_nets if is_gnd_net(n)]
        non_gnd_sides = [n for n in pad_nets if not is_gnd_net(n) and not n.startswith("unconnected-")]
        if gnd_sides and len(non_gnd_sides) == 1:
            cap_uf_by_net[non_gnd_sides[0]] += cap_uf

    name_to_id = {v: k for k, v in pcb_data["net_id_to_name"].items() if v}
    all_net_names = sorted(set(net_pins_acc.keys()) | set(name_to_id.keys()))
    nets: list[dict[str, Any]] = []
    for nn in all_net_names:
        if not nn:
            continue
        pins_dedup = sorted(
            {(p["ref"], p["pad"]) for p in net_pins_acc.get(nn, [])},
            key=lambda x: (x[0], x[1]),
        )
        nets.append(
            {
                "id": name_to_id.get(nn),
                "name": nn,
                "role": infer_net_role(nn),
                "pins": [{"ref": r, "pad": p} for r, p in pins_dedup],
                "total_cap_uf": round(cap_uf_by_net.get(nn, 0.0), 6),
            }
        )

    derived = _derive_views(components, nets, pcb_data["board"], pcb_data["zones"], pcb_data["keepouts"])
    derived["dnp_conflicts"] = dnp_conflicts

    ir_body: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "project_dir": str(pdir),
        "hashes": {**hashes, "ir": None},
        "board": pcb_data["board"],
        "components": components,
        "nets": nets,
        "derived": derived,
    }
    ir_body["hashes"]["ir"] = _compute_ir_digest(ir_body)

    # Atomic write
    target_out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".design_ir_", suffix=".json", dir=str(target_out.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(ir_body, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp_name, target_out)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass

    ir_body["_cache_hit"] = False
    return ir_body


# ---------------------------------------------------------------------------
# Self-Test
# ---------------------------------------------------------------------------


def self_test() -> dict[str, Any]:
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
      (layer "In1.Cu" (type "copper") (thickness 0.035))
      (layer "In2.Cu" (type "copper") (thickness 0.035))
      (layer "B.Cu" (type "copper") (thickness 0.035))
    )
  )
  (net 0 "")
  (net 1 "GND")
  (net 2 "VIN_24V")
  (net 3 "VBUS_SENSE")
  (net 4 "VOUT_3V3")
  (net 5 "BUS_DP")
  (net 6 "BUS_DM")
  (net 7 "AIN_SENSE")
  (net 8 "GND_ISO")
  (gr_rect (start 0 0) (end 60 40) (layer "Edge.Cuts"))
  (footprint "Connector:Conn_01x02" (layer "F.Cu") (at 5 10 0) (locked)
    (property "Reference" "J1") (property "Value" "PWR_IN")
    (fp_rect (start -2 -3) (end 4 3) (layer "F.CrtYd"))
    (pad "1" thru_hole rect (at 0 -1.27 0) (size 1.6 1.6) (drill 0.9) (layers "*.Cu") (net 2 "VIN_24V"))
    (pad "2" thru_hole circle (at 0 1.27 0) (size 1.6 1.6) (drill 0.9) (layers "*.Cu") (net 1 "GND"))
    (model "${KICAD_3D}/conn.step" (offset (xyz 0 0 1.2)) (scale (xyz 1 1 1)) (rotate (xyz 0 0 90)))
  )
  (footprint "Resistor_SMD:R_Shunt_2512" (layer "F.Cu") (at 15 10 0)
    (property "Reference" "R1") (property "Value" "10mR")
    (pad "1" smd rect (at -2.8 0 0) (size 1.2 3.0) (layers "F.Cu") (net 2 "VIN_24V"))
    (pad "2" smd rect (at 2.8 0 0) (size 1.2 3.0) (layers "F.Cu") (net 3 "VBUS_SENSE"))
  )
  (footprint "Package_SO:SOIC-8" (layer "F.Cu") (at 25 10 0)
    (property "Reference" "U1") (property "Value" "BUCK_REG")
    (pad "1" smd rect (at -2 -1 0) (size 1.0 0.6) (layers "F.Cu") (net 3 "VBUS_SENSE"))
    (pad "2" smd rect (at 2 -1 0) (size 1.0 0.6) (layers "F.Cu") (net 4 "VOUT_3V3"))
    (pad "3" smd rect (at 0 1 0) (size 1.0 0.6) (layers "F.Cu") (net 1 "GND"))
  )
  (footprint "Capacitor_SMD:C_0603" (layer "F.Cu") (at 30 10 0)
    (property "Reference" "C1") (property "Value" "10uF")
    (pad "1" smd rect (at -0.8 0 0) (size 0.8 0.9) (layers "F.Cu") (net 4 "VOUT_3V3"))
    (pad "2" smd rect (at 0.8 0 0) (size 0.8 0.9) (layers "F.Cu") (net 1 "GND"))
  )
  (footprint "Capacitor_SMD:C_0603" (layer "F.Cu") (at 32 10 0)
    (property "Reference" "C2") (property "Value" "100nF")
    (pad "1" smd rect (at -0.8 0 0) (size 0.8 0.9) (layers "F.Cu") (net 4 "VOUT_3V3"))
    (pad "2" smd rect (at 0.8 0 0) (size 0.8 0.9) (layers "F.Cu") (net 1 "GND"))
  )
  (footprint "Capacitor_SMD:C_0603" (layer "F.Cu") (at 34 10 0)
    (attr dnp)
    (property "Reference" "C3") (property "Value" "47uF")
    (pad "1" smd rect (at -0.8 0 0) (size 0.8 0.9) (layers "F.Cu") (net 4 "VOUT_3V3"))
    (pad "2" smd rect (at 0.8 0 0) (size 0.8 0.9) (layers "F.Cu") (net 1 "GND"))
  )
  (footprint "Connector:Data_Conn" (layer "F.Cu") (at 5 30 0)
    (property "Reference" "J2") (property "Value" "DATA_CONN")
    (pad "1" smd rect (at 0 -0.5 0) (size 0.8 0.5) (layers "F.Cu") (net 5 "BUS_DP"))
    (pad "2" smd rect (at 0 0.5 0) (size 0.8 0.5) (layers "F.Cu") (net 6 "BUS_DM"))
  )
  (footprint "Package_SOT:SOT-23-6" (layer "F.Cu") (at 12 30 0)
    (property "Reference" "D1") (property "Value" "TVS_ESD")
    (pad "1" smd rect (at 0 -0.5 0) (size 0.6 0.4) (layers "F.Cu") (net 5 "BUS_DP"))
    (pad "2" smd rect (at 0 0.5 0) (size 0.6 0.4) (layers "F.Cu") (net 6 "BUS_DM"))
  )
  (footprint "Package_QFP:LQFP-32" (layer "F.Cu") (at 28 30 0)
    (property "Reference" "U2") (property "Value" "CTRL_IC")
    (pad "1" smd rect (at -4 -0.5 0) (size 0.8 0.4) (layers "F.Cu") (net 5 "BUS_DP"))
    (pad "2" smd rect (at -4 0.5 0) (size 0.8 0.4) (layers "F.Cu") (net 6 "BUS_DM"))
  )
  (footprint "Package_SO:SOIC-8" (layer "F.Cu") (at 42 20 0)
    (property "Reference" "U3") (property "Value" "OPAMP_TIA")
    (pad "1" smd rect (at -2 0 0) (size 0.8 0.5) (layers "F.Cu") (net 7 "AIN_SENSE"))
    (pad "2" smd rect (at 2 0 0) (size 0.8 0.5) (layers "F.Cu") (net 1 "GND"))
  )
  (footprint "Package_SO:SOIC-8" (layer "F.Cu") (at 50 20 0)
    (property "Reference" "U4") (property "Value" "ADC_16B")
    (pad "1" smd rect (at -2 0 0) (size 0.8 0.5) (layers "F.Cu") (net 7 "AIN_SENSE"))
    (pad "2" smd rect (at 2 0 0) (size 0.8 0.5) (layers "F.Cu") (net 1 "GND"))
  )
  (footprint "Package_SO:SOIC-8W" (layer "F.Cu") (at 45 34 0)
    (property "Reference" "U5") (property "Value" "DIG_ISOLATOR")
    (pad "1" smd rect (at -3 0 0) (size 1.0 0.6) (layers "F.Cu") (net 1 "GND"))
    (pad "2" smd rect (at 3 0 0) (size 1.0 0.6) (layers "F.Cu") (net 8 "GND_ISO"))
  )
  (footprint "Connector:Conn_Rot90" (layer "F.Cu") (at 10 20 90)
    (property "Reference" "J3") (property "Value" "ROT90_HDR")
    (fp_rect (start 0 -1) (end 10 1) (layer "F.CrtYd"))
    (pad "1" smd rect (at 2 0 90) (size 1.0 1.0) (layers "F.Cu") (net 1 "GND"))
    (pad "2" smd rect (at 8 0 90) (size 1.0 1.0) (layers "F.Cu") (net 1 "GND"))
  )
  (zone (net "GND") (layer "In1.Cu")
    (polygon (pts (xy 1 1) (xy 59 1) (xy 59 39) (xy 1 39)))
  )
  (zone (net 0) (layer "F.Cu")
    (keepout (tracks not_allowed) (vias not_allowed) (pads not_allowed) (copperpour not_allowed) (footprints allowed))
    (polygon (pts (xy 8 12) (xy 12 12) (xy 12 16) (xy 8 16)))
  )
  (zone (net 0) (layer "F.Cu")
    (keepout (tracks allowed) (vias allowed) (pads allowed) (copperpour allowed) (footprints allowed))
    (polygon (pts (xy 28 8) (xy 36 8) (xy 36 12) (xy 28 12)))
  )
)"""
    # Value parsers & net-role / isolation-domain unit assertions
    assert abs((parse_capacitance_uf(".1uF") or 0.0) - 0.1) < 1e-9
    assert abs((parse_capacitance_uf("0,1uF") or 0.0) - 0.1) < 1e-9
    assert abs((parse_resistance_ohm("1MOhm") or 0.0) - 1e6) < 1e-3
    assert abs((parse_resistance_ohm("1mOhm") or 0.0) - 1e-3) < 1e-9
    assert abs((parse_resistance_ohm("10kΩ") or 0.0) - 1e4) < 1e-3
    assert infer_net_role("+3.3V") == "power"
    assert infer_net_role("AVCC") == "power"
    assert infer_isolation_domain("MISO") == "default"
    assert infer_isolation_domain("SPI1_MISO") == "default"
    assert infer_isolation_domain("GND_ISO") == "iso"
    assert infer_net_role("ENC_A") == "signal" and infer_net_role("ENC_B") == "signal"
    # RefDes precedence & stripped library nickname assertions
    assert infer_component_category("C1", "22uF", "CustomPwr:CP_Radial", "CustomPwr:C_Pol") == "capacitor"
    assert infer_component_category("H1", "M3 NPTH", "CustomPwr:MountingHole_3.2mm", "CustomPwr:MH") == "mounting_hole"
    assert infer_component_category("J3", "CAN_CONN", "Connector_Generic_MountingPin:Conn_01x03_MountingPin", "Connector_Generic_MountingPin:Conn_01x03_MountingPin") == "connector"
    assert infer_component_category("U1", "OPA2365A", "Package_SO:SOIC-8", "CustomAnalog:OPA2365A") == "opamp"
    assert infer_component_category("U3", "PCM1821", "Package_SO:TSSOP-20", "CustomAnalog:PCM1821") == "adc"
    assert infer_component_category("U5", "LT3042", "Package_DFN:DFN-10", "CustomAnalog:LT3042") == "regulator"
    assert infer_component_category("U5", "STM32G071", "CustomPwr:LQFP-32", "CustomPwr:STM32G071") == "mcu"
    assert _match_diff_suffix("A1_H") is None and _match_diff_suffix("A1_L") is None
    assert _match_diff_suffix("CAN_H") == ("p", "CAN", "_L")
    assert _match_diff_suffix("CANH") == ("p", "CAN", "L")
    assert infer_diff_preset("MIC_L", "MIC_L_P", "MIC_L_N") == "analog_balanced"

    with tempfile.TemporaryDirectory(prefix="pcbkit_ir_test_") as td:
        proj = Path(td)
        # Empty dir must raise ValueError
        empty_dir = proj / "empty"
        empty_dir.mkdir()
        try:
            build_design_ir(empty_dir)
            raise AssertionError("Expected ValueError on empty directory")
        except ValueError:
            pass

        # Truncated PCB must raise ValueError under strict=True
        trunc_dir = proj / "trunc"
        trunc_dir.mkdir()
        (trunc_dir / "bad.kicad_pcb").write_text("(kicad_pcb (version 20241229) (general (thickness 1.6)\n", encoding="utf-8")
        try:
            build_design_ir(trunc_dir)
            raise AssertionError("Expected ValueError on truncated PCB")
        except ValueError:
            pass

        (proj / "board.kicad_pcb").write_text(synthetic_pcb, encoding="utf-8")
        # Autosave file must be ignored in favor of real board.kicad_pcb
        (proj / "_autosave-board.kicad_pcb").write_text("(kicad_pcb (version 20241229))\n", encoding="utf-8")
        (proj / "board.kicad_pro").write_text('{"board": {}}\n', encoding="utf-8")
        (proj / "parts.lock.json").write_text(
            json.dumps(
                {
                    "parts": [
                        {"ref": "U1", "mpn": "REG-SYNTH-3V3", "category": "regulator"},
                        {"ref": "C1", "dnp": True},  # Conflicts with populated PCB C1!
                    ]
                }
            ),
            encoding="utf-8",
        )

        ir1 = build_design_ir(proj)
        assert ir1["schema"] == SCHEMA_VERSION
        assert ir1["_cache_hit"] is False
        assert ir1["board"]["outline_bbox_mm"]["width_mm"] == 60.0
        assert ir1["board"]["outline_bbox_mm"]["height_mm"] == 40.0

        # Check total_cap_uf on VOUT_3V3: PCB C1=10uF (populated despite lock dnp:true!) + C2=0.1uF = 10.1uF (excluding PCB DNP C3=47uF!)
        vout = next(n for n in ir1["nets"] if n["name"] == "VOUT_3V3")
        assert abs(vout["total_cap_uf"] - 10.1) < 1e-5, f"Expected 10.1uF, got {vout['total_cap_uf']}"
        assert any(c["ref"] == "C1" and c["authoritative_dnp"] is False for c in ir1["derived"]["dnp_conflicts"])

        # Check asymmetric courtyard & 3D model on J1, plus 90-deg rotated J3 courtyard matching pad coords (y=10..20!)
        j1 = next(c for c in ir1["components"] if c["ref"] == "J1")
        assert j1["pose"]["locked"] is True
        assert j1["courtyard_asym_mm"]["0"]["max_x"] == 4.0
        assert j1["courtyard_asym_mm"]["0"]["min_x"] == -2.0
        assert j1["courtyard_asym_mm"]["180"]["min_x"] == -4.0
        assert j1["model3d"][0]["offset_mm"] == [0.0, 0.0, 1.2]

        j3 = next(c for c in ir1["components"] if c["ref"] == "J3")
        assert j3["courtyard_asym_mm"]["90"]["min_y"] == -10.0 and j3["courtyard_asym_mm"]["90"]["max_y"] == 0.0
        # World y of J3 at (10, 20) rot=90 is [10, 20], crossing keepout y=[12, 16]!
        assert any(bs["ref"] == "J3" and "keepout_barrier_crossing" in bs["reasons"] for bs in ir1["derived"]["barrier_straddlers"])
        # All-allowed rule area over C1/C2 (x=28..36, y=8..12) must NOT flag C1/C2 as barrier straddlers!
        assert not any(bs["ref"] in ("C1", "C2") for bs in ir1["derived"]["barrier_straddlers"])

        # Derived views (including KiCad 10 zone without net_name -> plane_layers!)
        d = ir1["derived"]
        assert "VIN_24V" in d["power_path_nets"] and "VBUS_SENSE" in d["power_path_nets"]
        assert any(sb["ref"] == "R1" and abs((sb["resistance_ohm"] or 0.0) - 0.01) < 1e-6 for sb in d["series_bridges"])
        assert len(d["diff_chains"]) == 1
        assert [x["ref"] for x in d["diff_chains"][0]["order"]] == ["J2", "D1", "U2"]
        assert len(d["analog_blocks"]) == 1 and set(d["analog_blocks"][0]["refs"]) == {"U3", "U4"}
        assert any(bs["ref"] == "U5" for bs in d["barrier_straddlers"])
        assert any(pl["layer"] == "In1.Cu" and pl["dominant_net"] == "GND" for pl in d["plane_layers"])

        # Incremental cache hit check
        ir2 = build_design_ir(proj)
        assert ir2["_cache_hit"] is True
        assert ir2["hashes"]["ir"] == ir1["hashes"]["ir"]

        # Relocation invariance check (Fable P0-5 / Carbon P0-2): copy workspace to another path -> identical hashes.ir!
        proj_copy = proj.parent / (proj.name + "_relocated")
        proj_copy.mkdir()
        try:
            for fname in ("board.kicad_pcb", "board.kicad_pro", "parts.lock.json"):
                (proj_copy / fname).write_bytes((proj / fname).read_bytes())
            ir_reloc = build_design_ir(proj_copy)
            assert ir_reloc["hashes"]["ir"] == ir1["hashes"]["ir"], "hashes.ir must not depend on project_dir path!"
        finally:
            import shutil as _shutil
            _shutil.rmtree(proj_copy, ignore_errors=True)

        # Tampered design.ir.json (empty components with old hash) must invalidate cache and rebuild!
        ir_file = proj / "verify" / "design.ir.json"
        tampered = json.loads(ir_file.read_text(encoding="utf-8"))
        tampered["components"] = []
        ir_file.write_text(json.dumps(tampered, indent=2), encoding="utf-8")
        ir3 = build_design_ir(proj)
        assert ir3["_cache_hit"] is False
        assert len(ir3["components"]) == len(ir1["components"])

    return {
        "module": "core.pcbkit.design_ir",
        "self_test": "PASS",
        "checks": [
            "outline_stackup_extraction",
            "kicad10_zone_net_without_net_name",
            "non_dnp_total_cap_uf_and_dnp_conflicts",
            "courtyard_asym_90deg_rotation_and_keepout_barrier",
            "allowed_rule_area_not_barrier",
            "ir_cache_tamper_invalidation",
            "strict_parser_and_empty_dir_rejection",
            "value_parsers_and_anchored_net_roles",
            "autosave_pcb_ignored",
        ],
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Build unified Design IR (pcb.design_ir.v1)")
    ap.add_argument("--self-test", action="store_true", help="Run built-in self-test")
    ap.add_argument("--project-dir", type=str, help="KiCad project directory")
    ap.add_argument("--pcb", type=str, default=None, help="Explicit .kicad_pcb path (overrides auto-discovery)")
    ap.add_argument("--out", type=str, default=None, help="Output IR JSON path (default: <project>/verify/design.ir.json)")
    ap.add_argument("--force", action="store_true", help="Rebuild even if input hashes match cached IR")
    args = ap.parse_args()

    if args.self_test:
        print(json.dumps(self_test(), indent=2))
        sys.exit(0)
    if not args.project_dir:
        ap.error("--project-dir is required unless --self-test is given")

    ir = build_design_ir(args.project_dir, out_path=args.out, force=args.force, pcb_path=args.pcb)
    summary = {
        "schema": ir["schema"],
        "cache_hit": ir.get("_cache_hit", False),
        "hashes": ir["hashes"],
        "component_count": len(ir["components"]),
        "net_count": len(ir["nets"]),
        "derived_counts": {k: len(v) for k, v in ir["derived"].items()},
    }
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()

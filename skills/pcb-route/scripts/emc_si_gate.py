#!/usr/bin/env python3
"""Universal geometric EMC/EMI/SI verification gate for KiCad 9/10 .kicad_pcb files (v6.2.0).

Directly parses `.kicad_pcb` copper geometry (pads, segments, arcs, vias, filled zones,
and physical stackup layers — supporting both KiCad 8/9 2-arg and KiCad 10 1-arg net
syntax) with strict fail-closed validation (ZERO vacuous PASS on empty, corrupt,
unrouted, or typo-ridden inputs) to mechanically audit universal EMC/SI failure modes:

  1. ESD Physical Pass-Through Order (`ESD_TVS_BYPASSED`):
     Constructs the per-layer copper + via topology graph for each declared protection
     net and subtracts TVS pad copper. Any surviving connector -> IC path exits 3.
  2. Unshielded Adjacent-Layer Broadside Crosstalk & Kelvin-vs-Switching Projection
     Overlap (`BROADSIDE_CROSSTALK_OVERLAP`, `KELVIN_SW_PROJECTION_OVERLAP`):
     Unions parallel intersecting copper polygons across unshielded adjacent signal
     layers (immune to segment-split double counting) and checks full XY copper
     projection (pads + traces + vias + filled zones) between sensitive and aggressor nets.
  3. Differential Pair Same-Layer, Symmetric Parallel Coupling & Skew
     (`DIFF_PAIR_SPLIT_LAYER`, `DIFF_PAIR_LOW_COUPLING`, `DIFF_PAIR_SKEW`):
     Enforces identical routing layers (no split layers or reference-plane intrusion),
     P/N-symmetric 1-to-1 clamped parallel coupling ratio, and maximum length skew.
  4. Switching Node Radiating Area/Length & Layer-Span-Verified Stitch Vias
     (`SW_NODE_TOO_LONG`, `MISSING_STITCH_VIA`):
     Includes pads + traces + vias + filled zones in SW copper area and verifies
     reference stitch vias actually span/overlap the signal via's copper layers.
  5. Analog Rail Digital Leakage & High-Speed ESD Parasitic Capacitance
     (`AVDD_DIGITAL_LEAKAGE`, `ESD_CAPACITANCE_EXCEEDED`).
  6. Same-Layer 3W Clock/Aggressor-to-Sensitive Spacing (`CLOCK_3W_SPACING_VIOLATION`):
     Checks copper edge-to-edge clearance >= max(3W, min_spacing_mm) on same-layer
     clock/aggressor vs sensitive/analog traces.
  7. Return-Path Detour & Plane-Split Void Crossing (`RETURN_PATH_DETOUR`):
     Checks high-speed/clock/diff traces for unbacked reference-plane split crossings
     and reference-layer transitions lacking a stitch via within max(2.0 mm, lambda_knee/20).

Unified Semantic Exit Codes:
    0 = PASS (zero EMC/SI violations on non-empty, validated routed board)
    1 = TOOL_MISSING (required geometric dependency e.g. shapely missing)
    3 = DESIGN_VIOLATION (one or more EMC/SI violations detected)
    4 = VALIDATION_INCOMPLETE / INTERNAL_ERROR (missing/corrupt/empty/unrouted PCB,
        unknown spec keys, undeclared/nonexistent nets, or uncaught exception)
    5 = UNSOUND_TAMPER (reserved for contract consistency)
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import heapq
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

EXIT_PASS = 0
EXIT_TOOL_MISSING = 1
EXIT_DESIGN_VIOLATION = 3
EXIT_VALIDATION_INCOMPLETE = 4
EXIT_UNSOUND_TAMPER = 5

EXAMPLE_SPEC = {
    "_example_template": True,
    "notes": (
        "Diff-pair coupling counts same-layer parallel segments (<=15 deg) with edge_gap <= max_gap = 1.5 * target_gap_mm. "
        "Set target_gap_mm to the actual board .kicad_pro diff_pair_gap; inflating target_gap_mm triggers DIFF_PAIR_TARGET_GAP_INFLATED."
    ),
    "diff_pairs": [
        {
            "p": "DP_P",
            "n": "DP_N",
            "target_gap_mm": 0.20,
            "max_skew_mm": 0.5,
            "min_coupling": 0.6,
            "notes": "max_gap = 1.5 * target_gap_mm",
        }
    ],
    "reference_nets": ["GND"],
}
TOOL_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()

dependency_error = None
try:
    from shapely.geometry import LineString, Point, Polygon
    from shapely.ops import unary_union
    verify_scripts = Path(__file__).resolve().parents[2] / "pcb-verify-sim" / "scripts"
    if str(verify_scripts) not in sys.path:
        sys.path.insert(0, str(verify_scripts))
    from em_geometry_ir import _make_pad_polygon
except ImportError as exc:
    if __name__ != "__main__":
        raise
    dependency_error = f"Failed to import pad geometry dependencies: {exc}"


# Strict schema allowlists to reject typos fail-closed (exit 4)
ALLOWED_SPEC_TOP_KEYS: set[str] = {
    "_example_template",
    "esd_nets",
    "esd_components",
    "max_esd_pf",
    "sensitive_nets",
    "analog_nets",
    "aggressor_nets",
    "clock_nets",
    "crystal_nets",
    "crystal_max_length_mm",
    "clock_spacing_mult",
    "min_spacing_factor",
    "min_clock_spacing_mm",
    "switching_nets",
    "diff_pairs",
    "high_speed_nets",
    "analog_rails",
    "digital_aggressor_refs",
    "allowed_analog_refs",
    "reference_nets",
    "reference_layers",
    "broadside_layer_pairs",
    "edge_rate_ns",
    "er_eff",
    "max_return_detour_mm",
    "max_sw_len_mm",
    "sw_max_length_mm",
    "max_stitch_mm",
    "min_diff_coupling",
    "max_broadside_mm2",
    "kelvin_overlap_max_mm2",
    "description",
    "notes",
    "schema_version",
    "waivers",
}

ALLOWED_ESD_NET_KEYS: set[str] = {
    "net",
    "connector_ref",
    "tvs_ref",
    "ic_ref",
    "downstream_ref",
    "series_r_ref",
    "max_esd_pf",
    "capacitance_pf",
    "max_tvs_gnd_via_mm",
    "notes",
}

ALLOWED_DIFF_PAIR_KEYS: set[str] = {
    "p",
    "n",
    "name",
    "interface",
    "preset",
    "max_skew_mm",
    "target_gap_mm",
    "min_coupling",
    "edge_rate_ns",
    "waiver",
    "waiver_reason",
    "notes",
}

_FALLBACK_DIFF_PAIR_SKEW_MM: dict[str, float] = {
    "pcie_gen1": 0.15,
    "usb2_hs": 0.25,
    "default_hs": 0.50,
    "ethernet_100": 0.50,
    "spi_hs": 1.00,
    "usb2_fs": 1.50,
    "can_fd": 1.50,
    "rs485": 1.50,
}

_INTERFACE_SKEW_ALIAS: dict[str, str] = {
    "usb2": "usb2_hs",
    "usb2_hs": "usb2_hs",
    "usb_hs": "usb2_hs",
    "usb_2_0": "usb2_hs",
    "usb2_0_hs": "usb2_hs",
    "usb": "usb2_hs",
    "usb3": "default_hs",
    "usb3_ss": "default_hs",
    "usb_ss": "default_hs",
    "pcie": "pcie_gen1",
    "pcie_gen1": "pcie_gen1",
    "pcie_gen2": "pcie_gen1",
    "pcie_gen3": "pcie_gen1",
    "rgmii": "ethernet_100",
    "gmii": "ethernet_100",
    "rmii": "ethernet_100",
    "ethernet": "ethernet_100",
    "ethernet_100": "ethernet_100",
    "lvds": "default_hs",
    "hdmi": "default_hs",
    "mipi": "default_hs",
    "csi": "default_hs",
    "dsi": "default_hs",
    "default_hs": "default_hs",
    "hs": "default_hs",
    "usb2_fs": "usb2_fs",
    "usb_fs": "usb2_fs",
    "can": "can_fd",
    "can_fd": "can_fd",
    "canfd": "can_fd",
    "rs485": "rs485",
    "rs_485": "rs485",
    "spi": "spi_hs",
    "spi_hs": "spi_hs",
    "qspi": "spi_hs",
}


def _load_v7_defaults_with_sha() -> tuple[dict[str, Any], str]:
    """Pinned 3-tier lookup for core/pcbkit/defaults.v7.json (co-located repo core FIRST, never overridden by env)."""
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    xdg_home = Path(xdg).expanduser() if xdg else (Path.home() / ".local" / "share")
    candidates = [
        Path(__file__).resolve().parents[3] / "core",
        xdg_home / "pcb-agent-skills" / "core",
        Path(os.environ["PCBX_CORE_DIR"]).expanduser() if os.environ.get("PCBX_CORE_DIR") else None,
    ]
    for core_dir in candidates:
        if core_dir is None:
            continue
        p = core_dir / "pcbkit" / "defaults.v7.json"
        if p.is_file():
            try:
                raw_bytes = p.read_bytes()
                return json.loads(raw_bytes.decode("utf-8")), hashlib.sha256(raw_bytes).hexdigest()
            except Exception:
                pass
    fb = {
        "diff_pair_skew_mm": dict(_FALLBACK_DIFF_PAIR_SKEW_MM),
        "interfaces": {
            "max_skew_mm_by_preset": dict(_FALLBACK_DIFF_PAIR_SKEW_MM),
            "min_coupled_fraction": 0.80,
        },
    }
    return fb, hashlib.sha256(json.dumps(fb, sort_keys=True).encode("utf-8")).hexdigest()


def _load_v7_defaults() -> dict[str, Any]:
    """Backward-compatible lookup returning defaults.v7.json dict."""
    d, _ = _load_v7_defaults_with_sha()
    return d


def _get_default_min_diff_coupling(defaults: dict[str, Any]) -> float:
    iface = defaults.get("interfaces")
    if isinstance(iface, dict) and _is_finite_number(iface.get("min_coupled_fraction")):
        return float(iface["min_coupled_fraction"])
    dpc = defaults.get("diff_pair_coupling")
    if isinstance(dpc, dict) and _is_finite_number(dpc.get("min_coupled_fraction")):
        return float(dpc["min_coupled_fraction"])
    return 0.80


def _infer_preset_from_diff_net_names(p_net: str, n_net: str) -> str | None:
    """Infer mandatory minimum interface preset from unmistakable high-speed diff-pair net names."""
    blob = f"{p_net} {n_net}".upper()
    if re.search(r"\bPCIE|\bPCI_E|PCIE_", blob):
        return "pcie_gen1"
    if re.search(r"USB.*HS|HS_USB|USB2_HS", blob):
        return "usb2_hs"
    if re.search(r"USB.*(?:DP|DM|D\+|D-|_P|_N)", blob):
        return "usb2_fs"  # Allow usb2_fs (1.5mm) on generic USB, but reject unrelated rs485/loose overrides if stricter
    if re.search(r"RGMII|GMII|RMII|ETH_?TX|ETH_?RX|MDI[0-3]?_[PN]", blob):
        return "ethernet_100"
    if re.search(r"HDMI|MIPI|CSI|DSI|LVDS", blob):
        return "default_hs"
    if re.search(r"(?:^|[^A-Z0-9])(?:RS_?485|RS_?422|MODBUS)(?:[^A-Z0-9]|$)|RS485_|_RS485", blob):
        return "rs485"
    if re.search(r"(?:^|[^A-Z0-9])(?:CAN_?FD|CANFD|CAN[0-9]?_[HL]|CAN[0-9]?[HL]|CAN_?HIGH|CAN_?LOW|CAN[0-9]?_?[PN])(?:[^A-Z0-9]|$)", blob):
        return "can_fd"
    return None


def _resolve_diff_pair_skew_preset(dp: dict[str, Any], defaults: dict[str, Any]) -> tuple[str, float]:
    """Return (preset_key, default_max_skew_mm) reading interfaces.max_skew_mm_by_preset FIRST."""
    skew_table = dict(_FALLBACK_DIFF_PAIR_SKEW_MM)
    # Fallback table first
    raw_legacy = defaults.get("diff_pair_skew_mm")
    if isinstance(raw_legacy, dict):
        for k, v in raw_legacy.items():
            if _is_finite_number(v) and float(v) > 0.0:
                skew_table[str(k).strip().lower()] = float(v)
    # Authoritative unified interfaces.max_skew_mm_by_preset table overrides legacy table!
    raw_iface_cfg = defaults.get("interfaces")
    if isinstance(raw_iface_cfg, dict):
        raw_unified = raw_iface_cfg.get("max_skew_mm_by_preset")
        if isinstance(raw_unified, dict):
            for k, v in raw_unified.items():
                if _is_finite_number(v) and float(v) > 0.0:
                    skew_table[str(k).strip().lower()] = float(v)

    raw_iface = dp.get("interface") or dp.get("preset")
    if raw_iface is not None and str(raw_iface).strip():
        norm = re.sub(r"[^a-z0-9]+", "_", str(raw_iface).strip().lower()).strip("_")
        if norm in skew_table:
            return norm, skew_table[norm]
        mapped = _INTERFACE_SKEW_ALIAS.get(norm)
        if mapped and mapped in skew_table:
            return mapped, skew_table[mapped]
        return norm, skew_table.get("default_hs", 0.50)

    inferred = _infer_preset_from_diff_net_names(str(dp.get("p", "")), str(dp.get("n", "")))
    if inferred and inferred in skew_table:
        return inferred, skew_table[inferred]
    return "default_hs", skew_table.get("default_hs", 0.50)


def _has_skew_waiver(dp: dict[str, Any], cfg: dict[str, Any], scope: str, *, allow_waiver: bool = False) -> str | None:
    """Validate a skew waiver: reject 1-char free-text waivers unless --allow-waiver is passed
    OR the waiver is a structured object with both approved_by and reason (len >= 12).
    """
    def _validate_waiver_obj(val: Any) -> str | None:
        if isinstance(val, dict):
            rsn = str(val.get("reason") or val.get("justification") or "").strip()
            approver = str(val.get("approved_by") or "").strip()
            if approver and len(rsn) >= 12:
                return f"{rsn} (approved_by={approver})"
            if allow_waiver and rsn:
                return rsn
            return None
        if isinstance(val, str):
            s = val.strip()
            if allow_waiver and s:
                return s
            return None
        return None

    for wk in ("waiver", "waiver_reason"):
        res = _validate_waiver_obj(dp.get(wk))
        if res:
            return res
    waivers = cfg.get("waivers")
    if isinstance(waivers, dict):
        for wkey in (scope, "max_skew_mm"):
            res = _validate_waiver_obj(waivers.get(wkey))
            if res:
                return res
    elif isinstance(waivers, list):
        for item in waivers:
            if isinstance(item, dict):
                k = str(item.get("key") or item.get("rule") or "")
                sc = str(item.get("scope") or "")
                if k in ("max_skew_mm", "DIFF_PAIR_SKEW", "") and (not sc or sc == scope):
                    res = _validate_waiver_obj(item)
                    if res:
                        return res
    return None

ALLOWED_SW_NET_KEYS: set[str] = {"net", "max_len_mm", "max_area_mm2", "notes"}
ALLOWED_ESD_COMP_KEYS: set[str] = {"ref", "capacitance_pf", "max_esd_pf", "notes"}


# ---------------------------------------------------------------------------
# Strict KiCad 9/10 S-Expression Parser & Geometry Model
# ---------------------------------------------------------------------------

def parse_sexpr_strict(text: str) -> list[Any]:
    """Fail-closed S-expression parser rejecting unbalanced parens & unterminated strings."""
    tokens: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c in " \t\r\n":
            i += 1
        elif c == ";":
            while i < n and text[i] != "\n":
                i += 1
        elif c in "()":
            tokens.append(c)
            i += 1
        elif c == '"':
            j = i + 1
            buf: list[str] = []
            closed = False
            while j < n:
                ch = text[j]
                if ch == "\\" and j + 1 < n:
                    buf.append(text[j + 1])
                    j += 2
                elif ch == '"':
                    j += 1
                    closed = True
                    break
                else:
                    buf.append(ch)
                    j += 1
            if not closed:
                raise ValueError(f"Unterminated string literal at offset {i}")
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
            if len(stack) <= 1:
                raise ValueError("Unexpected extra closing parenthesis ')'")
            stack.pop()
        else:
            stack[-1].append(tok)
    if len(stack) != 1:
        raise ValueError(f"Unclosed parenthesis in S-expression (remaining depth={len(stack) - 1})")
    return root


def _unquote(val: Any) -> str:
    s = str(val)
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        return s[1:-1]
    return s


def _find_child(node: list[Any], tag: str) -> list[Any] | None:
    for ch in node[1:]:
        if isinstance(ch, list) and ch and _unquote(ch[0]) == tag:
            return ch
    return None


def _find_children(node: list[Any], tag: str) -> list[list[Any]]:
    return [ch for ch in node[1:] if isinstance(ch, list) and ch and _unquote(ch[0]) == tag]


def _parse_net_node(net_node: list[Any] | None, id_to_name: dict[int, str]) -> str:
    if not net_node or len(net_node) < 2:
        return ""
    if len(net_node) >= 3:
        return _unquote(net_node[2])
    raw = str(net_node[1])
    if raw.startswith('"'):
        return _unquote(raw)
    try:
        nid = int(raw)
        return id_to_name.get(nid, "")
    except ValueError:
        return _unquote(raw)


def _norm_net(name: str) -> str:
    return name.strip().lstrip("/")


def _net_matches(actual: str, target: str) -> bool:
    if not actual or not target:
        return False
    return actual == target or _norm_net(actual) == _norm_net(target)


@dataclass
class PadObj:
    ref: str
    pad_num: str
    net: str
    x: float
    y: float
    layers: list[str]
    geom: Any
    is_thru: bool
    uuid: str = ""


@dataclass
class SegmentObj:
    net: str
    layer: str
    x1: float
    y1: float
    x2: float
    y2: float
    width: float
    length: float
    angle_deg: float
    line: LineString
    geom: Any


@dataclass
class ViaObj:
    net: str
    x: float
    y: float
    size: float
    drill: float
    layers: list[str]
    geom: Any
    uuid: str = ""


@dataclass
class ZoneObj:
    net: str
    layer: str
    area_mm2: float
    filled_geom: Any  # union of filled_polygon(s); empty if unfilled
    is_filled: bool


@dataclass
class BoardModel:
    copper_layers: list[str] = field(default_factory=list)
    layer_types: dict[str, str] = field(default_factory=dict)
    layer_z_mm: dict[str, float] = field(default_factory=dict)
    board_thickness_mm: float = 1.6
    id_to_net: dict[int, str] = field(default_factory=dict)
    all_nets: set[str] = field(default_factory=set)
    pads: list[PadObj] = field(default_factory=list)
    segments: list[SegmentObj] = field(default_factory=list)
    track_counts: dict[str, int] = field(default_factory=dict)
    locked_track_counts: dict[str, int] = field(default_factory=dict)
    vias: list[ViaObj] = field(default_factory=list)
    zones: list[ZoneObj] = field(default_factory=list)
    fp_values: dict[str, str] = field(default_factory=dict)
    fp_lib_ids: dict[str, str] = field(default_factory=dict)
    footprint_count: int = 0
    board_area_mm2: float = 0.0

    def layer_z_span_mm(self, start_layer: str, end_layer: str) -> float:
        """Vertical copper center-to-center via barrel span between two copper layers."""
        if start_layer == end_layer:
            return 0.0
        if start_layer in self.layer_z_mm and end_layer in self.layer_z_mm:
            return abs(self.layer_z_mm[end_layer] - self.layer_z_mm[start_layer])
        if start_layer in self.copper_layers and end_layer in self.copper_layers and len(self.copper_layers) >= 2:
            i1 = self.copper_layers.index(start_layer)
            i2 = self.copper_layers.index(end_layer)
            return float(self.board_thickness_mm) * abs(i2 - i1) / (len(self.copper_layers) - 1)
        return float(self.board_thickness_mm)

    def net_via_z_length_mm(self, net_name: str, segs: list[SegmentObj] | None = None) -> float:
        """Total Z-barrel span contributed by layer-changing vias on `net_name`."""
        net_segs = segs if segs is not None else [s for s in self.segments if _net_matches(s.net, net_name)]
        net_pads = [p for p in self.pads if _net_matches(p.net, net_name)]
        net_vias = [v for v in self.vias if _net_matches(v.net, net_name)]
        if not net_vias:
            return 0.0
        total_z = 0.0
        for v in net_vias:
            vpt = Point(v.x, v.y)
            v_probe = v.geom.buffer(0.05)
            touched: set[str] = set()
            v_lyrs = set(v.layers)
            for s in net_segs:
                if s.layer in v_lyrs and s.line.distance(vpt) <= max(v.size / 2.0 + s.width / 2.0, 0.25):
                    touched.add(s.layer)
            for p in net_pads:
                if p.geom.intersects(v_probe):
                    for lyr in p.layers:
                        if lyr in v_lyrs:
                            touched.add(lyr)
            ordered = [lyr for lyr in self.copper_layers if lyr in touched]
            if len(ordered) >= 2:
                total_z += self.layer_z_span_mm(ordered[0], ordered[-1])
        return total_z


def _expand_copper_layers(raw_layers: list[str], all_cu: list[str]) -> list[str]:
    out: list[str] = []
    for lyr in raw_layers:
        if lyr == "*.Cu":
            for c in all_cu:
                if c not in out:
                    out.append(c)
        elif lyr in all_cu and lyr not in out:
            out.append(lyr)
    return out


def _discretize_arc(x1: float, y1: float, xm: float, ym: float, x2: float, y2: float, steps: int = 12) -> list[tuple[float, float]]:
    ax, ay, bx, by, cx, cy = x1, y1, xm, ym, x2, y2
    d = 2.0 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(d) < 1e-9:
        return [(x1, y1), (xm, ym), (x2, y2)]
    ux = ((ax * ax + ay * ay) * (by - cy) + (bx * bx + by * by) * (cy - ay) + (cx * cx + cy * cy) * (ay - by)) / d
    uy = ((ax * ax + ay * ay) * (cx - bx) + (bx * bx + by * by) * (ax - cx) + (cx * cx + cy * cy) * (bx - ax)) / d
    r = math.hypot(ax - ux, ay - uy)
    a1 = math.atan2(ay - uy, ax - ux)
    am = math.atan2(by - uy, bx - ux)
    a2 = math.atan2(cy - uy, cx - ux)

    na1 = a1 % (2.0 * math.pi)
    nam = am % (2.0 * math.pi)
    na2 = a2 % (2.0 * math.pi)
    ccw_span = (na2 - na1) % (2.0 * math.pi)
    ccw_mid = (nam - na1) % (2.0 * math.pi)
    delta = ccw_span if ccw_mid <= ccw_span else -(2.0 * math.pi - ccw_span)

    pts: list[tuple[float, float]] = []
    for k in range(steps + 1):
        ang = a1 + delta * (k / steps)
        pts.append((ux + r * math.cos(ang), uy + r * math.sin(ang)))
    return pts


def parse_board(pcb_path: Path, *, text: str | None = None) -> BoardModel:
    if text is None:
        text = pcb_path.read_text(encoding="utf-8", errors="strict")
    tree = parse_sexpr_strict(text)
    roots = [n for n in tree if isinstance(n, list) and n and _unquote(n[0]) == "kicad_pcb"]
    if len(roots) != 1:
        raise ValueError(f"Expected exactly 1 top-level (kicad_pcb ...) root, found {len(roots)}")
    root = roots[0]

    bm = BoardModel()

    # 1. Physical top-to-bottom copper layer stackup order
    layers_node = _find_child(root, "layers")
    cu_names: list[str] = []
    if layers_node:
        for ch in layers_node[1:]:
            if isinstance(ch, list) and len(ch) >= 3:
                l_name = _unquote(ch[1])
                l_type = _unquote(ch[2])
                if l_name.endswith(".Cu"):
                    cu_names.append(l_name)
                    bm.layer_types[l_name] = l_type

    general_n = _find_child(root, "general")
    if general_n:
        th_g = _find_child(general_n, "thickness")
        if th_g and len(th_g) >= 2:
            try:
                gt = float(th_g[1])
                if math.isfinite(gt) and gt > 0:
                    bm.board_thickness_mm = gt
            except ValueError:
                pass

    stackup_cu: list[str] = []
    setup_n = _find_child(root, "setup")
    stackup_n = _find_child(setup_n, "stackup") if setup_n else None
    if stackup_n:
        temp_z = 0.0
        z_valid = True
        cu_z_map: dict[str, float] = {}
        for ch in _find_children(stackup_n, "layer"):
            if len(ch) < 2:
                continue
            lname = _unquote(ch[1])
            tn = _find_child(ch, "type")
            ltype = _unquote(tn[1]) if tn and len(tn) >= 2 else ""
            th_n = _find_child(ch, "thickness")
            thick: float | None = None
            if th_n and len(th_n) >= 2:
                try:
                    tval = float(th_n[1])
                    if math.isfinite(tval) and tval > 0:
                        thick = tval
                except ValueError:
                    thick = None
            if lname.endswith(".Cu") or ltype == "copper":
                if lname not in stackup_cu:
                    stackup_cu.append(lname)
                if thick is not None and z_valid:
                    cu_z_map[lname] = round(temp_z + thick / 2.0, 6)
                    temp_z += thick
                else:
                    z_valid = False
            elif ltype in ("core", "prepreg", "dielectric") or lname.startswith("dielectric"):
                if thick is not None and z_valid:
                    temp_z += thick
                else:
                    z_valid = False
        if stackup_cu and z_valid and temp_z > 0:
            bm.layer_z_mm = cu_z_map
            bm.board_thickness_mm = round(temp_z, 6)

    def _cu_stack_key(name: str) -> tuple[int, int, str]:
        if name == "F.Cu":
            return (0, 0, name)
        if name == "B.Cu":
            return (2, 0, name)
        if name.startswith("In") and name.endswith(".Cu"):
            try:
                return (1, int(name[2:-3]), name)
            except ValueError:
                pass
        return (1, 999, name)

    if stackup_cu:
        bm.copper_layers = stackup_cu
        for l_name in cu_names:
            if l_name not in bm.copper_layers:
                bm.copper_layers.append(l_name)
    elif cu_names:
        bm.copper_layers = sorted(set(cu_names), key=_cu_stack_key)
    else:
        bm.copper_layers = ["F.Cu", "B.Cu"]
        bm.layer_types = {"F.Cu": "signal", "B.Cu": "signal"}

    # 2. Net table
    for net_n in _find_children(root, "net"):
        if len(net_n) >= 3:
            try:
                nname = _unquote(net_n[2])
                bm.id_to_net[int(str(net_n[1]))] = nname
                if nname:
                    bm.all_nets.add(nname)
            except ValueError:
                pass

    # 3. Edge.Cuts bounding box
    ex_xs: list[float] = []
    ex_ys: list[float] = []
    for tag in ("gr_line", "gr_rect", "gr_arc"):
        for g in _find_children(root, tag):
            ln = _find_child(g, "layer")
            if ln and len(ln) >= 2 and _unquote(ln[1]) == "Edge.Cuts":
                for pt_tag in ("start", "end", "mid"):
                    pt = _find_child(g, pt_tag)
                    if pt and len(pt) >= 3:
                        try:
                            ex_xs.append(float(pt[1]))
                            ex_ys.append(float(pt[2]))
                        except ValueError:
                            pass
    if ex_xs and ex_ys:
        bm.board_area_mm2 = max(0.0, (max(ex_xs) - min(ex_xs)) * (max(ex_ys) - min(ex_ys)))

    # 4. Footprints & Pads (KiCad 9/10 serialized pad coords already mirror B.Cu — NO double-Y negation!)
    fps = _find_children(root, "footprint")
    bm.footprint_count = len(fps)
    for fp in fps:
        at_n = _find_child(fp, "at")
        fx = float(at_n[1]) if at_n and len(at_n) >= 3 else 0.0
        fy = float(at_n[2]) if at_n and len(at_n) >= 3 else 0.0
        frot = float(at_n[3]) if at_n and len(at_n) >= 4 else 0.0

        ref = ""
        val = ""
        for prop in _find_children(fp, "property"):
            if len(prop) >= 3:
                pname = _unquote(prop[1])
                if pname == "Reference":
                    ref = _unquote(prop[2])
                elif pname == "Value":
                    val = _unquote(prop[2])
        if not ref:
            for ft in _find_children(fp, "fp_text"):
                if len(ft) >= 3 and _unquote(ft[1]) == "reference":
                    ref = _unquote(ft[2])
                elif len(ft) >= 3 and _unquote(ft[1]) == "value":
                    val = _unquote(ft[2])
        if ref:
            bm.fp_values[ref] = val
            if len(fp) >= 2 and isinstance(fp[1], str):
                bm.fp_lib_ids[ref] = _unquote(fp[1])

        rad = math.radians(frot)
        cos_r = math.cos(rad)
        sin_r = math.sin(rad)

        for pad in _find_children(fp, "pad"):
            if len(pad) < 4:
                continue
            pnum = _unquote(pad[1])
            ptype = _unquote(pad[2])
            pshape = _unquote(pad[3])
            pat = _find_child(pad, "at")
            px = float(pat[1]) if pat and len(pat) >= 3 else 0.0
            py = float(pat[2]) if pat and len(pat) >= 3 else 0.0
            prot = float(pat[3]) if pat and len(pat) >= 4 else frot
            # Exact KiCad board_item.cpp rotation (identical for F.Cu & B.Cu serialized coordinates)
            wx = fx + px * cos_r + py * sin_r
            wy = fy - px * sin_r + py * cos_r

            sz_n = _find_child(pad, "size")
            sx = float(sz_n[1]) if sz_n and len(sz_n) >= 3 else 0.5
            sy = float(sz_n[2]) if sz_n and len(sz_n) >= 3 else 0.5
            lyrs_n = _find_child(pad, "layers")
            raw_lyrs = [_unquote(x) for x in lyrs_n[1:]] if lyrs_n else []
            cu_lyrs = _expand_copper_layers(raw_lyrs, bm.copper_layers)
            if not cu_lyrs:
                continue
            net_name = _parse_net_node(_find_child(pad, "net"), bm.id_to_net)
            if net_name:
                bm.all_nets.add(net_name)
            rr = _find_child(pad, "roundrect_rratio")
            poly = _make_pad_polygon(pshape, sx, sy, wx, wy, prot, float(rr[1]) if rr else 0.25, pad)
            pad_id = _find_child(pad, "uuid") or _find_child(pad, "tstamp")
            bm.pads.append(
                PadObj(
                    ref=ref,
                    pad_num=pnum,
                    net=net_name,
                    x=wx,
                    y=wy,
                    layers=cu_lyrs,
                    geom=poly,
                    is_thru=(ptype == "thru_hole"),
                    uuid=_unquote(pad_id[1]) if pad_id else "",
                )
            )

    def count_track(node: list[Any], net: str) -> None:
        # Count physical KiCad items once, including each arc before tessellation.
        bm.track_counts[net] = bm.track_counts.get(net, 0) + 1
        lock = _find_child(node, "locked")
        if "locked" in node or (lock and (len(lock) == 1 or lock[1] == "yes")):
            bm.locked_track_counts[net] = bm.locked_track_counts.get(net, 0) + 1

    # 5. Segments
    for seg in _find_children(root, "segment"):
        st = _find_child(seg, "start")
        en = _find_child(seg, "end")
        wn = _find_child(seg, "width")
        ln = _find_child(seg, "layer")
        if not (st and en and wn and ln and len(st) >= 3 and len(en) >= 3):
            continue
        x1, y1 = float(st[1]), float(st[2])
        x2, y2 = float(en[1]), float(en[2])
        w = max(float(wn[1]), 0.01)
        lyr = _unquote(ln[1])
        net_name = _parse_net_node(_find_child(seg, "net"), bm.id_to_net)
        count_track(seg, net_name)
        if net_name:
            bm.all_nets.add(net_name)
        length = math.hypot(x2 - x1, y2 - y1)
        if length < 1e-6:
            continue
        ang = math.degrees(math.atan2(y2 - y1, x2 - x1)) % 180.0
        line = LineString([(x1, y1), (x2, y2)])
        bm.segments.append(
            SegmentObj(
                net=net_name,
                layer=lyr,
                x1=x1,
                y1=y1,
                x2=x2,
                y2=y2,
                width=w,
                length=length,
                angle_deg=ang,
                line=line,
                geom=line.buffer(w / 2.0, cap_style=1, quad_segs=6),
            )
        )

    # 6. Arcs
    for arc in _find_children(root, "arc"):
        st = _find_child(arc, "start")
        md = _find_child(arc, "mid")
        en = _find_child(arc, "end")
        wn = _find_child(arc, "width")
        ln = _find_child(arc, "layer")
        if not (st and md and en and wn and ln):
            continue
        pts = _discretize_arc(
            float(st[1]), float(st[2]), float(md[1]), float(md[2]), float(en[1]), float(en[2]), steps=10
        )
        w = max(float(wn[1]), 0.01)
        lyr = _unquote(ln[1])
        net_name = _parse_net_node(_find_child(arc, "net"), bm.id_to_net)
        count_track(arc, net_name)
        if net_name:
            bm.all_nets.add(net_name)
        for (ax, ay), (bx, by) in zip(pts[:-1], pts[1:]):
            length = math.hypot(bx - ax, by - ay)
            if length < 1e-6:
                continue
            ang = math.degrees(math.atan2(by - ay, bx - ax)) % 180.0
            line = LineString([(ax, ay), (bx, by)])
            bm.segments.append(
                SegmentObj(
                    net=net_name,
                    layer=lyr,
                    x1=ax,
                    y1=ay,
                    x2=bx,
                    y2=by,
                    width=w,
                    length=length,
                    angle_deg=ang,
                    line=line,
                    geom=line.buffer(w / 2.0, cap_style=1, quad_segs=6),
                )
            )

    # 7. Vias
    for via in _find_children(root, "via"):
        at_n = _find_child(via, "at")
        sz_n = _find_child(via, "size")
        dr_n = _find_child(via, "drill")
        ly_n = _find_child(via, "layers")
        if not (at_n and len(at_n) >= 3):
            continue
        vx, vy = float(at_n[1]), float(at_n[2])
        vsize = float(sz_n[1]) if sz_n and len(sz_n) >= 2 else 0.6
        vdrill = float(dr_n[1]) if dr_n and len(dr_n) >= 2 else 0.3
        net_name = _parse_net_node(_find_child(via, "net"), bm.id_to_net)
        if net_name:
            bm.all_nets.add(net_name)
        if ly_n and len(ly_n) >= 3:
            l_a, l_b = _unquote(ly_n[1]), _unquote(ly_n[2])
            if l_a in bm.copper_layers and l_b in bm.copper_layers:
                ia, ib = bm.copper_layers.index(l_a), bm.copper_layers.index(l_b)
                v_lyrs = bm.copper_layers[min(ia, ib) : max(ia, ib) + 1]
            else:
                v_lyrs = list(bm.copper_layers)
        else:
            v_lyrs = list(bm.copper_layers)
        via_id = _find_child(via, "uuid") or _find_child(via, "tstamp")
        bm.vias.append(
            ViaObj(
                net=net_name,
                x=vx,
                y=vy,
                size=vsize,
                drill=vdrill,
                uuid=_unquote(via_id[1]) if via_id else "",
                layers=v_lyrs,
                geom=Point(vx, vy).buffer(max(vsize / 2.0, 0.05), quad_segs=10),
            )
        )

    # 8. Copper Zones (store real filled_polygon geometry strictly per its OWN layer; exclude keepout rule areas)
    for zn in _find_children(root, "zone"):
        if _find_child(zn, "keepout") is not None:
            continue
        nn = _find_child(zn, "net_name")
        net_name = _unquote(nn[1]) if nn and len(nn) >= 2 else _parse_net_node(_find_child(zn, "net"), bm.id_to_net)
        if net_name:
            bm.all_nets.add(net_name)
        ln = _find_child(zn, "layer")
        lyrs = [_unquote(ln[1])] if ln and len(ln) >= 2 else []
        if not lyrs:
            lsn = _find_child(zn, "layers")
            if lsn:
                lyrs = _expand_copper_layers([_unquote(x) for x in lsn[1:]], bm.copper_layers)

        filled_nodes = _find_children(zn, "filled_polygon")
        polys_by_layer: dict[str, list[Any]] = defaultdict(list)
        for pnode in filled_nodes:
            fp_ln = _find_child(pnode, "layer")
            fp_lyr = _unquote(fp_ln[1]) if fp_ln and len(fp_ln) >= 2 else (lyrs[0] if len(lyrs) == 1 else "")
            if not fp_lyr:
                # Never broadcast an unlabeled filled_polygon across all layers of a multilayer zone
                continue
            pts_n = _find_child(pnode, "pts")
            if pts_n:
                coords = [(float(xy[1]), float(xy[2])) for xy in _find_children(pts_n, "xy") if len(xy) >= 3]
                if len(coords) >= 3:
                    try:
                        p = Polygon(coords)
                        if not p.is_valid:
                            p = p.buffer(0)
                        if not p.is_empty:
                            polys_by_layer[fp_lyr].append(p)
                    except Exception:
                        pass

        # Emit strictly isolated per-layer ZoneObj entries (never union/broadcast across layers!)
        target_lyrs = list(lyrs)
        for fp_lyr in polys_by_layer:
            if fp_lyr not in target_lyrs and (fp_lyr in bm.copper_layers or fp_lyr.endswith(".Cu")):
                target_lyrs.append(fp_lyr)
        for lyr in target_lyrs:
            l_polys = polys_by_layer.get(lyr, [])
            fgeom = unary_union(l_polys) if l_polys else Polygon()
            farea = float(fgeom.area) if not fgeom.is_empty else 0.0
            bm.zones.append(
                ZoneObj(net=net_name, layer=lyr, area_mm2=farea, filled_geom=fgeom, is_filled=bool(l_polys))
            )

    return bm


def _is_finite_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def validate_spec_schema_and_targets(bm: BoardModel, spec: dict[str, Any]) -> list[str]:
    """Fail-closed validation of emc_spec.json keys, types, thresholds, and declared net/ref existence."""
    errors: list[str] = []
    if not isinstance(spec, dict):
        return [f"EMC spec root must be a JSON object (dict), got {type(spec).__name__}"]

    if "_example_template" in spec:
        if spec["_example_template"] is True:
            return [
                "EXAMPLE_SPEC_UNMODIFIED: spec contains '_example_template': true; "
                "customize for your board and remove '_example_template'."
            ]
        if not isinstance(spec["_example_template"], bool):
            errors.append("Spec key '_example_template' must be a boolean (or omitted)")

    unknown_top = sorted(set(spec.keys()) - ALLOWED_SPEC_TOP_KEYS)
    if unknown_top:
        errors.append(f"Unknown top-level key(s) in emc_spec.json: {unknown_top}")

    # Validate top-level numeric thresholds
    if "min_diff_coupling" in spec and spec["min_diff_coupling"] is not None:
        v = spec["min_diff_coupling"]
        if not _is_finite_number(v) or not (0.0 <= float(v) <= 1.0):
            errors.append(f"Spec key 'min_diff_coupling' must be in [0.0, 1.0], got {v!r}")
    for nonneg_key in (
        "max_sw_len_mm",
        "sw_max_length_mm",
        "max_stitch_mm",
        "max_broadside_mm2",
        "kelvin_overlap_max_mm2",
        "max_return_detour_mm",
        "min_clock_spacing_mm",
        "clock_spacing_mult",
        "min_spacing_factor",
        "crystal_max_length_mm",
        "max_esd_pf",
    ):
        if nonneg_key in spec and spec[nonneg_key] is not None:
            v = spec[nonneg_key]
            if not _is_finite_number(v) or float(v) < 0.0:
                errors.append(f"Spec key '{nonneg_key}' must be a finite number >= 0.0, got {v!r}")
    if "edge_rate_ns" in spec and spec["edge_rate_ns"] is not None:
        v = spec["edge_rate_ns"]
        if not _is_finite_number(v) or float(v) <= 0.0:
            errors.append(f"Spec key 'edge_rate_ns' must be > 0.0, got {v!r}")
    if "er_eff" in spec and spec["er_eff"] is not None:
        v = spec["er_eff"]
        if not _is_finite_number(v) or float(v) < 1.0:
            errors.append(f"Spec key 'er_eff' must be >= 1.0, got {v!r}")

    # Validate nested list schemas
    def _check_list_of_dicts(key: str, allowed_keys: set[str]) -> None:
        if key not in spec:
            return
        val = spec[key]
        if not isinstance(val, list):
            errors.append(f"Spec key '{key}' must be a list")
            return
        for idx, item in enumerate(val):
            if not isinstance(item, dict):
                errors.append(f"Spec '{key}[{idx}]' must be an object")
                continue
            unk = sorted(set(item.keys()) - allowed_keys)
            if unk:
                errors.append(f"Unknown key(s) in '{key}[{idx}]': {unk}")

    _check_list_of_dicts("esd_nets", ALLOWED_ESD_NET_KEYS)
    _check_list_of_dicts("diff_pairs", ALLOWED_DIFF_PAIR_KEYS)
    _check_list_of_dicts("esd_components", ALLOWED_ESD_COMP_KEYS)

    # Validate diff_pairs definitions & threshold bounds fail-closed
    if isinstance(spec.get("diff_pairs"), list):
        for idx, dp in enumerate(spec["diff_pairs"]):
            if not isinstance(dp, dict):
                continue
            p_raw = dp.get("p")
            n_raw = dp.get("n")
            if not isinstance(p_raw, str) or not p_raw.strip():
                errors.append(f"diff_pairs[{idx}] missing valid non-empty 'p' net")
            if not isinstance(n_raw, str) or not n_raw.strip():
                errors.append(f"diff_pairs[{idx}] missing valid non-empty 'n' net")
            if isinstance(p_raw, str) and isinstance(n_raw, str) and p_raw.strip() and n_raw.strip():
                p_s, n_s = p_raw.strip(), n_raw.strip()
                if p_s == n_s or _net_matches(p_s, n_s):
                    errors.append(f"diff_pairs[{idx}] has identical P and N nets ({p_s!r} == {n_s!r})")
            if "min_coupling" in dp and dp["min_coupling"] is not None:
                mc = dp["min_coupling"]
                if not _is_finite_number(mc) or not (0.0 <= float(mc) <= 1.0):
                    errors.append(
                        f"diff_pairs[{idx}].min_coupling must be in [0.0, 1.0], got {mc!r}"
                    )
            if "max_skew_mm" in dp and dp["max_skew_mm"] is not None:
                ms = dp["max_skew_mm"]
                if not _is_finite_number(ms) or float(ms) < 0.0:
                    errors.append(
                        f"diff_pairs[{idx}].max_skew_mm must be >= 0.0, got {ms!r}"
                    )
            if "target_gap_mm" in dp and dp["target_gap_mm"] is not None:
                tg = dp["target_gap_mm"]
                if not _is_finite_number(tg) or float(tg) <= 0.0:
                    errors.append(
                        f"diff_pairs[{idx}].target_gap_mm must be > 0.0, got {tg!r}"
                    )
            if "edge_rate_ns" in dp and dp["edge_rate_ns"] is not None:
                er = dp["edge_rate_ns"]
                if not _is_finite_number(er) or float(er) <= 0.0:
                    errors.append(
                        f"diff_pairs[{idx}].edge_rate_ns must be > 0.0, got {er!r}"
                    )

    if "switching_nets" in spec:
        swv = spec["switching_nets"]
        if not isinstance(swv, list):
            errors.append("Spec key 'switching_nets' must be a list")
        else:
            for idx, item in enumerate(swv):
                if isinstance(item, dict):
                    unk = sorted(set(item.keys()) - ALLOWED_SW_NET_KEYS)
                    if unk:
                        errors.append(f"Unknown key(s) in 'switching_nets[{idx}]': {unk}")
                    for nk in ("max_len_mm", "max_area_mm2"):
                        if nk in item and item[nk] is not None:
                            if not _is_finite_number(item[nk]) or float(item[nk]) < 0.0:
                                errors.append(f"switching_nets[{idx}].{nk} must be >= 0.0, got {item[nk]!r}")
                elif not isinstance(item, str):
                    errors.append(f"Spec 'switching_nets[{idx}]' must be str or object")

    for lkey in (
        "sensitive_nets",
        "analog_nets",
        "aggressor_nets",
        "clock_nets",
        "crystal_nets",
        "high_speed_nets",
        "analog_rails",
        "digital_aggressor_refs",
        "allowed_analog_refs",
        "reference_nets",
        "reference_layers",
    ):
        if lkey in spec and not isinstance(spec[lkey], list):
            errors.append(f"Spec key '{lkey}' must be a list")

    if errors:
        return errors

    # Verify every declared net exists in PCB!
    def _has_net(target: str) -> bool:
        return any(_net_matches(actual, target) for actual in bm.all_nets)

    declared_nets: list[tuple[str, str]] = []
    for item in spec.get("esd_nets", []):
        if item.get("net"):
            declared_nets.append(("esd_nets", str(item["net"])))
    for k in ("sensitive_nets", "analog_nets", "aggressor_nets", "clock_nets", "crystal_nets", "high_speed_nets", "analog_rails"):
        for nm in spec.get(k, []):
            declared_nets.append((k, str(nm)))
    for item in spec.get("switching_nets", []):
        nm = str(item["net"]) if isinstance(item, dict) else str(item)
        if nm:
            declared_nets.append(("switching_nets", nm))
    for dp in spec.get("diff_pairs", []):
        for k in ("p", "n"):
            if dp.get(k):
                declared_nets.append(("diff_pairs", str(dp[k])))

    missing_nets = sorted({f"{src}:{nm}" for src, nm in declared_nets if nm and not _has_net(nm)})
    if missing_nets:
        errors.append(f"Declared net(s) do not exist in PCB: {missing_nets}")

    # Verify declared ESD component refs exist in PCB footprints
    all_refs = set(bm.fp_values.keys()) | {p.ref for p in bm.pads if p.ref}
    missing_refs: list[str] = []
    for item in spec.get("esd_components", []):
        r = str(item.get("ref", "")).strip()
        if r and r not in all_refs:
            missing_refs.append(f"esd_components:{r}")
    for item in spec.get("esd_nets", []):
        for rk in ("connector_ref", "tvs_ref", "ic_ref", "downstream_ref"):
            r = str(item.get(rk, "")).strip()
            if r and r not in all_refs:
                missing_refs.append(f"esd_nets.{rk}:{r}")
    if missing_refs:
        errors.append(f"Declared component ref(s) do not exist in PCB: {sorted(set(missing_refs))}")

    return errors


def _load_kicad_pro_rules(pcb_path: Path) -> dict[str, Any]:
    """Read sibling <stem>.kicad_pro design settings (min_clearance, netclass & diff_pair_dimensions gaps)."""
    pro_path = pcb_path.with_suffix(".kicad_pro")
    info: dict[str, Any] = {
        "pro_present": False,
        "pro_path": str(pro_path),
        "min_clearance_mm": None,
        "class_diff_pair_gaps": {},
        "diff_pair_dimensions_gaps": [],
        "netclass_assignments": {},
        "netclass_patterns": [],
    }
    if not pro_path.is_file():
        return info
    try:
        data = json.loads(pro_path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return info
    if not isinstance(data, dict):
        return info
    info["pro_present"] = True

    ds = (data.get("board") or {}).get("design_settings") or {}
    rules = ds.get("rules") or {}
    mc = rules.get("min_clearance")
    if _is_finite_number(mc) and float(mc) > 0:
        info["min_clearance_mm"] = float(mc)

    dp_dims = ds.get("diff_pair_dimensions") or []
    if isinstance(dp_dims, list):
        for entry in dp_dims:
            if isinstance(entry, dict):
                g = entry.get("gap", entry.get("diff_pair_gap"))
                if _is_finite_number(g) and float(g) > 0:
                    info["diff_pair_dimensions_gaps"].append(float(g))

    ns = data.get("net_settings") or {}
    classes = ns.get("classes") or []
    if isinstance(classes, list):
        for cls in classes:
            if not isinstance(cls, dict):
                continue
            cname = str(cls.get("name", "")).strip()
            g = cls.get("diff_pair_gap")
            if cname and _is_finite_number(g) and float(g) > 0:
                info["class_diff_pair_gaps"][cname] = float(g)
    assigns = ns.get("netclass_assignments")
    if isinstance(assigns, dict):
        for k, v in assigns.items():
            if isinstance(v, list) and v:
                info["netclass_assignments"][str(k)] = [str(x) for x in v]
            elif isinstance(v, str):
                info["netclass_assignments"][str(k)] = [v]
    pats = ns.get("netclass_patterns")
    if isinstance(pats, list):
        for pat in pats:
            if isinstance(pat, dict) and pat.get("pattern") and pat.get("netclass"):
                info["netclass_patterns"].append((str(pat["pattern"]), str(pat["netclass"])))
    return info


def _resolve_pro_diff_pair_gap(pro_rules: dict[str, Any], p_net: str, n_net: str) -> float | None:
    """Resolve the .kicad_pro diff_pair_gap_mm for (p_net, n_net) from netclass assignments/patterns or board rules."""
    if not pro_rules.get("pro_present"):
        return None
    cls_gaps: dict[str, float] = pro_rules.get("class_diff_pair_gaps") or {}
    assigns: dict[str, list[str]] = pro_rules.get("netclass_assignments") or {}
    pats: list[tuple[str, str]] = pro_rules.get("netclass_patterns") or []

    matched_gaps: list[float] = []
    for net in (p_net, n_net):
        candidates = {net, _norm_net(net), "/" + _norm_net(net)}
        for cand in candidates:
            for cname in assigns.get(cand, ()):
                if cname in cls_gaps:
                    matched_gaps.append(cls_gaps[cname])
        for pat, cname in pats:
            if cname not in cls_gaps:
                continue
            if any(fnmatch.fnmatchcase(cand, pat) for cand in candidates):
                matched_gaps.append(cls_gaps[cname])
            else:
                try:
                    if any(re.fullmatch(pat, cand) for cand in candidates):
                        matched_gaps.append(cls_gaps[cname])
                except re.error:
                    pass
    if matched_gaps:
        return min(matched_gaps)

    non_default = [g for cname, g in cls_gaps.items() if cname.lower() != "default" and g > 0]
    dim_gaps = [g for g in (pro_rules.get("diff_pair_dimensions_gaps") or []) if g > 0]
    if non_default:
        return min(non_default)
    if dim_gaps:
        return min(dim_gaps)
    if "Default" in cls_gaps:
        return cls_gaps["Default"]
    return None


def _detect_reference_layers(bm: BoardModel, spec: dict[str, Any]) -> set[str]:
    if "reference_layers" in spec and isinstance(spec["reference_layers"], list):
        return {str(x) for x in spec["reference_layers"]}
    ref_lyrs: set[str] = set()
    ref_nets = {
        _norm_net(x).upper()
        for x in spec.get("reference_nets", ["GND", "PGND", "AGND", "DGND", "VSS"])
    }
    for lyr, ltype in bm.layer_types.items():
        if ltype == "power":
            ref_lyrs.add(lyr)
    for lyr in bm.copper_layers[1:-1]:
        z_area = sum(z.area_mm2 for z in bm.zones if z.layer == lyr and z.is_filled and _norm_net(z.net).upper() in ref_nets)
        sig_segs = sum(1 for s in bm.segments if s.layer == lyr and _norm_net(s.net).upper() not in ref_nets)
        if z_area > 0 and sig_segs == 0 and (bm.board_area_mm2 <= 0 or z_area >= 0.35 * bm.board_area_mm2):
            ref_lyrs.add(lyr)
    return ref_lyrs


def _angle_diff_deg(a1: float, a2: float) -> float:
    d = abs(a1 - a2) % 180.0
    return min(d, 180.0 - d)


# ---------------------------------------------------------------------------
# Check 1: ESD Physical Pass-Through Order (`ESD_TVS_BYPASSED`)
# ---------------------------------------------------------------------------

def check_esd_pass_through(
    bm: BoardModel, spec: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    entries = spec.get("esd_nets", [])
    checked = 0
    skipped_missing_ic = 0

    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        net = str(entry.get("net", "")).strip()
        conn_ref = str(entry.get("connector_ref", "")).strip()
        tvs_ref = str(entry.get("tvs_ref", "")).strip()
        ic_ref = str(entry.get("ic_ref") or entry.get("downstream_ref") or "").strip()
        if not ic_ref:
            skipped_missing_ic += 1
            warnings.append(
                {
                    "code": "ESD_SPEC_MISSING_IC_REF",
                    "severity": "warning",
                    "index": idx,
                    "net": net or None,
                    "connector_ref": conn_ref or None,
                    "tvs_ref": tvs_ref or None,
                    "detail": (
                        f"esd_nets[{idx}] (net='{net or '?'}', connector_ref='{conn_ref or '?'}', "
                        f"tvs_ref='{tvs_ref or '?'}') omits 'ic_ref' (or 'downstream_ref'); "
                        "cannot verify ESD pass-through order without the downstream protected IC ref."
                    ),
                }
            )
            continue
        if not (net and conn_ref and tvs_ref):
            continue
        checked += 1

        net_pads = [p for p in bm.pads if _net_matches(p.net, net)]
        net_segs = [s for s in bm.segments if _net_matches(s.net, net)]
        net_vias = [v for v in bm.vias if _net_matches(v.net, net)]
        net_zones = [z for z in bm.zones if _net_matches(z.net, net) and z.is_filled and not z.filled_geom.is_empty]

        conn_pads = [p for p in net_pads if p.ref == conn_ref]
        tvs_pads = [p for p in net_pads if p.ref == tvs_ref]
        ic_pads = [p for p in net_pads if p.ref == ic_ref]

        if not (conn_pads and tvs_pads and ic_pads):
            violations.append(
                {
                    "code": "ESD_TVS_BYPASSED",
                    "net": net,
                    "connector_ref": conn_ref,
                    "tvs_ref": tvs_ref,
                    "ic_ref": ic_ref,
                    "detail": (
                        f"Missing required pads on net '{net}' "
                        f"(connector={len(conn_pads)}, tvs={len(tvs_pads)}, ic={len(ic_pads)})."
                    ),
                }
            )
            continue

        def _is_reachable(subtract_tvs: bool) -> bool:
            tvs_cut_by_layer: dict[str, Any] = {}
            if subtract_tvs:
                by_l: dict[str, list[Any]] = defaultdict(list)
                for tp in tvs_pads:
                    for lyr in tp.layers:
                        by_l[lyr].append(tp.geom.buffer(0.005))
                for lyr, geoms in by_l.items():
                    tvs_cut_by_layer[lyr] = unary_union(geoms)

            layer_shapes: dict[str, list[tuple[str, Any]]] = defaultdict(list)

            def _add_clipped(lyr: str, tag: str, geom: Any) -> None:
                g = geom
                if subtract_tvs and lyr in tvs_cut_by_layer:
                    g = g.difference(tvs_cut_by_layer[lyr])
                if g.is_empty:
                    return
                if g.geom_type in ("MultiPolygon", "GeometryCollection"):
                    for sub in g.geoms:
                        if not sub.is_empty and getattr(sub, "area", 0.0) > 1e-6:
                            layer_shapes[lyr].append((tag, sub))
                else:
                    layer_shapes[lyr].append((tag, g))

            for idx, p in enumerate(net_pads):
                if subtract_tvs and p.ref == tvs_ref:
                    continue
                for lyr in p.layers:
                    _add_clipped(lyr, f"pad:{idx}", p.geom)
            for idx, s in enumerate(net_segs):
                _add_clipped(s.layer, f"seg:{idx}", s.geom)
            for idx, v in enumerate(net_vias):
                for lyr in v.layers:
                    _add_clipped(lyr, f"via:{idx}", v.geom)
            for idx, z in enumerate(net_zones):
                _add_clipped(z.layer, f"zone:{idx}", z.filled_geom)

            adj: dict[tuple[str, int], set[tuple[str, int]]] = defaultdict(set)
            tag_nodes: dict[str, list[tuple[str, int]]] = defaultdict(list)
            for lyr, items in layer_shapes.items():
                n_it = len(items)
                for i in range(n_it):
                    tag_nodes[items[i][0]].append((lyr, i))
                for i in range(n_it):
                    gi = items[i][1].buffer(0.002)
                    for j in range(i + 1, n_it):
                        if gi.intersects(items[j][1]):
                            adj[(lyr, i)].add((lyr, j))
                            adj[(lyr, j)].add((lyr, i))

            for tag, nodes in tag_nodes.items():
                if len(nodes) > 1 and (
                    tag.startswith("via:")
                    or (tag.startswith("pad:") and net_pads[int(tag.split(":")[1])].is_thru)
                ):
                    for a in nodes:
                        for b in nodes:
                            if a != b:
                                adj[a].add(b)

            conn_idxs = {i for i, p in enumerate(net_pads) if p.ref == conn_ref}
            ic_idxs = {i for i, p in enumerate(net_pads) if p.ref == ic_ref}
            starts: list[tuple[str, int]] = []
            goals: set[tuple[str, int]] = set()
            for ci in conn_idxs:
                starts.extend(tag_nodes.get(f"pad:{ci}", []))
            for ii in ic_idxs:
                goals.update(tag_nodes.get(f"pad:{ii}", []))
            if not starts or not goals:
                return False

            seen = set(starts)
            q = deque(starts)
            while q:
                cur = q.popleft()
                if cur in goals:
                    return True
                for nxt in adj.get(cur, ()):
                    if nxt not in seen:
                        seen.add(nxt)
                        q.append(nxt)
            return False

        if not _is_reachable(subtract_tvs=False):
            violations.append(
                {
                    "code": "ESD_TVS_BYPASSED",
                    "net": net,
                    "connector_ref": conn_ref,
                    "tvs_ref": tvs_ref,
                    "ic_ref": ic_ref,
                    "detail": f"Net '{net}' has no continuous copper path from {conn_ref} to {ic_ref}.",
                }
            )
        elif _is_reachable(subtract_tvs=True):
            violations.append(
                {
                    "code": "ESD_TVS_BYPASSED",
                    "net": net,
                    "connector_ref": conn_ref,
                    "tvs_ref": tvs_ref,
                    "ic_ref": ic_ref,
                    "detail": (
                        f"Net '{net}' bypasses TVS '{tvs_ref}': removing TVS pad copper still leaves "
                        f"a continuous copper path from '{conn_ref}' to '{ic_ref}' (tee/stub branch before TVS)."
                    ),
                }
            )

    return violations, warnings, {
        "checked_esd_nets": checked,
        "skipped_missing_ic_ref": skipped_missing_ic,
        "violations": len(violations),
        "warnings": len(warnings),
    }


# ---------------------------------------------------------------------------
# Check 2: Broadside Crosstalk (Union-Deduplicated) & Kelvin-vs-SW Projection
# ---------------------------------------------------------------------------

def _net_full_xy_copper(bm: BoardModel, net_name: str) -> Any:
    """Full XY copper projection including pads, segments, arcs, vias, AND filled zones."""
    geoms: list[Any] = []
    for p in bm.pads:
        if _net_matches(p.net, net_name):
            geoms.append(p.geom)
    for s in bm.segments:
        if _net_matches(s.net, net_name):
            geoms.append(s.geom)
    for v in bm.vias:
        if _net_matches(v.net, net_name):
            geoms.append(v.geom)
    for z in bm.zones:
        if _net_matches(z.net, net_name) and z.is_filled and not z.filled_geom.is_empty:
            geoms.append(z.filled_geom)
    return unary_union(geoms) if geoms else Polygon()


def check_broadside_and_kelvin_sw(
    bm: BoardModel,
    spec: dict[str, Any],
    *,
    max_broadside_mm2: float,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    ref_layers = _detect_reference_layers(bm, spec)
    ref_nets = {
        _norm_net(x).upper()
        for x in spec.get("reference_nets", ["GND", "PGND", "AGND", "DGND", "VSS"])
    }

    # 2A: Sensitive (Kelvin / analog) vs Aggressor (SW / high-dv/dt) full copper XY projection (pads + traces + zones)
    sensitive_nets = [str(x) for x in spec.get("sensitive_nets", [])]
    aggressor_nets = [str(x) for x in spec.get("aggressor_nets", [])]
    if not aggressor_nets and spec.get("switching_nets"):
        aggressor_nets = [
            str(x["net"]) if isinstance(x, dict) else str(x)
            for x in spec.get("switching_nets", [])
        ]

    sens_geoms = {n: _net_full_xy_copper(bm, n) for n in sensitive_nets}
    agg_geoms = {n: _net_full_xy_copper(bm, n) for n in aggressor_nets}
    kelvin_lim = float(spec["kelvin_overlap_max_mm2"]) if spec.get("kelvin_overlap_max_mm2") is not None else max_broadside_mm2
    kelvin_pairs_checked = 0
    worst_kelvin_overlap_mm2 = 0.0
    for sn, sg in sens_geoms.items():
        if sg.is_empty:
            continue
        for an, ag in agg_geoms.items():
            if ag.is_empty or _net_matches(sn, an):
                continue
            kelvin_pairs_checked += 1
            inter = sg.intersection(ag)
            area = float(inter.area) if not inter.is_empty else 0.0
            worst_kelvin_overlap_mm2 = max(worst_kelvin_overlap_mm2, area)
            if area > kelvin_lim:
                bx1, by1, bx2, by2 = inter.bounds
                violations.append(
                    {
                        "code": "KELVIN_SW_PROJECTION_OVERLAP",
                        "sensitive_net": sn,
                        "aggressor_net": an,
                        "overlap_area_mm2": round(area, 6),
                        "limit_mm2": kelvin_lim,
                        "bbox_mm": [round(bx1, 3), round(by1, 3), round(bx2, 3), round(by2, 3)],
                        "detail": (
                            f"Sensitive net '{sn}' overlaps aggressor net '{an}' in XY copper projection "
                            f"(pads+traces+zones) by {area:.4f} mm^2 (> {kelvin_lim:.4f} mm^2)."
                        ),
                    }
                )

    # 2B: Unshielded adjacent-layer broadside parallel crosstalk (UNION-deduplicated so split segments never double-count!)
    if "broadside_layer_pairs" in spec and isinstance(spec["broadside_layer_pairs"], list):
        adj_pairs = [(str(a), str(b)) for a, b in spec["broadside_layer_pairs"]]
    else:
        adj_pairs = []
        for l_a, l_b in zip(bm.copper_layers[:-1], bm.copper_layers[1:]):
            if l_a not in ref_layers and l_b not in ref_layers:
                adj_pairs.append((l_a, l_b))

    diff_mates: set[tuple[str, str]] = set()
    for dp in spec.get("diff_pairs", []):
        if isinstance(dp, dict) and dp.get("p") and dp.get("n"):
            p_n, n_n = _norm_net(str(dp["p"])), _norm_net(str(dp["n"]))
            diff_mates.add((p_n, n_n))
            diff_mates.add((n_n, p_n))

    segs_by_layer: dict[str, list[SegmentObj]] = defaultdict(list)
    for s in bm.segments:
        if s.net and _norm_net(s.net).upper() not in ref_nets:
            segs_by_layer[s.layer].append(s)

    broadside_hits = 0
    worst_broadside_mm2 = 0.0
    for l_a, l_b in adj_pairs:
        sa_list = segs_by_layer.get(l_a, [])
        sb_list = segs_by_layer.get(l_b, [])
        pair_polys: dict[tuple[str, str], list[Any]] = defaultdict(list)
        for sa in sa_list:
            for sb in sb_list:
                if _net_matches(sa.net, sb.net):
                    continue
                if (_norm_net(sa.net), _norm_net(sb.net)) in diff_mates:
                    continue
                if _angle_diff_deg(sa.angle_deg, sb.angle_deg) > 20.0:
                    continue
                if not sa.geom.intersects(sb.geom):
                    continue
                inter = sa.geom.intersection(sb.geom)
                if not inter.is_empty and inter.area > 1e-6:
                    key = tuple(sorted((sa.net, sb.net)))
                    pair_polys[key].append(inter)

        for (na, nb), polys in sorted(pair_polys.items()):
            # Take geometric UNION of all parallel intersections so split traces NEVER double-count!
            union_area = float(unary_union(polys).area)
            worst_broadside_mm2 = max(worst_broadside_mm2, union_area)
            if union_area > max_broadside_mm2:
                broadside_hits += 1
                violations.append(
                    {
                        "code": "BROADSIDE_CROSSTALK_OVERLAP",
                        "layers": [l_a, l_b],
                        "nets": [na, nb],
                        "parallel_overlap_area_mm2": round(union_area, 6),
                        "limit_mm2": max_broadside_mm2,
                        "detail": (
                            f"Unshielded adjacent signal layers {l_a}/{l_b} have parallel broadside overlap "
                            f"between '{na}' and '{nb}' of {union_area:.4f} mm^2 (> {max_broadside_mm2:.4f} mm^2)."
                        ),
                    }
                )

    return violations, {
        "reference_layers_detected": sorted(ref_layers),
        "unshielded_adjacent_layer_pairs": adj_pairs,
        "kelvin_sw_pairs_checked": kelvin_pairs_checked,
        "worst_kelvin_overlap_mm2": round(worst_kelvin_overlap_mm2, 6),
        "worst_broadside_mm2": round(worst_broadside_mm2, 6),
        "broadside_violations": broadside_hits,
    }


# ---------------------------------------------------------------------------
# Check 3: Differential Pair Same-Layer, P/N-Symmetric Coupling & Skew
# ---------------------------------------------------------------------------

def _directional_clamped_coupled_len(
    src_segs: list[SegmentObj],
    mate_segs: list[SegmentObj],
    target_gap_mm: float | None,
) -> float:
    """Computes coupled length from src -> mate while clamping each mate segment's matched interval
    via 1D projection union so a folded meander cannot reuse the same straight mate segment twice."""
    mate_by_layer: dict[str, list[tuple[int, SegmentObj]]] = defaultdict(list)
    for idx, sm in enumerate(mate_segs):
        mate_by_layer[sm.layer].append((idx, sm))

    # Track matched length on src directly AND matched projection intervals [t0, t1] on each mate segment
    src_coupled = 0.0
    mate_intervals: dict[int, list[tuple[float, float]]] = defaultdict(list)
    step_mm = 0.10

    for sp in src_segs:
        mates = mate_by_layer.get(sp.layer, [])
        if not mates:
            continue
        n_steps = max(1, int(math.ceil(sp.length / step_mm)))
        ds = sp.length / n_steps
        for k in range(n_steps):
            pt = sp.line.interpolate((k + 0.5) / n_steps, normalized=True)
            best_mate_idx: int | None = None
            best_edge_gap = float("inf")
            for midx, sn in mates:
                if _angle_diff_deg(sp.angle_deg, sn.angle_deg) > 15.0:
                    continue
                c2c = pt.distance(sn.line)
                edge_gap = c2c - 0.5 * (sp.width + sn.width)
                max_gap = (target_gap_mm * 1.5) if target_gap_mm else max(0.50, 2.5 * max(sp.width, sn.width))
                if edge_gap <= max_gap and edge_gap < best_edge_gap:
                    best_edge_gap = edge_gap
                    best_mate_idx = midx
            if best_mate_idx is not None:
                src_coupled += ds
                sn_best = mate_segs[best_mate_idx]
                proj = sn_best.line.project(pt)
                t0 = max(0.0, proj - 0.5 * ds)
                t1 = min(sn_best.length, proj + 0.5 * ds)
                if t1 > t0:
                    mate_intervals[best_mate_idx].append((t0, t1))

    # Compute merged (deduplicated) unique length consumed on mate segments
    unique_mate_len = 0.0
    for intervals in mate_intervals.values():
        intervals.sort()
        cur_a, cur_b = intervals[0]
        for a, b in intervals[1:]:
            if a <= cur_b + 1e-6:
                cur_b = max(cur_b, b)
            else:
                unique_mate_len += cur_b - cur_a
                cur_a, cur_b = a, b
        unique_mate_len += cur_b - cur_a

    # Clamp by unique mate length so folded meanders never inflate coupling beyond mate length
    return min(src_coupled, unique_mate_len)


def _calc_diff_coupling_ratio_symmetric(
    segs_p: list[SegmentObj],
    segs_n: list[SegmentObj],
    target_gap_mm: float | None,
) -> float:
    """Strictly P/N-symmetric coupling ratio, invariant under swapping P <-> N, reversing direction, or splitting."""
    len_p = sum(s.length for s in segs_p)
    len_n = sum(s.length for s in segs_n)
    denom = max(len_p, len_n)
    if min(len_p, len_n) <= 1e-6 or denom <= 1e-6:
        return 0.0
    c_pn = _directional_clamped_coupled_len(segs_p, segs_n, target_gap_mm)
    c_np = _directional_clamped_coupled_len(segs_n, segs_p, target_gap_mm)
    return min(1.0, min(c_pn, c_np) / denom)


_DIFF_STUB_PAD_REF_RE = re.compile(r"^(?:TP|TEST|PROBE|MP|FID)(?:\d|_|$)", re.IGNORECASE)
_DIFF_PRIMARY_REF_RE = re.compile(
    r"^(?:U|IC|MCU|SOC|FPGA|PHY|ETH|J|P|CN|CON|USB|HDMI|X|MOD|M|SW|S|L|FL|CM|FB|T|TR|XF)(?:\d|_|$)",
    re.IGNORECASE,
)
_DIFF_ESD_REF_RE = re.compile(r"^(?:D|ESD|TVS|DZ|VR|Z|CR|MOV|RV|SURGE)(?:\d|_|$)", re.IGNORECASE)
_DIFF_ESD_DESC_RE = re.compile(
    r"(?:usblc|tpd\d|prtr5v|srv05|pesd|esd\d|esd_|_esd|\besd\b|\btvs\b|tvs_|_tvs|"
    r"smbj|smaj|smf\d|sp05|sp10|sp30|nup\d|rclamp|uclamp|lcda|cdsot|p6ke|1\.5ke|"
    r"varistor|diode_array|tvs_diode|sn65220|sn65240|ip4220|ip4223|max3207|dt1042|az1045|we-tvs)",
    re.IGNORECASE,
)


def _build_net_copper_graph(
    bm: BoardModel,
    net_name: str,
    net_segs: list[SegmentObj],
) -> dict[str, Any]:
    """Build exact per-layer copper + via connectivity graph for `net_name`, splitting segments
    at interior T-junctions, crossings, vias, and pad touch points so Dijkstra measures true
    driver-to-receiver copper path length (excluding test-point branches and dangling stubs).
    """
    net_pads = [p for p in bm.pads if _net_matches(p.net, net_name)]
    net_vias = [v for v in bm.vias if _net_matches(v.net, net_name)]
    total_seg_len = sum(s.length for s in net_segs)
    total_via_z = bm.net_via_z_length_mm(net_name, net_segs)

    segs_by_layer: dict[str, list[SegmentObj]] = defaultdict(list)
    for s in net_segs:
        if s.length > 1e-6:
            segs_by_layer[s.layer].append(s)

    junc_tol = 0.025
    adj: dict[Any, list[tuple[Any, float, bool]]] = defaultdict(list)
    cu_coords: dict[tuple[str, int], tuple[float, float]] = {}

    def _add_edge(u: Any, v: Any, w: float, is_xy: bool) -> None:
        if u == v:
            return
        adj[u].append((v, w, is_xy))
        adj[v].append((u, w, is_xy))

    layer_nodes: dict[str, list[tuple[int, float, float]]] = defaultdict(list)
    layer_grid: dict[str, dict[tuple[int, int], list[int]]] = defaultdict(lambda: defaultdict(list))

    def _get_cu_node(lyr: str, x: float, y: float) -> tuple[str, str, int]:
        gx = int(round(x / junc_tol))
        gy = int(round(y / junc_tol))
        gmap = layer_grid[lyr]
        nodes = layer_nodes[lyr]
        best_cid: int | None = None
        best_d = junc_tol + 1e-9
        for dx_g in (-1, 0, 1):
            for dy_g in (-1, 0, 1):
                for cid in gmap.get((gx + dx_g, gy + dy_g), ()):
                    _, nx, ny = nodes[cid]
                    d = math.hypot(x - nx, y - ny)
                    if d < best_d:
                        best_d = d
                        best_cid = cid
        if best_cid is not None:
            return ("cu", lyr, best_cid)
        cid = len(nodes)
        nodes.append((cid, x, y))
        gmap[(gx, gy)].append(cid)
        cu_coords[(lyr, cid)] = (x, y)
        return ("cu", lyr, cid)

    def _project_t(s: SegmentObj, px: float, py: float) -> tuple[float, float]:
        dx, dy = s.x2 - s.x1, s.y2 - s.y1
        l2 = dx * dx + dy * dy
        if l2 <= 1e-12:
            return 0.0, math.hypot(px - s.x1, py - s.y1)
        t = ((px - s.x1) * dx + (py - s.y1) * dy) / l2
        tc = max(0.0, min(1.0, t))
        qx, qy = s.x1 + tc * dx, s.y1 + tc * dy
        return tc, math.hypot(px - qx, py - qy)

    # Split each segment at interior T-junctions, crossings, vias, and pad touch points
    for lyr, lsegs in segs_by_layer.items():
        lyr_vias = [v for v in net_vias if lyr in v.layers]
        lyr_pads = [p for p in net_pads if lyr in p.layers]
        for idx_a, sa in enumerate(lsegs):
            ts: list[float] = [0.0, 1.0]
            for idx_b, sb in enumerate(lsegs):
                if idx_a == idx_b:
                    continue
                for px, py in ((sb.x1, sb.y1), (sb.x2, sb.y2)):
                    t, dist = _project_t(sa, px, py)
                    if dist <= junc_tol and 1e-5 < t < 1.0 - 1e-5:
                        ts.append(t)
                if sa.line.intersects(sb.line):
                    inter = sa.line.intersection(sb.line)
                    pts_i: list[tuple[float, float]] = []
                    if inter.geom_type == "Point":
                        pts_i.append((float(inter.x), float(inter.y)))
                    elif inter.geom_type == "MultiPoint":
                        pts_i.extend((float(pt.x), float(pt.y)) for pt in inter.geoms)
                    for px, py in pts_i:
                        t, dist = _project_t(sa, px, py)
                        if dist <= junc_tol and 1e-5 < t < 1.0 - 1e-5:
                            ts.append(t)
            for v in lyr_vias:
                v_tol = max(0.5 * v.size + 0.5 * sa.width, 0.05)
                t, dist = _project_t(sa, v.x, v.y)
                if dist <= v_tol and 1e-5 < t < 1.0 - 1e-5:
                    ts.append(t)
            for p in lyr_pads:
                if p.geom.buffer(0.025).intersects(sa.geom):
                    t, _ = _project_t(sa, p.x, p.y)
                    if 1e-5 < t < 1.0 - 1e-5:
                        ts.append(t)
            ts.sort()
            uniq_ts = [ts[0]]
            for t in ts[1:]:
                if (t - uniq_ts[-1]) * sa.length > 1e-4:
                    uniq_ts.append(t)
            if uniq_ts[-1] < 1.0 - 1e-6:
                uniq_ts.append(1.0)
            dx, dy = sa.x2 - sa.x1, sa.y2 - sa.y1
            for ta, tb in zip(uniq_ts, uniq_ts[1:]):
                xa, ya = sa.x1 + ta * dx, sa.y1 + ta * dy
                xb, yb = sa.x1 + tb * dx, sa.y1 + tb * dy
                sub_len = math.hypot(xb - xa, yb - ya)
                if sub_len <= 1e-6:
                    continue
                na = _get_cu_node(lyr, xa, ya)
                nb = _get_cu_node(lyr, xb, yb)
                _add_edge(na, nb, sub_len, True)

    # Connect vias across touched copper layers with exact vertical Z-barrel span
    via_layer_nodes: dict[tuple[int, str], tuple[str, int, str]] = {}
    for v_idx, v in enumerate(net_vias):
        touched_lyrs: list[str] = []
        for lyr in v.layers:
            v_node = ("via", v_idx, lyr)
            connected_here = False
            v_tol = max(0.5 * v.size + 0.05, 0.25)
            for cid, nx, ny in layer_nodes.get(lyr, []):
                if math.hypot(nx - v.x, ny - v.y) <= v_tol:
                    _add_edge(v_node, ("cu", lyr, cid), 0.0, True)
                    connected_here = True
            for p_idx, p in enumerate(net_pads):
                if lyr in p.layers and p.geom.buffer(0.05).intersects(v.geom):
                    _add_edge(v_node, ("pad", p_idx), 0.0, True)
                    connected_here = True
            if connected_here:
                via_layer_nodes[(v_idx, lyr)] = v_node
                touched_lyrs.append(lyr)
        for i_l in range(len(touched_lyrs)):
            for j_l in range(i_l + 1, len(touched_lyrs)):
                la, lb = touched_lyrs[i_l], touched_lyrs[j_l]
                z_span = bm.layer_z_span_mm(la, lb)
                _add_edge(via_layer_nodes[(v_idx, la)], via_layer_nodes[(v_idx, lb)], z_span, False)

    # Connect pads to touching copper nodes on their copper layers
    for p_idx, p in enumerate(net_pads):
        p_node = ("pad", p_idx)
        p_buf = p.geom.buffer(0.025)
        for lyr in p.layers:
            for cid, nx, ny in layer_nodes.get(lyr, []):
                if math.hypot(nx - p.x, ny - p.y) <= junc_tol or p_buf.covers(Point(nx, ny)):
                    _add_edge(p_node, ("cu", lyr, cid), 0.0, True)

    def _dijkstra(src: Any) -> dict[Any, tuple[float, float, float]]:
        dist: dict[Any, tuple[float, float, float]] = {src: (0.0, 0.0, 0.0)}
        pq: list[tuple[float, int, Any]] = [(0.0, 0, src)]
        seq = 1
        while pq:
            d_cur, _, u = heapq.heappop(pq)
            cur_rec = dist[u]
            if d_cur > cur_rec[0] + 1e-12:
                continue
            for v, w, is_xy in adj.get(u, ()):
                nd = cur_rec[0] + w
                prev = dist.get(v)
                if prev is None or nd + 1e-12 < prev[0]:
                    nxy = cur_rec[1] + (w if is_xy else 0.0)
                    nz = cur_rec[2] + (0.0 if is_xy else w)
                    dist[v] = (nd, nxy, nz)
                    heapq.heappush(pq, (nd, seq, v))
                    seq += 1
        return dist

    return {
        "pads": net_pads,
        "adj": adj,
        "dijkstra": _dijkstra,
        "total_seg_len": total_seg_len,
        "total_via_z": total_via_z,
        "total_copper": total_seg_len + total_via_z,
    }


def _compute_diff_pair_path_lengths(
    bm: BoardModel,
    p_net: str,
    n_net: str,
    segs_p: list[SegmentObj],
    segs_n: list[SegmentObj],
    spec: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute actual driver-to-receiver path length and branch/stub length for a differential pair.

    Excludes test-point (`TP*`/`TEST*`/`PROBE*`), single-pad stub branches, shunt ESD/TVS
    protection devices (even when named `U*`), and topologically intermediate pass-through taps
    from primary driver/receiver endpoint selection so neither stubs nor shunt ESD arrays can
    mask true driver-to-receiver skew!
    """
    gp = _build_net_copper_graph(bm, p_net, segs_p)
    gn = _build_net_copper_graph(bm, n_net, segs_n)

    fp_pad_counts: dict[str, int] = defaultdict(int)
    for p in bm.pads:
        if p.ref:
            fp_pad_counts[p.ref] += 1

    spec_esd_refs: set[str] = set()
    if isinstance(spec, dict):
        for ec in spec.get("esd_components") or []:
            if isinstance(ec, dict) and ec.get("ref"):
                spec_esd_refs.add(str(ec["ref"]).strip())
        for en in spec.get("esd_nets") or []:
            if isinstance(en, dict) and en.get("tvs_ref"):
                spec_esd_refs.add(str(en["tvs_ref"]).strip())

    def _is_esd_or_tvs_ref(ref: str) -> bool:
        r = (ref or "").strip()
        if not r:
            return False
        if r in spec_esd_refs:
            return True
        if _DIFF_ESD_REF_RE.match(r):
            return True
        val = bm.fp_values.get(r, "")
        lib_id = bm.fp_lib_ids.get(r, "")
        if _DIFF_ESD_DESC_RE.search(val) or _DIFF_ESD_DESC_RE.search(lib_id):
            return True
        return False

    def _is_stub_pad(p: PadObj) -> bool:
        if _DIFF_STUB_PAD_REF_RE.match(p.ref or ""):
            return True
        if p.ref and fp_pad_counts.get(p.ref, 0) == 1 and not _DIFF_PRIMARY_REF_RE.match(p.ref):
            return True
        return False

    def _pad_pair_dists(g: dict[str, Any], pad_indices: list[int]) -> dict[tuple[int, int], tuple[float, float, float]]:
        out: dict[tuple[int, int], tuple[float, float, float]] = {}
        d_cache: dict[int, dict[Any, tuple[float, float, float]]] = {}
        for i in pad_indices:
            d_cache[i] = g["dijkstra"](("pad", i))
        for a_pos, i in enumerate(pad_indices):
            for j in pad_indices[a_pos + 1 :]:
                rec = d_cache[i].get(("pad", j))
                if rec is not None:
                    out[(i, j)] = rec
        return out

    pads_p: list[PadObj] = gp["pads"]
    pads_n: list[PadObj] = gn["pads"]
    non_stub_p = [i for i, p in enumerate(pads_p) if not _is_stub_pad(p)]
    non_stub_n = [i for i, p in enumerate(pads_n) if not _is_stub_pad(p)]

    dists_p = _pad_pair_dists(gp, non_stub_p)
    dists_n = _pad_pair_dists(gn, non_stub_n)

    # Group reachable non-stub pad pairs by unordered component ref pair (ref_a, ref_b)
    def _by_ref_pair(
        pads: list[PadObj],
        dists: dict[tuple[int, int], tuple[float, float, float]],
    ) -> dict[tuple[str, str], tuple[float, float, float, int, int]]:
        best: dict[tuple[str, str], tuple[float, float, float, int, int]] = {}
        for (i, j), (dtot, dxy, dz) in dists.items():
            ra, rb = pads[i].ref, pads[j].ref
            if not ra or not rb or ra == rb:
                continue
            key = (ra, rb) if ra < rb else (rb, ra)
            prev = best.get(key)
            if prev is None or dtot > prev[0]:
                best[key] = (dtot, dxy, dz, i, j)
        return best

    ref_pairs_p = _by_ref_pair(pads_p, dists_p)
    ref_pairs_n = _by_ref_pair(pads_n, dists_n)
    shared_keys = set(ref_pairs_p.keys()) & set(ref_pairs_n.keys())

    # Identify ESD/TVS protection refs AND topologically intermediate pass-through/shunt taps along the pair
    shared_refs: set[str] = set()
    for ra, rb in shared_keys:
        shared_refs.add(ra)
        shared_refs.add(rb)
    esd_refs: set[str] = {r for r in shared_refs if _is_esd_or_tvs_ref(r)}

    def _pair_dist(rp_map: dict[tuple[str, str], tuple[float, float, float, int, int]], a: str, b: str) -> float | None:
        k = (a, b) if a < b else (b, a)
        rec = rp_map.get(k)
        return rec[0] if rec is not None else None

    intermediate_shunt_refs: set[str] = set()
    if len(shared_refs) >= 3:
        sr_list = sorted(shared_refs)
        for mid in sr_list:
            is_mid = False
            for idx_a, a in enumerate(sr_list):
                if a == mid:
                    continue
                for b in sr_list[idx_a + 1 :]:
                    if b == mid:
                        continue
                    dab_p, dam_p, dmb_p = _pair_dist(ref_pairs_p, a, b), _pair_dist(ref_pairs_p, a, mid), _pair_dist(ref_pairs_p, mid, b)
                    dab_n, dam_n, dmb_n = _pair_dist(ref_pairs_n, a, b), _pair_dist(ref_pairs_n, a, mid), _pair_dist(ref_pairs_n, mid, b)
                    if None in (dab_p, dam_p, dmb_p, dab_n, dam_n, dmb_n):
                        continue
                    assert dab_p is not None and dam_p is not None and dmb_p is not None
                    assert dab_n is not None and dam_n is not None and dmb_n is not None
                    # `mid` sits strictly along (or as a short shunt tap off) the copper path between `a` and `b`
                    if (
                        dam_p > 0.1 and dmb_p > 0.1 and dam_n > 0.1 and dmb_n > 0.1
                        and (dam_p + dmb_p <= dab_p + 2.0)
                        and (dam_n + dmb_n <= dab_n + 2.0)
                        and max(dab_p, dab_n) > max(dam_p, dam_n) + 0.1
                        and max(dab_p, dab_n) > max(dmb_p, dmb_n) + 0.1
                    ):
                        is_mid = True
                        break
                if is_mid:
                    break
            if is_mid:
                intermediate_shunt_refs.add(mid)

    excluded_shunts = esd_refs | intermediate_shunt_refs

    chosen_p: tuple[float, float, float, list[str], str] | None = None
    chosen_n: tuple[float, float, float, list[str], str] | None = None

    if shared_keys:
        terminal_shared = [
            k for k in shared_keys
            if k[0] not in excluded_shunts and k[1] not in excluded_shunts
        ]
        non_esd_shared = [
            k for k in shared_keys
            if k[0] not in esd_refs and k[1] not in esd_refs
        ]
        pool = terminal_shared if terminal_shared else (non_esd_shared if non_esd_shared else sorted(shared_keys))
        prim_pool = [
            k for k in pool
            if _DIFF_PRIMARY_REF_RE.match(k[0]) and _DIFF_PRIMARY_REF_RE.match(k[1])
        ]
        cand_keys = prim_pool if prim_pool else pool
        best_k = max(cand_keys, key=lambda k: max(ref_pairs_p[k][0], ref_pairs_n[k][0]))
        dp_t, dp_xy, dp_z, pi, pj = ref_pairs_p[best_k]
        dn_t, dn_xy, dn_z, ni, nj = ref_pairs_n[best_k]
        chosen_p = (dp_t, dp_xy, dp_z, sorted([f"{pads_p[pi].ref}:{pads_p[pi].pad_num}", f"{pads_p[pj].ref}:{pads_p[pj].pad_num}"]), "driver_receiver_pads")
        chosen_n = (dn_t, dn_xy, dn_z, sorted([f"{pads_n[ni].ref}:{pads_n[ni].pad_num}", f"{pads_n[nj].ref}:{pads_n[nj].pad_num}"]), "driver_receiver_pads")

    def _resolve_single_net(
        g: dict[str, Any],
        non_stub: list[int],
        dists: dict[tuple[int, int], tuple[float, float, float]],
    ) -> tuple[float, float, float, list[str], str]:
        pads: list[PadObj] = g["pads"]
        non_esd_pairs = [
            ((i, j), rec)
            for (i, j), rec in dists.items()
            if pads[i].ref != pads[j].ref
            and not _is_esd_or_tvs_ref(pads[i].ref or "")
            and not _is_esd_or_tvs_ref(pads[j].ref or "")
        ]
        prim_pairs = [
            ((i, j), rec)
            for (i, j), rec in non_esd_pairs
            if _DIFF_PRIMARY_REF_RE.match(pads[i].ref or "")
            and _DIFF_PRIMARY_REF_RE.match(pads[j].ref or "")
        ]
        all_pairs = [((i, j), rec) for (i, j), rec in dists.items() if pads[i].ref != pads[j].ref]
        use_pairs = prim_pairs if prim_pairs else (non_esd_pairs if non_esd_pairs else (all_pairs if all_pairs else list(dists.items())))
        if use_pairs:
            (bi, bj), (dtot, dxy, dz) = max(use_pairs, key=lambda kv: kv[1][0])
            eps = sorted([f"{pads[bi].ref}:{pads[bi].pad_num}", f"{pads[bj].ref}:{pads[bj].pad_num}"])
            return dtot, dxy, dz, eps, "driver_receiver_pads"

        # Fallback for segment-only / padless synthetic boards: longest path between degree-1 trace tips
        adj_g = g["adj"]
        tips = [u for u, nbrs in adj_g.items() if isinstance(u, tuple) and u[0] == "cu" and len(nbrs) == 1]
        if len(tips) >= 2:
            best_tip: tuple[float, float, float] | None = None
            for idx_t, ta in enumerate(tips):
                dm = g["dijkstra"](ta)
                for tb in tips[idx_t + 1 :]:
                    rec = dm.get(tb)
                    if rec is not None and (best_tip is None or rec[0] > best_tip[0]):
                        best_tip = rec
            if best_tip is not None:
                return best_tip[0], best_tip[1], best_tip[2], [], "copper_graph_diameter"

        return g["total_copper"], g["total_seg_len"], g["total_via_z"], [], "whole_net_fallback"

    if chosen_p is None:
        chosen_p = _resolve_single_net(gp, non_stub_p, dists_p)
    if chosen_n is None:
        chosen_n = _resolve_single_net(gn, non_stub_n, dists_n)

    len_p, xy_p, _, eps_p, method_p = chosen_p
    len_n, xy_n, _, eps_n, method_n = chosen_n
    stub_p = max(0.0, gp["total_seg_len"] - xy_p)
    stub_n = max(0.0, gn["total_seg_len"] - xy_n)

    return {
        "len_p": len_p,
        "len_n": len_n,
        "stub_p": stub_p,
        "stub_n": stub_n,
        "total_copper_p": gp["total_copper"],
        "total_copper_n": gn["total_copper"],
        "endpoints_p": eps_p,
        "endpoints_n": eps_n,
        "method_p": method_p,
        "method_n": method_n,
    }


def check_diff_pairs(
    bm: BoardModel,
    spec: dict[str, Any],
    *,
    min_diff_coupling: float,
    pro_rules: dict[str, Any] | None = None,
    v7_defaults: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    warnings_out: list[dict[str, Any]] = []
    ref_layers = _detect_reference_layers(bm, spec)
    pairs = spec.get("diff_pairs", [])
    summaries: list[dict[str, Any]] = []
    defaults = v7_defaults if v7_defaults is not None else _load_v7_defaults()

    for dp in pairs:
        if not isinstance(dp, dict):
            continue
        p_net = str(dp.get("p", "")).strip()
        n_net = str(dp.get("n", "")).strip()
        if not (p_net and n_net):
            continue
        preset_key, preset_max_skew = _resolve_diff_pair_skew_preset(dp, defaults)
        max_skew = float(dp["max_skew_mm"]) if dp.get("max_skew_mm") is not None else preset_max_skew
        target_gap = float(dp["target_gap_mm"]) if dp.get("target_gap_mm") is not None else None
        min_cpl = float(dp.get("min_coupling", min_diff_coupling))

        segs_p = [s for s in bm.segments if _net_matches(s.net, p_net)]
        segs_n = [s for s in bm.segments if _net_matches(s.net, n_net)]
        lyrs_p = sorted({s.layer for s in segs_p})
        lyrs_n = sorted({s.layer for s in segs_n})
        path_info = _compute_diff_pair_path_lengths(bm, p_net, n_net, segs_p, segs_n, spec=spec)
        len_p = path_info["len_p"]
        len_n = path_info["len_n"]
        stub_p = path_info["stub_p"]
        stub_n = path_info["stub_n"]
        skew = abs(len_p - len_n)
        coupling = _calc_diff_coupling_ratio_symmetric(segs_p, segs_n, target_gap)

        pro_gap = _resolve_pro_diff_pair_gap(pro_rules, p_net, n_net) if pro_rules else None
        coupling_at_pro_gap = (
            round(_calc_diff_coupling_ratio_symmetric(segs_p, segs_n, pro_gap), 4)
            if (pro_gap is not None and pro_gap > 0)
            else None
        )

        summaries.append(
            {
                "p": p_net,
                "n": n_net,
                "interface_preset": preset_key,
                "preset_max_skew_mm": preset_max_skew,
                "max_skew_mm": max_skew,
                "layers_p": lyrs_p,
                "layers_n": lyrs_n,
                "length_p_mm": round(len_p, 3),
                "length_n_mm": round(len_n, 3),
                "skew_mm": round(skew, 3),
                "stub_length_p_mm": round(stub_p, 3),
                "stub_length_n_mm": round(stub_n, 3),
                "total_copper_p_mm": round(path_info["total_copper_p"], 3),
                "total_copper_n_mm": round(path_info["total_copper_n"], 3),
                "endpoints_p": path_info["endpoints_p"],
                "endpoints_n": path_info["endpoints_n"],
                "path_method": path_info["method_p"] if path_info["method_p"] == path_info["method_n"] else f"{path_info['method_p']}/{path_info['method_n']}",
                "target_gap_mm": target_gap,
                "effective_max_gap_mm": round(target_gap * 1.5, 4) if target_gap is not None else None,
                "pro_diff_pair_gap_mm": pro_gap,
                "coupling_ratio": round(coupling, 4),
                "coupling_at_pro_gap": coupling_at_pro_gap,
            }
        )

        # Audit target_gap_mm inflation against absolute 0.50 mm cap & sibling .kicad_pro diff_pair_gap
        if target_gap is not None:
            inflated_abs = target_gap > 0.50 + 1e-9
            inflated_rel = pro_gap is not None and pro_gap > 0 and target_gap > 1.5 * pro_gap + 1e-9
            if inflated_abs or inflated_rel:
                is_err = (target_gap > 0.75 + 1e-9) or (
                    pro_gap is not None and pro_gap > 0 and target_gap > 2.0 * pro_gap + 1e-9
                )
                sev = "error" if is_err else "warning"
                finding = {
                    "code": "DIFF_PAIR_TARGET_GAP_INFLATED",
                    "severity": sev,
                    "p": p_net,
                    "n": n_net,
                    "target_gap_mm": target_gap,
                    "effective_max_gap_mm": round(target_gap * 1.5, 4),
                    "pro_diff_pair_gap_mm": pro_gap,
                    "coupling_ratio": round(coupling, 4),
                    "coupling_at_pro_gap": coupling_at_pro_gap,
                    "detail": (
                        f"Diff pair ({p_net}, {n_net}) target_gap_mm={target_gap:.3f} mm (max_gap=1.5*target_gap={target_gap * 1.5:.3f} mm) "
                        + (
                            f"exceeds board .kicad_pro diff_pair_gap={pro_gap:.3f} mm (coupling_at_pro_gap={coupling_at_pro_gap}). "
                            if pro_gap is not None
                            else "exceeds 0.50 mm cap. "
                        )
                        + "Set target_gap_mm to the true impedance-controlled diff-pair gap instead of inflating it to pass coupling."
                    ),
                }
                if is_err:
                    violations.append(finding)
                else:
                    warnings_out.append(finding)

        intruded = sorted((set(lyrs_p) | set(lyrs_n)) & ref_layers)
        if lyrs_p != lyrs_n or intruded:
            violations.append(
                {
                    "code": "DIFF_PAIR_SPLIT_LAYER",
                    "p": p_net,
                    "n": n_net,
                    "layers_p": lyrs_p,
                    "layers_n": lyrs_n,
                    "reference_plane_intrusion": intruded,
                    "detail": (
                        f"Diff pair ({p_net}, {n_net}) split across layers ({lyrs_p} vs {lyrs_n}) "
                        f"or intruded onto reference plane(s) {intruded}."
                    ),
                }
            )

        if coupling + 1e-9 < min_cpl:
            violations.append(
                {
                    "code": "DIFF_PAIR_LOW_COUPLING",
                    "p": p_net,
                    "n": n_net,
                    "coupling_ratio": round(coupling, 4),
                    "min_required": min_cpl,
                    "target_gap_mm": target_gap,
                    "effective_max_gap_mm": round(target_gap * 1.5, 4) if target_gap is not None else None,
                    "coupling_at_pro_gap": coupling_at_pro_gap,
                    "detail": (
                        f"Diff pair ({p_net}, {n_net}) symmetric parallel coupling ratio {coupling:.3f} "
                        f"< required minimum {min_cpl:.3f} (max_gap = 1.5 * target_gap_mm)."
                    ),
                }
            )

        if skew > max_skew:
            violations.append(
                {
                    "code": "DIFF_PAIR_SKEW",
                    "p": p_net,
                    "n": n_net,
                    "length_p_mm": round(len_p, 3),
                    "length_n_mm": round(len_n, 3),
                    "stub_length_p_mm": round(stub_p, 3),
                    "stub_length_n_mm": round(stub_n, 3),
                    "skew_mm": round(skew, 3),
                    "max_skew_mm": max_skew,
                    "detail": (
                        f"Diff pair ({p_net}, {n_net}) driver-to-receiver length skew {skew:.3f} mm "
                        f"({len_p:.3f} mm vs {len_n:.3f} mm; stubs {stub_p:.3f}/{stub_n:.3f} mm) "
                        f"> limit {max_skew:.3f} mm."
                    ),
                }
            )

    return violations, warnings_out, {
        "checked_diff_pairs": len(summaries),
        "coupling_formula": "edge_gap <= max_gap = 1.5 * target_gap_mm (same-layer, parallel within 15 deg)",
        "pairs": summaries,
    }


# ---------------------------------------------------------------------------
# Check 4: SW Radiating Area (Pads+Traces+Zones) & Layer-Span Stitch Vias
# ---------------------------------------------------------------------------

def _extract_polygon_components(geom: Any) -> list[Any]:
    """Decompose a Shapely geometry into its disjoint non-empty Polygon connected components."""
    if geom is None or geom.is_empty:
        return []
    if geom.geom_type == "Polygon":
        return [geom] if geom.area > 1e-8 else []
    if geom.geom_type in ("MultiPolygon", "GeometryCollection"):
        out: list[Any] = []
        for sub in geom.geoms:
            out.extend(_extract_polygon_components(sub))
        return out
    return []


def _build_ref_copper_by_layer(
    bm: BoardModel,
    ref_nets: set[str],
    allowed_layers: set[str] | None = None,
) -> dict[str, list[Any]]:
    """Build per-layer list of connected copper Polygon components belonging to reference nets."""
    geoms_by_layer: dict[str, list[Any]] = defaultdict(list)
    for z in bm.zones:
        if allowed_layers is not None and z.layer not in allowed_layers:
            continue
        if z.is_filled and not z.filled_geom.is_empty and _norm_net(z.net).upper() in ref_nets:
            geoms_by_layer[z.layer].append(z.filled_geom)
    for s in bm.segments:
        if allowed_layers is not None and s.layer not in allowed_layers:
            continue
        if _norm_net(s.net).upper() in ref_nets:
            geoms_by_layer[s.layer].append(s.geom)
    for p in bm.pads:
        if _norm_net(p.net).upper() in ref_nets:
            for lyr in p.layers:
                if allowed_layers is not None and lyr not in allowed_layers:
                    continue
                if lyr in bm.copper_layers:
                    geoms_by_layer[lyr].append(p.geom)

    comps_by_layer: dict[str, list[Any]] = {}
    for lyr, gs in geoms_by_layer.items():
        if not gs:
            continue
        merged = unary_union(gs)
        comps = _extract_polygon_components(merged)
        if comps:
            comps_by_layer[lyr] = comps
    return comps_by_layer


def _required_ref_components_for_signal_via(
    bm: BoardModel,
    sig_via: ViaObj,
    net_segs: list[SegmentObj],
    ref_layers: set[str],
    ref_comps_by_layer: dict[str, list[Any]],
) -> tuple[set[str], dict[str, set[int]]]:
    """Identify ALL reference layers & specific copper components required to bridge `sig_via`.

    For a signal transitioning between two signal layers with different adjacent reference layers
    (e.g. F.Cu over In1.Cu -> B.Cu over In2.Cu), BOTH reference layers AND the actual copper
    components beneath the signal near `sig_via` are required.
    """
    s_set = set(sig_via.layers)
    via_probe = Point(sig_via.x, sig_via.y).buffer(max(sig_via.size / 2.0, 0.25) + 0.15)
    near_segs = [s for s in net_segs if s.layer in s_set and s.geom.intersects(via_probe)]
    seg_layers = {s.layer for s in near_segs} if near_segs else ({s.layer for s in net_segs} & s_set)

    req_layers: set[str] = set()
    req_comp_ids: dict[str, set[int]] = defaultdict(set)

    # 1. Adjacent reference layers for each signal layer connected to this via
    for sl in seg_layers:
        if sl not in bm.copper_layers:
            continue
        idx = bm.copper_layers.index(sl)
        adj_cands: list[str] = []
        for nidx in (idx - 1, idx + 1):
            if 0 <= nidx < len(bm.copper_layers):
                cand = bm.copper_layers[nidx]
                if cand in ref_layers or cand in ref_comps_by_layer:
                    adj_cands.append(cand)
        for rl in adj_cands:
            req_layers.add(rl)
            comps = ref_comps_by_layer.get(rl, [])
            if comps:
                # Match the actual return copper component(s) beneath segments on `sl` near this via
                sl_segs = [s for s in near_segs if s.layer == sl] or [s for s in net_segs if s.layer == sl]
                probe_geom = unary_union([s.geom for s in sl_segs]) if sl_segs else via_probe
                for cid, comp in enumerate(comps):
                    if comp.intersects(probe_geom):
                        req_comp_ids[rl].add(cid)

    # 2. Also include ALL reference layers spanned by the signal via itself
    spanned_refs = s_set & ref_layers
    if spanned_refs:
        req_layers.update(spanned_refs)

    return req_layers, dict(req_comp_ids)


def _via_bridges_signal_span(
    sig_via: ViaObj,
    ref_via: ViaObj,
    ref_layers: set[str],
    *,
    required_ref_layers: set[str] | None = None,
    ref_comps_by_layer: dict[str, list[Any]] | None = None,
    required_comp_ids: dict[str, set[int]] | None = None,
) -> bool:
    """True ONLY when `ref_via` spans AND physically connects ALL required reference layers' actual copper components.

    Rejects:
      - disjoint blind/buried vias,
      - single-sided blind stitch vias that touch only one of two required reference planes,
      - vias landing in a void/antipad without contacting actual reference copper on every required layer,
      - vias touching a disconnected copper island instead of the signal's return copper component.
    """
    s_set = set(sig_via.layers)
    r_set = set(ref_via.layers)
    if not (s_set & r_set):
        return False

    req_lyrs = set(required_ref_layers) if required_ref_layers is not None else (s_set & ref_layers)
    if not req_lyrs:
        return True

    # Must span ALL required reference layers (not merely overlap at least one!)
    if not req_lyrs.issubset(r_set):
        return False

    # Must physically connect actual reference copper connected components on EVERY required reference layer!
    if ref_comps_by_layer is not None:
        rv_pad = ref_via.geom.buffer(0.02)
        for rl in req_lyrs:
            comps = ref_comps_by_layer.get(rl, [])
            if not comps:
                return False
            touched_ids = {cid for cid, comp in enumerate(comps) if comp.intersects(rv_pad)}
            if not touched_ids:
                return False
            needed = (required_comp_ids or {}).get(rl)
            if needed and not (touched_ids & needed):
                return False
    return True


def check_sw_and_stitch_vias(
    bm: BoardModel,
    spec: dict[str, Any],
    *,
    max_sw_len_mm: float,
    max_stitch_mm: float,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    ref_layers = _detect_reference_layers(bm, spec)

    # 4A: Switching node length + FULL radiating copper area (pads + traces + vias + filled zones!)
    sw_entries = spec.get("switching_nets", [])
    sw_summaries: list[dict[str, Any]] = []
    for item in sw_entries:
        if isinstance(item, dict):
            net = str(item.get("net", "")).strip()
            lim_len = float(item.get("max_len_mm", max_sw_len_mm))
            lim_area = float(item["max_area_mm2"]) if item.get("max_area_mm2") is not None else None
        else:
            net = str(item).strip()
            lim_len = max_sw_len_mm
            lim_area = None
        if not net:
            continue
        segs = [s for s in bm.segments if _net_matches(s.net, net)]
        total_len = sum(s.length for s in segs)
        trace_union = unary_union([s.geom for s in segs]) if segs else Polygon()
        trace_area = float(trace_union.area) if not trace_union.is_empty else 0.0
        full_cu = _net_full_xy_copper(bm, net)
        total_cu_area = float(full_cu.area) if not full_cu.is_empty else 0.0
        sw_summaries.append(
            {
                "net": net,
                "trace_length_mm": round(total_len, 3),
                "trace_area_mm2": round(trace_area, 3),
                "total_copper_area_mm2": round(total_cu_area, 3),
            }
        )
        if total_len > lim_len or (lim_area is not None and total_cu_area > lim_area):
            violations.append(
                {
                    "code": "SW_NODE_TOO_LONG",
                    "net": net,
                    "trace_length_mm": round(total_len, 3),
                    "max_len_mm": lim_len,
                    "trace_area_mm2": round(trace_area, 3),
                    "total_copper_area_mm2": round(total_cu_area, 3),
                    "max_area_mm2": lim_area,
                    "detail": (
                        f"Switching node '{net}' length {total_len:.2f} mm (limit {lim_len:.2f} mm) / "
                        f"total radiating copper area (pads+traces+zones) {total_cu_area:.2f} mm^2 exceeds limit."
                    ),
                }
            )

    # 4B: High-speed signal via -> nearest layer-span-compatible reference (GND) via
    hs_nets: list[str] = [str(x) for x in spec.get("high_speed_nets", []) if str(x).strip()]
    for cn in spec.get("clock_nets", []):
        cs = str(cn).strip()
        if cs and cs not in hs_nets:
            hs_nets.append(cs)
    for dp in spec.get("diff_pairs", []):
        if isinstance(dp, dict):
            for k in ("p", "n"):
                v = str(dp.get(k, "")).strip()
                if v and v not in hs_nets:
                    hs_nets.append(v)

    ref_nets = {
        _norm_net(x).upper()
        for x in spec.get("reference_nets", ["GND", "PGND", "AGND", "DGND", "VSS"])
    }
    explicit_ref_lyrs = (
        {str(x) for x in spec["reference_layers"]}
        if ("reference_layers" in spec and isinstance(spec["reference_layers"], list))
        else None
    )
    ref_comps_by_layer = _build_ref_copper_by_layer(bm, ref_nets, allowed_layers=explicit_ref_lyrs)
    ref_vias = [v for v in bm.vias if _norm_net(v.net).upper() in ref_nets]
    vias_checked = 0
    for net in hs_nets:
        net_segs = [s for s in bm.segments if _net_matches(s.net, net)]
        sig_vias = [v for v in bm.vias if _net_matches(v.net, net)]
        for sv in sig_vias:
            vias_checked += 1
            req_ref_lyrs, req_comp_ids = _required_ref_components_for_signal_via(
                bm, sv, net_segs, ref_layers, ref_comps_by_layer
            )
            valid_ref_vias = [
                rv
                for rv in ref_vias
                if _via_bridges_signal_span(
                    sv,
                    rv,
                    ref_layers,
                    required_ref_layers=req_ref_lyrs,
                    ref_comps_by_layer=ref_comps_by_layer,
                    required_comp_ids=req_comp_ids,
                )
            ]
            if not valid_ref_vias:
                violations.append(
                    {
                        "code": "MISSING_STITCH_VIA",
                        "net": net,
                        "via_at": [round(sv.x, 3), round(sv.y, 3)],
                        "via_layers": sv.layers,
                        "required_reference_layers": sorted(req_ref_lyrs),
                        "nearest_ref_via_mm": None,
                        "max_stitch_mm": max_stitch_mm,
                        "detail": (
                            f"High-speed via on '{net}' at ({sv.x:.2f}, {sv.y:.2f}) spanning {sv.layers} "
                            f"has 0 reference-net stitch vias connecting actual copper on all required "
                            f"reference layer(s) {sorted(req_ref_lyrs)}."
                        ),
                    }
                )
                continue
            min_d = min(math.hypot(sv.x - rv.x, sv.y - rv.y) for rv in valid_ref_vias)
            if min_d > max_stitch_mm:
                violations.append(
                    {
                        "code": "MISSING_STITCH_VIA",
                        "net": net,
                        "via_at": [round(sv.x, 3), round(sv.y, 3)],
                        "via_layers": sv.layers,
                        "nearest_ref_via_mm": round(min_d, 3),
                        "max_stitch_mm": max_stitch_mm,
                        "detail": (
                            f"High-speed via on '{net}' at ({sv.x:.2f}, {sv.y:.2f}) is {min_d:.2f} mm from "
                            f"nearest layer-compatible reference via (> {max_stitch_mm:.2f} mm limit)."
                        ),
                    }
                )

    return violations, {
        "switching_nets_checked": len(sw_summaries),
        "switching_nets": sw_summaries,
        "high_speed_vias_checked": vias_checked,
        "reference_vias_available": len(ref_vias),
    }


# ---------------------------------------------------------------------------
# Check 5: Analog Rail Digital Leakage & High-Speed ESD Capacitance
# ---------------------------------------------------------------------------

def _index_parts_lock(parts_lock: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    by_ref: dict[str, dict[str, Any]] = {}
    if not isinstance(parts_lock, dict):
        return by_ref
    parts = parts_lock.get("parts") or parts_lock.get("components") or []
    if isinstance(parts, dict):
        for ref, info in parts.items():
            if isinstance(info, dict):
                by_ref[str(ref)] = info
    elif isinstance(parts, list):
        for info in parts:
            if not isinstance(info, dict):
                continue
            refs = info.get("refs") or info.get("designators") or ([info["ref"]] if info.get("ref") else [])
            for r in refs:
                by_ref[str(r)] = info
    return by_ref


def _is_passive_ref(ref: str) -> bool:
    u = ref.upper()
    return any(
        u.startswith(p) and (len(u) == len(p) or u[len(p)].isdigit())
        for p in ("C", "R", "L", "FB", "TP", "J", "H")
    )


def _is_digital_aggressor(
    ref: str, spec: dict[str, Any], lock_by_ref: dict[str, dict[str, Any]], fp_val: str
) -> tuple[bool, str]:
    explicit_dig = {str(x) for x in spec.get("digital_aggressor_refs", [])}
    if ref in explicit_dig:
        return True, "declared in spec.digital_aggressor_refs"
    allowed_analog = {str(x) for x in spec.get("allowed_analog_refs", [])}
    if allowed_analog:
        if ref not in allowed_analog and not _is_passive_ref(ref):
            return True, "active component not in spec.allowed_analog_refs"
    info = lock_by_ref.get(ref, {})
    domain = str(info.get("domain", "")).lower()
    role = str(info.get("role", "")).lower()
    if info.get("is_digital_aggressor") is True:
        return True, "parts.lock is_digital_aggressor=true"
    if domain in ("digital", "switching", "clock", "digital_clock", "power_switching"):
        return True, f"parts.lock domain={domain!r}"
    if any(k in role for k in ("clock", "oscillator", "switching", "buck", "digital_core", "mcu_digital")):
        return True, f"parts.lock role={role!r}"
    if not _is_passive_ref(ref):
        v_low = fp_val.lower()
        if any(k in v_low for k in ("oscillator", "clk_gen", "clock_buf")):
            return True, f"footprint value={fp_val!r}"
    return False, ""


def check_analog_and_esd_cap(
    bm: BoardModel,
    spec: dict[str, Any],
    parts_lock: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    lock_by_ref = _index_parts_lock(parts_lock)

    analog_rails = [str(x) for x in spec.get("analog_rails", []) if str(x).strip()]
    analog_checked = 0
    for rail in analog_rails:
        analog_checked += 1
        connected_refs = sorted({p.ref for p in bm.pads if p.ref and _net_matches(p.net, rail)})
        for ref in connected_refs:
            is_bad, reason = _is_digital_aggressor(ref, spec, lock_by_ref, bm.fp_values.get(ref, ""))
            if is_bad:
                violations.append(
                    {
                        "code": "AVDD_DIGITAL_LEAKAGE",
                        "analog_rail": rail,
                        "component_ref": ref,
                        "reason": reason,
                        "detail": (
                            f"Digital/clock/switching component '{ref}' is directly connected to "
                            f"analog rail '{rail}' ({reason})."
                        ),
                    }
                )

    default_max_pf = spec.get("max_esd_pf")
    esd_checks: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, float]] = set()

    for item in spec.get("esd_components", []):
        if isinstance(item, dict) and item.get("ref"):
            ref = str(item["ref"])
            cap_pf = item.get("capacitance_pf")
            lim_pf = item.get("max_esd_pf", default_max_pf)
            if cap_pf is None and ref in lock_by_ref:
                cap_pf = (
                    lock_by_ref[ref].get("capacitance_pf")
                    or lock_by_ref[ref].get("junction_capacitance_pf")
                    or lock_by_ref[ref].get("esd_capacitance_pf")
                )
            if cap_pf is not None and lim_pf is not None:
                esd_checks.append({"ref": ref, "capacitance_pf": float(cap_pf), "max_esd_pf": float(lim_pf)})
                seen_pairs.add((ref, float(lim_pf)))

    for item in spec.get("esd_nets", []):
        if isinstance(item, dict) and item.get("tvs_ref"):
            ref = str(item["tvs_ref"])
            lim_pf = item.get("max_esd_pf", default_max_pf)
            if lim_pf is None:
                continue
            lim_pf_f = float(lim_pf)
            if (ref, lim_pf_f) in seen_pairs:
                continue
            cap_pf = item.get("capacitance_pf")
            if cap_pf is None and ref in lock_by_ref:
                cap_pf = (
                    lock_by_ref[ref].get("capacitance_pf")
                    or lock_by_ref[ref].get("junction_capacitance_pf")
                    or lock_by_ref[ref].get("esd_capacitance_pf")
                )
            if cap_pf is not None:
                esd_checks.append({"ref": ref, "capacitance_pf": float(cap_pf), "max_esd_pf": lim_pf_f})
                seen_pairs.add((ref, lim_pf_f))

    for chk in esd_checks:
        if chk["capacitance_pf"] > chk["max_esd_pf"]:
            violations.append(
                {
                    "code": "ESD_CAPACITANCE_EXCEEDED",
                    "component_ref": chk["ref"],
                    "capacitance_pf": chk["capacitance_pf"],
                    "max_esd_pf": chk["max_esd_pf"],
                    "detail": (
                        f"High-speed ESD device '{chk['ref']}' parasitic capacitance "
                        f"{chk['capacitance_pf']} pF > limit {chk['max_esd_pf']} pF."
                    ),
                }
            )

    return violations, {
        "analog_rails_checked": analog_checked,
        "esd_capacitance_checked": len(esd_checks),
    }


# ---------------------------------------------------------------------------
# Check 6 (v5.1): Same-Layer 3W Clock/Aggressor-to-Sensitive Spacing
# ---------------------------------------------------------------------------

def check_same_layer_3w_spacing(bm: BoardModel, spec: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    clock_nets = [str(x) for x in spec.get("clock_nets", []) if str(x).strip()]
    agg_nets = [str(x) for x in spec.get("aggressor_nets", []) if str(x).strip()]
    victims = [str(x) for x in (list(spec.get("sensitive_nets", [])) + list(spec.get("analog_nets", []))) if str(x).strip()]
    sources = list(dict.fromkeys(clock_nets + agg_nets))
    if not sources or not victims:
        return violations, {"pairs_checked": 0, "violations": 0}

    mult = float(spec.get("clock_spacing_mult", spec.get("min_spacing_factor", 3.0)))
    min_floor = float(spec.get("min_clock_spacing_mm", 0.0))

    src_segs = [s for s in bm.segments if any(_net_matches(s.net, sn) for sn in sources)]
    vic_segs = [s for s in bm.segments if any(_net_matches(s.net, vn) for vn in victims)]

    worst_by_pair: dict[tuple[str, str, str], dict[str, Any]] = {}
    pairs_checked = 0
    min_observed_factor: float | None = None
    for sa in src_segs:
        req_gap = max(mult * sa.width, min_floor)
        for sv in vic_segs:
            if sa.layer != sv.layer or _net_matches(sa.net, sv.net):
                continue
            pairs_checked += 1
            c2c = sa.line.distance(sv.line)
            edge_gap = c2c - 0.5 * (sa.width + sv.width)
            if sa.width > 1e-6:
                fac = max(0.0, edge_gap) / sa.width
                min_observed_factor = fac if min_observed_factor is None else min(min_observed_factor, fac)
            if edge_gap < req_gap - 1e-6:
                key = (sa.layer, sa.net, sv.net)
                cur = worst_by_pair.get(key)
                if cur is None or edge_gap < cur["edge_gap_mm"]:
                    worst_by_pair[key] = {
                        "code": "CLOCK_3W_SPACING_VIOLATION",
                        "layer": sa.layer,
                        "aggressor_net": sa.net,
                        "sensitive_net": sv.net,
                        "edge_gap_mm": round(max(0.0, edge_gap), 4),
                        "required_gap_mm": round(req_gap, 4),
                        "aggressor_width_mm": round(sa.width, 3),
                        "multiplier": mult,
                        "detail": (
                            f"Same-layer {mult:.1f}W violation on {sa.layer}: '{sa.net}' (w={sa.width:.2f} mm) "
                            f"is {max(0.0, edge_gap):.3f} mm from sensitive net '{sv.net}' (< {req_gap:.3f} mm)."
                        ),
                    }

    violations.extend(worst_by_pair[k] for k in sorted(worst_by_pair))
    return violations, {
        "pairs_checked": pairs_checked,
        "min_observed_spacing_factor": round(min_observed_factor, 4) if min_observed_factor is not None else None,
        "violations": len(violations),
    }


# ---------------------------------------------------------------------------
# Check 8 (v6.2): Crystal / Oscillator Net Via & Length Audit
# ---------------------------------------------------------------------------

def check_crystal_nets(bm: BoardModel, spec: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    warnings_out: list[dict[str, Any]] = []
    crystal_nets = [str(x).strip() for x in spec.get("crystal_nets", []) if str(x).strip()]
    max_len = float(spec.get("crystal_max_length_mm", 12.0))
    summaries: list[dict[str, Any]] = []

    for net in crystal_nets:
        segs = [s for s in bm.segments if _net_matches(s.net, net)]
        vias = [v for v in bm.vias if _net_matches(v.net, net)]
        total_len = sum(s.length for s in segs)
        summaries.append(
            {
                "net": net,
                "trace_length_mm": round(total_len, 3),
                "via_count": len(vias),
                "max_length_mm": max_len,
            }
        )
        if vias:
            warnings_out.append(
                {
                    "code": "CRYSTAL_NET_HAS_VIAS",
                    "severity": "warning",
                    "net": net,
                    "via_count": len(vias),
                    "via_coords_mm": [[round(v.x, 3), round(v.y, 3)] for v in vias[:10]],
                    "detail": (
                        f"Crystal/oscillator net '{net}' has {len(vias)} via(s); keep crystal traces short on a "
                        "single outer layer over continuous GND with zero vias to minimize parasitic capacitance and loop inductance."
                    ),
                }
            )
        if total_len > max_len + 1e-6:
            warnings_out.append(
                {
                    "code": "CRYSTAL_NET_TOO_LONG",
                    "severity": "warning",
                    "net": net,
                    "trace_length_mm": round(total_len, 3),
                    "max_length_mm": max_len,
                    "detail": (
                        f"Crystal/oscillator net '{net}' routed length {total_len:.2f} mm exceeds "
                        f"crystal_max_length_mm={max_len:.2f} mm."
                    ),
                }
            )
    return warnings_out, {
        "crystal_nets_checked": len(summaries),
        "crystal_max_length_mm": max_len,
        "nets": summaries,
        "warnings": len(warnings_out),
    }


def _audit_spec_relaxations(
    cfg: dict[str, Any],
    s2: dict[str, Any],
    s3: dict[str, Any],
    s4: dict[str, Any],
    s6: dict[str, Any],
    *,
    v7_defaults: dict[str, Any] | None = None,
    allow_waiver: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Audit spec thresholds relaxed beyond engineering defaults & detect threshold-fit-to-measurement."""
    relaxations: list[dict[str, Any]] = []
    warnings_out: list[dict[str, Any]] = []
    tamper_findings: list[dict[str, Any]] = []
    defaults = v7_defaults if v7_defaults is not None else _load_v7_defaults()

    def _record_upper(key: str, spec_val: float, default_val: float, scope: str, measured: float | None) -> None:
        if spec_val > default_val + 1e-9:
            reason = f"{scope} sets {key}={spec_val} > engineering default {default_val}"
            relaxations.append(
                {
                    "key": key,
                    "scope": scope,
                    "spec_value": spec_val,
                    "default_value": default_val,
                    "reason": reason,
                }
            )
            warnings_out.append(
                {
                    "code": "SPEC_RELAXED",
                    "severity": "warning",
                    "key": key,
                    "scope": scope,
                    "spec_value": spec_val,
                    "default_value": default_val,
                    "detail": f"EMC/SI spec relaxed ({reason}).",
                }
            )
            if (
                measured is not None
                and measured > default_val + 1e-9
                and measured - 1e-9 <= spec_val <= measured * 1.15 + 1e-9
            ):
                warnings_out.append(
                    {
                        "code": "THRESHOLD_FIT_TO_MEASUREMENT",
                        "severity": "warning",
                        "key": key,
                        "scope": scope,
                        "spec_value": spec_val,
                        "worst_measured": round(measured, 4),
                        "default_value": default_val,
                        "detail": (
                            f"Relaxed threshold {key}={spec_val} ({scope}) sits within +15% of worst measured "
                            f"{measured:.4f} (> default {default_val}); appears fit to layout defect."
                        ),
                    }
                )

    def _record_lower(key: str, spec_val: float, default_val: float, scope: str, measured: float | None) -> None:
        if spec_val < default_val - 1e-9:
            reason = f"{scope} sets {key}={spec_val} < engineering default {default_val}"
            relaxations.append(
                {
                    "key": key,
                    "scope": scope,
                    "spec_value": spec_val,
                    "default_value": default_val,
                    "reason": reason,
                }
            )
            warnings_out.append(
                {
                    "code": "SPEC_RELAXED",
                    "severity": "warning",
                    "key": key,
                    "scope": scope,
                    "spec_value": spec_val,
                    "default_value": default_val,
                    "detail": f"EMC/SI spec relaxed ({reason}).",
                }
            )
            if (
                measured is not None
                and measured < default_val - 1e-9
                and measured * 0.85 - 1e-9 <= spec_val <= measured + 1e-9
            ):
                warnings_out.append(
                    {
                        "code": "THRESHOLD_FIT_TO_MEASUREMENT",
                        "severity": "warning",
                        "key": key,
                        "scope": scope,
                        "spec_value": spec_val,
                        "worst_measured": round(measured, 4),
                        "default_value": default_val,
                        "detail": (
                            f"Relaxed lower-bound threshold {key}={spec_val} ({scope}) sits within 15% of worst measured "
                            f"{measured:.4f} (< default {default_val}); appears fit to layout defect."
                        ),
                    }
                )

    default_min_cpl = _get_default_min_diff_coupling(defaults)
    pair_by_pn = {(p["p"], p["n"]): p for p in (s3.get("pairs") or [])}
    min_cpl_global = min((p["coupling_ratio"] for p in (s3.get("pairs") or [])), default=None)
    if cfg.get("min_diff_coupling") is not None:
        _record_lower("min_diff_coupling", float(cfg["min_diff_coupling"]), default_min_cpl, "global", min_cpl_global)
    for dp in cfg.get("diff_pairs", []):
        if not isinstance(dp, dict):
            continue
        p_net, n_net = str(dp.get("p", "")).strip(), str(dp.get("n", "")).strip()
        row = pair_by_pn.get((p_net, n_net))
        if dp.get("min_coupling") is not None:
            _record_lower(
                "min_coupling",
                float(dp["min_coupling"]),
                default_min_cpl,
                f"diff_pair:{p_net}:{n_net}",
                row["coupling_ratio"] if row else None,
            )
        preset_key, preset_skew = _resolve_diff_pair_skew_preset(dp, defaults)
        inferred_key = _infer_preset_from_diff_net_names(p_net, n_net)
        # Enforce effective preset limit whether max_skew_mm is omitted OR explicitly provided
        effective_preset_key = preset_key
        effective_preset_skew = preset_skew
        has_explicit_iface = bool(str(dp.get("interface") or dp.get("preset") or "").strip())
        if inferred_key is not None:
            _, inferred_skew = _resolve_diff_pair_skew_preset({"interface": inferred_key}, defaults)
            if not has_explicit_iface:
                # Adopt inferred interface preset (e.g. rs485/can_fd -> 1.50 mm) when entry omits "interface"
                effective_preset_key = inferred_key
                effective_preset_skew = inferred_skew
            # Catch blatant interface downgrades on unmistakable nets (e.g. rs485 on PCIe or Ethernet or USB_HS)
            elif inferred_skew < effective_preset_skew - 1e-9:
                effective_preset_key = inferred_key
                effective_preset_skew = inferred_skew
            elif inferred_key == "usb2_fs" and preset_key not in ("usb2_hs", "usb2_fs", "default_hs"):
                # Non-USB low-speed preset like rs485/can_fd declared on USB_DP/USB_DN
                effective_preset_key = "usb2_hs"
                _, effective_preset_skew = _resolve_diff_pair_skew_preset({"interface": "usb2_hs"}, defaults)

        spec_skew = float(dp["max_skew_mm"]) if dp.get("max_skew_mm") is not None else preset_skew
        scope = f"diff_pair:{p_net}:{n_net}"
        if spec_skew > effective_preset_skew + 1e-9:
            waiver_txt = _has_skew_waiver(dp, cfg, scope, allow_waiver=allow_waiver)
            if waiver_txt:
                _record_upper(
                    "max_skew_mm",
                    spec_skew,
                    effective_preset_skew,
                    scope,
                    row["skew_mm"] if row else None,
                )
                if relaxations:
                    relaxations[-1]["interface_preset"] = effective_preset_key
                    relaxations[-1]["waived"] = True
                    relaxations[-1]["waiver"] = waiver_txt
            else:
                reason = (
                    f"{scope} relaxes max_skew_mm={spec_skew} mm beyond defaults.v7.json "
                    f"preset '{effective_preset_key}' ({effective_preset_skew} mm) without valid waiver"
                )
                relaxations.append(
                    {
                        "key": "max_skew_mm",
                        "scope": scope,
                        "interface_preset": effective_preset_key,
                        "spec_value": spec_skew,
                        "default_value": effective_preset_skew,
                        "waived": False,
                        "reason": reason,
                    }
                )
                tamper_findings.append(
                    {
                        "code": "SPEC_THRESHOLD_RELAXED",
                        "severity": "error",
                        "key": "max_skew_mm",
                        "scope": scope,
                        "interface_preset": effective_preset_key,
                        "spec_value": spec_skew,
                        "default_value": effective_preset_skew,
                        "measured_skew_mm": row["skew_mm"] if row else None,
                        "detail": f"Unwaived threshold relaxation ({reason}).",
                    }
                )

    sw_by_net = {item["net"]: item["trace_length_mm"] for item in (s4.get("switching_nets") or [])}
    worst_sw_len = max(sw_by_net.values(), default=None)
    for sw_k in ("max_sw_len_mm", "sw_max_length_mm"):
        if cfg.get(sw_k) is not None:
            _record_upper(sw_k, float(cfg[sw_k]), 15.0, "global", worst_sw_len)
    for sw_item in cfg.get("switching_nets", []):
        if isinstance(sw_item, dict) and sw_item.get("max_len_mm") is not None:
            net = str(sw_item.get("net", "")).strip()
            _record_upper("sw_max_length_mm", float(sw_item["max_len_mm"]), 15.0, f"switching_net:{net}", sw_by_net.get(net))

    worst_kelvin = s2.get("worst_kelvin_overlap_mm2")
    worst_bs = s2.get("worst_broadside_mm2")
    if cfg.get("kelvin_overlap_max_mm2") is not None:
        _record_upper("kelvin_overlap_max_mm2", float(cfg["kelvin_overlap_max_mm2"]), 0.05, "global", worst_kelvin)
    if cfg.get("max_broadside_mm2") is not None:
        meas_bs = max(float(worst_kelvin or 0.0), float(worst_bs or 0.0))
        _record_upper("max_broadside_mm2", float(cfg["max_broadside_mm2"]), 0.05, "global", meas_bs)

    min_fac = s6.get("min_observed_spacing_factor")
    for sp_k in ("clock_spacing_mult", "min_spacing_factor"):
        if cfg.get(sp_k) is not None:
            _record_lower(sp_k, float(cfg[sp_k]), 3.0, "global", min_fac)

    return relaxations, warnings_out, tamper_findings


# ---------------------------------------------------------------------------
# Check 7 (v5.1): Return-Path Detour (Plane-Split Crossings & Transitions)
# ---------------------------------------------------------------------------

def _compute_return_detour_limit_mm(spec: dict[str, Any], max_stitch_mm: float) -> float:
    if spec.get("max_return_detour_mm") is not None:
        return float(spec["max_return_detour_mm"])
    if spec.get("edge_rate_ns") is not None:
        tr_ns = max(float(spec["edge_rate_ns"]), 0.01)
        er_eff = max(float(spec.get("er_eff", 4.2)), 1.0)
        v_p_mm_per_ns = 299.792 / math.sqrt(er_eff)
        lambda_knee_mm = v_p_mm_per_ns * (tr_ns / 0.35)
        return max(max_stitch_mm, round(lambda_knee_mm / 20.0, 3))
    return max_stitch_mm


def check_return_path_detour(
    bm: BoardModel,
    spec: dict[str, Any],
    *,
    max_stitch_mm: float,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    ref_layers = _detect_reference_layers(bm, spec)
    ref_nets = {
        _norm_net(x).upper()
        for x in spec.get("reference_nets", ["GND", "PGND", "AGND", "DGND", "VSS"])
    }
    detour_limit_mm = _compute_return_detour_limit_mm(spec, max_stitch_mm)

    target_nets: list[str] = []
    for k in ("high_speed_nets", "clock_nets"):
        for nm in spec.get(k, []):
            s = str(nm).strip()
            if s and s not in target_nets:
                target_nets.append(s)
    for dp in spec.get("diff_pairs", []):
        if isinstance(dp, dict):
            for k in ("p", "n"):
                s = str(dp.get(k, "")).strip()
                if s and s not in target_nets:
                    target_nets.append(s)

    if not target_nets:
        return violations, {"nets_checked": 0, "detour_limit_mm": detour_limit_mm, "violations": 0}

    # Build filled reference-plane polygon per copper layer (strictly honoring explicit reference_layers if set)
    explicit_ref_lyrs = (
        {str(x) for x in spec["reference_layers"]}
        if ("reference_layers" in spec and isinstance(spec["reference_layers"], list))
        else None
    )
    candidate_ref_layers = explicit_ref_lyrs if explicit_ref_lyrs is not None else set(bm.copper_layers)
    ref_poly_by_layer: dict[str, Any] = {}
    for lyr in candidate_ref_layers:
        polys = [
            z.filled_geom
            for z in bm.zones
            if z.layer == lyr and z.is_filled and not z.filled_geom.is_empty and _norm_net(z.net).upper() in ref_nets
        ]
        if polys:
            ref_poly_by_layer[lyr] = unary_union(polys)

    ref_comps_by_layer = _build_ref_copper_by_layer(bm, ref_nets, allowed_layers=explicit_ref_lyrs)
    ref_vias = [v for v in bm.vias if _norm_net(v.net).upper() in ref_nets]

    def _adjacent_ref_layers(sig_lyr: str) -> list[str]:
        if sig_lyr not in bm.copper_layers:
            return []
        idx = bm.copper_layers.index(sig_lyr)
        adj: list[str] = []
        for nidx in (idx - 1, idx + 1):
            if 0 <= nidx < len(bm.copper_layers):
                cand = bm.copper_layers[nidx]
                if cand in ref_poly_by_layer:
                    adj.append(cand)
        return adj

    for net in target_nets:
        segs = [s for s in bm.segments if _net_matches(s.net, net)]
        # 7A: Check plane-split / void crossing AND missing adjacent reference plane copper!
        void_cross_len = 0.0
        void_layers: set[str] = set()
        missing_ref_len = 0.0
        missing_ref_layers: set[str] = set()
        for seg in segs:
            adj_refs = _adjacent_ref_layers(seg.layer)
            if not adj_refs:
                # Never silently `continue` and pass when a declared high-speed/clock/diff signal
                # has NO adjacent filled reference plane copper!
                missing_ref_len += float(seg.length)
                missing_ref_layers.add(seg.layer)
                continue
            ref_union = unary_union([ref_poly_by_layer[rl] for rl in adj_refs])
            unbacked = seg.line.difference(ref_union)
            if not unbacked.is_empty and unbacked.length > 1e-4:
                void_cross_len += float(unbacked.length)
                void_layers.add(seg.layer)

        if missing_ref_len > 1e-4:
            violations.append(
                {
                    "code": "MISSING_REFERENCE_PLANE",
                    "net": net,
                    "kind": "missing_adjacent_reference_plane",
                    "layers": sorted(missing_ref_layers),
                    "unbacked_length_mm": round(missing_ref_len, 3),
                    "limit_mm": round(detour_limit_mm, 3),
                    "detail": (
                        f"High-speed/clock/diff net '{net}' routes {missing_ref_len:.2f} mm on layer(s) "
                        f"{sorted(missing_ref_layers)} with NO adjacent filled reference plane copper."
                    ),
                }
            )

        if void_cross_len > detour_limit_mm:
            violations.append(
                {
                    "code": "RETURN_PATH_DETOUR",
                    "net": net,
                    "kind": "reference_plane_split_crossing",
                    "layers": sorted(void_layers),
                    "unbacked_length_mm": round(void_cross_len, 3),
                    "limit_mm": round(detour_limit_mm, 3),
                    "detail": (
                        f"High-speed/clock/diff net '{net}' crosses reference-plane void/split for "
                        f"{void_cross_len:.2f} mm (> {detour_limit_mm:.2f} mm limit)."
                    ),
                }
            )

        # 7B: Check reference-layer change at vias (stitch via must connect BOTH actual ref copper components!)
        net_layers = {s.layer for s in segs}
        if len(net_layers) > 1:
            sig_vias = [v for v in bm.vias if _net_matches(v.net, net)]
            for sv in sig_vias:
                req_ref_lyrs, req_comp_ids = _required_ref_components_for_signal_via(
                    bm, sv, segs, ref_layers, ref_comps_by_layer
                )
                valid_rv = [
                    rv
                    for rv in ref_vias
                    if _via_bridges_signal_span(
                        sv,
                        rv,
                        ref_layers,
                        required_ref_layers=req_ref_lyrs,
                        ref_comps_by_layer=ref_comps_by_layer,
                        required_comp_ids=req_comp_ids,
                    )
                ]
                min_d = min((math.hypot(sv.x - rv.x, sv.y - rv.y) for rv in valid_rv), default=None)
                if min_d is None or min_d > detour_limit_mm:
                    violations.append(
                        {
                            "code": "RETURN_PATH_DETOUR",
                            "net": net,
                            "kind": "unbridged_layer_transition",
                            "via_at": [round(sv.x, 3), round(sv.y, 3)],
                            "required_reference_layers": sorted(req_ref_lyrs),
                            "nearest_stitch_via_mm": round(min_d, 3) if min_d is not None else None,
                            "limit_mm": round(detour_limit_mm, 3),
                            "detail": (
                                f"Layer transition via on '{net}' at ({sv.x:.2f}, {sv.y:.2f}) lacks a "
                                f"bridging reference via connecting actual copper on all required reference "
                                f"layer(s) {sorted(req_ref_lyrs)} within {detour_limit_mm:.2f} mm."
                            ),
                        }
                    )

    return violations, {
        "nets_checked": len(target_nets),
        "detour_limit_mm": round(detour_limit_mm, 3),
        "violations": len(violations),
    }


# ---------------------------------------------------------------------------
# Board Evaluation Entry Point (Strict Fail-Closed)
# ---------------------------------------------------------------------------

def evaluate_board(
    pcb_path: Path,
    *,
    spec: dict[str, Any] | None = None,
    parts_lock: dict[str, Any] | None = None,
    max_sw_len_mm: float = 15.0,
    max_stitch_mm: float = 2.0,
    min_diff_coupling: float | None = None,
    max_broadside_mm2: float = 0.05,
    allow_empty_spec: bool = False,
    allow_waiver: bool = False,
    spec_sha256: str | None = None,
) -> tuple[int, dict[str, Any]]:
    v7_defaults, defaults_sha256 = _load_v7_defaults_with_sha()
    if min_diff_coupling is None:
        min_diff_coupling = _get_default_min_diff_coupling(v7_defaults)

    if not pcb_path.exists():
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "error": f"PCB file not found: {pcb_path}",
            "pcb_sha256": None,
            "defaults_sha256": defaults_sha256,
            "spec_sha256": spec_sha256,
        }
    pcb_sha256: str | None = None
    try:
        pcb_raw = pcb_path.read_bytes()
        pcb_sha256 = hashlib.sha256(pcb_raw).hexdigest()
        pcb_text = pcb_raw.decode("utf-8", errors="strict")
        bm = parse_board(pcb_path, text=pcb_text)
    except Exception as exc:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "error": f"Failed to parse .kicad_pcb: {exc}",
            "pcb_sha256": pcb_sha256,
            "defaults_sha256": defaults_sha256,
            "spec_sha256": spec_sha256,
        }

    input_hashes: dict[str, str | None] = {"pcb_sha256": pcb_sha256, "defaults_sha256": defaults_sha256}
    computed_spec_sha: str | None = spec_sha256
    if spec is not None and computed_spec_sha is None:
        try:
            computed_spec_sha = hashlib.sha256(json.dumps(spec, sort_keys=True).encode("utf-8")).hexdigest()
        except Exception:
            computed_spec_sha = None
    if computed_spec_sha is not None:
        input_hashes["spec_sha256"] = computed_spec_sha

    # Fail closed on empty or unrouted boards (ZERO vacuous PASS!)
    if bm.footprint_count == 0:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "pcb": str(pcb_path),
            "pcb_sha256": pcb_sha256,
            "defaults_sha256": defaults_sha256,
            "spec_sha256": computed_spec_sha,
            "input_hashes": input_hashes,
            "error": "Empty PCB (0 footprints); refusing vacuous EMC/SI PASS.",
        }
    if len(bm.segments) == 0:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "pcb": str(pcb_path),
            "pcb_sha256": pcb_sha256,
            "defaults_sha256": defaults_sha256,
            "spec_sha256": computed_spec_sha,
            "input_hashes": input_hashes,
            "error": "Unrouted PCB (0 copper segments); refusing vacuous EMC/SI PASS.",
        }

    # Validate CLI numeric thresholds fail-closed
    cli_errs: list[str] = []
    if not _is_finite_number(min_diff_coupling) or not (0.0 <= float(min_diff_coupling) <= 1.0):
        cli_errs.append(f"--min-diff-coupling must be in [0.0, 1.0], got {min_diff_coupling!r}")
    for flag_name, flag_val in (
        ("--max-sw-len-mm", max_sw_len_mm),
        ("--max-stitch-mm", max_stitch_mm),
        ("--max-broadside-mm2", max_broadside_mm2),
    ):
        if not _is_finite_number(flag_val) or float(flag_val) < 0.0:
            cli_errs.append(f"{flag_name} must be >= 0.0, got {flag_val!r}")
    if cli_errs:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "pcb": str(pcb_path),
            "pcb_sha256": pcb_sha256,
            "defaults_sha256": defaults_sha256,
            "spec_sha256": computed_spec_sha,
            "input_hashes": input_hashes,
            "error": "; ".join(cli_errs),
            "validation_errors": cli_errs,
            "findings": [{"code": "VALIDATION_INCOMPLETE", "severity": "error", "detail": e} for e in cli_errs],
        }

    cfg: dict[str, Any] = {}
    if spec is None:
        if not allow_empty_spec:
            msg = (
                "MISSING_EMC_SPEC: --spec emc_spec.json is required to prevent vacuous PASS "
                "(pass --allow-empty-spec only to explicitly opt out)."
            )
            return EXIT_VALIDATION_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_VALIDATION_INCOMPLETE,
                "pcb": str(pcb_path),
                "pcb_sha256": pcb_sha256,
                "defaults_sha256": defaults_sha256,
                "spec_sha256": None,
                "input_hashes": input_hashes,
                "error": msg,
                "validation_errors": [msg],
                "findings": [{"code": "MISSING_EMC_SPEC", "severity": "error", "detail": msg}],
                "summary": {
                    "status": "VALIDATION_INCOMPLETE",
                    "exit_code": EXIT_VALIDATION_INCOMPLETE,
                    "violation_count": 0,
                    "finding_count": 1,
                },
            }
    else:
        if isinstance(spec, dict) and spec.get("_example_template") is True:
            msg = (
                "EXAMPLE_SPEC_UNMODIFIED: spec contains '_example_template': true; "
                "customize for your board and remove '_example_template'."
            )
            return EXIT_VALIDATION_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_VALIDATION_INCOMPLETE,
                "pcb": str(pcb_path),
                "pcb_sha256": pcb_sha256,
                "defaults_sha256": defaults_sha256,
                "spec_sha256": computed_spec_sha,
                "input_hashes": input_hashes,
                "error": msg,
                "validation_errors": [msg],
                "findings": [{"code": "EXAMPLE_SPEC_UNMODIFIED", "severity": "error", "detail": msg}],
                "summary": {
                    "status": "VALIDATION_INCOMPLETE",
                    "exit_code": EXIT_VALIDATION_INCOMPLETE,
                    "violation_count": 0,
                    "finding_count": 1,
                },
            }
        schema_errs = validate_spec_schema_and_targets(bm, spec)
        if schema_errs:
            return EXIT_VALIDATION_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_VALIDATION_INCOMPLETE,
                "pcb": str(pcb_path),
                "pcb_sha256": pcb_sha256,
                "defaults_sha256": defaults_sha256,
                "spec_sha256": computed_spec_sha,
                "input_hashes": input_hashes,
                "error": "; ".join(schema_errs),
                "validation_errors": schema_errs,
                "findings": [{"code": "VALIDATION_INCOMPLETE", "severity": "error", "detail": e} for e in schema_errs],
                "summary": {
                    "status": "VALIDATION_INCOMPLETE",
                    "exit_code": EXIT_VALIDATION_INCOMPLETE,
                    "violation_count": 0,
                    "finding_count": len(schema_errs),
                },
            }
        cfg = spec

    sw_lim = float(cfg.get("max_sw_len_mm", cfg.get("sw_max_length_mm", max_sw_len_mm)))
    st_lim = float(cfg.get("max_stitch_mm", max_stitch_mm))
    dc_lim = float(cfg.get("min_diff_coupling", min_diff_coupling))
    bs_lim = float(cfg.get("max_broadside_mm2", max_broadside_mm2))

    pro_rules = _load_kicad_pro_rules(pcb_path)

    v1, w1, s1 = check_esd_pass_through(bm, cfg)
    v2, s2 = check_broadside_and_kelvin_sw(bm, cfg, max_broadside_mm2=bs_lim)
    v3, w3, s3 = check_diff_pairs(bm, cfg, min_diff_coupling=dc_lim, pro_rules=pro_rules, v7_defaults=v7_defaults)
    v4, s4 = check_sw_and_stitch_vias(bm, cfg, max_sw_len_mm=sw_lim, max_stitch_mm=st_lim)
    v5, s5 = check_analog_and_esd_cap(bm, cfg, parts_lock)
    v6, s6 = check_same_layer_3w_spacing(bm, cfg)
    v7, s7 = check_return_path_detour(bm, cfg, max_stitch_mm=st_lim)
    w8, s8 = check_crystal_nets(bm, cfg)
    spec_relaxations, w_relax, tamper_findings = _audit_spec_relaxations(
        cfg, s2, s3, s4, s6, v7_defaults=v7_defaults, allow_waiver=allow_waiver
    )

    all_v = v1 + v2 + v3 + v4 + v5 + v6 + v7
    all_w = w1 + w3 + w8 + w_relax
    all_findings = (
        [{**t, "severity": t.get("severity", "error")} for t in tamper_findings]
        + [{**v, "severity": v.get("severity", "error")} for v in all_v]
        + all_w
    )
    if tamper_findings:
        rc = EXIT_UNSOUND_TAMPER
        status_str = "UNSOUND_TAMPER"
    elif all_v:
        rc = EXIT_DESIGN_VIOLATION
        status_str = "DESIGN_VIOLATION"
    else:
        rc = EXIT_PASS
        status_str = "PASS"
    pro_summary = {
        "pro_present": pro_rules["pro_present"],
        "min_clearance_mm": pro_rules["min_clearance_mm"],
        "class_diff_pair_gaps_mm": pro_rules["class_diff_pair_gaps"],
        "diff_pair_dimensions_gaps_mm": pro_rules["diff_pair_dimensions_gaps"],
    }
    return rc, {
        "status": status_str,
        "exit_code": rc,
        "pcb": str(pcb_path),
        "pcb_sha256": pcb_sha256,
        "defaults_sha256": defaults_sha256,
        "spec_sha256": computed_spec_sha,
        "input_hashes": input_hashes,
        "copper_layers": bm.copper_layers,
        "pro_rules": pro_summary,
        "spec_relaxations": spec_relaxations,
        "tamper_findings": tamper_findings,
        "violation_count": len(all_v),
        "warning_count": len(all_w),
        "violations": all_v,
        "warnings": all_w,
        "findings": all_findings,
        "summary": {
            "status": status_str,
            "exit_code": rc,
            "violation_count": len(all_v),
            "warning_count": len(all_w),
            "finding_count": len(all_findings),
            "spec_relaxation_count": len(spec_relaxations),
            "checked_esd_nets": s1["checked_esd_nets"],
            "checked_diff_pairs": s3["checked_diff_pairs"],
            "switching_nets_checked": s4["switching_nets_checked"],
            "return_path_nets_checked": s7["nets_checked"],
            "crystal_nets_checked": s8["crystal_nets_checked"],
        },
        "checks": {
            "esd_pass_through": s1,
            "broadside_and_kelvin_sw": s2,
            "diff_pairs": s3,
            "sw_and_stitch_vias": s4,
            "analog_and_esd_cap": s5,
            "same_layer_3w_spacing": s6,
            "return_path_detour": s7,
            "crystal_nets": s8,
        },
    }


# ---------------------------------------------------------------------------
# Built-in Adversarial Self-Tests (v6.1.0)
# ---------------------------------------------------------------------------

def _fp_block(
    ref: str,
    val: str,
    x: float,
    y: float,
    pads: list[tuple[str, float, float, float, float, str]],
    *,
    layer: str = "F.Cu",
    rot: float = 0.0,
) -> str:
    pad_lines = []
    mask_l = "B.Mask" if layer == "B.Cu" else "F.Mask"
    paste_l = "B.Paste" if layer == "B.Cu" else "F.Paste"
    for pnum, px, py, sx, sy, net in pads:
        pad_lines.append(
            f'    (pad "{pnum}" smd rect (at {px} {py}) (size {sx} {sy}) (layers "{layer}" "{paste_l}" "{mask_l}") (net "{net}"))'
        )
    return (
        f'  (footprint "Generic:FP" (layer "{layer}") (at {x} {y} {rot})\n'
        f'    (property "Reference" "{ref}")\n'
        f'    (property "Value" "{val}")\n'
        + "\n".join(pad_lines)
        + "\n  )\n"
    )


def _build_synthetic_pcb(
    *,
    esd_bypass: bool = False,
    broadside_parallel: bool = False,
    broadside_split_seg: bool = False,
    kelvin_sw_overlap: bool = False,
    kelvin_sw_zone_overlap: bool = False,
    diff_split_layer: bool = False,
    diff_low_coupling: bool = False,
    diff_skew: bool = False,
    sw_too_long: bool = False,
    missing_stitch: bool = False,
    disjoint_blind_stitch: bool = False,
    digital_on_avdd: bool = False,
    clock_3w_close: bool = False,
    plane_split_detour: bool = False,
) -> str:
    # 4-layer board: F.Cu (0), In1.Cu (power GND, id=4), In2.Cu (id=6), B.Cu (id=2 -> tests KiCad 9/10 non-monotone IDs!)
    if plane_split_detour:
        # Cut a 6 mm wide vertical split in In1.Cu GND at x=22..28 right beneath DP_P/DP_N (x=20..30)!
        gnd_zone = (
            '  (zone (net_name "GND") (layer "In1.Cu")\n'
            '    (polygon (pts (xy 0 0) (xy 60 0) (xy 60 40) (xy 0 40)))\n'
            '    (filled_polygon (layer "In1.Cu") (pts (xy 0 0) (xy 22 0) (xy 22 40) (xy 0 40)))\n'
            '    (filled_polygon (layer "In1.Cu") (pts (xy 28 0) (xy 60 0) (xy 60 40) (xy 28 40)))\n'
            '  )\n'
        )
    else:
        gnd_zone = (
            '  (zone (net_name "GND") (layer "In1.Cu")\n'
            '    (polygon (pts (xy 0 0) (xy 60 0) (xy 60 40) (xy 0 40)))\n'
            '    (filled_polygon (layer "In1.Cu") (pts (xy 0 0) (xy 60 0) (xy 60 40) (xy 0 40)))\n'
            '  )\n'
        )

    parts: list[str] = [
        '(kicad_pcb (version 20241229) (generator "pcbnew")\n',
        '  (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (4 "In1.Cu" power) (6 "In2.Cu" signal))\n',
        '  (gr_rect (start 0 0) (end 60 40) (layer "Edge.Cuts"))\n',
        gnd_zone,
    ]

    # 1. ESD chain: J1 -> D1 -> U1 on IO_ESD
    parts.append(_fp_block("J1", "CONN", 10, 10, [("1", 0, 0, 1.0, 1.0, "IO_ESD")]))
    parts.append(_fp_block("D1", "TVS", 15, 10, [("1", 0, 0, 1.0, 1.0, "IO_ESD"), ("2", 0, 2, 1.0, 1.0, "GND")]))
    parts.append(_fp_block("U1", "IC_HOST", 22, 10, [("1", 0, 0, 1.0, 1.0, "IO_ESD")]))
    if not esd_bypass:
        parts.append('  (segment (start 10 10) (end 15 10) (width 0.25) (layer "F.Cu") (net "IO_ESD"))\n')
        parts.append('  (segment (start 15 10) (end 22 10) (width 0.25) (layer "F.Cu") (net "IO_ESD"))\n')
    else:
        parts.append('  (segment (start 10 10) (end 12 10) (width 0.25) (layer "F.Cu") (net "IO_ESD"))\n')
        parts.append('  (segment (start 12 10) (end 15 10) (width 0.25) (layer "F.Cu") (net "IO_ESD"))\n')
        parts.append('  (segment (start 12 10) (end 12 7) (width 0.25) (layer "F.Cu") (net "IO_ESD"))\n')
        parts.append('  (segment (start 12 7) (end 22 7) (width 0.25) (layer "F.Cu") (net "IO_ESD"))\n')
        parts.append('  (segment (start 22 7) (end 22 10) (width 0.25) (layer "F.Cu") (net "IO_ESD"))\n')

    # 2. SW node + Kelvin sensitive net
    parts.append(_fp_block("L1", "IND", 40, 10, [("1", 0, 0, 3.0, 3.0, "SW_NODE")]))
    sw_end_x = 58.0 if sw_too_long else 46.0
    parts.append(f'  (segment (start 40 10) (end {sw_end_x} 10) (width 0.6) (layer "F.Cu") (net "SW_NODE"))\n')
    if kelvin_sw_zone_overlap:
        parts.append(
            '  (zone (net_name "SW_NODE") (layer "F.Cu")\n'
            '    (polygon (pts (xy 37 15) (xy 43 15) (xy 43 17) (xy 37 17)))\n'
            '    (filled_polygon (layer "F.Cu") (pts (xy 37 15) (xy 43 15) (xy 43 17) (xy 37 17)))\n'
            '  )\n'
        )
    if kelvin_sw_overlap:
        parts.append('  (segment (start 38 10) (end 42 10) (width 0.2) (layer "In2.Cu") (net "KELVIN_S"))\n')
    else:
        parts.append('  (segment (start 38 16) (end 42 16) (width 0.2) (layer "In2.Cu") (net "KELVIN_S"))\n')

    # 2B. Unshielded adjacent In2.Cu / B.Cu broadside
    parts.append('  (segment (start 5 30) (end 15 30) (width 0.2) (layer "In2.Cu") (net "SIG_X"))\n')
    if broadside_parallel:
        if broadside_split_seg:
            parts.append('  (segment (start 5 30) (end 10 30) (width 0.2) (layer "B.Cu") (net "SIG_Y"))\n')
            parts.append('  (segment (start 10 30) (end 15 30) (width 0.2) (layer "B.Cu") (net "SIG_Y"))\n')
        else:
            parts.append('  (segment (start 5 30) (end 15 30) (width 0.2) (layer "B.Cu") (net "SIG_Y"))\n')
    else:
        parts.append('  (segment (start 10 25) (end 10 35) (width 0.2) (layer "B.Cu") (net "SIG_Y"))\n')

    # 3. Diff pair (DP_P, DP_N)
    # Note: split onto In2.Cu (still backed by In1.Cu GND) so diff_split_layer isolates split+coupling
    dp_n_layer = "In2.Cu" if diff_split_layer else "F.Cu"
    dp_n_y = 24.0 if diff_low_coupling else 20.5
    dp_n_end_x = 31.5 if diff_skew else 30.0
    parts.append('  (segment (start 20 20) (end 30 20) (width 0.25) (layer "F.Cu") (net "DP_P"))\n')
    parts.append(f'  (segment (start 20 {dp_n_y}) (end {dp_n_end_x} {dp_n_y}) (width 0.25) (layer "{dp_n_layer}") (net "DP_N"))\n')

    # 4. High-speed signal via & GND stitch via
    if disjoint_blind_stitch:
        parts.append('  (via (at 30 20) (size 0.5) (drill 0.25) (layers "F.Cu" "In1.Cu") (net "DP_P"))\n')
        parts.append('  (via (at 30.5 20) (size 0.5) (drill 0.25) (layers "In2.Cu" "B.Cu") (net "GND"))\n')
    else:
        parts.append('  (via (at 30 20) (size 0.5) (drill 0.25) (layers "F.Cu" "B.Cu") (net "DP_P"))\n')
        gnd_via_x = 36.0 if missing_stitch else 31.0
        parts.append(f'  (via (at {gnd_via_x} 20) (size 0.5) (drill 0.25) (layers "F.Cu" "B.Cu") (net "GND"))\n')

    # 5. Analog rail AVDD + U2 + U3
    parts.append(_fp_block("U2", "AFE_AMP", 50, 30, [("1", 0, 0, 0.8, 0.8, "AVDD")]))
    u3_pwr = "AVDD" if digital_on_avdd else "DVDD"
    parts.append(_fp_block("U3", "CLK_GEN", 55, 30, [("1", 0, 0, 0.8, 0.8, u3_pwr)]))

    # 6. Same-layer 3W clock spacing test (CLK_MAIN width=0.2 -> 3W=0.60 mm required vs ANALOG_IN)
    parts.append('  (segment (start 40 35) (end 50 35) (width 0.2) (layer "F.Cu") (net "CLK_MAIN"))\n')
    ana_y = 35.40 if clock_3w_close else 36.50  # edge_gap = 0.20 mm (<0.60) vs 1.30 mm (>=0.60)
    parts.append(f'  (segment (start 40 {ana_y}) (end 50 {ana_y}) (width 0.2) (layer "F.Cu") (net "ANALOG_IN"))\n')

    parts.append(")\n")
    return "".join(parts)


def run_self_test() -> tuple[int, dict[str, Any]]:
    base_spec: dict[str, Any] = {
        "esd_nets": [{"net": "IO_ESD", "connector_ref": "J1", "tvs_ref": "D1", "ic_ref": "U1", "max_esd_pf": 3.0}],
        "sensitive_nets": ["KELVIN_S", "ANALOG_IN"],
        "aggressor_nets": ["SW_NODE"],
        "clock_nets": ["CLK_MAIN"],
        "switching_nets": ["SW_NODE"],
        "diff_pairs": [{"p": "DP_P", "n": "DP_N", "max_skew_mm": 0.5, "target_gap_mm": 0.25}],
        "high_speed_nets": ["DP_P"],
        "analog_rails": ["AVDD"],
        "digital_aggressor_refs": ["U3"],
    }
    clean_lock = {"parts": [{"ref": "D1", "capacitance_pf": 1.2}, {"ref": "U3", "domain": "digital"}]}
    bad_cap_lock = {"parts": [{"ref": "D1", "capacitance_pf": 15.0}, {"ref": "U3", "domain": "digital"}]}

    results: list[dict[str, Any]] = []
    try:
        with tempfile.TemporaryDirectory(prefix="emc_si_selftest_") as td_str:
            td = Path(td_str)

            pad_board = td / "pad_shapes.kicad_pcb"
            pad_board.write_text(
                '(kicad_pcb (layers (0 "F.Cu" signal) (31 "B.Cu" signal))'
                ' (footprint "shape" (layer "F.Cu") (at 4 4) (property "Reference" "J1")'
                ' (pad "1" smd roundrect (at 0 0) (size 2 1) (roundrect_rratio 0.4) (layers "F.Cu"))'
                ' (pad "2" smd custom (at 4 0 90) (size 1 1) (layers "F.Cu")'
                ' (options (anchor rect)) (primitives (gr_rect (start 0 -0.5) (end 2 0.5)'
                ' (width 0) (fill yes))))))'
            )
            rounded, custom = parse_board(pad_board).pads
            results.append({
                "name": "roundrect_ratio_and_rotated_custom_pad",
                "passed": (abs(rounded.geom.area - (2 - (4 - math.pi) * 0.4**2)) < 0.001
                           and abs(custom.geom.area - 2.5) < 1e-8 and custom.geom.covers(Point(8, 2.1))),
            })

            example = subprocess.check_output([sys.executable, __file__, "--example-spec"], text=True)
            example_parsed = json.loads(example)
            example_board = td / "example.kicad_pcb"
            example_board.write_text(_build_synthetic_pcb())
            rc_ex, rep_ex = evaluate_board(example_board, spec=example_parsed)
            ex_codes = {f.get("code") for f in rep_ex.get("findings", [])}
            results.append({
                "name": "unmodified_example_spec_rejected_exit4",
                "passed": (
                    example_parsed.get("_example_template") is True
                    and rc_ex == EXIT_VALIDATION_INCOMPLETE
                    and "EXAMPLE_SPEC_UNMODIFIED" in ex_codes
                    and isinstance(rep_ex.get("spec_sha256"), str)
                    and len(rep_ex["spec_sha256"]) == 64
                    and isinstance(rep_ex.get("summary"), dict)
                ),
                "rc": rc_ex,
            })
            custom_example = {k: v for k, v in example_parsed.items() if k != "_example_template"}
            errors = validate_spec_schema_and_targets(parse_board(example_board), custom_example)
            results.append({"name": "example_spec_passes_strict_validator", "passed": not errors})

            # Standard defect injection cases
            cases: list[tuple[str, dict[str, bool], dict[str, Any], dict[str, Any], int, set[str]]] = [
                ("clean_board_all_7_pass", {}, base_spec, clean_lock, EXIT_PASS, set()),
                ("inject_esd_tvs_bypass", {"esd_bypass": True}, base_spec, clean_lock, EXIT_DESIGN_VIOLATION, {"ESD_TVS_BYPASSED"}),
                ("inject_broadside_parallel", {"broadside_parallel": True}, base_spec, clean_lock, EXIT_DESIGN_VIOLATION, {"BROADSIDE_CROSSTALK_OVERLAP"}),
                ("inject_kelvin_sw_pad_overlap", {"kelvin_sw_overlap": True}, base_spec, clean_lock, EXIT_DESIGN_VIOLATION, {"KELVIN_SW_PROJECTION_OVERLAP"}),
                ("inject_kelvin_sw_zone_overlap", {"kelvin_sw_zone_overlap": True}, base_spec, clean_lock, EXIT_DESIGN_VIOLATION, {"KELVIN_SW_PROJECTION_OVERLAP"}),
                ("inject_diff_split_and_coupling", {"diff_split_layer": True}, base_spec, clean_lock, EXIT_DESIGN_VIOLATION, {"DIFF_PAIR_SPLIT_LAYER", "DIFF_PAIR_LOW_COUPLING"}),
                ("inject_diff_low_coupling", {"diff_low_coupling": True}, base_spec, clean_lock, EXIT_DESIGN_VIOLATION, {"DIFF_PAIR_LOW_COUPLING"}),
                ("inject_diff_skew", {"diff_skew": True}, base_spec, clean_lock, EXIT_DESIGN_VIOLATION, {"DIFF_PAIR_SKEW"}),
                ("inject_sw_too_long", {"sw_too_long": True}, base_spec, clean_lock, EXIT_DESIGN_VIOLATION, {"SW_NODE_TOO_LONG"}),
                ("inject_missing_stitch_via", {"missing_stitch": True}, base_spec, clean_lock, EXIT_DESIGN_VIOLATION, {"MISSING_STITCH_VIA"}),
                ("inject_disjoint_blind_stitch_via", {"disjoint_blind_stitch": True}, base_spec, clean_lock, EXIT_DESIGN_VIOLATION, {"MISSING_STITCH_VIA"}),
                ("inject_avdd_digital_leakage", {"digital_on_avdd": True}, base_spec, clean_lock, EXIT_DESIGN_VIOLATION, {"AVDD_DIGITAL_LEAKAGE"}),
                ("inject_esd_cap_exceeded", {}, base_spec, bad_cap_lock, EXIT_DESIGN_VIOLATION, {"ESD_CAPACITANCE_EXCEEDED"}),
                ("inject_clock_3w_spacing", {"clock_3w_close": True}, base_spec, clean_lock, EXIT_DESIGN_VIOLATION, {"CLOCK_3W_SPACING_VIOLATION"}),
                ("inject_return_path_plane_split", {"plane_split_detour": True}, base_spec, clean_lock, EXIT_DESIGN_VIOLATION, {"RETURN_PATH_DETOUR"}),
            ]
            for name, pcb_kw, sp, lk, exp_rc, exp_codes in cases:
                p_path = td / f"{name}.kicad_pcb"
                p_path.write_text(_build_synthetic_pcb(**pcb_kw), encoding="utf-8")
                rc, rep = evaluate_board(p_path, spec=sp, parts_lock=lk)
                got_codes = {v["code"] for v in rep.get("violations", [])}
                results.append({
                    "name": name,
                    "passed": (rc == exp_rc and exp_codes == got_codes),
                    "rc": rc,
                    "got_codes": sorted(got_codes),
                })

            # Adversarial Test A: Empty PCB (0 footprints) -> MUST fail closed exit 4 (NEVER 0 PASS!)
            p_empty = td / "empty.kicad_pcb"
            p_empty.write_text('(kicad_pcb (version 20241229))\n', encoding="utf-8")
            rc_e, _ = evaluate_board(p_empty)
            results.append({"name": "fail_closed_empty_pcb_exit4", "passed": rc_e == EXIT_VALIDATION_INCOMPLETE, "rc": rc_e})

            # Adversarial Test B: Unbalanced S-expr -> MUST fail closed exit 4
            p_bad = td / "corrupt.kicad_pcb"
            p_bad.write_text('(kicad_pcb (version 20241229))\n)\n', encoding="utf-8")
            rc_b, _ = evaluate_board(p_bad)
            results.append({"name": "fail_closed_corrupt_sexpr_exit4", "passed": rc_b == EXIT_VALIDATION_INCOMPLETE, "rc": rc_b})

            # Adversarial Test C: Unknown/typo spec key -> MUST fail closed exit 4
            p_clean = td / "clean_ref.kicad_pcb"
            p_clean.write_text(_build_synthetic_pcb(), encoding="utf-8")
            typo_spec = dict(base_spec, esd_net_typo=[])
            rc_t, _ = evaluate_board(p_clean, spec=typo_spec, parts_lock=clean_lock)
            results.append({"name": "fail_closed_unknown_spec_key_exit4", "passed": rc_t == EXIT_VALIDATION_INCOMPLETE, "rc": rc_t})

            # Adversarial Test D: Nonexistent declared net in spec -> MUST fail closed exit 4
            ghost_spec = dict(base_spec, switching_nets=["DOES_NOT_EXIST_NET"])
            rc_g, _ = evaluate_board(p_clean, spec=ghost_spec, parts_lock=clean_lock)
            results.append({"name": "fail_closed_nonexistent_net_exit4", "passed": rc_g == EXIT_VALIDATION_INCOMPLETE, "rc": rc_g})

            # Adversarial Test E: B.Cu pad coordinate transform (parent (10,20), pad (1,2) -> 0deg:(11,22), 90deg:(12,19))
            p_bcu = td / "bcu_pads.kicad_pcb"
            p_bcu.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (2 "B.Cu" signal))\n'
                + _fp_block("U_B0", "TEST", 10, 20, [("1", 1, 2, 0.5, 0.5, "N1")], layer="B.Cu", rot=0)
                + _fp_block("U_B90", "TEST", 10, 20, [("1", 1, 2, 0.5, 0.5, "N1")], layer="B.Cu", rot=90)
                + '  (segment (start 0 0) (end 1 0) (width 0.2) (layer "B.Cu") (net "N1"))\n)\n',
                encoding="utf-8",
            )
            bm_b = parse_board(p_bcu)
            b0 = next(p for p in bm_b.pads if p.ref == "U_B0")
            b90 = next(p for p in bm_b.pads if p.ref == "U_B90")
            bcu_ok = (
                math.isclose(b0.x, 11.0, abs_tol=1e-4)
                and math.isclose(b0.y, 22.0, abs_tol=1e-4)
                and math.isclose(b90.x, 12.0, abs_tol=1e-4)
                and math.isclose(b90.y, 19.0, abs_tol=1e-4)
            )
            results.append({"name": "bcu_pad_coords_no_double_y_inversion", "passed": bcu_ok, "b0": [round(b0.x, 3), round(b0.y, 3)], "b90": [round(b90.x, 3), round(b90.y, 3)]})

            # Adversarial Test F: Broadside split-segment union invariance (single vs split must yield identical area!)
            p_bs1 = td / "bs_single.kicad_pcb"
            p_bs2 = td / "bs_split.kicad_pcb"
            p_bs1.write_text(_build_synthetic_pcb(broadside_parallel=True, broadside_split_seg=False), encoding="utf-8")
            p_bs2.write_text(_build_synthetic_pcb(broadside_parallel=True, broadside_split_seg=True), encoding="utf-8")
            _, rep_bs1 = evaluate_board(p_bs1, spec=base_spec, parts_lock=clean_lock)
            _, rep_bs2 = evaluate_board(p_bs2, spec=base_spec, parts_lock=clean_lock)
            a1 = next(v["parallel_overlap_area_mm2"] for v in rep_bs1["violations"] if v["code"] == "BROADSIDE_CROSSTALK_OVERLAP")
            a2 = next(v["parallel_overlap_area_mm2"] for v in rep_bs2["violations"] if v["code"] == "BROADSIDE_CROSSTALK_OVERLAP")
            results.append({"name": "broadside_split_segment_union_invariance", "passed": math.isclose(a1, a2, abs_tol=1e-4), "a1": a1, "a2": a2})

            # Adversarial Test G: Symmetric P/N coupling ratio invariance on folded meander vs straight line
            p_sym = td / "pn_sym.kicad_pcb"
            p_sym.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (2 "B.Cu" signal))\n'
                + _fp_block("U1", "IC", 0, 0, [("1", 0, 0, 0.5, 0.5, "P"), ("2", 0, 0.4, 0.5, 0.5, "N")])
                + '  (segment (start 0 0) (end 10 0) (width 0.1) (layer "F.Cu") (net "P"))\n'
                + '  (segment (start 10 0) (end 10 0.2) (width 0.1) (layer "F.Cu") (net "P"))\n'
                + '  (segment (start 10 0.2) (end 0 0.2) (width 0.1) (layer "F.Cu") (net "P"))\n'
                + '  (segment (start 0 0.4) (end 10 0.4) (width 0.1) (layer "F.Cu") (net "N"))\n)\n',
                encoding="utf-8",
            )
            sp_pn = {"diff_pairs": [{"p": "P", "n": "N", "target_gap_mm": 0.3, "max_skew_mm": 50.0}]}
            sp_np = {"diff_pairs": [{"p": "N", "n": "P", "target_gap_mm": 0.3, "max_skew_mm": 50.0}]}
            _, r_pn = evaluate_board(p_sym, spec=sp_pn)
            _, r_np = evaluate_board(p_sym, spec=sp_np)
            c_pn = r_pn["checks"]["diff_pairs"]["pairs"][0]["coupling_ratio"]
            c_np = r_np["checks"]["diff_pairs"]["pairs"][0]["coupling_ratio"]
            results.append({"name": "diff_pair_coupling_pn_swap_symmetry", "passed": math.isclose(c_pn, c_np, abs_tol=1e-4) and c_pn < 0.6, "c_pn": c_pn, "c_np": c_np})

            # Adversarial Test H: SW copper area includes pads (3x3=9 mm^2 pad exceeds 6 mm^2 limit even when trace < 6 mm^2)
            sw_pad_spec = dict(base_spec, switching_nets=[{"net": "SW_NODE", "max_len_mm": 20.0, "max_area_mm2": 6.0}])
            rc_swp, rep_swp = evaluate_board(p_clean, spec=sw_pad_spec, parts_lock=clean_lock)
            got_swp = {v["code"] for v in rep_swp.get("violations", [])}
            results.append({"name": "sw_area_includes_pad_copper", "passed": rc_swp == EXIT_DESIGN_VIOLATION and "SW_NODE_TOO_LONG" in got_swp, "rc": rc_swp})

            # Adversarial Test I (v6.0): Multilayer zone filled_polygon strict layer isolation (1 mm^2 F.Cu + 1 mm^2 B.Cu != 2 mm^2!)
            p_mlz = td / "multilayer_zone.kicad_pcb"
            p_mlz.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (2 "B.Cu" signal))\n'
                + _fp_block("U1", "IC", 0, 0, [("1", 0, 0, 0.5, 0.5, "GND")])
                + '  (segment (start 0 0) (end 1 0) (width 0.2) (layer "F.Cu") (net "GND"))\n'
                + '  (zone (net_name "GND") (layers "F.Cu" "B.Cu")\n'
                + '    (polygon (pts (xy 0 0) (xy 10 0) (xy 10 10) (xy 0 10)))\n'
                + '    (filled_polygon (layer "F.Cu") (pts (xy 0 0) (xy 1 0) (xy 1 1) (xy 0 1)))\n'
                + '    (filled_polygon (layer "B.Cu") (pts (xy 5 5) (xy 6 5) (xy 6 6) (xy 5 6)))\n'
                + '  )\n)\n',
                encoding="utf-8",
            )
            bm_mlz = parse_board(p_mlz)
            z_f = next(z for z in bm_mlz.zones if z.layer == "F.Cu")
            z_b = next(z for z in bm_mlz.zones if z.layer == "B.Cu")
            mlz_ok = (
                math.isclose(z_f.area_mm2, 1.0, abs_tol=1e-6)
                and math.isclose(z_b.area_mm2, 1.0, abs_tol=1e-6)
                and z_f.filled_geom.intersection(z_b.filled_geom).is_empty
            )
            results.append({
                "name": "multilayer_zone_isolation_1mm2_per_layer",
                "passed": mlz_ok,
                "f_cu_area_mm2": round(z_f.area_mm2, 6),
                "b_cu_area_mm2": round(z_b.area_mm2, 6),
            })

            # Adversarial Test J (v6.0): Single-sided stitch via (blind F.Cu..In1.Cu OR voided on In2.Cu) MUST be REJECTED; dual-connected stitch PASSES!
            def _dual_plane_transition_pcb(stitch_mode: str) -> str:
                # 4-layer stackup: F.Cu (sig), In1.Cu (GND), In2.Cu (GND), B.Cu (sig)
                # Signal HS_SIG transitions F.Cu -> B.Cu at via (20, 20).
                if stitch_mode == "in2_void":
                    # In2.Cu GND has a cutout around stitch via (20.8, 20): copper only in x=0..18 and x=23..40
                    in2_zone = (
                        '  (zone (net_name "GND") (layer "In2.Cu")\n'
                        '    (polygon (pts (xy 0 0) (xy 40 0) (xy 40 40) (xy 0 40)))\n'
                        '    (filled_polygon (layer "In2.Cu") (pts (xy 0 0) (xy 18 0) (xy 18 40) (xy 0 40)))\n'
                        '    (filled_polygon (layer "In2.Cu") (pts (xy 23 0) (xy 40 0) (xy 40 40) (xy 23 40)))\n'
                        '  )\n'
                    )
                    stitch_via = '  (via (at 20.8 20) (size 0.5) (drill 0.25) (layers "F.Cu" "B.Cu") (net "GND"))\n'
                elif stitch_mode == "blind_one_side":
                    in2_zone = (
                        '  (zone (net_name "GND") (layer "In2.Cu")\n'
                        '    (polygon (pts (xy 0 0) (xy 40 0) (xy 40 40) (xy 0 40)))\n'
                        '    (filled_polygon (layer "In2.Cu") (pts (xy 0 0) (xy 40 0) (xy 40 40) (xy 0 40)))\n'
                        '  )\n'
                    )
                    stitch_via = '  (via (at 20.8 20) (size 0.5) (drill 0.25) (layers "F.Cu" "In1.Cu") (net "GND"))\n'
                else:
                    in2_zone = (
                        '  (zone (net_name "GND") (layer "In2.Cu")\n'
                        '    (polygon (pts (xy 0 0) (xy 40 0) (xy 40 40) (xy 0 40)))\n'
                        '    (filled_polygon (layer "In2.Cu") (pts (xy 0 0) (xy 40 0) (xy 40 40) (xy 0 40)))\n'
                        '  )\n'
                    )
                    stitch_via = '  (via (at 20.8 20) (size 0.5) (drill 0.25) (layers "F.Cu" "B.Cu") (net "GND"))\n'
                return (
                    '(kicad_pcb (version 20241229)\n'
                    '  (layers (0 "F.Cu" signal) (4 "In1.Cu" power) (6 "In2.Cu" power) (2 "B.Cu" signal))\n'
                    '  (gr_rect (start 0 0) (end 40 40) (layer "Edge.Cuts"))\n'
                    '  (zone (net_name "GND") (layer "In1.Cu")\n'
                    '    (polygon (pts (xy 0 0) (xy 40 0) (xy 40 40) (xy 0 40)))\n'
                    '    (filled_polygon (layer "In1.Cu") (pts (xy 0 0) (xy 40 0) (xy 40 40) (xy 0 40)))\n'
                    '  )\n'
                    + in2_zone
                    + _fp_block("U1", "IC", 10, 20, [("1", 0, 0, 0.8, 0.8, "HS_SIG")])
                    + _fp_block("U2", "IC", 30, 20, [("1", 0, 0, 0.8, 0.8, "HS_SIG")], layer="B.Cu")
                    + '  (segment (start 10 20) (end 20 20) (width 0.2) (layer "F.Cu") (net "HS_SIG"))\n'
                    + '  (segment (start 20 20) (end 30 20) (width 0.2) (layer "B.Cu") (net "HS_SIG"))\n'
                    + '  (via (at 20 20) (size 0.5) (drill 0.25) (layers "F.Cu" "B.Cu") (net "HS_SIG"))\n'
                    + stitch_via
                    + ')\n'
                )

            sp_hs = {"high_speed_nets": ["HS_SIG"]}
            p_blind = td / "stitch_blind.kicad_pcb"
            p_void = td / "stitch_void.kicad_pcb"
            p_good = td / "stitch_good.kicad_pcb"
            p_blind.write_text(_dual_plane_transition_pcb("blind_one_side"), encoding="utf-8")
            p_void.write_text(_dual_plane_transition_pcb("in2_void"), encoding="utf-8")
            p_good.write_text(_dual_plane_transition_pcb("good"), encoding="utf-8")
            rc_bl, rep_bl = evaluate_board(p_blind, spec=sp_hs)
            rc_vd, rep_vd = evaluate_board(p_void, spec=sp_hs)
            rc_gd, rep_gd = evaluate_board(p_good, spec=sp_hs)
            codes_bl = {v["code"] for v in rep_bl.get("violations", [])}
            codes_vd = {v["code"] for v in rep_vd.get("violations", [])}
            results.append({
                "name": "single_sided_and_antipad_stitch_via_rejected",
                "passed": (
                    rc_bl == EXIT_DESIGN_VIOLATION
                    and {"MISSING_STITCH_VIA", "RETURN_PATH_DETOUR"}.issubset(codes_bl)
                    and rc_vd == EXIT_DESIGN_VIOLATION
                    and {"MISSING_STITCH_VIA", "RETURN_PATH_DETOUR"}.issubset(codes_vd)
                    and rc_gd == EXIT_PASS
                ),
                "rc_blind": rc_bl,
                "rc_void": rc_vd,
                "rc_good": rc_gd,
            })

            # Adversarial Test K (v6.0): Missing adjacent reference plane MUST emit MISSING_REFERENCE_PLANE (never silent continue!)
            p_noref = td / "missing_ref_plane.kicad_pcb"
            p_noref.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (4 "In1.Cu" power) (6 "In2.Cu" signal) (2 "B.Cu" signal))\n'
                '  (gr_rect (start 0 0) (end 40 40) (layer "Edge.Cuts"))\n'
                '  (zone (net_name "GND") (layer "In1.Cu")\n'
                '    (polygon (pts (xy 0 0) (xy 40 0) (xy 40 40) (xy 0 40)))\n'
                '    (filled_polygon (layer "In1.Cu") (pts (xy 0 0) (xy 40 0) (xy 40 40) (xy 0 40)))\n'
                '  )\n'
                + _fp_block("U1", "IC", 10, 20, [("1", 0, 0, 0.8, 0.8, "CLK_NO_REF")], layer="B.Cu")
                + '  (segment (start 10 20) (end 25 20) (width 0.2) (layer "B.Cu") (net "CLK_NO_REF"))\n'
                + ')\n',
                encoding="utf-8",
            )
            rc_nr, rep_nr = evaluate_board(p_noref, spec={"clock_nets": ["CLK_NO_REF"]})
            codes_nr = {v["code"] for v in rep_nr.get("violations", [])}
            results.append({
                "name": "missing_adjacent_reference_plane_detected",
                "passed": (rc_nr == EXIT_DESIGN_VIOLATION and "MISSING_REFERENCE_PLANE" in codes_nr),
                "rc": rc_nr,
                "got_codes": sorted(codes_nr),
            })

            # Adversarial Test L: Invalid diff_pairs thresholds (min_coupling < 0 / > 1, max_skew_mm < 0) -> exit 4
            neg_cpl_spec = {"diff_pairs": [{"p": "DP_P", "n": "DP_N", "min_coupling": -0.2}], "reference_nets": ["GND"]}
            hi_cpl_spec = {"diff_pairs": [{"p": "DP_P", "n": "DP_N", "min_coupling": 1.2}], "reference_nets": ["GND"]}
            neg_skew_spec = {"diff_pairs": [{"p": "DP_P", "n": "DP_N", "max_skew_mm": -0.1}], "reference_nets": ["GND"]}
            rc_nc, _ = evaluate_board(p_clean, spec=neg_cpl_spec)
            rc_hc, _ = evaluate_board(p_clean, spec=hi_cpl_spec)
            rc_ns, _ = evaluate_board(p_clean, spec=neg_skew_spec)
            results.append({
                "name": "invalid_diff_pair_thresholds_rejected_exit4",
                "passed": (
                    rc_nc == EXIT_VALIDATION_INCOMPLETE
                    and rc_hc == EXIT_VALIDATION_INCOMPLETE
                    and rc_ns == EXIT_VALIDATION_INCOMPLETE
                ),
                "rc_neg_coupling": rc_nc,
                "rc_gt1_coupling": rc_hc,
                "rc_neg_skew": rc_ns,
            })

            # Adversarial Test M: Identical P and N nets in diff_pairs (exact or normalized) -> exit 4
            same_pn_spec = {"diff_pairs": [{"p": "DP_P", "n": "DP_P"}], "reference_nets": ["GND"]}
            same_pn_norm_spec = {"diff_pairs": [{"p": "/DP_P", "n": "DP_P"}], "reference_nets": ["GND"]}
            rc_spn, _ = evaluate_board(p_clean, spec=same_pn_spec)
            rc_spnn, _ = evaluate_board(p_clean, spec=same_pn_norm_spec)
            results.append({
                "name": "diff_pair_same_p_and_n_rejected_exit4",
                "passed": (rc_spn == EXIT_VALIDATION_INCOMPLETE and rc_spnn == EXIT_VALIDATION_INCOMPLETE),
                "rc_exact": rc_spn,
                "rc_norm": rc_spnn,
            })

            # Adversarial Test N: Missing --spec defaults to exit 4 (MISSING_EMC_SPEC); --allow-empty-spec opts out
            rc_nospec, rep_nospec = evaluate_board(p_clean, spec=None)
            nospec_codes = {f.get("code") for f in rep_nospec.get("findings", [])}
            rc_allow_empty, rep_allow_empty = evaluate_board(p_clean, spec=None, allow_empty_spec=True)
            results.append({
                "name": "missing_spec_fail_closed_and_allow_empty_opt_out",
                "passed": (
                    rc_nospec == EXIT_VALIDATION_INCOMPLETE
                    and "MISSING_EMC_SPEC" in nospec_codes
                    and rc_allow_empty == EXIT_PASS
                    and isinstance(rep_allow_empty.get("summary"), dict)
                ),
                "rc_no_spec": rc_nospec,
                "rc_allow_empty": rc_allow_empty,
            })

            # Adversarial Test O: spec_sha256 & summary emitted on valid evaluation
            rc_ok_meta, rep_ok_meta = evaluate_board(p_clean, spec=base_spec, parts_lock=clean_lock)
            results.append({
                "name": "spec_sha256_and_summary_emitted",
                "passed": (
                    rc_ok_meta == EXIT_PASS
                    and isinstance(rep_ok_meta.get("spec_sha256"), str)
                    and len(rep_ok_meta["spec_sha256"]) == 64
                    and rep_ok_meta.get("input_hashes", {}).get("spec_sha256") == rep_ok_meta["spec_sha256"]
                    and isinstance(rep_ok_meta.get("summary"), dict)
                    and rep_ok_meta["summary"].get("status") == "PASS"
                    and rep_ok_meta["summary"].get("checked_diff_pairs") == 1
                ),
            })

            # Adversarial Test P (v6.2): Diff-pair target_gap_mm inflation vs sibling .kicad_pro + coupling_at_pro_gap
            p_inf = td / "dp_inflated.kicad_pcb"
            p_inf.write_text(_build_synthetic_pcb(), encoding="utf-8")
            p_inf.with_suffix(".kicad_pro").write_text(
                json.dumps(
                    {
                        "board": {"design_settings": {"rules": {"min_clearance": 0.15}}},
                        "net_settings": {
                            "classes": [{"name": "DIFF", "diff_pair_gap": 0.20}],
                            "netclass_assignments": {"DP_P": ["DIFF"], "DP_N": ["DIFF"]},
                        },
                    }
                ),
                encoding="utf-8",
            )
            # 0.35 mm > 1.5*0.20 (0.30) but <= 2.0*0.20 (0.40) -> warning
            rc_inf_w, rep_inf_w = evaluate_board(
                p_inf, spec={"diff_pairs": [{"p": "DP_P", "n": "DP_N", "target_gap_mm": 0.35}]}
            )
            # 0.55 mm > 2.0*0.20 (0.40) -> error (exit 3)
            rc_inf_e, rep_inf_e = evaluate_board(
                p_inf, spec={"diff_pairs": [{"p": "DP_P", "n": "DP_N", "target_gap_mm": 0.55}]}
            )
            pair_inf = (rep_inf_e.get("checks") or {}).get("diff_pairs", {}).get("pairs", [{}])[0]
            results.append({
                "name": "diff_pair_target_gap_inflation_audit_v62",
                "passed": (
                    rc_inf_w == EXIT_PASS
                    and any(w["code"] == "DIFF_PAIR_TARGET_GAP_INFLATED" for w in rep_inf_w.get("warnings", []))
                    and rc_inf_e == EXIT_DESIGN_VIOLATION
                    and any(v["code"] == "DIFF_PAIR_TARGET_GAP_INFLATED" for v in rep_inf_e.get("violations", []))
                    and pair_inf.get("pro_diff_pair_gap_mm") == 0.2
                    and pair_inf.get("coupling_at_pro_gap") is not None
                ),
                "rc_warn": rc_inf_w,
                "rc_err": rc_inf_e,
                "coupling_at_pro_gap": pair_inf.get("coupling_at_pro_gap"),
            })

            # Adversarial Test Q (v6.2): Spec relaxation & threshold-fit-to-measurement + crystal_nets audit
            p_sw_fit = td / "sw_fit.kicad_pcb"
            p_sw_fit.write_text(_build_synthetic_pcb(sw_too_long=True), encoding="utf-8")
            # SW_NODE trace length is 18.0 mm (>15.0 default); relaxing max_sw_len_mm to 19.0 (within +15%) triggers both warnings!
            rc_fit, rep_fit = evaluate_board(
                p_sw_fit,
                spec={
                    "switching_nets": ["SW_NODE"],
                    "sw_max_length_mm": 19.0,
                    "crystal_nets": ["DP_P"],
                    "crystal_max_length_mm": 8.0,
                },
            )
            fit_warn_codes = {w["code"] for w in rep_fit.get("warnings", [])}
            results.append({
                "name": "spec_relaxation_fit_and_crystal_nets_v62",
                "passed": (
                    rc_fit == EXIT_PASS
                    and len(rep_fit.get("spec_relaxations", [])) >= 1
                    and {"SPEC_RELAXED", "THRESHOLD_FIT_TO_MEASUREMENT", "CRYSTAL_NET_HAS_VIAS", "CRYSTAL_NET_TOO_LONG"}.issubset(fit_warn_codes)
                ),
                "warn_codes": sorted(fit_warn_codes),
            })

    except Exception as exc:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "self_test": True,
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "error": f"Uncaught exception in self-test: {type(exc).__name__}: {exc}",
            "tests": results,
        }

    all_passed = all(r["passed"] for r in results)
    rc_st = EXIT_PASS if all_passed else EXIT_DESIGN_VIOLATION
    passed_cnt = sum(1 for r in results if r["passed"])
    return rc_st, {
        "status": "PASS" if all_passed else "FAIL",
        "self_test": True,
        "tests_passed": passed_cnt,
        "tests_total": len(results),
        "summary": {
            "status": "PASS" if all_passed else "FAIL",
            "exit_code": rc_st,
            "tests_passed": passed_cnt,
            "tests_total": len(results),
        },
        "tests": results,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Mechanical EMC/EMI/SI verification gate for KiCad 9/10 .kicad_pcb boards (v6.2.0)."
    )
    p.add_argument("--pcb", type=Path, help="Path to .kicad_pcb file")
    p.add_argument("--spec", type=Path, help="Path to emc_spec.json (required unless --allow-empty-spec)")
    p.add_argument(
        "--allow-empty-spec",
        action="store_true",
        help="Explicitly allow running without --spec (default without --spec exits 4 MISSING_EMC_SPEC)",
    )
    p.add_argument("--parts-lock", type=Path, help="Optional path to parts.lock.json")
    p.add_argument("--max-sw-len-mm", type=float, default=15.0, help="Max switching-node routed length mm (default: 15.0)")
    p.add_argument("--max-stitch-mm", type=float, default=2.0, help="Max high-speed via to GND stitch via distance mm (default: 2.0)")
    p.add_argument("--min-diff-coupling", type=float, default=None, help="Minimum diff-pair symmetric parallel coupling ratio (default: from defaults.v7.json = 0.80)")
    p.add_argument("--allow-waiver", action="store_true", help="Allow free-text skew waivers to downgrade SPEC_THRESHOLD_RELAXED")
    p.add_argument("--max-broadside-mm2", type=float, default=0.05, help="Max broadside / Kelvin-SW overlap area mm^2 (default: 0.05)")
    p.add_argument("--out", type=Path, help="Also write the JSON report to this path")
    p.add_argument("--example-spec", action="store_true", help="Print an example EMC spec as JSON")
    p.add_argument("--self-test", action="store_true", help="Run built-in adversarial PASS/FAIL self-tests and exit")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.example_spec:
        print(json.dumps(EXAMPLE_SPEC))
        return EXIT_PASS

    try:
        if dependency_error:
            rc = EXIT_TOOL_MISSING
            report = {"status": "TOOL_MISSING", "error": dependency_error}
        elif args.self_test:
            rc, report = run_self_test()
        else:
            if not args.pcb:
                raise ValueError("--pcb is required")
            spec_sha: str | None = None
            if args.spec:
                spec_raw = args.spec.read_bytes()
                spec_sha = hashlib.sha256(spec_raw).hexdigest()
                spec = json.loads(spec_raw.decode("utf-8"))
            else:
                spec = None
            lock = json.loads(args.parts_lock.read_bytes()) if args.parts_lock else None
            rc, report = evaluate_board(
                args.pcb, spec=spec, parts_lock=lock,
                max_sw_len_mm=args.max_sw_len_mm, max_stitch_mm=args.max_stitch_mm,
                min_diff_coupling=args.min_diff_coupling, max_broadside_mm2=args.max_broadside_mm2,
                allow_empty_spec=args.allow_empty_spec, allow_waiver=args.allow_waiver, spec_sha256=spec_sha,
            )
    except Exception as exc:
        rc = EXIT_VALIDATION_INCOMPLETE
        _, def_sha = _load_v7_defaults_with_sha()
        err_pcb_sha: str | None = None
        if getattr(args, "pcb", None) and Path(args.pcb).is_file():
            try:
                err_pcb_sha = hashlib.sha256(Path(args.pcb).read_bytes()).hexdigest()
            except Exception:
                pass
        report = {
            "status": "VALIDATION_INCOMPLETE",
            "pcb_sha256": err_pcb_sha,
            "defaults_sha256": def_sha,
            "error": f"{type(exc).__name__}: {exc}",
        }
    report["exit_code"] = rc
    report["tool_sha256"] = TOOL_SHA256
    if "defaults_sha256" not in report:
        _, report["defaults_sha256"] = _load_v7_defaults_with_sha()
    report.setdefault("findings", [t for t in report.get("tests", []) if not t["passed"]])
    if rc and not report["findings"]:
        report["findings"].append({"code": report["status"], "detail": report.get("error", report["status"])})
    report.setdefault(
        "summary",
        {
            "status": report.get("status"),
            "exit_code": rc,
            "finding_count": len(report["findings"]),
        },
    )
    output = json.dumps(report, indent=2)
    if args.out:
        try:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(output + "\n", encoding="utf-8")
        except OSError as exc:
            if rc not in (EXIT_TOOL_MISSING, EXIT_UNSOUND_TAMPER):
                rc = EXIT_VALIDATION_INCOMPLETE
                report.update(status="VALIDATION_INCOMPLETE", exit_code=rc)
            report["error"] = f"Failed to write report: {exc}"
            report["findings"].append({"code": "REPORT_WRITE_FAILED", "detail": report["error"]})
            output = json.dumps(report, indent=2)
    print(output)
    return rc


if __name__ == "__main__":
    sys.exit(main())

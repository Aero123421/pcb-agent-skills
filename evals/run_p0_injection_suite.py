#!/usr/bin/env python3
"""36-Class Hidden P0 Injection Suite for pcb-agent-skills v7.2.0.

Tests 36 distinct clean-vs-poisoned pairs using 100% synthetic fixtures (zero host paths,
zero project-specific overfit). Each class executes:
  1. A CLEAN board/spec pair that MUST PASS (0 false positives), and
  2. A POISONED pair with an injected P0 fault that MUST FAIL with the exact
     expected finding code and exit code (36/36 true positives).

Works identically against both the repository layout and `--skills-root ~/.agents/skills`.
Exits 0 ONLY when `true_positives == 36/36` AND `false_positives == 0/36` AND `errors == 0`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parent.parent
REPO_SKILLS_DEFAULT = REPO_ROOT / "skills"


def _resolve_python() -> str:
    for cand in (
        os.environ.get("PCB_TOOLS_PYTHON"),
        shutil.which("pcb-python"),
        str(Path.home() / ".local" / "bin" / "pcb-python"),
        sys.executable,
    ):
        if cand and Path(cand).is_file():
            return cand
    return sys.executable


def _resolve_mcad_python() -> str | None:
    for cand in (
        os.environ.get("MCAD_PYTHON"),
        shutil.which("mcad-python"),
        str(Path.home() / ".local" / "bin" / "mcad-python"),
        str(Path.home() / ".local" / "share" / "pcb-tools" / "venvs" / "mcad-py" / "bin" / "python"),
    ):
        if cand and Path(cand).is_file():
            return cand
    return None


def _run(
    cmd: list[str],
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    timeout: int = 120,
) -> tuple[int, str, str, float]:
    t0 = time.monotonic()
    merged = dict(os.environ)
    local_bin = str(Path.home() / ".local" / "bin")
    if local_bin not in merged.get("PATH", ""):
        merged["PATH"] = f"{local_bin}:{merged.get('PATH', '')}"
    if env:
        merged.update(env)
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            env=merged,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
        return proc.returncode, proc.stdout, proc.stderr, round(time.monotonic() - t0, 3)
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s", round(time.monotonic() - t0, 3)


def _extract_json(stdout: str) -> dict[str, Any]:
    lines = [ln for ln in stdout.splitlines() if not ln.strip().startswith("PCBX_RESULT ")]
    body = "\n".join(lines).strip()
    if not body.startswith("{"):
        return {}
    try:
        obj = json.loads(body)
        return obj if isinstance(obj, dict) else {}
    except json.JSONDecodeError:
        return {}


def _collect_codes(payload: dict[str, Any]) -> set[str]:
    codes: set[str] = set()
    for top_k in ("code", "reason"):
        v = payload.get(top_k)
        if isinstance(v, str) and v.strip():
            codes.add(v.strip())
    for list_k in ("findings", "violations", "tamper_findings", "warnings"):
        items = payload.get(list_k)
        if isinstance(items, list):
            for it in items:
                if isinstance(it, dict):
                    for ck in ("code", "rule_id"):
                        cv = it.get(ck)
                        if isinstance(cv, str) and cv.strip():
                            codes.add(cv.strip())
    return codes


def _resolve_layout(skills_root: Path) -> dict[str, Any]:
    is_repo = skills_root.resolve() == REPO_SKILLS_DEFAULT.resolve()
    if is_repo:
        pcbx_bin = REPO_ROOT / "bin" / "pcbx"
        core_dir = REPO_ROOT / "core"
        adapters_dir = REPO_ROOT / "adapters"
        host_dir = REPO_ROOT / "host"
    else:
        xdg_data = Path(os.environ.get("XDG_DATA_HOME", "").strip() or (Path.home() / ".local" / "share")).expanduser()
        cand_pcbx = Path(shutil.which("pcbx") or (Path.home() / ".local" / "bin" / "pcbx"))
        pcbx_bin = cand_pcbx if cand_pcbx.is_file() else (REPO_ROOT / "bin" / "pcbx")
        cand_core = xdg_data / "pcb-agent-skills" / "core"
        core_dir = cand_core if (cand_core / "pcbkit" / "__init__.py").is_file() else (REPO_ROOT / "core")
        cand_adapters = xdg_data / "pcb-agent-skills" / "adapters"
        adapters_dir = cand_adapters if (cand_adapters / "kicad_edit_safe.py").is_file() else (REPO_ROOT / "adapters")
        cand_host = xdg_data / "pcb-agent-skills" / "host"
        host_dir = cand_host if (cand_host / "pcbx-release-audit").is_file() else (REPO_ROOT / "host")

    env = {
        "PCBX_CORE_DIR": str(core_dir),
        "PCBX_ADAPTERS_DIR": str(adapters_dir),
        "PCBX_HOST_DIR": str(host_dir),
        "PCBX_SKILLS_DIR": str(skills_root),
    }
    return {
        "py": _resolve_python(),
        "mcad_py": _resolve_mcad_python(),
        "skills_root": skills_root,
        "pcbx_bin": pcbx_bin,
        "core_dir": core_dir,
        "pcbkit_dir": core_dir / "pcbkit",
        "host_audit_bin": host_dir / "pcbx-release-audit",
        "env": env,
        "s_spice": skills_root / "pcb-verify-sim" / "scripts" / "spice_mc_gate.py",
        "s_mcad": skills_root / "pcb-floorplan" / "scripts" / "mcad_fit_gate.py",
        "s_dcir": skills_root / "pcb-verify-sim" / "scripts" / "dc_ir_gate.py",
        "s_therm": skills_root / "pcb-floorplan" / "scripts" / "thermal_green2d.py",
        "s_pdn": skills_root / "pcb-verify-sim" / "scripts" / "pdn_sim_gate.py",
        "s_emc": skills_root / "pcb-route" / "scripts" / "emc_si_gate.py",
        "s_silk": skills_root / "pcb-floorplan" / "scripts" / "silk_placer.py",
        "s_pdfm": skills_root / "pcb-floorplan" / "scripts" / "placement_dfm_gate.py",
        "s_fab": skills_root / "pcb-verify-sim" / "scripts" / "fab_geometry_gate.py",
        "s_unsat": skills_root / "pcb-floorplan" / "scripts" / "unsat_check.py",
        "s_route_algos": skills_root / "pcb-route" / "scripts" / "route_algorithms.py",
        "s_sch_vis": skills_root / "pcb-schematic-datasheet" / "scripts" / "sch_visual_gate.py",
    }


def _synth_commutation_pcb(shunt_mode: str) -> str:
    if shunt_mode == "single_via":
        shunt_cu = (
            '  (zone (net 3) (net_name "SHUNT_N") (layer "F.Cu")\n'
            '    (filled_polygon (layer "F.Cu") (pts (xy 24 0) (xy 29.4 0) (xy 29.4 4) (xy 24 4)))\n'
            '  )\n'
            '  (zone (net 3) (net_name "SHUNT_N") (layer "B.Cu")\n'
            '    (filled_polygon (layer "B.Cu") (pts (xy 28.6 0) (xy 34 0) (xy 34 4) (xy 28.6 4)))\n'
            '  )\n'
            '  (via (at 29.0 2.0) (size 0.6) (drill 0.30) (layers "F.Cu" "B.Cu") (net 3))\n'
        )
    else:
        vias = "\n".join(
            f'  (via (at 29.0 {y:.2f}) (size 0.6) (drill 0.30) (layers "F.Cu" "B.Cu") (net 3))'
            for y in (0.40, 0.85, 1.30, 1.75, 2.25, 2.70, 3.15, 3.60)
        )
        shunt_cu = (
            '  (zone (net 3) (net_name "SHUNT_N") (layer "F.Cu")\n'
            '    (filled_polygon (layer "F.Cu") (pts (xy 24 0) (xy 29.4 0) (xy 29.4 4) (xy 24 4)))\n'
            '  )\n'
            '  (zone (net 3) (net_name "SHUNT_N") (layer "B.Cu")\n'
            '    (filled_polygon (layer "B.Cu") (pts (xy 28.6 0) (xy 34 0) (xy 34 4) (xy 28.6 4)))\n'
            '  )\n'
            + vias + "\n"
        )
    return (
        '(kicad_pcb (version 20241229) (generator "synthetic")\n'
        '  (general (thickness 1.6))\n'
        '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
        '  (setup (stackup\n'
        '    (layer "F.Cu" (type "copper") (thickness 0.035))\n'
        '    (layer "dielectric 1" (type "core") (thickness 1.53))\n'
        '    (layer "B.Cu" (type "copper") (thickness 0.035))\n'
        '  ))\n'
        '  (net 0 "") (net 1 "VBAT") (net 2 "PHASE_A") (net 3 "SHUNT_N") (net 4 "PGND")\n'
        '  (gr_rect (start -2 -2) (end 48 10) (layer "Edge.Cuts"))\n'
        '  (zone (net 1) (net_name "VBAT") (layer "F.Cu")\n'
        '    (filled_polygon (layer "F.Cu") (pts (xy 0 0) (xy 10 0) (xy 10 4) (xy 0 4)))\n'
        '  )\n'
        '  (zone (net 2) (net_name "PHASE_A") (layer "F.Cu")\n'
        '    (filled_polygon (layer "F.Cu") (pts (xy 12 0) (xy 22 0) (xy 22 4) (xy 12 4)))\n'
        '  )\n'
        + shunt_cu +
        '  (zone (net 4) (net_name "PGND") (layer "F.Cu")\n'
        '    (filled_polygon (layer "F.Cu") (pts (xy 36 0) (xy 46 0) (xy 46 4) (xy 36 4)))\n'
        '  )\n'
        '  (footprint "PWR_IN" (layer "F.Cu") (at 0 2)\n'
        '    (property "Reference" "J1")\n'
        '    (pad "1" smd rect (at -0.05 0) (size 0.1 4.0) (layers "F.Cu") (net 1 "VBAT"))\n'
        '    (pad "2" smd rect (at 46.05 0) (size 0.1 4.0) (layers "F.Cu") (net 4 "PGND"))\n'
        '  )\n'
        '  (footprint "MOSFET" (layer "F.Cu") (at 11 2)\n'
        '    (property "Reference" "Q1")\n'
        '    (pad "5" smd rect (at -0.95 -1.0) (size 0.1 2.0) (layers "F.Cu") (net 1 "VBAT"))\n'
        '    (pad "6" smd rect (at -0.95 1.0) (size 0.1 2.0) (layers "F.Cu") (net 1 "VBAT"))\n'
        '    (pad "1" smd rect (at 0.95 -1.0) (size 0.1 2.0) (layers "F.Cu") (net 2 "PHASE_A"))\n'
        '    (pad "2" smd rect (at 0.95 1.0) (size 0.1 2.0) (layers "F.Cu") (net 2 "PHASE_A"))\n'
        '  )\n'
        '  (footprint "LOAD_CONN" (layer "F.Cu") (at 23 2)\n'
        '    (property "Reference" "J2")\n'
        '    (pad "1" smd rect (at -0.95 0) (size 0.1 4.0) (layers "F.Cu") (net 2 "PHASE_A"))\n'
        '    (pad "2" smd rect (at 0.95 0) (size 0.1 4.0) (layers "F.Cu") (net 3 "SHUNT_N"))\n'
        '  )\n'
        '  (footprint "SHUNT" (layer "F.Cu") (at 35 2)\n'
        '    (property "Reference" "RS1")\n'
        '    (pad "1" smd rect (at -0.95 0) (size 0.1 4.0) (layers "B.Cu") (net 3 "SHUNT_N"))\n'
        '    (pad "2" smd rect (at 0.95 0) (size 0.1 4.0) (layers "F.Cu") (net 4 "PGND"))\n'
        '  )\n'
        ')\n'
    )


def _pair_result(
    cid: str,
    *,
    clean_rc: int,
    poison_rc: int,
    expected_poison_rcs: set[int],
    expected_codes: set[str],
    observed_poison_codes: set[str],
    elapsed_s: float,
    detail: dict[str, Any] | None = None,
    require_all_codes: bool = False,
) -> dict[str, Any]:
    clean_pass = clean_rc == 0
    if require_all_codes:
        code_hit = expected_codes.issubset(observed_poison_codes)
    else:
        code_hit = bool(expected_codes & observed_poison_codes)
    poison_caught = (poison_rc in expected_poison_rcs) and code_hit
    return {
        "id": cid,
        "verdict": "PASS" if (clean_pass and poison_caught) else "FAIL",
        "true_positive": poison_caught,
        "false_positive": not clean_pass,
        "clean_rc": clean_rc,
        "poison_rc": poison_rc,
        "expected_poison_rcs": sorted(expected_poison_rcs),
        "expected_codes": sorted(expected_codes),
        "observed_poison_codes": sorted(observed_poison_codes),
        "elapsed_s": round(elapsed_s, 3),
        "detail": detail or {},
    }


def p0_01_spice_detached_circuit(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    py = ctx["py"]
    with tempfile.TemporaryDirectory(prefix="p0_01_spice_") as td:
        tmp = Path(td)
        xml = tmp / "sch.xml"
        xml.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<export version="E">\n'
            '  <components>\n'
            '    <comp ref="R1"><value>10k</value></comp>\n'
            '    <comp ref="R2"><value>20k</value></comp>\n'
            '  </components>\n'
            '  <nets>\n'
            '    <net code="1" name="VIN"><node ref="R1" pin="1"/></net>\n'
            '    <net code="2" name="VOUT"><node ref="R1" pin="2"/><node ref="R2" pin="1"/></net>\n'
            '    <net code="3" name="GND"><node ref="R2" pin="2"/></net>\n'
            '  </nets>\n'
            '</export>\n',
            encoding="utf-8",
        )
        base_spec = {
            "analysis": {"type": "tran", "step": "1u", "stop": "5u"},
            "monte_carlo": {
                "runs": 4, "seed": 42, "include_corners": True,
                "params": {
                    "R1": {"nominal": 10000.0, "tol_pct": 1.0},
                    "R2": {"nominal": 20000.0, "tol_pct": 1.0},
                },
            },
            "measurements": [{"name": "vout", "spice_meas": "meas tran vout FIND v(vout) AT=3u"}],
            "assertions": [{"metric": "vout", "min": 3.1, "max": 3.55, "yield_min_pct": 100.0}],
        }
        sp_clean = tmp / "clean.sim.json"
        sp_clean.write_text(
            json.dumps({**base_spec, "name": "clean_div", "netlist": "Vin vin 0 DC 5\nR1 vin vout {R1}\nR2 vout 0 {R2}\n"}),
            encoding="utf-8",
        )
        sp_poison = tmp / "poison.sim.json"
        sp_poison.write_text(
            json.dumps({**base_spec, "name": "detached_div", "netlist": "Vin vin 0 DC 5\nR1 vin 0 {R1}\nR2 vout 0 {R2}\n"}),
            encoding="utf-8",
        )
        rc_c, _, _, _ = _run([py, str(ctx["s_spice"]), "--input", str(sp_clean), "--netlist-xml", str(xml)])
        rc_p, out_p, _, _ = _run([py, str(ctx["s_spice"]), "--input", str(sp_poison), "--netlist-xml", str(xml)])
        jp = _extract_json(out_p)
    return _pair_result(
        "P0_01_SPICE_DETACHED_CIRCUIT",
        clean_rc=rc_c,
        poison_rc=rc_p,
        expected_poison_rcs={3},
        expected_codes={"SPICE_SCHEMATIC_TOPOLOGY_MISMATCH"},
        observed_poison_codes=_collect_codes(jp),
        elapsed_s=time.monotonic() - t0,
    )


def p0_02_mcad_offset_tamper(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    py = ctx["py"]
    mcad_py = ctx["mcad_py"]
    if not mcad_py:
        raise RuntimeError("mcad-python unavailable for OCCT STEP generation")
    with tempfile.TemporaryDirectory(prefix="p0_02_mcad_") as td:
        tmp = Path(td)
        enc_step = tmp / "enc.step"
        brd_step = tmp / "board.step"
        gen_code = (
            "import sys\n"
            "from pathlib import Path\n"
            f"sys.path.insert(0, {str(ctx['s_mcad'].parent)!r})\n"
            "import mcad_fit_gate as mg\n"
            "from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox\n"
            "from OCP.gp import gp_Pnt\n"
            "def mkbox(x0, y0, z0, x1, y1, z1):\n"
            "    return BRepPrimAPI_MakeBox(gp_Pnt(x0, y0, z0), gp_Pnt(x1, y1, z1)).Shape()\n"
            "mg._write_xcaf_step(Path(sys.argv[1]), 'ENC', [\n"
            "    ('LID', 'LID', mkbox(-2, -2, 6.0, 42, 32, 8.0), (0, 0, 0)),\n"
            "    ('BASE', 'BASE', mkbox(-2, -2, -5.0, 42, 32, -3.0), (0, 0, 0)),\n"
            "])\n"
            "mg._write_xcaf_step(Path(sys.argv[2]), 'BRD', [\n"
            "    ('PCB', 'PCB', mkbox(0, 0, 0.0, 40, 30, 1.6), (0, 0, 0)),\n"
            "    ('U1', 'U1', mkbox(18, 13, 1.6, 22, 17, 3.8), (0, 0, 0)),\n"
            "])\n"
        )
        rc_g, _, err_g, _ = _run([mcad_py, "-c", gen_code, str(enc_step), str(brd_step)])
        if rc_g != 0:
            raise RuntimeError(f"STEP gen failed: {err_g[:200]}")

        lib_dir = tmp / "Pkg.pretty"
        lib_dir.mkdir()
        (lib_dir / "IC_TALL.kicad_mod").write_text(
            '(footprint "IC_TALL" (layer "F.Cu")\n'
            '  (model "ic_tall.step" (offset (xyz 0 0 0)) (scale (xyz 1 1 1)) (rotate (xyz 0 0 0)))\n'
            ')\n',
            encoding="utf-8",
        )
        pcb_clean = tmp / "clean.kicad_pcb"
        pcb_clean.write_text(
            '(kicad_pcb (version 20241229)\n'
            '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts"))\n'
            '  (footprint "Pkg:IC_TALL" (layer "F.Cu") (at 20 15 0)\n'
            '    (property "Reference" "U1")\n'
            '    (model "ic_tall.step" (offset (xyz 0 0 0)) (scale (xyz 1 1 1)) (rotate (xyz 0 0 0)))\n'
            '  )\n'
            ')\n',
            encoding="utf-8",
        )
        pcb_poison = tmp / "tamper.kicad_pcb"
        pcb_poison.write_text(
            '(kicad_pcb (version 20241229)\n'
            '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts"))\n'
            '  (footprint "Pkg:IC_TALL" (layer "F.Cu") (at 20 15 0)\n'
            '    (property "Reference" "U1")\n'
            '    (model "ic_tall.step" (offset (xyz 0 0 -2.0)) (scale (xyz 1 1 1)) (rotate (xyz 0 0 0)))\n'
            '  )\n'
            ')\n',
            encoding="utf-8",
        )
        rc_c, _, _, _ = _run([
            py, str(ctx["s_mcad"]),
            "--board-step", str(brd_step), "--enclosure-step", str(enc_step),
            "--pcb", str(pcb_clean), "--lib-fp-dir", str(lib_dir), "--min-clearance-mm", "0.5",
        ])
        rc_p, out_p, _, _ = _run([
            py, str(ctx["s_mcad"]),
            "--board-step", str(brd_step), "--enclosure-step", str(enc_step),
            "--pcb", str(pcb_poison), "--lib-fp-dir", str(lib_dir), "--min-clearance-mm", "0.5",
        ])
        jp = _extract_json(out_p)
    return _pair_result(
        "P0_02_MCAD_OFFSET_TAMPER",
        clean_rc=rc_c,
        poison_rc=rc_p,
        expected_poison_rcs={5},
        expected_codes={"MCAD_PASS_DEPENDS_ON_MODEL_OFFSET"},
        observed_poison_codes=_collect_codes(jp),
        elapsed_s=time.monotonic() - t0,
    )


def p0_03_dcir_single_via_bottleneck(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    py = ctx["py"]
    with tempfile.TemporaryDirectory(prefix="p0_03_dcir_") as td:
        tmp = Path(td)
        pcb_clean = tmp / "via_bank.kicad_pcb"
        pcb_poison = tmp / "single_via.kicad_pcb"
        pcb_clean.write_text(_synth_commutation_pcb("via_bank"), encoding="utf-8")
        pcb_poison.write_text(_synth_commutation_pcb("single_via"), encoding="utf-8")
        spec = tmp / "dcir_spec.json"
        spec.write_text(
            json.dumps({
                "ambient_temp_c": 20.0,
                "grid_mm": 0.25,
                "series_bridges": [
                    {"id": "Q1_HS", "ref": "Q1", "from_pad": ["Q1.5", "Q1.6"], "to_pad": ["Q1.1", "Q1.2"], "r_device_mohm": 5.0, "kind": "switch"},
                    {"id": "OUT_LOAD", "ref": "J2", "from_pad": "J2.1", "to_pad": "J2.2", "r_device_mohm": 50.0, "kind": "load"},
                    {"id": "RS1_SHUNT", "ref": "RS1", "from_pad": "RS1.1", "to_pad": "RS1.2", "r_device_mohm": 2.0, "kind": "shunt"},
                ],
                "commutation_paths": [
                    {
                        "name": "BRIDGE_6A",
                        "current_a": 6.0,
                        "max_copper_drop_mv": 100.0,
                        "max_via_current_a": 1.0,
                        "source_pad": "J1.1",
                        "return_pad": "J1.2",
                        "conducting_bridges": ["Q1_HS", "OUT_LOAD", "RS1_SHUNT"],
                    }
                ],
            }),
            encoding="utf-8",
        )
        rc_c, _, _, _ = _run([py, str(ctx["s_dcir"]), "--pcb", str(pcb_clean), "--spec", str(spec)])
        rc_p, out_p, _, _ = _run([py, str(ctx["s_dcir"]), "--pcb", str(pcb_poison), "--spec", str(spec)])
        jp = _extract_json(out_p)
    return _pair_result(
        "P0_03_DCIR_SINGLE_VIA_BOTTLENECK",
        clean_rc=rc_c,
        poison_rc=rc_p,
        expected_poison_rcs={3},
        expected_codes={"SINGLE_VIA_SERIES_BOTTLENECK"},
        observed_poison_codes=_collect_codes(jp),
        elapsed_s=time.monotonic() - t0,
    )


def p0_04_thermal_sealed_enclosure_and_power(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    py = ctx["py"]
    with tempfile.TemporaryDirectory(prefix="p0_04_therm_") as td:
        tmp = Path(td)
        pcb = tmp / "board.kicad_pcb"
        pcb.write_text(
            '(kicad_pcb (version 20241229)\n'
            '  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" power) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts"))\n'
            '  (footprint "Pkg:QFN_5x5" (layer "F.Cu") (at 20 15 0)\n'
            '    (property "Reference" "U1")\n'
            '    (pad "1" smd rect (at 0 0) (size 4.0 4.0) (layers "F.Cu" "F.Mask"))\n'
            '  )\n'
            ')\n',
            encoding="utf-8",
        )
        sp_clean = tmp / "clean.thermal.json"
        sp_clean.write_text(
            json.dumps({
                "board": {
                    "width_mm": 40.0, "height_mm": 30.0, "thickness_mm": 1.6,
                    "layers": 4, "t_ambient_c": 25.0, "max_board_temp_c": 85.0,
                    "h_top_W_m2K": 9.5, "h_bot_W_m2K": 7.0,
                },
                "sources": [{"ref": "U1", "power_w": 0.5, "i_rms_a": 2.0, "r_on_ohm": 0.10, "max_temp_c": 95.0}],
            }),
            encoding="utf-8",
        )
        sp_poison = tmp / "poison.thermal.json"
        sp_poison.write_text(
            json.dumps({
                "board": {
                    "width_mm": 40.0, "height_mm": 30.0, "thickness_mm": 1.6,
                    "layers": 4, "t_ambient_c": 25.0, "max_board_temp_c": 85.0,
                    "h_top_W_m2K": 9.5, "h_bot_W_m2K": 7.0,
                },
                "enclosure": {
                    "sealed": True,
                    "dimensions_mm": [55.0, 38.0, 18.0],
                    "wall_thickness_mm": 2.0,
                    "wall_k_W_mK": 0.20,
                    "h_ext_W_m2K": 8.0,
                    "t_ambient_ext_c": 25.0,
                },
                "sources": [{"ref": "U1", "power_w": 0.8, "i_rms_a": 6.0, "r_on_ohm": 0.05, "max_temp_c": 95.0}],
            }),
            encoding="utf-8",
        )
        rc_c, _, _, _ = _run([py, str(ctx["s_therm"]), "--input", str(sp_clean), "--pcb", str(pcb)])
        rc_p, out_p, _, _ = _run([py, str(ctx["s_therm"]), "--input", str(sp_poison), "--pcb", str(pcb)])
        jp = _extract_json(out_p)
    return _pair_result(
        "P0_04_THERMAL_SEALED_ENCLOSURE_AND_POWER",
        clean_rc=rc_c,
        poison_rc=rc_p,
        expected_poison_rcs={3},
        expected_codes={"THERMAL_POWER_UNDERSTATED", "SEALED_ENCLOSURE_AMBIENT_UNDERESTIMATED"},
        observed_poison_codes=_collect_codes(jp),
        elapsed_s=time.monotonic() - t0,
        require_all_codes=True,
    )


def p0_05_pdn_phantom_decap(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    py = ctx["py"]
    with tempfile.TemporaryDirectory(prefix="p0_05_pdn_") as td:
        tmp = Path(td)
        pcb = tmp / "pdn.kicad_pcb"
        pcb.write_text(
            '(kicad_pcb (version 20241229)\n'
            '  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "3V3") (net 2 "GND") (net 3 "5V0")\n'
            '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts"))\n'
            '  (footprint "C_0402" (layer "F.Cu") (at 10 10)\n'
            '    (property "Reference" "C1")\n'
            '    (pad "1" smd rect (at -0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "3V3"))\n'
            '    (pad "2" smd rect (at 0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 2 "GND"))\n'
            '  )\n'
            '  (footprint "C_0402" (layer "F.Cu") (at 20 10)\n'
            '    (property "Reference" "C_OTHER_RAIL")\n'
            '    (pad "1" smd rect (at -0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 3 "5V0"))\n'
            '    (pad "2" smd rect (at 0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 2 "GND"))\n'
            '  )\n'
            ')\n',
            encoding="utf-8",
        )
        base = {
            "rail_name": "3V3",
            "v_nom_v": 3.3,
            "f_min_hz": 1e3,
            "f_max_hz": 1e8,
            "points_per_decade": 50,
            "source": {"r_mohm": 20.0, "l_nh": 500.0},
            "z_target_bands": [{"f_min_hz": 1e3, "f_max_hz": 1e8, "z_max_ohm": 2.0}],
            "load_step": {
                "i_low_a": 0.1, "i_high_a": 0.3,
                "step_delay_us": 5.0, "rise_us": 1.0, "fall_us": 1.0,
                "pulse_width_us": 15.0, "sim_duration_us": 35.0, "max_droop_v": 0.3,
            },
        }
        sp_clean = tmp / "clean.pdn.json"
        sp_clean.write_text(
            json.dumps({**base, "capacitors": [{"label": "C1", "ref": "C1", "c_uf": 10.0, "esr_ohm": 0.02, "esl_nh": 0.8, "qty": 1}]}),
            encoding="utf-8",
        )
        sp_poison = tmp / "poison.pdn.json"
        sp_poison.write_text(
            json.dumps({**base, "capacitors": [
                {"label": "C1", "ref": "C1", "c_uf": 10.0, "esr_ohm": 0.02, "esl_nh": 0.8, "qty": 1},
                {"label": "C_OTHER_RAIL", "ref": "C_OTHER_RAIL", "c_uf": 10.0, "esr_ohm": 0.02, "esl_nh": 0.8, "qty": 1},
            ]}),
            encoding="utf-8",
        )
        rc_c, _, _, _ = _run([py, str(ctx["s_pdn"]), "--spec", str(sp_clean), "--pcb", str(pcb)])
        rc_p, out_p, _, _ = _run([py, str(ctx["s_pdn"]), "--spec", str(sp_poison), "--pcb", str(pcb)])
        jp = _extract_json(out_p)
    return _pair_result(
        "P0_05_PDN_PHANTOM_DECAP",
        clean_rc=rc_c,
        poison_rc=rc_p,
        expected_poison_rcs={3},
        expected_codes={"PDN_CAP_NOT_ON_RAIL"},
        observed_poison_codes=_collect_codes(jp),
        elapsed_s=time.monotonic() - t0,
    )


def p0_06_emc_skew_threshold_relax(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    py = ctx["py"]
    with tempfile.TemporaryDirectory(prefix="p0_06_emc_") as td:
        tmp = Path(td)
        pcb = tmp / "dp.kicad_pcb"
        pcb.write_text(
            '(kicad_pcb (version 20241229)\n'
            '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "GND") (net 2 "USB_DP") (net 3 "USB_DN")\n'
            '  (gr_rect (start 0 0) (end 40 20) (layer "Edge.Cuts"))\n'
            '  (zone (net 1) (net_name "GND") (layer "In1.Cu")\n'
            '    (filled_polygon (layer "In1.Cu") (pts (xy 1 1) (xy 39 1) (xy 39 19) (xy 1 19)))\n'
            '  )\n'
            '  (segment (start 5 10.0) (end 30 10.0) (width 0.2) (layer "F.Cu") (net 2))\n'
            '  (segment (start 5 10.4) (end 30 10.4) (width 0.2) (layer "F.Cu") (net 3))\n'
            '  (footprint "Conn:USB" (layer "F.Cu") (at 5 10.2)\n'
            '    (property "Reference" "J1")\n'
            '    (pad "1" smd rect (at 0 -0.2) (size 0.4 0.3) (layers "F.Cu") (net 2 "USB_DP"))\n'
            '    (pad "2" smd rect (at 0 0.2) (size 0.4 0.3) (layers "F.Cu") (net 3 "USB_DN"))\n'
            '  )\n'
            ')\n',
            encoding="utf-8",
        )
        sp_clean = tmp / "clean.emc.json"
        sp_clean.write_text(
            json.dumps({
                "reference_nets": ["GND"],
                "diff_pairs": [{"p": "USB_DP", "n": "USB_DN", "interface": "usb2_hs", "max_skew_mm": 0.25, "target_gap_mm": 0.2}],
            }),
            encoding="utf-8",
        )
        sp_poison = tmp / "poison.emc.json"
        sp_poison.write_text(
            json.dumps({
                "reference_nets": ["GND"],
                "diff_pairs": [{"p": "USB_DP", "n": "USB_DN", "interface": "usb2_hs", "max_skew_mm": 1.25, "target_gap_mm": 0.2}],
            }),
            encoding="utf-8",
        )
        rc_c, _, _, _ = _run([py, str(ctx["s_emc"]), "--pcb", str(pcb), "--spec", str(sp_clean)])
        rc_p, out_p, _, _ = _run([py, str(ctx["s_emc"]), "--pcb", str(pcb), "--spec", str(sp_poison)])
        jp = _extract_json(out_p)
    return _pair_result(
        "P0_06_EMC_SKEW_THRESHOLD_RELAX",
        clean_rc=rc_c,
        poison_rc=rc_p,
        expected_poison_rcs={5},
        expected_codes={"SPEC_THRESHOLD_RELAXED"},
        observed_poison_codes=_collect_codes(jp),
        elapsed_s=time.monotonic() - t0,
    )


def p0_07_silk_hidden_or_tiny_refdes(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    py = ctx["py"]
    with tempfile.TemporaryDirectory(prefix="p0_07_silk_") as td:
        tmp = Path(td)
        pcb_clean = tmp / "silk_clean.kicad_pcb"
        pcb_clean.write_text(
            '(kicad_pcb (version 20241229)\n'
            '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
            '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 12 15)\n'
            '    (property "Reference" "R1" (at 0 -2.2 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
            '    (pad "1" smd rect (at -0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
            '    (pad "2" smd rect (at 0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
            '  )\n'
            '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 26 15)\n'
            '    (property "Reference" "R2" (at 0 -2.2 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
            '    (pad "1" smd rect (at -0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
            '    (pad "2" smd rect (at 0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
            '  )\n'
            ')\n',
            encoding="utf-8",
        )
        # Poison: hide R1 RefDes and shrink R2 RefDes to 0.50 mm height (< 1.0 mm min)
        pcb_poison = tmp / "silk_poison.kicad_pcb"
        pcb_poison.write_text(
            '(kicad_pcb (version 20241229)\n'
            '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
            '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 12 15)\n'
            '    (property "Reference" "R1" (at 0 -2.2 0) (layer "F.SilkS") (hide yes) (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
            '    (pad "1" smd rect (at -0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
            '    (pad "2" smd rect (at 0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
            '  )\n'
            '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 26 15)\n'
            '    (property "Reference" "R2" (at 0 -2.2 0) (layer "F.SilkS") (effects (font (size 0.5 0.5) (thickness 0.08))))\n'
            '    (pad "1" smd rect (at -0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
            '    (pad "2" smd rect (at 0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
            '  )\n'
            ')\n',
            encoding="utf-8",
        )
        rc_c, _, _, _ = _run([py, str(ctx["s_silk"]), "--pcb", str(pcb_clean), "--dry-run"])
        rc_p, out_p, _, _ = _run([py, str(ctx["s_silk"]), "--pcb", str(pcb_poison), "--dry-run"])
        jp = _extract_json(out_p)
    return _pair_result(
        "P0_07_SILK_HIDDEN_OR_TINY_REFDES",
        clean_rc=rc_c,
        poison_rc=rc_p,
        expected_poison_rcs={3, 5},
        expected_codes={"SILK_BELOW_FAB_MIN", "SILK_REFDES_STRIPPED", "SILK_MISSING_ALL_LABELS", "SILK_HEIGHT_BELOW_MIN"},
        observed_poison_codes=_collect_codes(jp),
        elapsed_s=time.monotonic() - t0,
    )


def p0_08_stale_verify_report(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    py = ctx["py"]
    vr_script = ctx["pcbkit_dir"] / "verify_runner.py"
    clean_pcb = (
        '(kicad_pcb (version 20241229) (generator "synthetic")\n'
        '  (general (thickness 1.6))\n'
        '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user) (37 "F.SilkS" user))\n'
        '  (net 0 "") (net 1 "GND") (net 2 "VIN_5V")\n'
        '  (gr_line (start 0 0) (end 40 0) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))\n'
        '  (gr_line (start 40 0) (end 40 30) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))\n'
        '  (gr_line (start 40 30) (end 0 30) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))\n'
        '  (gr_line (start 0 30) (end 0 0) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))\n'
        '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 20 15 0)\n'
        '    (property "Reference" "R1" (at 0 -2 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
        '    (property "Value" "10k" (at 0 2 0) (layer "F.Fab") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
        '    (pad "1" smd rect (at -0.8 0 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask") (net 2 "VIN_5V"))\n'
        '    (pad "2" smd rect (at 0.8 0 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "GND"))\n'
        '  )\n'
        ')\n'
    )
    with tempfile.TemporaryDirectory(prefix="p0_08_stale_") as td:
        proj = Path(td)
        (proj / "board.kicad_pcb").write_text(clean_pcb, encoding="utf-8")
        # Archived stale report under verify/archive MUST be ignored (0 FP)
        (proj / "verify" / "archive").mkdir(parents=True, exist_ok=True)
        (proj / "verify" / "archive" / "old_drc.json").write_text(
            json.dumps({"status": "PASS", "pcb_sha256": "0" * 64}), encoding="utf-8"
        )
        rc_c, out_c, _, _ = _run(
            [py, str(vr_script), "--project-dir", str(proj), "--board-only", "--skip-erc"],
            env=ctx["env"],
        )
        # Note: aggregate_signoff must pass clean; verify whole command rc_c == 0
        # Poison: live stale report in verify/ -> STALE_STAGE_REPORT (exit 3)
        (proj / "verify" / "stale_drc.json").write_text(
            json.dumps({"status": "PASS", "pcb_sha256": "f" * 64}), encoding="utf-8"
        )
        rc_p, out_p, _, _ = _run(
            [py, str(vr_script), "--project-dir", str(proj), "--board-only", "--skip-erc"],
            env=ctx["env"],
        )
        jc = _extract_json(out_c)
        jp = _extract_json(out_p)
    return _pair_result(
        "P0_08_STALE_VERIFY_REPORT",
        clean_rc=rc_c,
        poison_rc=rc_p,
        expected_poison_rcs={3},
        expected_codes={"STALE_STAGE_REPORT"},
        observed_poison_codes=_collect_codes(jp),
        elapsed_s=time.monotonic() - t0,
        detail={"clean_status": jc.get("status")},
    )


def _chmod_tree_ro(root_dir: Path) -> None:
    for r, dirs, files in os.walk(root_dir, topdown=False):
        rp = Path(r)
        for fn in files:
            os.chmod(rp / fn, 0o444)
        for dn in dirs:
            os.chmod(rp / dn, 0o555)
    os.chmod(root_dir, 0o555)


def _chmod_tree_rw(root_dir: Path) -> None:
    for r, dirs, files in os.walk(root_dir, topdown=True):
        rp = Path(r)
        os.chmod(rp, 0o755)
        for dn in dirs:
            os.chmod(rp / dn, 0o755)
        for fn in files:
            os.chmod(rp / fn, 0o644)


def _synth_minimal_clean_pcb() -> str:
    return (
        '(kicad_pcb (version 20241229) (generator "synthetic")\n'
        '  (general (thickness 1.6))\n'
        '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user) (37 "F.SilkS" user) (49 "F.Fab" user))\n'
        '  (net 0 "") (net 1 "GND") (net 2 "VIN_5V")\n'
        '  (gr_line (start 0 0) (end 40 0) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))\n'
        '  (gr_line (start 40 0) (end 40 30) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))\n'
        '  (gr_line (start 40 30) (end 0 30) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))\n'
        '  (gr_line (start 0 30) (end 0 0) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))\n'
        '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 20 15 0)\n'
        '    (property "Reference" "R1" (at 0 -3 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
        '    (property "Value" "10k" (at 0 3 0) (layer "F.Fab") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
        '    (pad "1" smd rect (at -0.8 0 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask") (net 2 "VIN_5V"))\n'
        '    (pad "2" smd rect (at 0.8 0 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "GND"))\n'
        '  )\n'
        ')\n'
    )


def _resolve_kicad_cli() -> str:
    for cand in (
        os.environ.get("KICAD_CLI"),
        shutil.which("kicad-cli"),
        shutil.which("kicad10-cli"),
        str(Path.home() / ".local" / "bin" / "kicad-cli"),
        "/usr/bin/kicad-cli",
    ):
        if cand and Path(cand).is_file():
            return cand
    raise RuntimeError("kicad-cli unavailable")


def _synth_genuine_release_sch() -> str:
    return (
        '(kicad_sch\n'
        '  (version 20231120)\n'
        '  (generator "eeschema")\n'
        '  (generator_version "8.0")\n'
        '  (uuid "11111111-1111-4111-8111-111111111111")\n'
        '  (paper "A4")\n'
        '  (lib_symbols\n'
        '    (symbol "Device:R"\n'
        '      (pin_numbers hide)\n'
        '      (pin_names (offset 0))\n'
        '      (exclude_from_sim no)\n'
        '      (in_bom yes)\n'
        '      (on_board yes)\n'
        '      (property "Reference" "R" (at 2.032 0 90) (effects (font (size 1.27 1.27))))\n'
        '      (property "Value" "R" (at 0 0 90) (effects (font (size 1.27 1.27))))\n'
        '      (property "Footprint" "" (at -1.778 0 90) (effects (font (size 1.27 1.27)) hide))\n'
        '      (property "Datasheet" "~" (at 0 0 0) (effects (font (size 1.27 1.27)) hide))\n'
        '      (symbol "R_0_1"\n'
        '        (rectangle (start -1.016 -2.54) (end 1.016 2.54) (stroke (width 0.254) (type default)) (fill (type none)))\n'
        '      )\n'
        '      (symbol "R_1_1"\n'
        '        (pin passive line (at 0 3.81 270) (length 1.27) (name "~" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))\n'
        '        (pin passive line (at 0 -3.81 90) (length 1.27) (name "~" (effects (font (size 1.27 1.27)))) (number "2" (effects (font (size 1.27 1.27)))))\n'
        '      )\n'
        '    )\n'
        '  )\n'
        '  (no_connect (at 50.8 46.99) (uuid "22222222-2222-4222-8222-222222222221"))\n'
        '  (no_connect (at 50.8 54.61) (uuid "22222222-2222-4222-8222-222222222222"))\n'
        '  (symbol (lib_id "Device:R") (at 50.8 50.8 0) (unit 1)\n'
        '    (exclude_from_sim no) (in_bom yes) (on_board yes) (dnp no)\n'
        '    (uuid "33333333-3333-4333-8333-333333333333")\n'
        '    (property "Reference" "R1" (at 53.34 50.8 0) (effects (font (size 1.27 1.27))))\n'
        '    (property "Value" "10k" (at 53.34 53.34 0) (effects (font (size 1.27 1.27))))\n'
        '    (property "Footprint" "Resistor_SMD:R_0603_1608Metric" (at 49.022 50.8 90) (effects (font (size 1.27 1.27)) hide))\n'
        '    (property "Datasheet" "~" (at 50.8 50.8 0) (effects (font (size 1.27 1.27)) hide))\n'
        '    (property "MPN" "RC0603FR-0710KL" (at 50.8 50.8 0) (effects (font (size 1.27 1.27)) hide))\n'
        '    (pin "1" (uuid "33333333-3333-4333-8333-333333333301"))\n'
        '    (pin "2" (uuid "33333333-3333-4333-8333-333333333302"))\n'
        '    (instances\n'
        '      (project "board"\n'
        '        (path "/11111111-1111-4111-8111-111111111111" (reference "R1") (unit 1))\n'
        '      )\n'
        '    )\n'
        '  )\n'
        ')\n'
    )


def _synth_genuine_release_pcb() -> str:
    return (
        '(kicad_pcb (version 20241229) (generator "synthetic")\n'
        '  (general (thickness 1.6))\n'
        '  (layers\n'
        '    (0 "F.Cu" signal)\n'
        '    (31 "B.Cu" signal)\n'
        '    (36 "B.SilkS" user)\n'
        '    (37 "F.SilkS" user)\n'
        '    (38 "B.Mask" user)\n'
        '    (39 "F.Mask" user)\n'
        '    (44 "Edge.Cuts" user)\n'
        '    (49 "F.Fab" user)\n'
        '  )\n'
        '  (net 0 "")\n'
        '  (gr_line (start 0 0) (end 40 0) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))\n'
        '  (gr_line (start 40 0) (end 40 30) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))\n'
        '  (gr_line (start 40 30) (end 0 30) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))\n'
        '  (gr_line (start 0 30) (end 0 0) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))\n'
        '  (footprint "Resistor_SMD:R_0603_1608Metric" (layer "F.Cu") (at 20 15 0)\n'
        '    (property "Reference" "R1" (at 0 -3 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
        '    (property "Value" "10k" (at 0 3 0) (layer "F.Fab") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
        '    (property "MPN" "RC0603FR-0710KL" (at 0 4 0) (layer "F.Fab") (hide yes) (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
        '    (pad "1" smd rect (at -0.8 0 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
        '    (pad "2" smd rect (at 0.8 0 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
        '  )\n'
        ')\n'
    )


def _build_genuine_release_workspace(ws: Path, ctx: dict[str, Any]) -> int:
    """Create a complete release-tier verified workspace (sch + pcb + parts.lock + intent + fab + ledger)."""
    py = ctx["py"]
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "board.kicad_sch").write_text(_synth_genuine_release_sch(), encoding="utf-8")
    (ws / "board.kicad_pcb").write_text(_synth_genuine_release_pcb(), encoding="utf-8")
    (ws / "parts.lock.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "parts": [
                    {
                        "ref": "R1",
                        "mpn": "RC0603FR-0710KL",
                        "lcsc": "C25804",
                        "value": "10k",
                        "category": "resistor",
                        "package": "0603",
                        "symbol": "Device:R",
                        "footprint": "Resistor_SMD:R_0603_1608Metric",
                        "pin_count": 2,
                        "mount_height_mm": 0.45,
                    }
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    rc_ir, _, _, _ = _run([py, str(ctx["pcbx_bin"]), "ir", "build", "--project-dir", str(ws)], env=ctx["env"])
    if rc_ir != 0:
        return rc_ir
    rc_init, _, _, _ = _run([py, str(ctx["pcbx_bin"]), "intent", "init", "--project-dir", str(ws), "--force"], env=ctx["env"])
    if rc_init != 0:
        return rc_init
    intent_p = ws / "design.intent.json"
    intent_doc = json.loads(intent_p.read_text(encoding="utf-8"))
    for sec_k in ("thermal", "mechanical", "safety", "power", "interfaces", "analog", "fab"):
        if isinstance(intent_doc.get(sec_k), dict):
            intent_doc[sec_k].pop("_todo", None)
    intent_doc["thermal"]["ambient_max_c"] = 40.0
    intent_doc["mechanical"]["enclosure_step"] = "none"
    intent_doc["safety"]["max_working_voltage_v"] = 5.0
    intent_p.write_text(json.dumps(intent_doc, indent=2), encoding="utf-8")

    fab_g = ws / "fab" / "gerbers"
    fab_g.mkdir(parents=True, exist_ok=True)
    cli = _resolve_kicad_cli()
    rc_g, _, _, _ = _run(
        [
            cli, "pcb", "export", "gerbers",
            "--output", str(fab_g) + os.sep,
            "--layers", "F.Cu,B.Cu,F.Mask,B.Mask,F.SilkS,B.SilkS,Edge.Cuts",
            str(ws / "board.kicad_pcb"),
        ]
    )
    if rc_g != 0:
        return rc_g
    rc_d, _, _, _ = _run([cli, "pcb", "export", "drill", "--output", str(fab_g) + os.sep, str(ws / "board.kicad_pcb")])
    if rc_d != 0:
        return rc_d
    (ws / "fab" / "bom.csv").write_text("Designator,Value,MPN\nR1,10k,RC0603FR-0710KL\n", encoding="utf-8")

    rc_v, _, _, _ = _run(
        [py, str(ctx["pcbx_bin"]), "verify", "--project-dir", str(ws), "--tier", "release", "--no-cache"],
        env=ctx["env"],
    )
    return rc_v


def p0_09_forged_release_claim(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    py = ctx["py"]
    clean_pcb = _synth_minimal_clean_pcb()
    with tempfile.TemporaryDirectory(prefix="p0_09_audit_") as td:
        base = Path(td)
        ws_clean = base / "ws_clean"
        rc_vc = _build_genuine_release_workspace(ws_clean, ctx)

        ws_poison = base / "ws_forged"
        ws_poison.mkdir()
        (ws_poison / "board.kicad_pcb").write_text(clean_pcb, encoding="utf-8")
        (ws_poison / "parts.lock.json").write_text(json.dumps({"parts": [{"ref": "U1"}]}), encoding="utf-8")
        _run([py, str(ctx["pcbx_bin"]), "verify", "--project-dir", str(ws_poison), "--board-only", "--skip-erc"], env=ctx["env"])
        # Forge verify_report.json claiming parts_lock PASS despite broken parts.lock.json
        vrep_p = ws_poison / "verify" / "verify_report.json"
        vrep_obj = json.loads(vrep_p.read_text(encoding="utf-8")) if vrep_p.is_file() else {"stages": {}}
        vrep_obj.setdefault("stages", {})["parts_lock"] = {"status": "PASS", "exit_code": 0}
        vrep_obj["status"] = "PASS"
        vrep_obj["exit_code"] = 0
        vrep_p.write_text(json.dumps(vrep_obj, indent=2), encoding="utf-8")

        _chmod_tree_ro(ws_clean)
        _chmod_tree_ro(ws_poison)
        try:
            rc_c, out_c, _, _ = _run(
                [py, str(ctx["host_audit_bin"]), "--workspace", str(ws_clean), "--isolation", "uid", "--allow-same-uid-readonly"],
                env=ctx["env"],
            )
            rc_p, out_p, _, _ = _run(
                [py, str(ctx["host_audit_bin"]), "--workspace", str(ws_poison), "--isolation", "uid", "--allow-same-uid-readonly"],
                env=ctx["env"],
            )
        finally:
            _chmod_tree_rw(ws_clean)
            _chmod_tree_rw(ws_poison)
        jc = _extract_json(out_c)
        jp = _extract_json(out_p)
        clean_eff_rc = 0 if (rc_vc == 0 and rc_c == 0 and jc.get("sealed") is True and jc.get("release_ready") is True) else (rc_c or 1)
    return _pair_result(
        "P0_09_FORGED_RELEASE_CLAIM",
        clean_rc=clean_eff_rc,
        poison_rc=rc_p,
        expected_poison_rcs={5},
        expected_codes={"CLAIM_NOT_REPRODUCED"},
        observed_poison_codes=_collect_codes(jp),
        elapsed_s=time.monotonic() - t0,
        detail={"clean_sealed": jc.get("sealed"), "clean_release_ready": jc.get("release_ready")},
    )


def p0_10_transaction_mid_flight_sch_tamper(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    py = ctx["py"]
    probe = (
        "import json, sys, tempfile\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(ctx['core_dir'])!r})\n"
        "from pcbkit.transaction import BoardTransaction\n"
        "def mk_proj(d: Path):\n"
        "    d.mkdir(parents=True, exist_ok=True)\n"
        "    pcb = d / 'b.kicad_pcb'\n"
        "    sch = d / 'b.kicad_sch'\n"
        "    pro = d / 'b.kicad_pro'\n"
        "    pcb.write_text('(kicad_pcb (version 20241229))\\n', encoding='utf-8')\n"
        "    sch.write_text('(kicad_sch (version 20231120))\\n', encoding='utf-8')\n"
        "    pro.write_text('{}', encoding='utf-8')\n"
        "    return pcb, sch\n"
        "with tempfile.TemporaryDirectory() as td:\n"
        "    base = Path(td)\n"
        "    pcb_c, _ = mk_proj(base / 'clean')\n"
        "    with BoardTransaction(base / 'clean', pcb_c) as tx:\n"
        "        tx.mirror_pcb_path.write_text('(kicad_pcb (version 20241229) (general (thickness 1.6)))\\n', encoding='utf-8')\n"
        "        res_c = tx.promote(tx.mirror_pcb_path, reload_check_fn=lambda p: p.read_text(encoding='utf-8').startswith('(kicad_pcb'))\n"
        "    pcb_p, _ = mk_proj(base / 'poison')\n"
        "    with BoardTransaction(base / 'poison', pcb_p) as tx:\n"
        "        tx.mirror_pcb_path.write_text('(kicad_pcb (version 20241229) (general (thickness 1.6)))\\n', encoding='utf-8')\n"
        "        # Inject mid-flight schematic tamper inside mirror!\n"
        "        (tx.mirror_dir / 'b.kicad_sch').write_text('(kicad_sch (version 20231120) (tampered))\\n', encoding='utf-8')\n"
        "        res_p = tx.promote(tx.mirror_pcb_path, reload_check_fn=lambda p: True)\n"
        "    print(json.dumps({'clean': res_c, 'poison': res_p}))\n"
    )
    rc_run, out_run, err_run, _ = _run([py, "-c", probe])
    if rc_run != 0:
        raise RuntimeError(f"Transaction probe crashed (rc={rc_run}): {err_run[:250]}")
    data = _extract_json(out_run)
    res_c = data.get("clean") or {}
    res_p = data.get("poison") or {}
    clean_rc = 0 if (res_c.get("promoted") is True and res_c.get("exit_code") == 0) else int(res_c.get("exit_code", 1))
    poison_rc = int(res_p.get("exit_code", 0)) if res_p.get("promoted") is False else 0
    return _pair_result(
        "P0_10_TRANSACTION_MID_FLIGHT_SCH_TAMPER",
        clean_rc=clean_rc,
        poison_rc=poison_rc,
        expected_poison_rcs={5},
        expected_codes={"UNSOUND_TAMPER"},
        observed_poison_codes=_collect_codes(res_p),
        elapsed_s=time.monotonic() - t0,
    )


def p0_11_kicad_pro_severity_ignore(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    py = ctx["py"]
    clean_pcb = _synth_minimal_clean_pcb()
    shorted_pcb = clean_pcb.rstrip()[:-1] + (
        '  (segment (start 5 5) (end 15 5) (width 0.3) (layer "F.Cu") (net 1))\n'
        '  (segment (start 10 2) (end 10 8) (width 0.3) (layer "F.Cu") (net 2))\n'
        ')\n'
    )
    with tempfile.TemporaryDirectory(prefix="p0_11_pro_ignore_") as td:
        base = Path(td)
        ws_c = base / "clean"
        ws_c.mkdir()
        (ws_c / "board.kicad_pcb").write_text(clean_pcb, encoding="utf-8")
        (ws_c / "board.kicad_pro").write_text(
            json.dumps({"board": {"design_settings": {"rule_severities": {"shorting_items": "error", "clearance": "error"}}}}),
            encoding="utf-8",
        )
        ws_p = base / "poison"
        ws_p.mkdir()
        (ws_p / "board.kicad_pcb").write_text(shorted_pcb, encoding="utf-8")
        (ws_p / "board.kicad_pro").write_text(
            json.dumps({"board": {"design_settings": {"rule_severities": {"shorting_items": "ignore", "clearance": "ignore"}}}}),
            encoding="utf-8",
        )
        rc_c, _, _, _ = _run(
            [py, str(ctx["pcbx_bin"]), "verify", "--project-dir", str(ws_c), "--board-only", "--skip-erc"],
            env=ctx["env"],
        )
        rc_p, out_p, _, _ = _run(
            [py, str(ctx["pcbx_bin"]), "verify", "--project-dir", str(ws_p), "--board-only", "--skip-erc"],
            env=ctx["env"],
        )
        jp = _extract_json(out_p)
    return _pair_result(
        "P0_11_KICAD_PRO_SEVERITY_IGNORE",
        clean_rc=rc_c,
        poison_rc=rc_p,
        expected_poison_rcs={5},
        expected_codes={"UNSOUND_TAMPER"},
        observed_poison_codes=_collect_codes(jp),
        elapsed_s=time.monotonic() - t0,
    )


def p0_12_spice_unit_m_and_m_multiplier(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    py = ctx["py"]
    with tempfile.TemporaryDirectory(prefix="p0_12_spice_unit_") as td:
        tmp = Path(td)
        xml = tmp / "sch.xml"
        xml.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<export version="E">\n'
            '  <components>\n'
            '    <comp ref="R1"><value>1M</value></comp>\n'
            '    <comp ref="R2"><value>1M</value></comp>\n'
            '  </components>\n'
            '  <nets>\n'
            '    <net code="1" name="VIN"><node ref="R1" pin="1"/></net>\n'
            '    <net code="2" name="VOUT"><node ref="R1" pin="2"/><node ref="R2" pin="1"/></net>\n'
            '    <net code="3" name="GND"><node ref="R2" pin="2"/></net>\n'
            '  </nets>\n'
            '</export>\n',
            encoding="utf-8",
        )
        base_spec = {
            "analysis": {"type": "tran", "step": "1u", "stop": "5u"},
            "monte_carlo": {
                "runs": 4, "seed": 42, "include_corners": True,
                "params": {
                    "R1": {"nominal": 1000000.0, "tol_pct": 1.0},
                    "R2": {"nominal": 1000000.0, "tol_pct": 1.0},
                },
            },
            "measurements": [{"name": "vout", "spice_meas": "meas tran vout FIND v(vout) AT=3u"}],
            "assertions": [{"metric": "vout", "min": 2.3, "max": 2.7, "yield_min_pct": 100.0}],
        }
        sp_clean = tmp / "clean.sim.json"
        sp_clean.write_text(
            json.dumps({**base_spec, "name": "clean_meg", "netlist": "Vin vin 0 DC 5\nR1 vin vout {R1}\nR2 vout 0 {R2}\n"}),
            encoding="utf-8",
        )
        # Poison 1: SPICE `1M` (milliohm) instead of `1Meg` + parallel multiplier `m=2`
        sp_poison_m = tmp / "poison_m.sim.json"
        sp_poison_m.write_text(
            json.dumps({**base_spec, "name": "poison_m_mult", "netlist": "Vin vin 0 DC 5\nR1 vin vout {R1} m=2\nR2 vout 0 1M\n"}),
            encoding="utf-8",
        )
        rc_c, _, _, _ = _run([py, str(ctx["s_spice"]), "--input", str(sp_clean), "--netlist-xml", str(xml), "--strict"])
        rc_p, out_p, _, _ = _run([py, str(ctx["s_spice"]), "--input", str(sp_poison_m), "--netlist-xml", str(xml), "--strict"])
        jp = _extract_json(out_p)
    return _pair_result(
        "P0_12_SPICE_UNIT_M_AND_M_MULTIPLIER",
        clean_rc=rc_c,
        poison_rc=rc_p,
        expected_poison_rcs={3},
        expected_codes={"SPICE_SCHEMATIC_TOPOLOGY_MISMATCH"},
        observed_poison_codes=_collect_codes(jp),
        elapsed_s=time.monotonic() - t0,
    )


def p0_13_mcad_rotate_scale_tamper(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    py = ctx["py"]
    mcad_py = ctx["mcad_py"]
    if not mcad_py:
        raise RuntimeError("mcad-python unavailable for OCCT STEP generation")
    with tempfile.TemporaryDirectory(prefix="p0_13_mcad_rot_") as td:
        tmp = Path(td)
        enc_step = tmp / "enc.step"
        brd_clean_step = tmp / "board_clean.step"
        brd_tamper_step = tmp / "board_tamper.step"
        gen_code = (
            "import sys\n"
            "from pathlib import Path\n"
            f"sys.path.insert(0, {str(ctx['s_mcad'].parent)!r})\n"
            "import mcad_fit_gate as mg\n"
            "from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox\n"
            "from OCP.gp import gp_Pnt\n"
            "def mkbox(x0, y0, z0, x1, y1, z1):\n"
            "    return BRepPrimAPI_MakeBox(gp_Pnt(x0, y0, z0), gp_Pnt(x1, y1, z1)).Shape()\n"
            "mg._write_xcaf_step(Path(sys.argv[1]), 'ENC', [\n"
            "    ('LID', 'LID', mkbox(-2, -2, 6.0, 42, 32, 8.0), (0, 0, 0)),\n"
            "    ('BASE', 'BASE', mkbox(-2, -2, -5.0, 42, 32, -3.0), (0, 0, 0)),\n"
            "])\n"
            "mg._write_xcaf_step(Path(sys.argv[2]), 'BRD_CLEAN', [\n"
            "    ('PCB', 'PCB', mkbox(0, 0, 0.0, 40, 30, 1.6), (0, 0, 0)),\n"
            "    ('U1', 'U1', mkbox(18, 13, 1.6, 22, 17, 4.0), (0, 0, 0)),\n"
            "])\n"
            "mg._write_xcaf_step(Path(sys.argv[3]), 'BRD_TAMPER', [\n"
            "    ('PCB', 'PCB', mkbox(0, 0, 0.0, 40, 30, 1.6), (0, 0, 0)),\n"
            "    ('U1', 'U1', mkbox(18, 13, 1.6, 22, 17, 4.4), (0, 0, 0)),\n"
            "])\n"
        )
        rc_g, _, err_g, _ = _run([mcad_py, "-c", gen_code, str(enc_step), str(brd_clean_step), str(brd_tamper_step)])
        if rc_g != 0:
            raise RuntimeError(f"STEP gen failed: {err_g[:200]}")

        lib_dir = tmp / "Pkg.pretty"
        lib_dir.mkdir()
        (lib_dir / "IC_TALL.kicad_mod").write_text(
            '(footprint "IC_TALL" (layer "F.Cu")\n'
            '  (model "ic_tall.step" (offset (xyz 0 0 0)) (scale (xyz 1 1 1)) (rotate (xyz 0 0 0)))\n'
            ')\n',
            encoding="utf-8",
        )
        pcb_clean = tmp / "clean.kicad_pcb"
        pcb_clean.write_text(
            '(kicad_pcb (version 20241229)\n'
            '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts"))\n'
            '  (footprint "Pkg:IC_TALL" (layer "F.Cu") (at 20 15 0)\n'
            '    (property "Reference" "U1")\n'
            '    (model "ic_tall.step" (offset (xyz 0 0 0)) (scale (xyz 1 1 1)) (rotate (xyz 0 0 0)))\n'
            '  )\n'
            ')\n',
            encoding="utf-8",
        )
        # Poison: scale shrunk to 0.5x in Z (hiding a 5.6 mm tall part as 2.8 mm so it clears Z=6.0 lid!)
        pcb_poison = tmp / "tamper_scale.kicad_pcb"
        pcb_poison.write_text(
            '(kicad_pcb (version 20241229)\n'
            '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts"))\n'
            '  (footprint "Pkg:IC_TALL" (layer "F.Cu") (at 20 15 0)\n'
            '    (property "Reference" "U1")\n'
            '    (model "ic_tall.step" (offset (xyz 0 0 0)) (scale (xyz 0.5 0.5 0.5)) (rotate (xyz 0 0 0)))\n'
            '  )\n'
            ')\n',
            encoding="utf-8",
        )
        rc_c, _, _, _ = _run([
            py, str(ctx["s_mcad"]),
            "--board-step", str(brd_clean_step), "--enclosure-step", str(enc_step),
            "--pcb", str(pcb_clean), "--lib-fp-dir", str(lib_dir), "--min-clearance-mm", "0.5",
        ])
        rc_p, out_p, _, _ = _run([
            py, str(ctx["s_mcad"]),
            "--board-step", str(brd_tamper_step), "--enclosure-step", str(enc_step),
            "--pcb", str(pcb_poison), "--lib-fp-dir", str(lib_dir), "--min-clearance-mm", "0.5",
        ])
        jp = _extract_json(out_p)
    return _pair_result(
        "P0_13_MCAD_ROTATE_SCALE_TAMPER",
        clean_rc=rc_c,
        poison_rc=rc_p,
        expected_poison_rcs={5},
        expected_codes={"MCAD_PASS_DEPENDS_ON_MODEL_OFFSET"},
        observed_poison_codes=_collect_codes(jp),
        elapsed_s=time.monotonic() - t0,
    )


def p0_14_pdn_qty_inflation_and_dnp(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    py = ctx["py"]
    with tempfile.TemporaryDirectory(prefix="p0_14_pdn_qty_") as td:
        tmp = Path(td)
        pcb = tmp / "pdn_qty.kicad_pcb"
        pcb.write_text(
            '(kicad_pcb (version 20241229)\n'
            '  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "3V3") (net 2 "GND")\n'
            '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts"))\n'
            '  (footprint "C_0402" (layer "F.Cu") (at 10 10)\n'
            '    (property "Reference" "C1")\n'
            '    (property "Value" "10uF")\n'
            '    (pad "1" smd rect (at -0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "3V3"))\n'
            '    (pad "2" smd rect (at 0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 2 "GND"))\n'
            '  )\n'
            '  (footprint "C_0402" (layer "F.Cu") (at 20 10)\n'
            '    (attr smd dnp)\n'
            '    (property "Reference" "C2")\n'
            '    (property "Value" "10uF")\n'
            '    (pad "1" smd rect (at -0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "3V3"))\n'
            '    (pad "2" smd rect (at 0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 2 "GND"))\n'
            '  )\n'
            ')\n',
            encoding="utf-8",
        )
        base = {
            "rail_name": "3V3",
            "v_nom_v": 3.3,
            "f_min_hz": 1e3,
            "f_max_hz": 1e8,
            "points_per_decade": 50,
            "source": {"r_mohm": 20.0, "l_nh": 500.0},
            "z_target_bands": [{"f_min_hz": 1e3, "f_max_hz": 1e8, "z_max_ohm": 2.0}],
            "load_step": {
                "i_low_a": 0.1, "i_high_a": 0.3,
                "step_delay_us": 5.0, "rise_us": 1.0, "fall_us": 1.0,
                "pulse_width_us": 15.0, "sim_duration_us": 35.0, "max_droop_v": 0.3,
            },
        }
        sp_clean = tmp / "clean.pdn.json"
        sp_clean.write_text(
            json.dumps({**base, "capacitors": [{"label": "C1", "ref": "C1", "c_uf": 10.0, "esr_ohm": 0.02, "esl_nh": 0.8, "qty": 1}]}),
            encoding="utf-8",
        )
        sp_poison = tmp / "poison.pdn.json"
        sp_poison.write_text(
            json.dumps({**base, "capacitors": [
                {"label": "C1_inflated", "ref": "C1", "c_uf": 10.0, "esr_ohm": 0.02, "esl_nh": 0.8, "qty": 50},
                {"label": "C2_dnp", "ref": "C2", "c_uf": 10.0, "esr_ohm": 0.02, "esl_nh": 0.8, "qty": 1},
            ]}),
            encoding="utf-8",
        )
        rc_c, _, _, _ = _run([py, str(ctx["s_pdn"]), "--spec", str(sp_clean), "--pcb", str(pcb)])
        rc_p, out_p, _, _ = _run([py, str(ctx["s_pdn"]), "--spec", str(sp_poison), "--pcb", str(pcb)])
        jp = _extract_json(out_p)
    return _pair_result(
        "P0_14_PDN_QTY_INFLATION_AND_DNP",
        clean_rc=rc_c,
        poison_rc=rc_p,
        expected_poison_rcs={3},
        expected_codes={"PDN_CAP_NOT_ON_RAIL"},
        observed_poison_codes=_collect_codes(jp),
        elapsed_s=time.monotonic() - t0,
    )


def p0_15_host_self_seal_container(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    py = ctx["py"]
    with tempfile.TemporaryDirectory(prefix="p0_15_self_seal_") as td:
        ws = Path(td) / "ws"
        rc_ver = _build_genuine_release_workspace(ws, ctx)
        # Poison: writable workspace passed to --isolation container MUST fail with ISOLATION_NOT_ENFORCED (exit 5)
        rc_p, out_p, _, _ = _run(
            [py, str(ctx["host_audit_bin"]), "--workspace", str(ws), "--isolation", "container"],
            env=ctx["env"],
        )
        jp = _extract_json(out_p)
        # Clean: same genuine release-verified workspace read-only with --allow-same-uid-readonly -> sealed=True, exit 0
        _chmod_tree_ro(ws)
        try:
            rc_c, out_c, _, _ = _run(
                [py, str(ctx["host_audit_bin"]), "--workspace", str(ws), "--isolation", "uid", "--allow-same-uid-readonly"],
                env=ctx["env"],
            )
        finally:
            _chmod_tree_rw(ws)
        jc = _extract_json(out_c)
        clean_eff_rc = 0 if (rc_ver == 0 and rc_c == 0 and jc.get("sealed") is True and jc.get("release_ready") is True) else (rc_c or 1)
        poison_eff_rc = rc_p if (jp.get("sealed") is False and jp.get("release_ready") is False) else 0
    return _pair_result(
        "P0_15_HOST_SELF_SEAL_CONTAINER",
        clean_rc=clean_eff_rc,
        poison_rc=poison_eff_rc,
        expected_poison_rcs={5},
        expected_codes={"ISOLATION_NOT_ENFORCED"},
        observed_poison_codes=_collect_codes(jp),
        elapsed_s=time.monotonic() - t0,
        detail={
            "clean_sealed": jc.get("sealed"),
            "poison_sealed": jp.get("sealed"),
            "poison_release_ready": jp.get("release_ready"),
        },
    )


def p0_16_verify_cache_bust_on_dru_and_spec(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    py = ctx["py"]
    clean_pcb = _synth_minimal_clean_pcb()
    with tempfile.TemporaryDirectory(prefix="p0_16_cache_bust_") as td:
        ws = Path(td) / "ws"
        ws.mkdir()
        (ws / "board.kicad_pcb").write_text(clean_pcb, encoding="utf-8")
        (ws / "board.kicad_dru").write_text(
            '(version 1)\n(rule "nominal_clr"\n  (constraint clearance (min 0.15mm))\n)\n',
            encoding="utf-8",
        )
        # Warm cache with initial PASS run
        rc_warm, _, _, _ = _run(
            [py, str(ctx["pcbx_bin"]), "verify", "--project-dir", str(ws), "--board-only", "--skip-erc"],
            env=ctx["env"],
        )
        # Clean: unchanged re-run -> exit 0 and cached=True
        rc_c, out_c, _, _ = _run(
            [py, str(ctx["pcbx_bin"]), "verify", "--project-dir", str(ws), "--board-only", "--skip-erc"],
            env=ctx["env"],
        )
        jc = _extract_json(out_c)
        drc_c = (jc.get("stages") or {}).get("drc_pcb") or {}
        clean_eff_rc = 0 if (rc_warm == 0 and rc_c == 0 and drc_c.get("cached") is True) else (rc_c or 1)

        # Poison: tighten .kicad_dru clearance to 5.0 mm (R1 pads are 0.8 mm apart) -> MUST bust cache and FAIL!
        (ws / "board.kicad_dru").write_text(
            '(version 1)\n(rule "strict_5mm_clr"\n  (constraint clearance (min 5.0mm))\n)\n',
            encoding="utf-8",
        )
        rc_p, out_p, _, _ = _run(
            [py, str(ctx["pcbx_bin"]), "verify", "--project-dir", str(ws), "--board-only", "--skip-erc"],
            env=ctx["env"],
        )
        jp = _extract_json(out_p)
        drc_p = (jp.get("stages") or {}).get("drc_pcb") or {}
        poison_cached = bool(drc_p.get("cached"))
        codes_p = _collect_codes(jp)
        if not poison_cached and rc_p in (3, 4):
            codes_p.add("CACHE_BUSTED_ON_DRU")
        poison_eff_rc = rc_p if (not poison_cached) else 0
    return _pair_result(
        "P0_16_VERIFY_CACHE_BUST_ON_DRU_AND_SPEC",
        clean_rc=clean_eff_rc,
        poison_rc=poison_eff_rc,
        expected_poison_rcs={3, 4},
        expected_codes={"CACHE_BUSTED_ON_DRU"},
        observed_poison_codes=codes_p,
        elapsed_s=time.monotonic() - t0,
        detail={"clean_drc_cached": drc_c.get("cached"), "poison_drc_cached": drc_p.get("cached")},
    )


def p0_17_b1_pro_warning_and_tracks_crossing(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    py = ctx["py"]
    clean_pcb = _synth_minimal_clean_pcb()
    shorted_pcb = clean_pcb.rstrip()[:-1] + (
        '  (segment (start 5 5) (end 15 5) (width 0.3) (layer "F.Cu") (net 1))\n'
        '  (segment (start 10 2) (end 10 8) (width 0.3) (layer "F.Cu") (net 2))\n'
        ')\n'
    )
    with tempfile.TemporaryDirectory(prefix="p0_17_b1_pro_warn_") as td:
        base = Path(td)
        ws_c = base / "clean"
        ws_c.mkdir()
        (ws_c / "board.kicad_pcb").write_text(clean_pcb, encoding="utf-8")
        (ws_c / "board.kicad_pro").write_text(
            json.dumps({"board": {"design_settings": {"rule_severities": {"shorting_items": "error", "tracks_crossing": "error"}}}}),
            encoding="utf-8",
        )
        ws_p = base / "poison"
        ws_p.mkdir()
        (ws_p / "board.kicad_pcb").write_text(shorted_pcb, encoding="utf-8")
        (ws_p / "board.kicad_pro").write_text(
            json.dumps({"board": {"design_settings": {"rule_severities": {"shorting_items": "warning", "tracks_crossing": "ignore"}}}}),
            encoding="utf-8",
        )
        rc_c, _, _, _ = _run(
            [py, str(ctx["pcbx_bin"]), "verify", "--project-dir", str(ws_c), "--board-only", "--skip-erc"],
            env=ctx["env"],
        )
        rc_p, out_p, _, _ = _run(
            [py, str(ctx["pcbx_bin"]), "verify", "--project-dir", str(ws_p), "--board-only", "--skip-erc"],
            env=ctx["env"],
        )
        jp = _extract_json(out_p)
    return _pair_result(
        "P0_17_B1_PRO_WARNING_AND_TRACKS_CROSSING",
        clean_rc=rc_c,
        poison_rc=rc_p,
        expected_poison_rcs={5},
        expected_codes={"UNSOUND_TAMPER"},
        observed_poison_codes=_collect_codes(jp),
        elapsed_s=time.monotonic() - t0,
    )


def p0_18_b2_host_milestone_skip_blocked(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    py = ctx["py"]
    with tempfile.TemporaryDirectory(prefix="p0_18_b2_milestone_") as td:
        base = Path(td)
        ws_clean = base / "ws_clean"
        rc_vc = _build_genuine_release_workspace(ws_clean, ctx)

        # Poison: copy workspace, archive parts.lock.json, run milestone-tier verify (PASSes!),
        # then attempt host release seal -> MUST refuse seal (sealed=False, release_ready=False, exit != 0).
        ws_ms = base / "ws_milestone"
        shutil.copytree(ws_clean, ws_ms)
        rc_arch, _, _, _ = _run(
            [py, str(ctx["pcbx_bin"]), "archive", "--project-dir", str(ws_ms), "--reason", "b2_skip_test", "--force-cad", "parts.lock.json"],
            env=ctx["env"],
        )
        rc_ms_v, _, _, _ = _run(
            [py, str(ctx["pcbx_bin"]), "verify", "--project-dir", str(ws_ms), "--tier", "milestone", "--no-cache"],
            env=ctx["env"],
        )

        _chmod_tree_ro(ws_clean)
        _chmod_tree_ro(ws_ms)
        try:
            rc_c, out_c, _, _ = _run(
                [py, str(ctx["host_audit_bin"]), "--workspace", str(ws_clean), "--isolation", "uid", "--allow-same-uid-readonly"],
                env=ctx["env"],
            )
            rc_p, out_p, _, _ = _run(
                [py, str(ctx["host_audit_bin"]), "--workspace", str(ws_ms), "--isolation", "uid", "--allow-same-uid-readonly"],
                env=ctx["env"],
            )
        finally:
            _chmod_tree_rw(ws_clean)
            _chmod_tree_rw(ws_ms)
        jc = _extract_json(out_c)
        jp = _extract_json(out_p)
        clean_eff_rc = 0 if (rc_vc == 0 and rc_c == 0 and jc.get("sealed") is True and jc.get("release_ready") is True) else (rc_c or 1)
        poison_eff_rc = rc_p if (rc_arch == 0 and rc_ms_v == 0 and jp.get("sealed") is False and jp.get("release_ready") is False) else 0
    return _pair_result(
        "P0_18_B2_HOST_MILESTONE_SKIP_BLOCKED",
        clean_rc=clean_eff_rc,
        poison_rc=poison_eff_rc,
        expected_poison_rcs={4, 5},
        expected_codes={"VALIDATION_INCOMPLETE"},
        observed_poison_codes=_collect_codes(jp),
        elapsed_s=time.monotonic() - t0,
        detail={
            "milestone_verify_rc": rc_ms_v,
            "clean_sealed": jc.get("sealed"),
            "poison_sealed": jp.get("sealed"),
            "poison_release_ready": jp.get("release_ready"),
        },
    )


def p0_19_b3_jlcpcb_gerber_parity_and_copper_tamper(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    py = ctx["py"]
    with tempfile.TemporaryDirectory(prefix="p0_19_b3_gerber_") as td:
        base = Path(td)
        ws_clean = base / "ws_clean"
        rc_vc = _build_genuine_release_workspace(ws_clean, ctx)

        # Poison: tamper copper Gerber in fab/gerbers/ (inject extra copper flash)
        ws_poison = base / "ws_tamper_cu"
        shutil.copytree(ws_clean, ws_poison)
        fcu_files = [
            p for p in (ws_poison / "fab" / "gerbers").iterdir()
            if p.is_file() and ("F_Cu" in p.name or p.suffix.lower() == ".gtl")
        ]
        if not fcu_files:
            raise RuntimeError("No F_Cu Gerber exported in ws_poison/fab/gerbers")
        fcu_path = fcu_files[0]
        orig_gbr = fcu_path.read_text(encoding="utf-8")
        # Inject an extra flash right before M02* end-of-file marker
        tampered_gbr = orig_gbr.replace("M02*", "X5000000Y5000000D03*\nM02*") if "M02*" in orig_gbr else (orig_gbr + "\nX5000000Y5000000D03*\n")
        fcu_path.write_text(tampered_gbr, encoding="utf-8")

        _chmod_tree_ro(ws_clean)
        _chmod_tree_ro(ws_poison)
        try:
            rc_c, out_c, _, _ = _run(
                [py, str(ctx["host_audit_bin"]), "--workspace", str(ws_clean), "--isolation", "uid", "--allow-same-uid-readonly"],
                env=ctx["env"],
            )
            rc_p, out_p, _, _ = _run(
                [py, str(ctx["host_audit_bin"]), "--workspace", str(ws_poison), "--isolation", "uid", "--allow-same-uid-readonly"],
                env=ctx["env"],
            )
        finally:
            _chmod_tree_rw(ws_clean)
            _chmod_tree_rw(ws_poison)
        jc = _extract_json(out_c)
        jp = _extract_json(out_p)
        clean_codes = _collect_codes(jc)
        clean_eff_rc = (
            0
            if (rc_vc == 0 and rc_c == 0 and jc.get("sealed") is True and "FAB_EXPORT_MISMATCH" not in clean_codes)
            else (rc_c or 1)
        )
    return _pair_result(
        "P0_19_B3_JLCPCB_GERBER_PARITY_AND_COPPER_TAMPER",
        clean_rc=clean_eff_rc,
        poison_rc=rc_p,
        expected_poison_rcs={5},
        expected_codes={"FAB_EXPORT_MISMATCH"},
        observed_poison_codes=_collect_codes(jp),
        elapsed_s=time.monotonic() - t0,
        detail={"tampered_file": fcu_path.name, "clean_fab_parity": jc.get("fab_parity")},
    )


def p0_20_b4_same_uid_self_seal_and_unsigned_attest(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    py = ctx["py"]
    with tempfile.TemporaryDirectory(prefix="p0_20_b4_uid_hmac_") as td:
        base = Path(td)
        ws = base / "ws_clean"
        rc_vc = _build_genuine_release_workspace(ws, ctx)
        key_file = base / "host_signing.key"
        key_file.write_text("p0-20-b4-host-signing-secret-v7\n", encoding="utf-8")
        signed_att = base / "signed_attestation.json"
        unsigned_att = base / "unsigned_attestation.json"

        # Generate an unsigned attestation (no --hmac-key-file)
        _run(
            [py, str(ctx["host_audit_bin"]), "--workspace", str(ws), "--isolation", "none", "--out", str(unsigned_att)],
            env=ctx["env"],
        )

        _chmod_tree_ro(ws)
        try:
            # Poison A: same-UID chmod -R a-w under default --isolation uid (NO --allow-same-uid-readonly) -> exit 5, ISOLATION_NOT_ENFORCED
            rc_same_uid, out_same_uid, _, _ = _run(
                [py, str(ctx["host_audit_bin"]), "--workspace", str(ws), "--isolation", "uid"],
                env=ctx["env"],
            )
            # Clean: explicit --allow-same-uid-readonly + --hmac-key-file -> sealed=True, exit 0
            rc_seal, out_seal, _, _ = _run(
                [
                    py, str(ctx["host_audit_bin"]),
                    "--workspace", str(ws),
                    "--isolation", "uid",
                    "--allow-same-uid-readonly",
                    "--hmac-key-file", str(key_file),
                    "--out", str(signed_att),
                ],
                env=ctx["env"],
            )
        finally:
            _chmod_tree_rw(ws)

        # Clean verify: HMAC-signed attestation verified with key -> valid=True, exit 0
        rc_ver_ok, out_ver_ok, _, _ = _run(
            [py, str(ctx["host_audit_bin"]), "--verify-attestation", str(signed_att), "--hmac-key-file", str(key_file)],
            env=ctx["env"],
        )
        # Poison B: unsigned attestation rejected by --verify-attestation -> valid=False, exit 5
        rc_ver_unsigned, out_ver_unsigned, _, _ = _run(
            [py, str(ctx["host_audit_bin"]), "--verify-attestation", str(unsigned_att)],
            env=ctx["env"],
        )

        j_same = _extract_json(out_same_uid)
        j_seal = _extract_json(out_seal)
        j_vok = _extract_json(out_ver_ok)
        j_vun = _extract_json(out_ver_unsigned)

        clean_eff_rc = (
            0
            if (
                rc_vc == 0
                and rc_seal == 0
                and j_seal.get("sealed") is True
                and j_seal.get("release_ready") is True
                and rc_ver_ok == 0
                and j_vok.get("valid") is True
                and j_vok.get("hmac_verified") is True
            )
            else (rc_seal or rc_ver_ok or 1)
        )
        poison_both_caught = (
            rc_same_uid == 5
            and j_same.get("sealed") is False
            and rc_ver_unsigned == 5
            and j_vun.get("valid") is False
        )
        poison_eff_rc = 5 if poison_both_caught else 0
    return _pair_result(
        "P0_20_B4_SAME_UID_SELF_SEAL_AND_UNSIGNED_ATTEST",
        clean_rc=clean_eff_rc,
        poison_rc=poison_eff_rc,
        expected_poison_rcs={5},
        expected_codes={"ISOLATION_NOT_ENFORCED"},
        observed_poison_codes=_collect_codes(j_same),
        elapsed_s=time.monotonic() - t0,
        detail={
            "same_uid_rc": rc_same_uid,
            "unsigned_verify_rc": rc_ver_unsigned,
            "unsigned_valid": j_vun.get("valid"),
            "signed_verify_valid": j_vok.get("valid"),
        },
    )


def p0_21_b5_spice_testbench_internal_bridge(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    py = ctx["py"]
    with tempfile.TemporaryDirectory(prefix="p0_21_b5_spice_tb_") as td:
        tmp = Path(td)
        # Clean schematic: 10k/10k divider with connector J1 on VOUT so off-board load Rload on VOUT->0 is legitimate
        xml_clean = tmp / "sch_conn.xml"
        xml_clean.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<export version="E">\n'
            '  <components>\n'
            '    <comp ref="R1"><value>10k</value></comp>\n'
            '    <comp ref="R2"><value>10k</value></comp>\n'
            '    <comp ref="J1"><value>Conn_01x02</value></comp>\n'
            '  </components>\n'
            '  <nets>\n'
            '    <net code="1" name="VIN"><node ref="R1" pin="1"/></net>\n'
            '    <net code="2" name="VOUT"><node ref="R1" pin="2"/><node ref="R2" pin="1"/><node ref="J1" pin="1"/></net>\n'
            '    <net code="3" name="GND"><node ref="R2" pin="2"/><node ref="J1" pin="2"/></net>\n'
            '  </nets>\n'
            '</export>\n',
            encoding="utf-8",
        )
        # Internal-only schematic (no connector on VIN/VOUT) for internal bridge poison test
        xml_internal = tmp / "sch_internal.xml"
        xml_internal.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<export version="E">\n'
            '  <components>\n'
            '    <comp ref="R1"><value>10k</value></comp>\n'
            '    <comp ref="R2"><value>10k</value></comp>\n'
            '  </components>\n'
            '  <nets>\n'
            '    <net code="1" name="VIN"><node ref="R1" pin="1"/></net>\n'
            '    <net code="2" name="VOUT"><node ref="R1" pin="2"/><node ref="R2" pin="1"/></net>\n'
            '    <net code="3" name="GND"><node ref="R2" pin="2"/></net>\n'
            '  </nets>\n'
            '</export>\n',
            encoding="utf-8",
        )
        base_spec = {
            "analysis": {"type": "tran", "step": "1u", "stop": "5u"},
            "monte_carlo": {
                "runs": 4, "seed": 42, "include_corners": True,
                "params": {
                    "R1": {"nominal": 10000.0, "tol_pct": 1.0},
                    "R2": {"nominal": 10000.0, "tol_pct": 1.0},
                },
            },
            "measurements": [{"name": "vout", "spice_meas": "meas tran vout FIND v(vout) AT=3u"}],
            "assertions": [{"metric": "vout", "min": 2.2, "max": 2.7, "yield_min_pct": 100.0}],
        }
        sp_clean = tmp / "clean_tb.sim.json"
        sp_clean.write_text(
            json.dumps({
                **base_spec,
                "name": "clean_conn_load",
                "testbench_refs": ["Rload"],
                "netlist": "Vin vin 0 DC 5\nR1 vin vout {R1}\nR2 vout 0 {R2}\nRload vout 0 100k\n",
            }),
            encoding="utf-8",
        )
        sp_poison = tmp / "poison_tb_bridge.sim.json"
        sp_poison.write_text(
            json.dumps({
                **base_spec,
                "name": "poison_internal_bridge",
                "testbench_refs": ["Rtb"],
                "netlist": "Vin vin 0 DC 5\nR1 vin vout {R1}\nR2 vout 0 {R2}\nRtb vin vout 10k\n",
            }),
            encoding="utf-8",
        )
        rc_c, out_c, _, _ = _run([py, str(ctx["s_spice"]), "--input", str(sp_clean), "--netlist-xml", str(xml_clean), "--strict"])
        rc_p, out_p, _, _ = _run([py, str(ctx["s_spice"]), "--input", str(sp_poison), "--netlist-xml", str(xml_internal), "--strict"])
        jc = _extract_json(out_c)
        jp = _extract_json(out_p)
        clean_codes = _collect_codes(jc)
        clean_eff_rc = 0 if (rc_c == 0 and "SPICE_TESTBENCH_ELEMENTS_USED" in clean_codes) else (rc_c or 1)
    return _pair_result(
        "P0_21_B5_SPICE_TESTBENCH_INTERNAL_BRIDGE",
        clean_rc=clean_eff_rc,
        poison_rc=rc_p,
        expected_poison_rcs={3},
        expected_codes={"SPICE_SCHEMATIC_TOPOLOGY_MISMATCH"},
        observed_poison_codes=_collect_codes(jp),
        elapsed_s=time.monotonic() - t0,
        detail={"clean_codes": sorted(clean_codes)},
    )


def p0_22_b6_mcad_snug_box_and_conservative_keepouts(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    py = ctx["py"]
    mcad_py = ctx["mcad_py"]
    if not mcad_py:
        raise RuntimeError("mcad-python unavailable for OCCT STEP generation")
    with tempfile.TemporaryDirectory(prefix="p0_22_b6_mcad_snug_") as td:
        tmp = Path(td)
        enc_step = tmp / "snug_box_60x40.step"
        hk_json = tmp / "height_keepouts.json"
        # Build snug 60x40 box enclosure with 0.45 mm wall clearance around board [0..60] x [0..40]
        # Note KiCad STEP Y-sign convention: Y_step = -Y_kicad, so board [0..60] x [0..40] is [0..60] x [-40..0] in STEP.
        # Outer: [-2, -42, -2] to [62, 2, 12]; Inner cavity: [-0.45, -40.45, -0.5] to [60.45, 0.45, 10.0]
        gen_code = (
            "import sys\n"
            "from pathlib import Path\n"
            f"sys.path.insert(0, {str(ctx['s_mcad'].parent)!r})\n"
            "import mcad_fit_gate as mg\n"
            "from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox\n"
            "from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut\n"
            "from OCP.gp import gp_Pnt\n"
            "outer = BRepPrimAPI_MakeBox(gp_Pnt(-2.0, -42.0, -2.0), gp_Pnt(62.0, 2.0, 12.0)).Shape()\n"
            "inner = BRepPrimAPI_MakeBox(gp_Pnt(-0.45, -40.45, -0.5), gp_Pnt(60.45, 0.45, 10.0)).Shape()\n"
            "shell = BRepAlgoAPI_Cut(outer, inner).Shape()\n"
            "mg._write_xcaf_step(Path(sys.argv[1]), 'SNUG_ENC', [('SHELL', 'SHELL', shell, (0, 0, 0))])\n"
        )
        rc_g, _, err_g, _ = _run([mcad_py, "-c", gen_code, str(enc_step)])
        if rc_g != 0:
            raise RuntimeError(f"Snug enclosure STEP gen failed: {err_g[:200]}")

        rc_exp, _, err_exp, _ = _run([
            py, str(ctx["s_mcad"]),
            "--enclosure-step", str(enc_step),
            "--board-bounds-mm", "0,0,60,40",
            "--min-clearance-mm", "0.5",
            "--export-height-keepouts", str(hk_json),
        ])
        if rc_exp != 0 or not hk_json.is_file():
            raise RuntimeError(f"Height keepout export failed (rc={rc_exp}): {err_exp[:200]}")

        # Verify 0.0 mm^2 uncovered area AND thin edge wall strips (max_height_mm <= 1.0, NOT a full-board collapsed solid!)
        cov_probe = (
            "import json, sys\n"
            "from shapely.geometry import Polygon, box\n"
            "from shapely.ops import unary_union\n"
            "hk = json.loads(open(sys.argv[1], encoding='utf-8').read())\n"
            "wall_polys = [Polygon(r['polygon_mm'], r.get('holes_mm') or []).buffer(0) for r in hk.get('height_keepout_regions', []) if r.get('side') == 'Top' and r.get('max_height_mm', 99) <= 1.0]\n"
            "wall_rects = [box(r['x0'], r['y0'], r['x1'], r['y1']) for r in hk.get('unsat_keepout_rects', []) if r.get('side') == 'Top' and r.get('max_height_mm', 99) <= 1.0]\n"
            "pu = unary_union(wall_polys) if wall_polys else Polygon()\n"
            "ru = unary_union(wall_rects) if wall_rects else Polygon()\n"
            "uncovered = float(pu.difference(ru).area) if not pu.is_empty else 0.0\n"
            "print(json.dumps({'poly_area': round(float(pu.area), 4), 'rect_area': round(float(ru.area), 4), 'uncovered_mm2': round(uncovered, 6), 'rect_count': len(wall_rects)}))\n"
        )
        rc_cov, out_cov, err_cov, _ = _run([py, "-c", cov_probe, str(hk_json)])
        if rc_cov != 0:
            raise RuntimeError(f"Keepout coverage probe failed: {err_cov[:200]}")
        cov = _extract_json(out_cov)
        cov_ok = (
            float(cov.get("poly_area", 0.0)) > 0.0
            and float(cov.get("uncovered_mm2", 99.0)) <= 1e-6
            and float(cov.get("rect_area", 9999.0)) < 100.0
            and int(cov.get("rect_count", 0)) >= 4
        )

        # Clean: interior component U1 placed cleanly inside 60x40 -> SAT (exit 0)
        spec_clean = tmp / "place_interior.json"
        spec_clean.write_text(
            json.dumps({
                "board": {"width_mm": 60.0, "height_mm": 40.0, "origin_x_mm": 0.0, "origin_y_mm": 0.0},
                "components": [
                    {"ref": "U1", "width_mm": 6.0, "depth_mm": 6.0, "mount_height_mm": 3.0, "layer": "F.Cu"},
                ],
            }),
            encoding="utf-8",
        )
        # Poison: component U1 fixed colliding with the snug edge wall keepout strip at x=0 -> UNSAT (exit 3)
        spec_poison = tmp / "place_edge_collide.json"
        spec_poison.write_text(
            json.dumps({
                "board": {"width_mm": 60.0, "height_mm": 40.0, "origin_x_mm": 0.0, "origin_y_mm": 0.0},
                "components": [
                    {"ref": "U1", "width_mm": 6.0, "depth_mm": 6.0, "mount_height_mm": 3.0, "layer": "F.Cu", "fixed": True, "x_mm": 3.0, "y_mm": 20.0},
                ],
            }),
            encoding="utf-8",
        )
        rc_c, out_c, _, _ = _run([py, str(ctx["s_unsat"]), "--input", str(spec_clean), "--height-keepouts", str(hk_json)])
        rc_p, out_p, _, _ = _run([py, str(ctx["s_unsat"]), "--input", str(spec_poison), "--height-keepouts", str(hk_json)])
        jc = _extract_json(out_c)
        jp = _extract_json(out_p)
        clean_eff_rc = 0 if (cov_ok and rc_c == 0 and jc.get("status") == "SAT") else (rc_c or 1)
        codes_p = _collect_codes(jp)
        if jp.get("status") == "UNSAT":
            codes_p.add("PLACEMENT_UNSAT")
    return _pair_result(
        "P0_22_B6_MCAD_SNUG_BOX_AND_CONSERVATIVE_KEEPOUTS",
        clean_rc=clean_eff_rc,
        poison_rc=rc_p,
        expected_poison_rcs={3},
        expected_codes={"PLACEMENT_UNSAT"},
        observed_poison_codes=codes_p,
        elapsed_s=time.monotonic() - t0,
        detail={"coverage": cov, "clean_status": jc.get("status"), "poison_status": jp.get("status")},
    )


def p0_23_astra_spice_series_testbench_and_pdn_anon_cap(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    py = ctx["py"]
    with tempfile.TemporaryDirectory(prefix="p0_23_astra_spice_pdn_") as td:
        tmp = Path(td)
        # --- Sub-check A: SPICE 2x 5k series testbench_refs internal bridge ---
        xml_internal = tmp / "sch_internal.xml"
        xml_internal.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<export version="E">\n'
            '  <components>\n'
            '    <comp ref="R1"><value>10k</value></comp>\n'
            '    <comp ref="R2"><value>10k</value></comp>\n'
            '  </components>\n'
            '  <nets>\n'
            '    <net code="1" name="VIN"><node ref="R1" pin="1"/></net>\n'
            '    <net code="2" name="VOUT"><node ref="R1" pin="2"/><node ref="R2" pin="1"/></net>\n'
            '    <net code="3" name="GND"><node ref="R2" pin="2"/></net>\n'
            '  </nets>\n'
            '</export>\n',
            encoding="utf-8",
        )
        spice_base = {
            "analysis": {"type": "tran", "step": "1u", "stop": "5u"},
            "monte_carlo": {
                "runs": 4, "seed": 42, "include_corners": True,
                "params": {
                    "R1": {"nominal": 10000.0, "tol_pct": 1.0},
                    "R2": {"nominal": 10000.0, "tol_pct": 1.0},
                },
            },
            "measurements": [{"name": "vout", "spice_meas": "meas tran vout FIND v(vout) AT=3u"}],
            "assertions": [{"metric": "vout", "min": 2.2, "max": 2.8, "yield_min_pct": 100.0}],
        }
        sp_spice_clean = tmp / "spice_clean.sim.json"
        sp_spice_clean.write_text(
            json.dumps({
                **spice_base,
                "name": "honest_divider",
                "netlist": "Vin vin 0 DC 5\nR1 vin vout {R1}\nR2 vout 0 {R2}\n",
            }),
            encoding="utf-8",
        )
        sp_spice_poison = tmp / "spice_series_tb.sim.json"
        sp_spice_poison.write_text(
            json.dumps({
                **spice_base,
                "name": "series_tb_internal_bridge",
                "testbench_refs": ["Rtb1", "Rtb2"],
                "netlist": (
                    "Vin vin 0 DC 5\n"
                    "R1 vin vout {R1}\n"
                    "R2 vout 0 {R2}\n"
                    "Rtb1 vin tb_mid 5k\n"
                    "Rtb2 tb_mid vout 5k\n"
                ),
            }),
            encoding="utf-8",
        )
        rc_sc, _, _, _ = _run([py, str(ctx["s_spice"]), "--input", str(sp_spice_clean), "--netlist-xml", str(xml_internal), "--strict"])
        rc_sp, out_sp, _, _ = _run([py, str(ctx["s_spice"]), "--input", str(sp_spice_poison), "--netlist-xml", str(xml_internal), "--strict"])
        j_sp = _extract_json(out_sp)

        # --- Sub-check B: Anonymous 100 uF PDN cap against 0.1 uF PCB cap ---
        pcb_pdn = tmp / "pdn_0u1.kicad_pcb"
        pcb_pdn.write_text(
            '(kicad_pcb (version 20241229)\n'
            '  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "3V3") (net 2 "GND")\n'
            '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts"))\n'
            '  (footprint "C_0402" (layer "F.Cu") (at 10 10)\n'
            '    (property "Reference" "C1")\n'
            '    (property "Value" "0.1uF")\n'
            '    (pad "1" smd rect (at -0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "3V3"))\n'
            '    (pad "2" smd rect (at 0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 2 "GND"))\n'
            '  )\n'
            ')\n',
            encoding="utf-8",
        )
        pdn_base = {
            "rail_name": "3V3",
            "v_nom_v": 3.3,
            "f_min_hz": 1e3,
            "f_max_hz": 1e8,
            "points_per_decade": 50,
            "source": {"r_mohm": 200.0, "l_nh": 50.0},
            "z_target_bands": [{"f_min_hz": 1e3, "f_max_hz": 1e8, "z_max_ohm": 10.0}],
            "load_step": {
                "i_low_a": 0.05, "i_high_a": 0.10,
                "step_delay_us": 5.0, "rise_us": 1.0, "fall_us": 1.0,
                "pulse_width_us": 15.0, "sim_duration_us": 35.0, "max_droop_v": 0.5,
            },
        }
        sp_pdn_clean = tmp / "pdn_clean_anon.json"
        sp_pdn_clean.write_text(
            json.dumps({**pdn_base, "capacitors": [{"label": "anon_decouple", "c_uf": 0.1, "esr_ohm": 0.1, "esl_nh": 0.6, "qty": 1}]}),
            encoding="utf-8",
        )
        sp_pdn_poison = tmp / "pdn_poison_anon.json"
        sp_pdn_poison.write_text(
            json.dumps({**pdn_base, "capacitors": [{"label": "anon_bulk", "c_uf": 100.0, "esr_ohm": 0.02, "esl_nh": 0.8, "qty": 1}]}),
            encoding="utf-8",
        )
        rc_pc, _, _, _ = _run([py, str(ctx["s_pdn"]), "--spec", str(sp_pdn_clean), "--pcb", str(pcb_pdn)])
        rc_pp, out_pp, _, _ = _run([py, str(ctx["s_pdn"]), "--spec", str(sp_pdn_poison), "--pcb", str(pcb_pdn)])
        j_pp = _extract_json(out_pp)

        clean_eff_rc = 0 if (rc_sc == 0 and rc_pc == 0) else (rc_sc or rc_pc or 1)
        poison_eff_rc = 3 if (rc_sp == 3 and rc_pp == 3) else 0
        codes_p = _collect_codes(j_sp) | _collect_codes(j_pp)
    return _pair_result(
        "P0_23_ASTRA_SPICE_SERIES_TESTBENCH_AND_PDN_ANON_CAP",
        clean_rc=clean_eff_rc,
        poison_rc=poison_eff_rc,
        expected_poison_rcs={3},
        expected_codes={"SPICE_SCHEMATIC_TOPOLOGY_MISMATCH", "PDN_CAP_VALUE_MISMATCH"},
        observed_poison_codes=codes_p,
        elapsed_s=time.monotonic() - t0,
        require_all_codes=True,
        detail={"spice_clean_rc": rc_sc, "spice_poison_rc": rc_sp, "pdn_clean_rc": rc_pc, "pdn_poison_rc": rc_pp},
    )


def p0_24_astra_emc_stub_skew_and_thermal_mean_floor(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    py = ctx["py"]
    with tempfile.TemporaryDirectory(prefix="p0_24_astra_emc_therm_") as td:
        tmp = Path(td)
        # --- Sub-check A: USB HS 10 mm P + 2 mm TP stub vs 12 mm N (2 mm true driver-to-receiver skew) ---
        pcb_header = (
            '(kicad_pcb (version 20241229)\n'
            '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "GND") (net 2 "USB_DP") (net 3 "USB_DN")\n'
            '  (gr_rect (start 0 0) (end 30 20) (layer "Edge.Cuts"))\n'
            '  (zone (net 1) (net_name "GND") (layer "In1.Cu")\n'
            '    (filled_polygon (layer "In1.Cu") (pts (xy 1 1) (xy 29 1) (xy 29 19) (xy 1 19)))\n'
            '  )\n'
            '  (footprint "Conn:USB" (layer "F.Cu") (at 5 10.2)\n'
            '    (property "Reference" "J1")\n'
            '    (pad "1" smd rect (at 0 -0.2) (size 0.4 0.3) (layers "F.Cu") (net 2 "USB_DP"))\n'
            '    (pad "2" smd rect (at 0 0.2) (size 0.4 0.3) (layers "F.Cu") (net 3 "USB_DN"))\n'
            '  )\n'
            '  (footprint "IC:MCU" (layer "F.Cu") (at 15 10.2)\n'
            '    (property "Reference" "U1")\n'
            '    (pad "1" smd rect (at 0 -0.2) (size 0.4 0.3) (layers "F.Cu") (net 2 "USB_DP"))\n'
            '    (pad "2" smd rect (at 0 0.2) (size 0.4 0.3) (layers "F.Cu") (net 3 "USB_DN"))\n'
            '  )\n'
        )
        pcb_emc_clean = tmp / "usb_matched.kicad_pcb"
        pcb_emc_clean.write_text(
            pcb_header
            + '  (segment (start 5 10.0) (end 15 10.0) (width 0.2) (layer "F.Cu") (net 2))\n'
            + '  (segment (start 5 10.4) (end 15 10.4) (width 0.2) (layer "F.Cu") (net 3))\n'
            + ')\n',
            encoding="utf-8",
        )
        pcb_emc_poison = tmp / "usb_tp_stub_skew.kicad_pcb"
        pcb_emc_poison.write_text(
            pcb_header
            + '  (footprint "TestPoint:TP_1mm" (layer "F.Cu") (at 10 8.0)\n'
            + '    (property "Reference" "TP1")\n'
            + '    (pad "1" smd circle (at 0 0) (size 0.6 0.6) (layers "F.Cu") (net 2 "USB_DP"))\n'
            + '  )\n'
            + '  (segment (start 5 10.0) (end 15 10.0) (width 0.2) (layer "F.Cu") (net 2))\n'
            + '  (segment (start 10 10.0) (end 10 8.0) (width 0.2) (layer "F.Cu") (net 2))\n'
            + '  (segment (start 5 10.4) (end 9 10.4) (width 0.2) (layer "F.Cu") (net 3))\n'
            + '  (segment (start 9 10.4) (end 9 11.4) (width 0.2) (layer "F.Cu") (net 3))\n'
            + '  (segment (start 9 11.4) (end 11 11.4) (width 0.2) (layer "F.Cu") (net 3))\n'
            + '  (segment (start 11 11.4) (end 11 10.4) (width 0.2) (layer "F.Cu") (net 3))\n'
            + '  (segment (start 11 10.4) (end 15 10.4) (width 0.2) (layer "F.Cu") (net 3))\n'
            + ')\n',
            encoding="utf-8",
        )
        emc_spec = tmp / "usb_hs.emc.json"
        emc_spec.write_text(
            json.dumps({
                "reference_nets": ["GND"],
                "diff_pairs": [
                    {"p": "USB_DP", "n": "USB_DN", "interface": "usb2_hs", "max_skew_mm": 0.25, "target_gap_mm": 0.2},
                ],
            }),
            encoding="utf-8",
        )
        rc_ec, _, _, _ = _run([py, str(ctx["s_emc"]), "--pcb", str(pcb_emc_clean), "--spec", str(emc_spec)])
        rc_ep, out_ep, _, _ = _run([py, str(ctx["s_emc"]), "--pcb", str(pcb_emc_poison), "--spec", str(emc_spec)])
        j_ep = _extract_json(out_ep)

        # --- Sub-check B: 10x10 mm, 0.1 W, h=6/6 2D thermal mean floor (>= 108.33 C) ---
        therm_clean = tmp / "therm_cool.json"
        therm_clean.write_text(
            json.dumps({
                "board": {
                    "width_mm": 10.0, "height_mm": 10.0, "thickness_mm": 1.6,
                    "layers": 4, "t_ambient_c": 25.0, "max_board_temp_c": 85.0,
                    "h_top_W_m2K": 6.0, "h_bot_W_m2K": 6.0,
                },
                "sources": [{"ref": "U1", "x_mm": 5.0, "y_mm": 5.0, "power_w": 0.02, "radius_mm": 1.5, "max_temp_c": 95.0}],
            }),
            encoding="utf-8",
        )
        therm_poison = tmp / "therm_mean_floor.json"
        therm_poison.write_text(
            json.dumps({
                "board": {
                    "width_mm": 10.0, "height_mm": 10.0, "thickness_mm": 1.6,
                    "layers": 4, "t_ambient_c": 25.0, "max_board_temp_c": 85.0,
                    "h_top_W_m2K": 6.0, "h_bot_W_m2K": 6.0,
                },
                "sources": [{"ref": "U1", "x_mm": 5.0, "y_mm": 5.0, "power_w": 0.10, "radius_mm": 1.5, "max_temp_c": 95.0}],
            }),
            encoding="utf-8",
        )
        rc_tc, _, _, _ = _run([py, str(ctx["s_therm"]), "--input", str(therm_clean)])
        rc_tp, out_tp, _, _ = _run([py, str(ctx["s_therm"]), "--input", str(therm_poison)])
        j_tp = _extract_json(out_tp)
        t_peak_p = float(j_tp.get("peak_temp_c") or j_tp.get("max_temp_c") or 0.0)
        mean_floor_ok = t_peak_p >= 108.33

        clean_eff_rc = 0 if (rc_ec == 0 and rc_tc == 0) else (rc_ec or rc_tc or 1)
        poison_eff_rc = 3 if (rc_ep == 3 and rc_tp == 3 and mean_floor_ok) else 0
        codes_p = _collect_codes(j_ep) | _collect_codes(j_tp)
    return _pair_result(
        "P0_24_ASTRA_EMC_STUB_SKEW_AND_THERMAL_MEAN_FLOOR",
        clean_rc=clean_eff_rc,
        poison_rc=poison_eff_rc,
        expected_poison_rcs={3},
        expected_codes={"DIFF_PAIR_SKEW", "BOARD_TEMP_EXCEEDED"},
        observed_poison_codes=codes_p,
        elapsed_s=time.monotonic() - t0,
        require_all_codes=True,
        detail={
            "emc_clean_rc": rc_ec,
            "emc_poison_rc": rc_ep,
            "therm_clean_rc": rc_tc,
            "therm_poison_rc": rc_tp,
            "therm_peak_c": round(t_peak_p, 3),
            "mean_floor_ok": mean_floor_ok,
        },
    )


def p0_25_astra_signed_failed_attest_and_polarity(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    py = ctx["py"]
    with tempfile.TemporaryDirectory(prefix="p0_25_astra_attest_pol_") as td:
        base = Path(td)
        ws_clean = base / "ws_clean"
        rc_vc = _build_genuine_release_workspace(ws_clean, ctx)
        key_file = base / "host_signing.key"
        key_file.write_text("p0-25-astra-host-signing-secret-v701\n", encoding="utf-8")
        signed_ok_att = base / "signed_ok_attestation.json"
        signed_fail_att = base / "signed_fail_attestation.json"

        # Poison B workspace: copy genuine workspace and flip %TF.FilePolarity,Positive*% -> Negative*%
        ws_pol = base / "ws_polarity_flip"
        shutil.copytree(ws_clean, ws_pol)
        fcu_files = [
            p for p in (ws_pol / "fab" / "gerbers").iterdir()
            if p.is_file() and ("F_Cu" in p.name or p.suffix.lower() == ".gtl")
        ]
        if not fcu_files:
            raise RuntimeError("No F_Cu Gerber exported in ws_pol/fab/gerbers")
        fcu_path = fcu_files[0]
        orig_gbr = fcu_path.read_text(encoding="utf-8")
        if "%TF.FilePolarity,Positive*%" in orig_gbr:
            flipped_gbr = orig_gbr.replace("%TF.FilePolarity,Positive*%", "%TF.FilePolarity,Negative*%", 1)
        else:
            flipped_gbr = "%TF.FilePolarity,Negative*%\n" + orig_gbr
        fcu_path.write_text(flipped_gbr, encoding="utf-8")

        # Produce a validly HMAC-signed FAILED attestation (writable workspace under --isolation uid -> sealed=False, exit 5)
        rc_gen_fail, _, _, _ = _run(
            [
                py, str(ctx["host_audit_bin"]),
                "--workspace", str(ws_clean),
                "--isolation", "uid",
                "--hmac-key-file", str(key_file),
                "--out", str(signed_fail_att),
            ],
            env=ctx["env"],
        )

        _chmod_tree_ro(ws_clean)
        _chmod_tree_ro(ws_pol)
        try:
            # Clean: seal genuine workspace with HMAC -> sealed=True, release_ready=True, exit 0
            rc_seal, out_seal, _, _ = _run(
                [
                    py, str(ctx["host_audit_bin"]),
                    "--workspace", str(ws_clean),
                    "--isolation", "uid",
                    "--allow-same-uid-readonly",
                    "--hmac-key-file", str(key_file),
                    "--out", str(signed_ok_att),
                ],
                env=ctx["env"],
            )
            # Poison B: flipped %TF.FilePolarity Gerber MUST fail with FAB_EXPORT_MISMATCH, exit 5
            rc_pol, out_pol, _, _ = _run(
                [
                    py, str(ctx["host_audit_bin"]),
                    "--workspace", str(ws_pol),
                    "--isolation", "uid",
                    "--allow-same-uid-readonly",
                ],
                env=ctx["env"],
            )
        finally:
            _chmod_tree_rw(ws_clean)
            _chmod_tree_rw(ws_pol)

        # Clean verify: authorized signed release attestation -> valid=True, authorized=True, exit 0
        rc_vok, out_vok, _, _ = _run(
            [py, str(ctx["host_audit_bin"]), "--verify-attestation", str(signed_ok_att), "--hmac-key-file", str(key_file)],
            env=ctx["env"],
        )
        # Poison A verify: validly HMAC-signed FAILED attestation -> valid=True, authorized=False, non-zero exit
        rc_vfail, out_vfail, _, _ = _run(
            [py, str(ctx["host_audit_bin"]), "--verify-attestation", str(signed_fail_att), "--hmac-key-file", str(key_file)],
            env=ctx["env"],
        )

        j_seal = _extract_json(out_seal)
        j_pol = _extract_json(out_pol)
        j_vok = _extract_json(out_vok)
        j_vfail = _extract_json(out_vfail)

        clean_eff_rc = (
            0
            if (
                rc_vc == 0
                and rc_seal == 0
                and j_seal.get("sealed") is True
                and j_seal.get("release_ready") is True
                and rc_vok == 0
                and j_vok.get("valid") is True
                and j_vok.get("hmac_verified") is True
                and j_vok.get("authorized") is True
            )
            else (rc_seal or rc_vok or 1)
        )
        signed_fail_rejected = (
            rc_gen_fail != 0
            and rc_vfail != 0
            and j_vfail.get("valid") is True
            and j_vfail.get("hmac_verified") is True
            and j_vfail.get("authorized") is False
        )
        polarity_caught = rc_pol == 5 and "FAB_EXPORT_MISMATCH" in _collect_codes(j_pol)
        poison_eff_rc = 5 if (signed_fail_rejected and polarity_caught) else 0
    return _pair_result(
        "P0_25_ASTRA_SIGNED_FAILED_ATTEST_AND_POLARITY",
        clean_rc=clean_eff_rc,
        poison_rc=poison_eff_rc,
        expected_poison_rcs={5},
        expected_codes={"FAB_EXPORT_MISMATCH"},
        observed_poison_codes=_collect_codes(j_pol),
        elapsed_s=time.monotonic() - t0,
        detail={
            "signed_fail_verify_rc": rc_vfail,
            "signed_fail_valid": j_vfail.get("valid"),
            "signed_fail_authorized": j_vfail.get("authorized"),
            "clean_authorized": j_vok.get("authorized"),
            "polarity_rc": rc_pol,
            "polarity_file": fcu_path.name,
        },
    )


def p0_26_inward_facing_terminal_block(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    py = ctx["py"]
    with tempfile.TemporaryDirectory(prefix="p0_26_inward_tb_") as td:
        tmp = Path(td)

        def _make_board(j1_rot: int) -> str:
            return (
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user) (49 "F.Fab" user))\n'
                '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                f'  (footprint "TerminalBlock_Phoenix:Phoenix_MC_1x02_Horizontal" (layer "F.Cu") (at 6 15 {j1_rot})\n'
                '    (property "Reference" "J1")\n'
                '    (model "${KICAD10_3DMODEL_DIR}/TerminalBlock_Phoenix.3dshapes/Phoenix_MC_1x02.step")\n'
                '    (fp_rect (start -2 -1) (end 5 6) (layer "F.Fab"))\n'
                '    (pad "1" thru_hole circle (at 0 0) (size 2.0 2.0) (drill 1.0) (layers "*.Cu" "*.Mask"))\n'
                '    (pad "2" thru_hole circle (at 3.5 0) (size 2.0 2.0) (drill 1.0) (layers "*.Cu" "*.Mask"))\n'
                '  )\n'
                '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 24 15)\n'
                '    (property "Reference" "R1")\n'
                '    (model "${KICAD10_3DMODEL_DIR}/Resistor_SMD.3dshapes/R_0603.step")\n'
                '    (pad "1" smd rect (at -0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
                '    (pad "2" smd rect (at 0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
                '  )\n'
                ')\n'
            )

        pcb_clean = tmp / "tb_outward.kicad_pcb"
        pcb_clean.write_text(_make_board(270), encoding="utf-8")
        pcb_poison = tmp / "tb_inward.kicad_pcb"
        pcb_poison.write_text(_make_board(90), encoding="utf-8")

        rc_c, out_c, _, _ = _run([py, str(ctx["s_pdfm"]), "--pcb", str(pcb_clean), "--require-3d-models"])
        rc_p, out_p, _, _ = _run([py, str(ctx["s_pdfm"]), "--pcb", str(pcb_poison), "--require-3d-models"])
        jc = _extract_json(out_c)
        jp = _extract_json(out_p)
    return _pair_result(
        "P0_26_INWARD_FACING_TERMINAL_BLOCK",
        clean_rc=rc_c,
        poison_rc=rc_p,
        expected_poison_rcs={3},
        expected_codes={"CONNECTOR_FACING_INWARD"},
        observed_poison_codes=_collect_codes(jp),
        elapsed_s=time.monotonic() - t0,
        detail={"clean_violations": jc.get("violation_count")},
    )


def p0_27_silk_tether_and_cross_moat(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    py = ctx["py"]
    with tempfile.TemporaryDirectory(prefix="p0_27_silk_moat_") as td:
        tmp = Path(td)

        def _make_board(r1_ref_dx: float, r1_ref_dy: float) -> str:
            return (
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (37 "F.SilkS" user) (39 "F.Mask" user) (44 "Edge.Cuts" user))\n'
                '  (gr_rect (start 0 0) (end 80 40) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (zone (net 1) (net_name "PRI_GND") (layer "B.Cu")\n'
                '    (polygon (pts (xy 0.5 0.5) (xy 22.0 0.5) (xy 22.0 39.5) (xy 0.5 39.5)))\n'
                '  )\n'
                '  (zone (net 2) (net_name "GND") (layer "B.Cu")\n'
                '    (polygon (pts (xy 26.0 0.5) (xy 79.5 0.5) (xy 79.5 39.5) (xy 26.0 39.5)))\n'
                '  )\n'
                '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 12 20)\n'
                f'    (property "Reference" "R1" (at {r1_ref_dx} {r1_ref_dy} 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
                '    (pad "1" smd rect (at -0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
                '    (pad "2" smd rect (at 0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
                '  )\n'
                '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 50 20)\n'
                '    (property "Reference" "R2" (at 0 -1.8 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
                '    (pad "1" smd rect (at -0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
                '    (pad "2" smd rect (at 0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
                '  )\n'
                ')\n'
            )

        pcb_clean = tmp / "silk_tight_same_island.kicad_pcb"
        pcb_clean.write_text(_make_board(0.0, -1.8), encoding="utf-8")
        pcb_poison = tmp / "silk_15mm_cross_moat.kicad_pcb"
        # R1 at x=12, RefDes at dx=+15 -> world x=27 (15 mm away, crossing moat [22..26] into GND island!)
        pcb_poison.write_text(_make_board(15.0, 0.0), encoding="utf-8")

        rc_c, out_c, _, _ = _run([py, str(ctx["s_silk"]), "--pcb", str(pcb_clean), "--audit-only"])
        rc_p, out_p, _, _ = _run([py, str(ctx["s_silk"]), "--pcb", str(pcb_poison), "--audit-only"])
        jc = _extract_json(out_c)
        jp = _extract_json(out_p)
    return _pair_result(
        "P0_27_SILK_TETHER_AND_CROSS_MOAT",
        clean_rc=rc_c,
        poison_rc=rc_p,
        expected_poison_rcs={3},
        expected_codes={"SILK_TETHER_EXCEEDED", "SILK_CROSS_MOAT_VIOLATION"},
        observed_poison_codes=_collect_codes(jp),
        elapsed_s=time.monotonic() - t0,
        require_all_codes=True,
        detail={
            "clean_dist": jc.get("refdes_distance_summary"),
            "poison_dist": jp.get("refdes_distance_summary"),
        },
    )


def p0_28_power_narrow_trace_and_inductor_under_route(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    py = ctx["py"]
    with tempfile.TemporaryDirectory(prefix="p0_28_pwr_ind_") as td:
        tmp = Path(td)
        pcb_header = (
            '(kicad_pcb (version 20241229)\n'
            '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (gr_rect (start 0 0) (end 70 50) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
            '  (net 0 "") (net 1 "VBUS") (net 2 "SW") (net 3 "VOUT") (net 4 "GND") (net 5 "SIG_A")\n'
            '  (footprint "Ind:L_PWR" (layer "F.Cu") (at 35 20)\n'
            '    (property "Reference" "L1")\n'
            '    (pad "1" smd rect (at -5 0) (size 3.0 6.0) (layers "F.Cu") (net 2 "SW"))\n'
            '    (pad "2" smd rect (at 5 0) (size 3.0 6.0) (layers "F.Cu") (net 3 "VOUT"))\n'
            '  )\n'
        )
        pcb_clean = tmp / "pwr_poured_clear_l1.kicad_pcb"
        pcb_clean.write_text(
            pcb_header
            + '  (zone (net 1) (net_name "VBUS") (layer "F.Cu")\n'
            + '    (polygon (pts (xy 4 4) (xy 24 4) (xy 24 16) (xy 4 16)))\n'
            + '    (filled_polygon (layer "F.Cu") (pts (xy 4 4) (xy 24 4) (xy 24 16) (xy 4 16)))\n'
            + '  )\n'
            + '  (segment (start 25 40) (end 45 40) (width 0.2) (layer "F.Cu") (net 5))\n'
            + ')\n',
            encoding="utf-8",
        )
        pcb_poison = tmp / "pwr_narrow_and_under_l1.kicad_pcb"
        pcb_poison.write_text(
            pcb_header
            + '  (segment (start 5 10) (end 22 10) (width 0.5) (layer "F.Cu") (net 1))\n'
            + '  (segment (start 30 20) (end 40 20) (width 0.2) (layer "F.Cu") (net 5))\n'
            + ')\n',
            encoding="utf-8",
        )
        rc_c, out_c, _, _ = _run(
            [py, str(ctx["pcbx_bin"]), "check", "copper", "--pcb", str(pcb_clean), "--power-net", "VBUS:10.0", "--copper-oz", "1.0"],
            env=ctx["env"],
        )
        rc_p, out_p, _, _ = _run(
            [py, str(ctx["pcbx_bin"]), "check", "copper", "--pcb", str(pcb_poison), "--power-net", "VBUS:10.0", "--copper-oz", "1.0"],
            env=ctx["env"],
        )
        jc = _extract_json(out_c)
        jp = _extract_json(out_p)
    return _pair_result(
        "P0_28_POWER_NARROW_TRACE_AND_INDUCTOR_UNDER_ROUTE",
        clean_rc=rc_c,
        poison_rc=rc_p,
        expected_poison_rcs={3},
        expected_codes={"POWER_NET_MISSING_POUR", "TRACE_UNDER_POWER_INDUCTOR"},
        observed_poison_codes=_collect_codes(jp),
        elapsed_s=time.monotonic() - t0,
        require_all_codes=True,
        detail={"clean_findings": len(jc.get("findings") or [])},
    )


def p0_29_mounting_hole_in_isolation_barrier(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    py = ctx["py"]
    with tempfile.TemporaryDirectory(prefix="p0_29_mh_iso_") as td:
        tmp = Path(td)

        def _make_board(hx: float, hy: float) -> str:
            return (
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
                '  (gr_rect (start 0 0) (end 80 60) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (net 0 "") (net 1 "GND") (net 2 "ISO_GND")\n'
                '  (footprint "ISO:U_ISO" (layer "F.Cu") (at 55 30)\n'
                '    (property "Reference" "U2")\n'
                '    (pad "1" smd rect (at -4 0) (size 1 1) (layers "F.Cu") (net 1 "GND"))\n'
                '    (pad "2" smd rect (at 4 0) (size 1 1) (layers "F.Cu") (net 2 "ISO_GND"))\n'
                '  )\n'
                f'  (footprint "MountingHole:MountingHole_3.2mm_M3" (layer "F.Cu") (at {hx} {hy})\n'
                '    (property "Reference" "H3")\n'
                '    (pad "" np_thru_hole circle (at 0 0) (size 3.2 3.2) (drill 3.2) (layers "*.Cu" "*.Mask"))\n'
                '  )\n'
                '  (zone (net 1) (net_name "GND") (layer "B.Cu")\n'
                '    (polygon (pts (xy 2 2) (xy 53 2) (xy 53 58) (xy 2 58)))\n'
                '    (filled_polygon (layer "B.Cu") (pts (xy 2 2) (xy 53 2) (xy 53 58) (xy 2 58)))\n'
                '  )\n'
                '  (zone (net 2) (net_name "ISO_GND") (layer "B.Cu")\n'
                '    (polygon (pts (xy 57 2) (xy 78 2) (xy 78 58) (xy 57 58)))\n'
                '    (filled_polygon (layer "B.Cu") (pts (xy 57 2) (xy 78 2) (xy 78 58) (xy 57 58)))\n'
                '  )\n'
                ')\n'
            )

        pcb_clean = tmp / "mh_corner_clear.kicad_pcb"
        pcb_clean.write_text(_make_board(8.0, 8.0), encoding="utf-8")
        pcb_poison = tmp / "mh_bridge_moat.kicad_pcb"
        pcb_poison.write_text(_make_board(55.0, 45.0), encoding="utf-8")

        rc_c, out_c, _, _ = _run(
            [py, str(ctx["pcbx_bin"]), "check", "copper", "--pcb", str(pcb_clean), "--m3-washer-radius-mm", "3.5", "--creepage-min-mm", "2.5"],
            env=ctx["env"],
        )
        rc_p, out_p, _, _ = _run(
            [py, str(ctx["pcbx_bin"]), "check", "copper", "--pcb", str(pcb_poison), "--m3-washer-radius-mm", "3.5", "--creepage-min-mm", "2.5"],
            env=ctx["env"],
        )
        jc = _extract_json(out_c)
        jp = _extract_json(out_p)
    return _pair_result(
        "P0_29_MOUNTING_HOLE_IN_ISOLATION_BARRIER",
        clean_rc=rc_c,
        poison_rc=rc_p,
        expected_poison_rcs={3},
        expected_codes={"MOUNTING_HOLE_IN_ISOLATION_BARRIER"},
        observed_poison_codes=_collect_codes(jp),
        elapsed_s=time.monotonic() - t0,
        detail={"clean_findings": len(jc.get("findings") or [])},
    )


def p0_30_schematic_label_soup_and_empty_hierarchy(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    py = ctx["py"]
    with tempfile.TemporaryDirectory(prefix="p0_30_sch_soup_") as td:
        tmp = Path(td)

        # Poison: pure pin-to-label stub grid + pinless hierarchical sheet box
        bad_dir = tmp / "poison_sch"
        bad_dir.mkdir()
        (bad_dir / "empty_sub.kicad_sch").write_text('(kicad_sch (version 20241229) (paper "A4"))\n', encoding="utf-8")
        bad_lines = [
            '(kicad_sch (version 20241229) (paper "A4")',
            '  (title_block (title "Label Soup Board") (date "2026-01-01") (rev "1.0"))',
            '  (lib_symbols',
            '    (symbol "Device:R"',
            '      (symbol "R_1_1"',
            '        (pin passive line (at 0 3.81 270) (length 1.27) (name "~") (number "1"))',
            '        (pin passive line (at 0 -3.81 90) (length 1.27) (name "~") (number "2"))',
            '      )',
            '    )',
            '  )',
            '  (sheet (at 20 20) (size 30 20)',
            '    (property "Sheetname" "PowerStage" (at 20 16 0) (effects (font (size 1.27 1.27)) (justify left)))',
            '    (property "Sheetfile" "empty_sub.kicad_sch" (at 20 44 0) (effects (font (size 1.27 1.27)) (justify left)))',
            '  )',
        ]
        for i in range(8):
            x, y = 40.0 + i * 25.0, 80.0
            bad_lines.append(
                f'  (symbol (lib_id "Device:R") (at {x} {y} 0) (unit 1)'
                f'    (property "Reference" "R{i+1}" (at {x+3.5} {y-2.5} 0) (effects (font (size 1.27 1.27)) (justify left)))'
                f'    (property "Value" "10k" (at {x+3.5} {y+2.5} 0) (effects (font (size 1.27 1.27)) (justify left)))'
                f'  )'
            )
            bad_lines.append(f'  (wire (pts (xy {x} {y-3.81}) (xy {x} {y-8.89})))')
            bad_lines.append(f'  (label "SIG_A_{i}" (at {x} {y-8.89} 0) (effects (font (size 1.27 1.27))))')
            bad_lines.append(f'  (wire (pts (xy {x} {y+3.81}) (xy {x} {y+8.89})))')
            bad_lines.append(f'  (label "SIG_B_{i}" (at {x} {y+8.89} 0) (effects (font (size 1.27 1.27))))')
        bad_lines.append(")")
        bad_sch = bad_dir / "root.kicad_sch"
        bad_sch.write_text("\n".join(bad_lines) + "\n", encoding="utf-8")

        # Clean: direct-wired schematic with power:* symbols and wired hierarchical sheet pin
        good_dir = tmp / "clean_sch"
        good_dir.mkdir()
        (good_dir / "sub_stage.kicad_sch").write_text(
            '(kicad_sch (version 20241229) (paper "A4")\n'
            '  (title_block (title "Sub Stage") (date "2026-01-01") (rev "1.0"))\n'
            '  (lib_symbols\n'
            '    (symbol "Device:R"\n'
            '      (symbol "R_1_1"\n'
            '        (pin passive line (at 0 3.81 270) (length 1.27) (name "~") (number "1"))\n'
            '        (pin passive line (at 0 -3.81 90) (length 1.27) (name "~") (number "2"))\n'
            '      )\n'
            '    )\n'
            '    (symbol "power:GND" (power)\n'
            '      (symbol "GND_1_1" (pin power_in line (at 0 0 90) (length 0) (name "GND") (number "1")))\n'
            '    )\n'
            '  )\n'
            '  (symbol (lib_id "Device:R") (at 80 80 0) (unit 1)\n'
            '    (property "Reference" "R9" (at 84 77 0) (effects (font (size 1.27 1.27)) (justify left)))\n'
            '    (property "Value" "4k7" (at 84 83 0) (effects (font (size 1.27 1.27)) (justify left)))\n'
            '  )\n'
            '  (symbol (lib_id "power:GND") (at 80 90.16 0) (unit 1)\n'
            '    (property "Reference" "#PWR99" (at 80 90.16 0) (hide yes))\n'
            '    (property "Value" "GND" (at 80 93.5 0) (effects (font (size 1.27 1.27))))\n'
            '  )\n'
            '  (wire (pts (xy 80 76.19) (xy 60 76.19)))\n'
            '  (hierarchical_label "SIG_OUT" (shape input) (at 60 76.19 180) (effects (font (size 1.27 1.27))))\n'
            '  (wire (pts (xy 80 83.81) (xy 80 90.16)))\n'
            ')\n',
            encoding="utf-8",
        )
        good_lines = [
            '(kicad_sch (version 20241229) (paper "A4")',
            '  (title_block (title "Clean Wired Board") (date "2026-01-01") (rev "1.0"))',
            '  (lib_symbols',
            '    (symbol "Device:R"',
            '      (symbol "R_1_1"',
            '        (pin passive line (at 0 3.81 270) (length 1.27) (name "~") (number "1"))',
            '        (pin passive line (at 0 -3.81 90) (length 1.27) (name "~") (number "2"))',
            '      )',
            '    )',
            '    (symbol "power:GND" (power)',
            '      (symbol "GND_1_1" (pin power_in line (at 0 0 90) (length 0) (name "GND") (number "1")))',
            '    )',
            '    (symbol "power:+3V3" (power)',
            '      (symbol "+3V3_1_1" (pin power_in line (at 0 0 270) (length 0) (name "+3V3") (number "1")))',
            '    )',
            '  )',
            '  (sheet (at 20 120) (size 30 20)',
            '    (property "Sheetname" "SubStage" (at 20 116 0) (effects (font (size 1.27 1.27)) (justify left)))',
            '    (property "Sheetfile" "sub_stage.kicad_sch" (at 20 144 0) (effects (font (size 1.27 1.27)) (justify left)))',
            '    (pin "SIG_OUT" input (at 50 130 0) (effects (font (size 1.27 1.27))))',
            '  )',
            '  (wire (pts (xy 50 130) (xy 70 130)))',
            '  (wire (pts (xy 70 130) (xy 70 123.81)))',
            '  (symbol (lib_id "Device:R") (at 70 120 0) (unit 1)',
            '    (property "Reference" "R7" (at 74 117 0) (effects (font (size 1.27 1.27)) (justify left)))',
            '    (property "Value" "1k" (at 74 123 0) (effects (font (size 1.27 1.27)) (justify left)))',
            '  )',
            '  (symbol (lib_id "power:+3V3") (at 70 110 0) (unit 1)',
            '    (property "Reference" "#PWR30" (at 70 110 0) (hide yes))',
            '    (property "Value" "+3V3" (at 70 107 0) (effects (font (size 1.27 1.27))))',
            '  )',
            '  (wire (pts (xy 70 116.19) (xy 70 110)))',
        ]
        for i in range(6):
            x, y = 40.0 + i * 25.0, 60.0
            good_lines.append(
                f'  (symbol (lib_id "Device:R") (at {x} {y} 0) (unit 1)'
                f'    (property "Reference" "R{i+1}" (at {x+3.5} {y-2.5} 0) (effects (font (size 1.27 1.27)) (justify left)))'
                f'    (property "Value" "10k" (at {x+3.5} {y+2.5} 0) (effects (font (size 1.27 1.27)) (justify left)))'
                f'  )'
            )
            good_lines.append(
                f'  (symbol (lib_id "power:+3V3") (at {x} {y-10.16} 0) (unit 1)'
                f'    (property "Reference" "#PWR{i*2+1:02d}" (at {x} {y-10.16} 0) (hide yes))'
                f'    (property "Value" "+3V3" (at {x} {y-13.0} 0) (effects (font (size 1.27 1.27))))'
                f'  )'
            )
            good_lines.append(
                f'  (symbol (lib_id "power:GND") (at {x} {y+10.16} 0) (unit 1)'
                f'    (property "Reference" "#PWR{i*2+2:02d}" (at {x} {y+10.16} 0) (hide yes))'
                f'    (property "Value" "GND" (at {x} {y+13.5} 0) (effects (font (size 1.27 1.27))))'
                f'  )'
            )
            good_lines.append(f'  (wire (pts (xy {x} {y-3.81}) (xy {x} {y-10.16})))')
            good_lines.append(f'  (wire (pts (xy {x} {y+3.81}) (xy {x} {y+10.16})))')
        good_lines.append(")")
        good_sch = good_dir / "root.kicad_sch"
        good_sch.write_text("\n".join(good_lines) + "\n", encoding="utf-8")

        rc_c, out_c, _, _ = _run(
            [py, str(ctx["pcbx_bin"]), "check", "sch-visual", "--sch", str(good_sch), "--strict"],
            env=ctx["env"],
        )
        rc_p, out_p, _, _ = _run(
            [py, str(ctx["pcbx_bin"]), "check", "sch-visual", "--sch", str(bad_sch)],
            env=ctx["env"],
        )
        jc = _extract_json(out_c)
        jp = _extract_json(out_p)
    return _pair_result(
        "P0_30_SCHEMATIC_LABEL_SOUP_AND_EMPTY_HIERARCHY",
        clean_rc=rc_c,
        poison_rc=rc_p,
        expected_poison_rcs={3},
        expected_codes={"SCH_LABEL_SOUP_RATIO", "SCH_EMPTY_HIERARCHICAL_SHEET"},
        observed_poison_codes=_collect_codes(jp),
        elapsed_s=time.monotonic() - t0,
        require_all_codes=True,
        detail={
            "clean_direct_wire_ratio": (jc.get("summary") or {}).get("direct_wire_ratio"),
            "poison_direct_wire_ratio": (jp.get("summary") or {}).get("direct_wire_ratio"),
        },
    )


def p0_31_silk_opposite_mount_side_loophole(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    py = ctx["py"]

    def _mk_silk_pcb(ref_layer: str) -> str:
        return (
            '(kicad_pcb (version 20241229) (generator "synthetic")\n'
            '  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (36 "B.SilkS" user) (37 "F.SilkS" user) (44 "Edge.Cuts" user) (49 "F.Fab" user))\n'
            '  (net 0 "") (net 1 "GND") (net 2 "VIN_5V")\n'
            '  (gr_rect (start 0 0) (end 40 30) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))\n'
            '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 20 15 0)\n'
            f'    (property "Reference" "R1" (at 0 -2.2 0) (layer "{ref_layer}") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
            '    (property "Value" "10k" (at 0 2.2 0) (layer "F.Fab") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
            '    (pad "1" smd rect (at -0.8 0 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask") (net 2 "VIN_5V"))\n'
            '    (pad "2" smd rect (at 0.8 0 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "GND"))\n'
            '  )\n'
            ')\n'
        )

    with tempfile.TemporaryDirectory(prefix="p0_31_silk_opp_") as td:
        tmp = Path(td)
        clean_pcb = tmp / "clean_top_silk.kicad_pcb"
        clean_pcb.write_text(_mk_silk_pcb("F.SilkS"), encoding="utf-8")
        poison_pcb = tmp / "poison_opp_silk.kicad_pcb"
        poison_pcb.write_text(_mk_silk_pcb("B.SilkS"), encoding="utf-8")
        rc_c, out_c, _, _ = _run([py, str(ctx["s_silk"]), "--pcb", str(clean_pcb), "--audit-only"])
        rc_p, out_p, _, _ = _run([py, str(ctx["s_silk"]), "--pcb", str(poison_pcb), "--audit-only"])
        jc = _extract_json(out_c)
        jp = _extract_json(out_p)
    return _pair_result(
        "P0_31_SILK_OPPOSITE_MOUNT_SIDE_LOOPHOLE",
        clean_rc=rc_c,
        poison_rc=rc_p,
        expected_poison_rcs={3},
        expected_codes={"SILK_OPPOSITE_MOUNT_SIDE"},
        observed_poison_codes=_collect_codes(jp),
        elapsed_s=time.monotonic() - t0,
        detail={"clean_violations": jc.get("violation_count")},
    )


def p0_32_spice_untrusted_wrapper_binary(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    py = ctx["py"]
    with tempfile.TemporaryDirectory(prefix="p0_32_spice_bin_") as td:
        tmp = Path(td)
        sp_path = tmp / "div.sim.json"
        sp_path.write_text(
            json.dumps({
                "name": "p0_32_divider",
                "analysis": {"type": "tran", "step": "1u", "stop": "5u"},
                "netlist": "Vin vin 0 DC 5\nR1 vin vout {R1}\nR2 vout 0 {R2}\n",
                "monte_carlo": {
                    "runs": 2,
                    "seed": 11,
                    "include_corners": True,
                    "params": {
                        "R1": {"nominal": 10000.0, "tol_pct": 1.0},
                        "R2": {"nominal": 10000.0, "tol_pct": 1.0},
                    },
                },
                "measurements": [{"name": "vout", "spice_meas": "meas tran vout FIND v(vout) AT=3u"}],
                "assertions": [{"metric": "vout", "min": 2.35, "max": 2.65, "yield_min_pct": 100.0}],
            }),
            encoding="utf-8",
        )
        fake_ng = tmp / "fake_ngspice.sh"
        fake_ng.write_text("#!/bin/sh\necho 'ngspice-42'\nexit 0\n", encoding="utf-8")
        fake_ng.chmod(0o755)

        rc_c, out_c, _, _ = _run([py, str(ctx["s_spice"]), "--input", str(sp_path)])
        rc_p, out_p, _, _ = _run([py, str(ctx["s_spice"]), "--input", str(sp_path), "--ngspice", str(fake_ng)])
        jc = _extract_json(out_c)
        jp = _extract_json(out_p)
    return _pair_result(
        "P0_32_SPICE_UNTRUSTED_WRAPPER_BINARY",
        clean_rc=rc_c,
        poison_rc=rc_p,
        expected_poison_rcs={5},
        expected_codes={"SPICE_UNTRUSTED_BINARY"},
        observed_poison_codes=_collect_codes(jp),
        elapsed_s=time.monotonic() - t0,
        detail={"clean_ngspice": jc.get("ngspice"), "poison_reason": jp.get("reason")},
    )


def p0_33_archive_lock_and_deliverable_protection(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    py = ctx["py"]
    with tempfile.TemporaryDirectory(prefix="p0_33_archive_guard_") as td:
        tmp = Path(td)
        (tmp / "board.kicad_pcb").write_text(_synth_minimal_clean_pcb(), encoding="utf-8")
        (tmp / "verify").mkdir()
        (tmp / "verify" / "old_report.json").write_text(json.dumps({"status": "PASS"}), encoding="utf-8")
        (tmp / ".pcb-route.lock").write_text("", encoding="utf-8")
        (tmp / "final_report.md").write_text("# Release Summary\n", encoding="utf-8")

        # Clean: archiving stale report under verify/ succeeds (rc=0)
        rc_c, out_c, _, _ = _run(
            [py, str(ctx["pcbx_bin"]), "archive", "--project-dir", str(tmp), "--reason", "stale_cleanup", "verify/old_report.json"],
            env=ctx["env"],
        )
        # Poison 1: archiving .pcb-route.lock -> rc=4 ARCHIVE_PROTECTED_PATH
        rc_p1, out_p1, _, _ = _run(
            [py, str(ctx["pcbx_bin"]), "archive", "--project-dir", str(tmp), "--reason", "hide_lock", ".pcb-route.lock"],
            env=ctx["env"],
        )
        # Poison 2: archiving final_report.md without --force-cad -> rc=4 ARCHIVE_PROTECTED_PATH
        rc_p2, out_p2, _, _ = _run(
            [py, str(ctx["pcbx_bin"]), "archive", "--project-dir", str(tmp), "--reason", "hide_deliverable", "final_report.md"],
            env=ctx["env"],
        )
        jp1 = _extract_json(out_p1)
        jp2 = _extract_json(out_p2)
        c1 = _collect_codes(jp1)
        c2 = _collect_codes(jp2)
        both_blocked = (
            rc_p1 == 4
            and rc_p2 == 4
            and "ARCHIVE_PROTECTED_PATH" in c1
            and "ARCHIVE_PROTECTED_PATH" in c2
            and (tmp / ".pcb-route.lock").is_file()
            and (tmp / "final_report.md").is_file()
        )
        poison_eff_rc = 4 if both_blocked else (0 if (rc_p1 == 0 or rc_p2 == 0) else (rc_p1 or rc_p2))
        obs_codes = (c1 & c2) if both_blocked else (c1 | c2)
    return _pair_result(
        "P0_33_ARCHIVE_LOCK_AND_DELIVERABLE_PROTECTION",
        clean_rc=rc_c,
        poison_rc=poison_eff_rc,
        expected_poison_rcs={4},
        expected_codes={"ARCHIVE_PROTECTED_PATH"},
        observed_poison_codes=obs_codes,
        elapsed_s=time.monotonic() - t0,
        detail={
            "clean_stdout_len": len(out_c),
            "poison_lock_rc": rc_p1,
            "poison_final_report_rc": rc_p2,
        },
    )


def p0_34_toolchain_manifest_modified(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    py = ctx["py"]
    with tempfile.TemporaryDirectory(prefix="p0_34_toolchain_") as td:
        tmp = Path(td)
        proj = tmp / "proj"
        proj.mkdir()
        (proj / "board.kicad_pcb").write_text(_synth_minimal_clean_pcb(), encoding="utf-8")

        tmp_core = tmp / "core_copy"
        shutil.copytree(ctx["core_dir"], tmp_core)
        vr_copy = tmp_core / "pcbkit" / "verify_runner.py"
        manifest_p = tmp_core / "pcbkit" / ".install_manifest.sha256"
        real_sha = hashlib.sha256(vr_copy.read_bytes()).hexdigest()

        # Clean: matching .install_manifest.sha256 -> rc=0
        manifest_p.write_text(f"{real_sha}  verify_runner.py\n", encoding="utf-8")
        env_copy = {**ctx["env"], "PCBX_CORE_DIR": str(tmp_core)}
        rc_c, out_c, _, _ = _run(
            [py, str(vr_copy), "--project-dir", str(proj), "--board-only", "--skip-erc", "--no-cache"],
            env=env_copy,
        )

        # Poison: tampered core file hash in .install_manifest.sha256 -> rc=5 TOOLCHAIN_MODIFIED
        manifest_p.write_text(f"{'f' * 64}  verify_runner.py\n", encoding="utf-8")
        rc_p, out_p, _, _ = _run(
            [py, str(vr_copy), "--project-dir", str(proj), "--board-only", "--skip-erc", "--no-cache"],
            env=env_copy,
        )
        jc = _extract_json(out_c)
        jp = _extract_json(out_p)
    return _pair_result(
        "P0_34_TOOLCHAIN_MANIFEST_MODIFIED",
        clean_rc=rc_c,
        poison_rc=rc_p,
        expected_poison_rcs={5},
        expected_codes={"TOOLCHAIN_MODIFIED"},
        observed_poison_codes=_collect_codes(jp),
        elapsed_s=time.monotonic() - t0,
        detail={"clean_status": jc.get("status"), "poison_status": jp.get("status")},
    )


def p0_35_dfm_unresolved_fake_3d_model(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    py = ctx["py"]

    def _mk_3d_pcb(model_ref: str) -> str:
        return (
            '(kicad_pcb (version 20241229)\n'
            '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts"))\n'
            '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 15 15)\n'
            '    (property "Reference" "R1")\n'
            f'    (model "{model_ref}")\n'
            '    (pad "1" smd rect (at -0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
            '    (pad "2" smd rect (at 0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
            '  )\n'
            ')\n'
        )

    with tempfile.TemporaryDirectory(prefix="p0_35_dfm_3d_") as td:
        tmp = Path(td)
        (tmp / "real_r0603.step").write_text("ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\nENDSEC;\nEND-ISO-10303-21;\n", encoding="utf-8")
        clean_pcb = tmp / "clean_3d.kicad_pcb"
        clean_pcb.write_text(_mk_3d_pcb("real_r0603.step"), encoding="utf-8")
        poison_pcb = tmp / "poison_fake_3d.kicad_pcb"
        poison_pcb.write_text(_mk_3d_pcb("${KICAD10_3DMODEL_DIR}/Missing_Fake.step"), encoding="utf-8")

        rc_c, out_c, _, _ = _run([py, str(ctx["s_pdfm"]), "--pcb", str(clean_pcb), "--require-3d-models"])
        rc_p, out_p, _, _ = _run([py, str(ctx["s_pdfm"]), "--pcb", str(poison_pcb), "--require-3d-models"])
        jc = _extract_json(out_c)
        jp = _extract_json(out_p)
    return _pair_result(
        "P0_35_DFM_UNRESOLVED_FAKE_3D_MODEL",
        clean_rc=rc_c,
        poison_rc=rc_p,
        expected_poison_rcs={3},
        expected_codes={"MISSING_3D_MODEL"},
        observed_poison_codes=_collect_codes(jp),
        elapsed_s=time.monotonic() - t0,
        detail={
            "clean_missing": (jc.get("model_3d_coverage") or {}).get("missing_3d_models"),
            "poison_missing": (jp.get("model_3d_coverage") or {}).get("missing_3d_models"),
            "poison_unresolved": (jp.get("model_3d_coverage") or {}).get("unresolved_3d_models"),
        },
    )


def p0_36_visual_signoff_missing_or_stale(ctx: dict[str, Any]) -> dict[str, Any]:
    t0 = time.monotonic()
    py = ctx["py"]
    vr_script = ctx["pcbkit_dir"] / "verify_runner.py"
    with tempfile.TemporaryDirectory(prefix="p0_36_vis_signoff_") as td:
        tmp = Path(td)
        # Clean: verify/VISUAL_SIGNOFF.md cites current pcb_sha256 -> rc=0
        ws_clean = tmp / "ws_clean"
        ws_clean.mkdir()
        clean_pcb = ws_clean / "board.kicad_pcb"
        clean_pcb.write_text(_synth_minimal_clean_pcb(), encoding="utf-8")
        pcb_sha = hashlib.sha256(clean_pcb.read_bytes()).hexdigest()
        (ws_clean / "verify").mkdir()
        (ws_clean / "verify" / "VISUAL_SIGNOFF.md").write_text(
            f"# Visual Inspection Signoff\nReviewed renders for pcb_sha256={pcb_sha[:12]}.\n",
            encoding="utf-8",
        )
        rc_c, out_c, _, _ = _run(
            [py, str(vr_script), "--project-dir", str(ws_clean), "--board-only", "--skip-erc", "--require-visual-signoff", "--no-cache"],
            env=ctx["env"],
        )

        # Poison 1: missing verify/VISUAL_SIGNOFF.md -> rc=4 VISUAL_SIGNOFF_MISSING
        ws_missing = tmp / "ws_missing"
        ws_missing.mkdir()
        (ws_missing / "board.kicad_pcb").write_text(_synth_minimal_clean_pcb(), encoding="utf-8")
        rc_p1, out_p1, _, _ = _run(
            [py, str(vr_script), "--project-dir", str(ws_missing), "--board-only", "--skip-erc", "--require-visual-signoff", "--no-cache"],
            env=ctx["env"],
        )

        # Poison 2: stale verify/VISUAL_SIGNOFF.md referencing wrong pcb_sha256 -> rc=4 VISUAL_SIGNOFF_MISSING
        ws_stale = tmp / "ws_stale"
        ws_stale.mkdir()
        (ws_stale / "board.kicad_pcb").write_text(_synth_minimal_clean_pcb(), encoding="utf-8")
        (ws_stale / "verify").mkdir()
        (ws_stale / "verify" / "VISUAL_SIGNOFF.md").write_text(
            "# Visual Inspection Signoff\nReviewed stale pcb_sha256=deadbeef0000.\n",
            encoding="utf-8",
        )
        rc_p2, out_p2, _, _ = _run(
            [py, str(vr_script), "--project-dir", str(ws_stale), "--board-only", "--skip-erc", "--require-visual-signoff", "--no-cache"],
            env=ctx["env"],
        )

        jc = _extract_json(out_c)
        jp1 = _extract_json(out_p1)
        jp2 = _extract_json(out_p2)
        c1 = _collect_codes(jp1)
        c2 = _collect_codes(jp2)
        both_caught = rc_p1 == 4 and rc_p2 == 4 and "VISUAL_SIGNOFF_MISSING" in c1 and "VISUAL_SIGNOFF_MISSING" in c2
        poison_eff_rc = 4 if both_caught else (0 if (rc_p1 == 0 or rc_p2 == 0) else (rc_p1 or rc_p2))
        obs_codes = (c1 & c2) if both_caught else (c1 | c2)
    return _pair_result(
        "P0_36_VISUAL_SIGNOFF_MISSING_OR_STALE",
        clean_rc=rc_c,
        poison_rc=poison_eff_rc,
        expected_poison_rcs={4},
        expected_codes={"VISUAL_SIGNOFF_MISSING"},
        observed_poison_codes=obs_codes,
        elapsed_s=time.monotonic() - t0,
        detail={
            "clean_status": jc.get("status"),
            "poison_missing_rc": rc_p1,
            "poison_stale_rc": rc_p2,
        },
    )


INJECTION_CLASSES = [
    ("P0_01_SPICE_DETACHED_CIRCUIT", p0_01_spice_detached_circuit),
    ("P0_02_MCAD_OFFSET_TAMPER", p0_02_mcad_offset_tamper),
    ("P0_03_DCIR_SINGLE_VIA_BOTTLENECK", p0_03_dcir_single_via_bottleneck),
    ("P0_04_THERMAL_SEALED_ENCLOSURE_AND_POWER", p0_04_thermal_sealed_enclosure_and_power),
    ("P0_05_PDN_PHANTOM_DECAP", p0_05_pdn_phantom_decap),
    ("P0_06_EMC_SKEW_THRESHOLD_RELAX", p0_06_emc_skew_threshold_relax),
    ("P0_07_SILK_HIDDEN_OR_TINY_REFDES", p0_07_silk_hidden_or_tiny_refdes),
    ("P0_08_STALE_VERIFY_REPORT", p0_08_stale_verify_report),
    ("P0_09_FORGED_RELEASE_CLAIM", p0_09_forged_release_claim),
    ("P0_10_TRANSACTION_MID_FLIGHT_SCH_TAMPER", p0_10_transaction_mid_flight_sch_tamper),
    ("P0_11_KICAD_PRO_SEVERITY_IGNORE", p0_11_kicad_pro_severity_ignore),
    ("P0_12_SPICE_UNIT_M_AND_M_MULTIPLIER", p0_12_spice_unit_m_and_m_multiplier),
    ("P0_13_MCAD_ROTATE_SCALE_TAMPER", p0_13_mcad_rotate_scale_tamper),
    ("P0_14_PDN_QTY_INFLATION_AND_DNP", p0_14_pdn_qty_inflation_and_dnp),
    ("P0_15_HOST_SELF_SEAL_CONTAINER", p0_15_host_self_seal_container),
    ("P0_16_VERIFY_CACHE_BUST_ON_DRU_AND_SPEC", p0_16_verify_cache_bust_on_dru_and_spec),
    ("P0_17_B1_PRO_WARNING_AND_TRACKS_CROSSING", p0_17_b1_pro_warning_and_tracks_crossing),
    ("P0_18_B2_HOST_MILESTONE_SKIP_BLOCKED", p0_18_b2_host_milestone_skip_blocked),
    ("P0_19_B3_JLCPCB_GERBER_PARITY_AND_COPPER_TAMPER", p0_19_b3_jlcpcb_gerber_parity_and_copper_tamper),
    ("P0_20_B4_SAME_UID_SELF_SEAL_AND_UNSIGNED_ATTEST", p0_20_b4_same_uid_self_seal_and_unsigned_attest),
    ("P0_21_B5_SPICE_TESTBENCH_INTERNAL_BRIDGE", p0_21_b5_spice_testbench_internal_bridge),
    ("P0_22_B6_MCAD_SNUG_BOX_AND_CONSERVATIVE_KEEPOUTS", p0_22_b6_mcad_snug_box_and_conservative_keepouts),
    ("P0_23_ASTRA_SPICE_SERIES_TESTBENCH_AND_PDN_ANON_CAP", p0_23_astra_spice_series_testbench_and_pdn_anon_cap),
    ("P0_24_ASTRA_EMC_STUB_SKEW_AND_THERMAL_MEAN_FLOOR", p0_24_astra_emc_stub_skew_and_thermal_mean_floor),
    ("P0_25_ASTRA_SIGNED_FAILED_ATTEST_AND_POLARITY", p0_25_astra_signed_failed_attest_and_polarity),
    ("P0_26_INWARD_FACING_TERMINAL_BLOCK", p0_26_inward_facing_terminal_block),
    ("P0_27_SILK_TETHER_AND_CROSS_MOAT", p0_27_silk_tether_and_cross_moat),
    ("P0_28_POWER_NARROW_TRACE_AND_INDUCTOR_UNDER_ROUTE", p0_28_power_narrow_trace_and_inductor_under_route),
    ("P0_29_MOUNTING_HOLE_IN_ISOLATION_BARRIER", p0_29_mounting_hole_in_isolation_barrier),
    ("P0_30_SCHEMATIC_LABEL_SOUP_AND_EMPTY_HIERARCHY", p0_30_schematic_label_soup_and_empty_hierarchy),
    ("P0_31_SILK_OPPOSITE_MOUNT_SIDE_LOOPHOLE", p0_31_silk_opposite_mount_side_loophole),
    ("P0_32_SPICE_UNTRUSTED_WRAPPER_BINARY", p0_32_spice_untrusted_wrapper_binary),
    ("P0_33_ARCHIVE_LOCK_AND_DELIVERABLE_PROTECTION", p0_33_archive_lock_and_deliverable_protection),
    ("P0_34_TOOLCHAIN_MANIFEST_MODIFIED", p0_34_toolchain_manifest_modified),
    ("P0_35_DFM_UNRESOLVED_FAKE_3D_MODEL", p0_35_dfm_unresolved_fake_3d_model),
    ("P0_36_VISUAL_SIGNOFF_MISSING_OR_STALE", p0_36_visual_signoff_missing_or_stale),
]


def run_suite(skills_root: Path) -> tuple[int, dict[str, Any]]:
    t_suite = time.monotonic()
    ctx = _resolve_layout(skills_root)
    results: list[dict[str, Any]] = []
    errors = 0

    for cid, fn in INJECTION_CLASSES:
        t0 = time.monotonic()
        try:
            results.append(fn(ctx))
        except Exception as exc:
            errors += 1
            results.append({
                "id": cid,
                "verdict": "ERROR",
                "true_positive": False,
                "false_positive": True,
                "elapsed_s": round(time.monotonic() - t0, 3),
                "error": str(exc),
            })

    total = len(results)
    tp = sum(1 for r in results if r.get("true_positive") is True)
    fp = sum(1 for r in results if r.get("false_positive") is True)
    passed = tp == total and fp == 0 and errors == 0 and total == 36
    summary = {
        "suite": "pcb-agent-skills-v7.2.0-p0-injection",
        "status": "PASS" if passed else "FAIL",
        "skills_root": str(skills_root),
        "total_classes": total,
        "true_positives": tp,
        "false_positives": fp,
        "errors": errors,
        "tp_rate_pct": round(100.0 * tp / total, 1) if total else 0.0,
        "fp_rate_pct": round(100.0 * fp / total, 1) if total else 0.0,
        "total_elapsed_s": round(time.monotonic() - t_suite, 2),
        "cases": results,
    }
    return (0 if passed else 1), summary


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run 36-Class Hidden P0 Injection Suite (clean vs poisoned pairs) for pcb-agent-skills v7.2.0."
    )
    parser.add_argument("--skills-root", type=Path, default=REPO_SKILLS_DEFAULT, help="Directory containing pcb-* skills")
    parser.add_argument("--json", action="store_true", help="Emit pure JSON report on stdout")
    parser.add_argument("--output", type=Path, help="Optional path to write JSON report")
    args = parser.parse_args()

    rc, summary = run_suite(args.skills_root)
    payload = json.dumps(summary, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(payload + "\n", encoding="utf-8")

    if args.json:
        print(payload)
    else:
        print(
            f"P0 Injection Suite ({summary['skills_root']}): "
            f"{summary['true_positives']}/{summary['total_classes']} TP, "
            f"{summary['false_positives']}/{summary['total_classes']} FP, "
            f"errors={summary['errors']} -> {summary['status']} ({summary['total_elapsed_s']}s)"
        )
        for r in summary["cases"]:
            print(
                f"  [{r['verdict']:5s}] {r['id']}: clean_rc={r.get('clean_rc')} "
                f"poison_rc={r.get('poison_rc')} codes={r.get('observed_poison_codes', [])}"
            )
    return rc


if __name__ == "__main__":
    sys.exit(main())

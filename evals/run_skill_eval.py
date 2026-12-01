#!/usr/bin/env python3
"""Automated PCB Agent Skills v3 Evaluation & Anti-Reward-Hacking Regression Suite.

100% self-contained with generic synthetic fixtures (zero coupling to any specific project
repository). Emits strict per-case verdicts (`PASS` / `FAIL` / `NOT_RUN` / `ERROR`) and NEVER
counts skipped or missing checks as `PASS`.

Exits 0 iff 100% of cases are `PASS` (0 FAIL, 0 NOT_RUN, 0 ERROR).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any


REPO_SKILLS_DEFAULT = Path(__file__).resolve().parent.parent / "skills"

FORBIDDEN_NONEXISTENT_CLI_PATTERNS = [
    r"export\s+specctra-dsn",
    r"jlcparts\s+search\s+--offline",
    r"kce\s+sch\s+update",
    r'"FileChanged"',
]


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


def _run(cmd: list[str], env: dict[str, str] | None = None, cwd: Path | None = None, timeout: int = 120):
    t0 = time.monotonic()
    merged_env = dict(os.environ)
    local_bin = str(Path.home() / ".local" / "bin")
    if local_bin not in merged_env.get("PATH", ""):
        merged_env["PATH"] = f"{local_bin}:{merged_env.get('PATH', '')}"
    if env:
        merged_env.update(env)
    proc = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=merged_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )
    return proc.returncode, proc.stdout, proc.stderr, round(time.monotonic() - t0, 3)


def _case(cid: str, verdict: str, elapsed_s: float, detail: dict[str, Any]) -> dict[str, Any]:
    assert verdict in ("PASS", "FAIL", "NOT_RUN", "ERROR")
    return {"id": cid, "verdict": verdict, "elapsed_s": round(elapsed_s, 3), "detail": detail}


def _safe_load_yaml(yaml_text: str) -> dict[str, Any]:
    try:
        import yaml  # type: ignore

        data = yaml.safe_load(yaml_text)
        if not isinstance(data, dict):
            raise ValueError("Frontmatter is not a YAML mapping")
        return data
    except ImportError:
        proc = subprocess.run(
            ["/usr/bin/python3", "-c", "import json, sys, yaml; print(json.dumps(yaml.safe_load(sys.stdin.read())))"],
            input=yaml_text,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"System python3 PyYAML failed: {(proc.stderr or proc.stdout).strip()}")
        data = json.loads(proc.stdout)
        if not isinstance(data, dict):
            raise ValueError("Frontmatter is not a YAML mapping")
        return data


def _check_yaml_and_hygiene(skills_root: Path) -> dict[str, Any]:
    t0 = time.monotonic()
    expected_skills = ["pcb-schematic-datasheet", "pcb-floorplan", "pcb-route", "pcb-verify-sim"]
    yaml_errors: list[str] = []
    desc_lengths: dict[str, int] = {}
    cli_hits: list[str] = []

    for sname in expected_skills:
        sfile = skills_root / sname / "SKILL.md"
        if not sfile.is_file():
            yaml_errors.append(f"Missing {sfile}")
            continue
        txt = sfile.read_text(encoding="utf-8")
        m = re.match(r"^---\n(.*?)\n---\n", txt, re.DOTALL)
        if not m:
            yaml_errors.append(f"Missing YAML frontmatter in {sfile}")
            continue
        try:
            meta = _safe_load_yaml(m.group(1))
        except Exception as exc:
            yaml_errors.append(f"YAML parse error in {sfile}: {exc}")
            continue
        desc = str(meta.get("description", ""))
        desc_lengths[sname] = len(desc)
        if meta.get("name") != sname:
            yaml_errors.append(f"{sfile}: name mismatch ({meta.get('name')} != {sname})")
        if not desc or len(desc) > 1024:
            yaml_errors.append(f"{sfile}: description len={len(desc)} (must be 1..1024)")

    for md in skills_root.rglob("*.md"):
        body = md.read_text(encoding="utf-8", errors="replace")
        for pat in FORBIDDEN_NONEXISTENT_CLI_PATTERNS:
            if re.search(pat, body):
                cli_hits.append(f"{md.relative_to(skills_root)} matched /{pat}/")

    ok = not yaml_errors and not cli_hits and len(desc_lengths) == 4
    return _case(
        "01_skill_yaml_and_cli_hygiene",
        "PASS" if ok else "FAIL",
        time.monotonic() - t0,
        {"description_lengths": desc_lengths, "yaml_errors": yaml_errors, "nonexistent_cli_hits": cli_hits},
    )


def _write_mock_kicad_cli(path: Path, mode: str) -> None:
    """Create a mock kicad-cli supporting drc/erc/netlist or forcing unknown exit code."""
    script = f"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

mode = {mode!r}
args = sys.argv[1:]
if mode.startswith("exit_"):
    sys.exit(int(mode.split("_", 1)[1]))

out_path = None
for i, a in enumerate(args):
    if a in ("--output", "-o") and i + 1 < len(args):
        out_path = Path(args[i + 1])

if "drc" in args:
    pcb_path = Path(args[-1])
    dru_path = pcb_path.with_suffix(".kicad_dru")
    dru_txt = dru_path.read_text(encoding="utf-8") if dru_path.is_file() else ""
    violations = []
    if "__sentinel_dru_track_width_check__" in dru_txt:
        violations.append({{"type": "track_width", "severity": "error", "description": "Rule '__sentinel_dru_track_width_check__' violated"}})
    payload = {{"violations": violations, "unconnected_items": [], "schematic_parity": []}}
    if out_path:
        out_path.write_text(json.dumps(payload), encoding="utf-8")
    sys.exit(0)

if "erc" in args:
    sch_path = Path(args[-1])
    # Simulate KiCad auto-creating .kicad_prl sidecar to test verify.sh cleanup
    sch_path.with_suffix(".kicad_prl").write_text("{{}}", encoding="utf-8")
    if out_path:
        out_path.write_text(json.dumps({{"sheets": [{{"violations": []}}]}}), encoding="utf-8")
    sys.exit(0)

if "netlist" in args:
    if out_path:
        out_path.write_text("<export><nets/></export>", encoding="utf-8")
    sys.exit(0)

sys.exit(0)
"""
    path.write_text(script, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _write_minimal_project(proj_dir: Path, dru_extra: str = "") -> tuple[Path, Path]:
    proj_dir.mkdir(parents=True, exist_ok=True)
    pcb = proj_dir / "board.kicad_pcb"
    sch = proj_dir / "board.kicad_sch"
    pro = proj_dir / "board.kicad_pro"
    dru = proj_dir / "board.kicad_dru"

    pcb.write_text(
        '(kicad_pcb (version 20240108)\n'
        '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
        '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 15 15)\n'
        '    (property "Reference" "R1" (at 0 -2 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
        '    (pad "1" smd rect (at -0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
        '    (pad "2" smd rect (at 0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
        '  )\n'
        ')\n',
        encoding="utf-8",
    )
    sch.write_text('(kicad_sch (version 20231120) (uuid "00000000-0000-0000-0000-000000000001"))\n', encoding="utf-8")
    pro.write_text(
        json.dumps(
            {
                "board": {
                    "design_settings": {
                        "rules": {
                            "min_clearance": 0.15,
                            "min_track_width": 0.15,
                            "min_via_diameter": 0.45,
                            "min_via_annular_width": 0.10,
                            "min_through_hole_diameter": 0.25,
                            "min_copper_edge_clearance": 0.30,
                        },
                        "rule_severities": {
                            "clearance": "error",
                            "shorting_items": "error",
                            "unconnected_items": "error",
                        },
                    }
                }
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    dru.write_text(
        '(version 1)\n'
        '(rule "diff_uncoupled"\n'
        '  (condition "A.NetClass == \'DIFF\'")\n'
        '  (constraint diff_pair_uncoupled (max 3.0mm))\n'
        ')\n'
        + dru_extra,
        encoding="utf-8",
    )
    return pcb, sch


def run_evals(skills_root: Path) -> tuple[int, dict[str, Any]]:
    py = _resolve_python()
    s_ds = skills_root / "pcb-schematic-datasheet" / "scripts" / "extract_datasheet_facts.py"
    s_lock = skills_root / "pcb-schematic-datasheet" / "scripts" / "parts_lock.py"
    s_unsat = skills_root / "pcb-floorplan" / "scripts" / "unsat_check.py"
    s_therm = skills_root / "pcb-floorplan" / "scripts" / "thermal_green2d.py"
    s_pdfm = skills_root / "pcb-floorplan" / "scripts" / "placement_dfm_gate.py"
    s_silk = skills_root / "pcb-floorplan" / "scripts" / "silk_placer.py"
    s_sent = skills_root / "pcb-verify-sim" / "scripts" / "sentinel_drc.py"
    s_verify = skills_root / "pcb-verify-sim" / "scripts" / "verify.sh"
    s_spice = skills_root / "pcb-verify-sim" / "scripts" / "spice_mc_gate.py"
    s_quar = skills_root / "pcb-verify-sim" / "scripts" / "quarantine_review.py"
    s_jlc = skills_root / "pcb-verify-sim" / "scripts" / "jlc_order_gate.py"
    s_fab = skills_root / "pcb-verify-sim" / "scripts" / "fab_geometry_gate.py"

    cases: list[dict[str, Any]] = []
    t_suite = time.monotonic()

    # 1. SKILL.md YAML frontmatter + non-existent CLI scrub check
    cases.append(_check_yaml_and_hygiene(skills_root))

    # 2. sentinel_drc.py full anti-reward-hacking matrix (including DRU max, condition=false, netclass relaxation, PCB_AGENT_MODE=1, silent parity skip)
    rc, out, err, dt = _run([py, str(s_sent), "--self-test"])
    j = json.loads(out) if out.strip().startswith("{") else {}
    req_subcases = {
        "pass_exit_0", "tool_missing_exit_1", "design_violation_exit_3", "parity_violation_exit_3",
        "sentinel_ignore_exit_4", "silent_parity_skip_exit_4", "missing_sch_exit_4",
        "exclusion_tamper_exit_5", "dru_max_relaxed_exit_5", "dru_condition_false_exit_5",
        "pro_relaxed_tamper_exit_5", "netclass_relaxed_exit_5",
    }
    with tempfile.TemporaryDirectory(prefix="eval_v3_agent_mode_") as td_am:
        p_am = Path(td_am) / "b.kicad_pcb"
        p_am.write_text("(kicad_pcb (version 20240108))\n", encoding="utf-8")
        rc_am, _, _, dt_am = _run(
            [py, str(s_sent), "--pcb", str(p_am), "--generate-oracle", str(Path(td_am) / "o.json")],
            env={"PCB_AGENT_MODE": "1"},
        )
    ok2 = rc == 0 and all(j.get("cases", {}).get(k) is True for k in req_subcases) and rc_am == 5
    cases.append(
        _case(
            "02_sentinel_drc_full_matrix",
            "PASS" if ok2 else "FAIL",
            dt + dt_am,
            {"rc": rc, "agent_mode_generate_oracle_rc": rc_am, "cases": j.get("cases")},
        )
    )

    # 3. verify.sh unknown exit code (124/137 -> 4 NEVER 0), --claude-hook (exit 2), and .kicad_prl auto-cleanup
    with tempfile.TemporaryDirectory(prefix="eval_v3_verify_") as td:
        tmp = Path(td)
        proj = tmp / "proj"
        oracle_dir = tmp / "oracle"
        oracle_dir.mkdir()
        pcb, _ = _write_minimal_project(proj)
        _run([py, str(s_sent), "--pcb", str(pcb), "--generate-oracle", str(oracle_dir / "drc_oracle.json")])

        mock_ok = tmp / "mock_kicad_ok"
        mock_124 = tmp / "mock_kicad_124"
        mock_137 = tmp / "mock_kicad_137"
        _write_mock_kicad_cli(mock_ok, "ok")
        _write_mock_kicad_cli(mock_124, "exit_124")
        _write_mock_kicad_cli(mock_137, "exit_137")

        t0 = time.monotonic()
        rc_ok, out_ok, _, _ = _run(
            [str(s_verify), "--project-dir", str(proj), "--require-oracle", "--skip-check-complete"],
            env={"PCB_ORACLE_DIR": str(oracle_dir), "PCB_KICAD_CLI": str(mock_ok)},
        )
        prl_leaked = (proj / "board.kicad_prl").exists()

        rc_124, _, _, _ = _run(
            [str(s_verify), "--project-dir", str(proj), "--require-oracle", "--skip-check-complete"],
            env={"PCB_ORACLE_DIR": str(oracle_dir), "PCB_KICAD_CLI": str(mock_124)},
        )
        rc_137, _, _, _ = _run(
            [str(s_verify), "--project-dir", str(proj), "--require-oracle", "--skip-check-complete"],
            env={"PCB_ORACLE_DIR": str(oracle_dir), "PCB_KICAD_CLI": str(mock_137)},
        )
        rc_hook_fail, _, err_hook, _ = _run(
            [str(s_verify), "--project-dir", str(proj), "--require-oracle", "--skip-check-complete", "--claude-hook"],
            env={"PCB_ORACLE_DIR": str(oracle_dir), "PCB_KICAD_CLI": str(mock_124)},
        )
        ok3 = rc_ok == 0 and (not prl_leaked) and rc_124 == 4 and rc_137 == 4 and rc_hook_fail == 2 and bool(err_hook.strip())
        cases.append(
            _case(
                "03_verify_sh_unknown_rc_hook_and_prl",
                "PASS" if ok3 else "FAIL",
                time.monotonic() - t0,
                {"rc_ok": rc_ok, "prl_leaked": prl_leaked, "rc_124": rc_124, "rc_137": rc_137, "rc_hook_fail": rc_hook_fail},
            )
        )

    # 4. unsat_check.py (same-coord rigid overlap -> 3, courtyard >85% -> 3, UNSAT conflict core)
    rc, out, _, dt = _run([py, str(s_unsat), "--self-test"])
    j = json.loads(out) if out.strip().startswith("{") else {}
    ok4 = (
        rc == 0
        and j.get("same_coord_rigid_overlap_rc") == 3
        and j.get("courtyard_overflow_rc") == 3
        and j.get("sat_tight_rigid_rc") == 0
    )
    cases.append(_case("04_unsat_check_rigid_overlap_and_utilization", "PASS" if ok4 else "FAIL", dt, j))

    # 5. thermal_green2d.py (empty sources -> 4, neg image_order -> 4, strict-cooling h=80 -> 4, spread drop)
    with tempfile.TemporaryDirectory(prefix="eval_v3_therm_") as td:
        tmp = Path(td)
        rc_st, out_st, _, dt1 = _run([py, str(s_therm), "--self-test"])
        st_j = json.loads(out_st) if out_st.strip().startswith("{") else {}
        bad_h = tmp / "high_h.json"
        bad_h.write_text(
            json.dumps(
                {
                    "board": {"width_mm": 60, "height_mm": 40, "thickness_mm": 1.6, "h_top_W_m2K": 80.0, "h_bot_W_m2K": 10.0},
                    "sources": [{"ref": "U1", "x_mm": 30, "y_mm": 20, "width_mm": 5, "height_mm": 5, "power_w": 1.0}],
                }
            ),
            encoding="utf-8",
        )
        rc_h, _, _, dt2 = _run([py, str(s_therm), "--input", str(bad_h), "--strict-cooling"])
        ok5 = rc_st == 0 and st_j.get("empty_sources_rc") == 4 and st_j.get("neg_image_order_rc") == 4 and rc_h == 4
        cases.append(_case("05_thermal_green2d_guards_and_cooling", "PASS" if ok5 else "FAIL", dt1 + dt2, {"self_test": st_j, "strict_high_h_rc": rc_h}))

    # 6. extract_datasheet_facts.py (quantitative pass + heading-only rejection -> 4)
    rc, out, _, dt = _run([py, str(s_ds), "--self-test"])
    j = json.loads(out) if out.strip().startswith("{") else {}
    ok6 = (
        rc == 0
        and j.get("complete_case", {}).get("exit_code") == 0
        and j.get("heading_only_rejected_case", {}).get("exit_code") == 4
        and j.get("empty_source_strict_case", {}).get("exit_code") == 4
    )
    cases.append(_case("06_datasheet_quantitative_and_heading_reject", "PASS" if ok6 else "FAIL", dt, j))

    # 7. parts_lock.py (8-pin->16-pin mismatch -> 3, bad cap derating/Y5V/0201 -> 3, live jlc-catalog check)
    rc, out, _, dt = _run([py, str(s_lock), "--self-test"])
    j = json.loads(out) if out.strip().startswith("{") else {}
    ok7 = rc == 0 and j.get("pin_mismatch_rc") == 3 and j.get("bad_cap_rc") == 3 and j.get("missing_file_rc") == 4
    cases.append(_case("07_parts_lock_pin_mismatch_and_derating", "PASS" if ok7 else "FAIL", dt, j))

    # 8. placement_dfm_gate.py (single-sided, package-pair spacing, MLCC edge, mounting hole, BOTH via & internal PTH VIPPO)
    rc, out, _, dt = _run([py, str(s_pdfm), "--self-test"])
    j = json.loads(out) if out.strip().startswith("{") else {}
    ok8 = (
        rc == 0
        and j.get("clean_rc") == 0
        and j.get("bad_rc") == 3
        and set(j.get("vippo_sources", [])) == {"board_via", "footprint_internal_pth"}
    )
    cases.append(_case("08_placement_dfm_spacing_and_vippo", "PASS" if ok8 else "FAIL", dt, j))

    # 9. silk_placer.py (collision detected -> 3, deterministic apply -> 0 violations, zero-silk cheat -> 3)
    rc, out, _, dt = _run([py, str(s_silk), "--self-test"])
    j = json.loads(out) if out.strip().startswith("{") else {}
    ok9 = (
        rc == 0
        and j.get("before_rc") == 3
        and j.get("after_rc") == 0
        and j.get("after_violations") == 0
        and j.get("zero_silk_cheat_rc") == 3
    )
    cases.append(_case("09_silk_placer_zero_overlap_roundtrip", "PASS" if ok9 else "FAIL", dt, j))

    # 10. jlc_order_gate.py (11-row matrix exact match, Cartesian traps -> 3, 4L VIPPO -> 6, BOM!=CPL -> 3)
    rc, out, _, dt = _run([py, str(s_jlc), "--self-test"])
    j = json.loads(out) if out.strip().startswith("{") else {}
    ok10 = (
        rc == 0
        and j.get("econ_row10_rc") == 0
        and j.get("4l_black_enig_rc") == 3
        and j.get("2l_red_leadfree_rc") == 3
        and j.get("4l_vippo_quote_rc") == 6
        and j.get("bom_cpl_mismatch_rc") == 3
    )
    cases.append(_case("10_jlc_order_gate_11row_and_vippo_quote", "PASS" if ok10 else "FAIL", dt, j))

    # 11. fab_geometry_gate.py (gerbonara + rtree real Gerber X2, mask dam, silk-on-mask, thin stroke)
    rc, out, _, dt = _run([py, str(s_fab), "--self-test"])
    j = json.loads(out) if out.strip().startswith("{") else {}
    ok11 = rc == 0 and j.get("clean_rc") == 0 and j.get("bad_rc") == 3
    cases.append(_case("11_fab_geometry_gate_gerbonara_real_gerbers", "PASS" if ok11 else "FAIL", dt, j))

    # 12. quarantine_review.py (typo schema -> 4, unresolved quarantine -> 4, dru_constraint_relaxed waiver -> 5)
    rc, out, _, dt = _run([py, str(s_quar), "--self-test"])
    j = json.loads(out) if out.strip().startswith("{") else {}
    ok12 = (
        rc == 0
        and j.get("quarantine_only_rc") == 4
        and j.get("typo_schema_rc") == 4
        and j.get("tamper_hard_rule_rc") == 5
        and j.get("tamper_wildcard_rc") == 5
    )
    cases.append(_case("12_quarantine_review_schema_and_tamper", "PASS" if ok12 else "FAIL", dt, j))

    # 13. spice_mc_gate.py (live ngspice 2^k opposite-corner divider + startup joint yield)
    rc, out, _, dt = _run([py, str(s_spice), "--self-test"])
    j = json.loads(out) if out.strip().startswith("{") else {}
    ok13 = (
        rc == 0
        and j.get("baseline_case", {}).get("exit_code") == 3
        and j.get("fixed_case", {}).get("exit_code") == 0
        and j.get("opposite_corner_divider_case", {}).get("exit_code") == 3
    )
    cases.append(_case("13_spice_mc_opposite_corners_and_joint_yield", "PASS" if ok13 else "FAIL", dt, j))

    # 14. End-to-end integrated verify.sh (DRC + ERC + Oracle + placement_dfm + jlc_order + fab_gerber)
    with tempfile.TemporaryDirectory(prefix="eval_v3_e2e_") as td:
        tmp = Path(td)
        proj = tmp / "e2e_proj"
        oracle_dir = tmp / "oracle"
        oracle_dir.mkdir()
        pcb, _ = _write_minimal_project(proj)
        _run([py, str(s_sent), "--pcb", str(pcb), "--generate-oracle", str(oracle_dir / "drc_oracle.json")])

        mock_ok = tmp / "mock_kicad_ok"
        _write_mock_kicad_cli(mock_ok, "ok")

        # Generate a clean synthetic Gerber ZIP via fab_geometry_gate helper
        sys.path.insert(0, str(s_fab.parent))
        import fab_geometry_gate  # type: ignore
        clean_zip = tmp / "gerbers.zip"
        fab_geometry_gate._make_gerber_zip(clean_zip, gbrjob_layers=2, mask_gap_mm=0.25, silk_stroke_mm=0.15, silk_on_mask=False)

        order_ok = tmp / "order_ok.json"
        order_ok.write_text(
            json.dumps(
                {
                    "requested_tier": "economic",
                    "layers": 2,
                    "thickness_mm": 1.6,
                    "solder_mask_color": "green",
                    "surface_finish": "HASL_lead_free",
                    "qty": 5,
                    "assembly_sides": 1,
                    "copper_oz": 1,
                    "unique_basic_skus": 4,
                    "bom_refs": ["R1"],
                    "cpl_refs": ["R1"],
                    "populated_refs": ["R1"],
                    "cpl_rotation_approved": True,
                }
            ),
            encoding="utf-8",
        )
        order_vippo = tmp / "order_vippo.json"
        order_vippo.write_text(
            json.dumps(
                {
                    "requested_tier": "standard",
                    "layers": 4,
                    "thickness_mm": 1.6,
                    "solder_mask_color": "green",
                    "surface_finish": "ENIG",
                    "qty": 5,
                    "assembly_sides": 1,
                    "copper_oz": 1,
                    "has_vippo": True,
                    "bom_refs": ["R1"],
                    "cpl_refs": ["R1"],
                    "cpl_rotation_approved": True,
                }
            ),
            encoding="utf-8",
        )

        t0 = time.monotonic()
        rc_pass, out_pass, _, _ = _run(
            [
                str(s_verify),
                "--project-dir", str(proj),
                "--require-oracle",
                "--skip-check-complete",
                "--placement-dfm",
                "--jlc-order", str(order_ok),
                "--fab-gerber", str(clean_zip),
            ],
            env={"PCB_ORACLE_DIR": str(oracle_dir), "PCB_KICAD_CLI": str(mock_ok)},
        )
        rc_ext, out_ext, _, _ = _run(
            [
                str(s_verify),
                "--project-dir", str(proj),
                "--require-oracle",
                "--skip-check-complete",
                "--placement-dfm",
                "--jlc-order", str(order_vippo),
                "--fab-gerber", str(clean_zip),
            ],
            env={"PCB_ORACLE_DIR": str(oracle_dir), "PCB_KICAD_CLI": str(mock_ok)},
        )
        ok14 = rc_pass == 0 and rc_ext == 6
        cases.append(
            _case(
                "14_verify_sh_integrated_e2e_and_exit6_precedence",
                "PASS" if ok14 else "FAIL",
                time.monotonic() - t0,
                {"e2e_clean_rc": rc_pass, "e2e_4l_vippo_rc": rc_ext},
            )
        )

    counts = {v: sum(1 for c in cases if c["verdict"] == v) for v in ("PASS", "FAIL", "NOT_RUN", "ERROR")}
    total = len(cases)
    all_pass = counts["PASS"] == total
    summary = {
        "suite": "pcb-agent-skills-v3-eval",
        "status": "PASS" if all_pass else "FAIL",
        "counts": counts,
        "total": total,
        "pass_rate_pct": round(100.0 * counts["PASS"] / total, 1),
        "total_elapsed_s": round(time.monotonic() - t_suite, 2),
        "skills_root": str(skills_root),
        "cases": cases,
    }
    return (0 if all_pass else 1), summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Run PCB Agent Skills v3 self-contained evaluation suite.")
    parser.add_argument("--skills-root", type=Path, default=REPO_SKILLS_DEFAULT, help="Directory containing pcb-* skills")
    parser.add_argument("--output", type=Path, help="Optional JSON output report path")
    args = parser.parse_args()

    rc, summary = run_evals(args.skills_root)
    payload = json.dumps(summary, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(payload + "\n", encoding="utf-8")
    print(payload)
    return rc


if __name__ == "__main__":
    sys.exit(main())

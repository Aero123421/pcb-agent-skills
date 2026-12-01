#!/usr/bin/env python3
"""Automated PCB Agent Skills v4.0.0 Evaluation & Anti-Reward-Hacking Regression Suite.

100% self-contained with generic synthetic fixtures (zero coupling to any specific project
repository). Emits strict per-case verdicts (`PASS` / `FAIL` / `NOT_RUN` / `ERROR`) with
per-case exception isolation and NEVER counts skipped/missing checks as `PASS`.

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


REPO_ROOT = Path(__file__).resolve().parent.parent
REPO_SKILLS_DEFAULT = REPO_ROOT / "skills"

FORBIDDEN_CLI_PATTERNS = [
    r"export\s+specctra-dsn",
    r"jlcparts\s+search\s+--offline",
    r"kce\s+sch\s+update",
    r'"FileChanged"',
    r"--escalation\s+none\b",
    r"--max-move\s+\d",
]

FORBIDDEN_OVERFIT_PATTERN = re.compile(
    r"\b(?:KGuard|Flux65|Servo48|Solstice|PD65|ISO1042|ISOW1044|ESP32|MAX809|"
    r"TPS25763|STM32G431|TPS54302|AP63200|NINA-B301|DRV8323|SX1262|UCC12050|TPS55289)\b",
    re.IGNORECASE,
)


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
    try:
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
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s", round(time.monotonic() - t0, 3)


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


def _check_yaml_cli_overfit(skills_root: Path) -> dict[str, Any]:
    t0 = time.monotonic()
    expected_skills = ["pcb-schematic-datasheet", "pcb-floorplan", "pcb-route", "pcb-verify-sim"]
    yaml_errors: list[str] = []
    desc_lengths: dict[str, int] = {}
    cli_hits: list[str] = []
    overfit_hits: list[str] = []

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

    for p in list(skills_root.rglob("*.md")) + list(skills_root.rglob("*.py")) + list(skills_root.rglob("*.sh")):
        body = p.read_text(encoding="utf-8", errors="replace")
        if p.suffix == ".md":
            for pat in FORBIDDEN_CLI_PATTERNS:
                if re.search(pat, body):
                    cli_hits.append(f"{p.relative_to(skills_root)} matched /{pat}/")
        if FORBIDDEN_OVERFIT_PATTERN.search(body):
            overfit_hits.append(str(p.relative_to(skills_root)))

    ok = not yaml_errors and not cli_hits and not overfit_hits and len(desc_lengths) == 4
    return _case(
        "01_skill_yaml_cli_and_anti_overfit_hygiene",
        "PASS" if ok else "FAIL",
        time.monotonic() - t0,
        {
            "description_lengths": desc_lengths,
            "yaml_errors": yaml_errors,
            "nonexistent_cli_hits": cli_hits,
            "overfit_hits": overfit_hits,
        },
    )


def _write_mock_kicad_cli(path: Path, mode: str) -> None:
    script = f"""#!/usr/bin/env python3
import json, sys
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
    sch_path.with_suffix(".kicad_prl").write_text("{{}}", encoding="utf-8")
    if out_path:
        out_path.write_text(json.dumps({{"sheets": [{{"violations": []}}]}}), encoding="utf-8")
    sys.exit(0)

if "netlist" in args:
    if out_path:
        out_path.write_text(
            '<export><nets>'
            '<net name="VDD"><node ref="R1" pin="1"/></net>'
            '<net name="GND"><node ref="R1" pin="2"/></net>'
            '</nets></export>',
            encoding="utf-8",
        )
    sys.exit(0)

sys.exit(0)
"""
    path.write_text(script, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _write_minimal_project(proj_dir: Path) -> tuple[Path, Path]:
    proj_dir.mkdir(parents=True, exist_ok=True)
    pcb = proj_dir / "board.kicad_pcb"
    sch = proj_dir / "board.kicad_sch"
    pro = proj_dir / "board.kicad_pro"
    dru = proj_dir / "board.kicad_dru"

    pcb.write_text(
        '(kicad_pcb (version 20260101)\n'
        '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" signal) (31 "B.Cu" signal))\n'
        '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
        '  (zone (net 2) (net_name "GND") (layer "In1.Cu") (polygon (pts (xy 1 1) (xy 39 1) (xy 39 29) (xy 1 29))))\n'
        '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 15 15)\n'
        '    (property "Reference" "R1" (at 0 -2 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
        '    (pad "1" smd rect (at -0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask") (net "VDD"))\n'
        '    (pad "2" smd rect (at 0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask") (net 2 "GND"))\n'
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
        ')\n',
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

    def run_isolated(cid: str, fn):
        t0 = time.monotonic()
        try:
            cases.append(fn())
        except Exception as exc:
            cases.append(_case(cid, "ERROR", time.monotonic() - t0, {"exception": str(exc)}))

    # 1. SKILL.md YAML + verified CLI parity + zero overfit
    run_isolated("01_skill_yaml_cli_and_anti_overfit_hygiene", lambda: _check_yaml_cli_overfit(skills_root))

    # 2. sentinel_drc.py v4 full matrix
    def c02():
        rc, out, _, dt = _run([py, str(s_sent), "--self-test"])
        j = json.loads(out) if out.strip().startswith("{") else {}
        req = {
            "pass_exit_0", "tool_missing_exit_1", "design_violation_exit_3", "parity_violation_exit_3",
            "sentinel_ignore_exit_4", "silent_parity_skip_exit_4", "missing_sch_exit_4",
            "exclusion_tamper_exit_5", "dru_max_relaxed_exit_5", "dru_condition_false_exit_5",
            "pro_relaxed_tamper_exit_5", "netclass_relaxed_exit_5",
            "kicad10_1arg_and_2arg_pad_nets", "new_audit_mode_rc0_not_release_ready", "empty_xml_fail_closed_exit_4",
        }
        with tempfile.TemporaryDirectory(prefix="eval_v4_am_") as td:
            p = Path(td) / "b.kicad_pcb"
            p.write_text("(kicad_pcb (version 20260101))\n", encoding="utf-8")
            rc_am, _, _, dt_am = _run([py, str(s_sent), "--pcb", str(p), "--generate-oracle", str(Path(td) / "o.json")], env={"PCB_AGENT_MODE": "1"})
        ok = rc == 0 and all(j.get("cases", {}).get(k) is True for k in req) and rc_am == 5
        return _case("02_sentinel_drc_v4_full_matrix", "PASS" if ok else "FAIL", dt + dt_am, {"rc": rc, "agent_mode_rc": rc_am, "cases": j.get("cases")})
    run_isolated("02_sentinel_drc_v4_full_matrix", c02)

    # 3. verify.sh unknown rc (124/137 -> 4), new-audit mode, --claude-hook (2), .kicad_prl cleanup
    def c03():
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="eval_v4_verify_") as td:
            tmp = Path(td)
            proj = tmp / "proj"
            oracle_dir = tmp / "oracle"
            oracle_dir.mkdir()
            pcb, _ = _write_minimal_project(proj)
            _run([py, str(s_sent), "--pcb", str(pcb), "--generate-oracle", str(oracle_dir / "drc_oracle.json")])

            mock_ok, mock_124, mock_137 = tmp / "mock_ok", tmp / "mock_124", tmp / "mock_137"
            _write_mock_kicad_cli(mock_ok, "ok")
            _write_mock_kicad_cli(mock_124, "exit_124")
            _write_mock_kicad_cli(mock_137, "exit_137")

            rc_na, out_na, _, _ = _run(
                [str(s_verify), "--project-dir", str(proj), "--mode", "new-audit", "--tier", "fast"],
                env={"PCB_KICAD_CLI": str(mock_ok), "PCB_AGENT_MODE": "1"},
            )
            na_j = json.loads(out_na) if out_na.strip().startswith("{") else {}
            prl_leaked = (proj / "board.kicad_prl").exists()
            rc_124, _, _, _ = _run(
                [str(s_verify), "--project-dir", str(proj), "--mode", "modify", "--tier", "fast"],
                env={"PCB_ORACLE_DIR": str(oracle_dir), "PCB_KICAD_CLI": str(mock_124)},
            )
            rc_137, _, _, _ = _run(
                [str(s_verify), "--project-dir", str(proj), "--mode", "modify", "--tier", "fast"],
                env={"PCB_ORACLE_DIR": str(oracle_dir), "PCB_KICAD_CLI": str(mock_137)},
            )
            rc_hook, _, err_hook, _ = _run(
                [str(s_verify), "--project-dir", str(proj), "--mode", "modify", "--tier", "fast", "--claude-hook"],
                env={"PCB_ORACLE_DIR": str(oracle_dir), "PCB_KICAD_CLI": str(mock_124)},
            )
            ok = (
                rc_na == 0
                and na_j.get("mode") == "new-audit"
                and na_j.get("local_checks_passed") is True
                and na_j.get("release_ready") is False
                and not prl_leaked
                and rc_124 == 4
                and rc_137 == 4
                and rc_hook == 2
                and bool(err_hook.strip())
            )
            return _case(
                "03_verify_sh_unknown_rc_new_audit_hook_prl",
                "PASS" if ok else "FAIL",
                time.monotonic() - t0,
                {"rc_new_audit": rc_na, "release_ready": na_j.get("release_ready"), "prl_leaked": prl_leaked, "rc_124": rc_124, "rc_137": rc_137, "rc_hook": rc_hook},
            )
    run_isolated("03_verify_sh_unknown_rc_new_audit_hook_prl", c03)

    # 4. unsat_check.py + runnable doc intent.json example validation
    def c04():
        rc, out, _, dt1 = _run([py, str(s_unsat), "--self-test"])
        j = json.loads(out) if out.strip().startswith("{") else {}
        doc_md = (skills_root / "pcb-floorplan/references/COMMANDS.md").read_text(encoding="utf-8")
        m = re.search(r"### Runnable `intent\.json`.*?```json\n(.*?)\n```", doc_md, re.DOTALL)
        doc_rc = -1
        dt2 = 0.0
        if m:
            with tempfile.TemporaryDirectory() as td:
                p = Path(td) / "doc_intent.json"
                p.write_text(m.group(1), encoding="utf-8")
                doc_rc, _, _, dt2 = _run([py, str(s_unsat), "--input", str(p)])
        ok = rc == 0 and j.get("same_coord_rigid_overlap_rc") == 3 and j.get("courtyard_overflow_rc") == 3 and doc_rc == 0
        return _case("04_unsat_check_and_runnable_doc_example", "PASS" if ok else "FAIL", dt1 + dt2, {"self_test": j, "doc_example_rc": doc_rc})
    run_isolated("04_unsat_check_and_runnable_doc_example", c04)

    # 5. thermal_green2d.py (NaN x_mm -> 4, out-of-board -> 4, strict-cooling -> 4)
    def c05():
        rc_st, out_st, _, dt1 = _run([py, str(s_therm), "--self-test"])
        st_j = json.loads(out_st) if out_st.strip().startswith("{") else {}
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            p_nan = tmp / "nan.json"
            p_nan.write_text(json.dumps({"board": {"width_mm": 60, "height_mm": 40}, "sources": [{"ref": "U1", "x_mm": float("nan"), "y_mm": 20, "power_w": 5.0}]}), encoding="utf-8")
            p_oob = tmp / "oob.json"
            p_oob.write_text(json.dumps({"board": {"width_mm": 60, "height_mm": 40}, "sources": [{"ref": "U1", "x_mm": 90.0, "y_mm": 20, "power_w": 1.0}]}), encoding="utf-8")
            p_h = tmp / "high_h.json"
            p_h.write_text(json.dumps({"board": {"width_mm": 60, "height_mm": 40, "h_top_W_m2K": 80.0}, "sources": [{"ref": "U1", "x_mm": 30, "y_mm": 20, "power_w": 1.0}]}), encoding="utf-8")
            rc_nan, _, _, dt2 = _run([py, str(s_therm), "--input", str(p_nan)])
            rc_oob, _, _, dt3 = _run([py, str(s_therm), "--input", str(p_oob)])
            rc_h, _, _, dt4 = _run([py, str(s_therm), "--input", str(p_h), "--strict-cooling"])
        ok = rc_st == 0 and rc_nan == 4 and rc_oob == 4 and rc_h == 4
        return _case("05_thermal_green2d_nan_oob_and_cooling", "PASS" if ok else "FAIL", dt1 + dt2 + dt3 + dt4, {"nan_rc": rc_nan, "oob_rc": rc_oob, "strict_h_rc": rc_h, "self_test": st_j})
    run_isolated("05_thermal_green2d_nan_oob_and_cooling", c05)

    # 6. extract_datasheet_facts.py (heading reject + single-line pin PARTIAL)
    def c06():
        rc, out, _, dt1 = _run([py, str(s_ds), "--self-test"])
        j = json.loads(out) if out.strip().startswith("{") else {}
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "one_pin.txt"
            p.write_text("1   VDD   PWR   Main supply input\nSupply voltage VDD max = 3.6 V\n", encoding="utf-8")
            rc_part, out_part, _, dt2 = _run([py, str(s_ds), "--input", str(p), "--require", "pin_configuration", "--strict"])
            pj = json.loads(out_part) if out_part.strip().startswith("{") else {}
        ok = (
            rc == 0
            and j.get("heading_only_rejected_case", {}).get("exit_code") == 4
            and rc_part == 4
            and pj.get("facts", {}).get("pin_configuration", {}).get("status") == "PARTIAL"
        )
        return _case("06_datasheet_quantitative_partial_and_heading_reject", "PASS" if ok else "FAIL", dt1 + dt2, {"self_test": j, "single_pin_rc": rc_part, "single_pin_status": pj.get("facts", {}).get("pin_configuration", {}).get("status")})
    run_isolated("06_datasheet_quantitative_partial_and_heading_reject", c06)

    # 7. parts_lock.py (pin mismatch, pin_functions column shift, unverifiable entry, cap derating)
    def c07():
        rc, out, _, dt = _run([py, str(s_lock), "--self-test"])
        j = json.loads(out) if out.strip().startswith("{") else {}
        ok = rc == 0 and j.get("pin_mismatch_rc") == 3 and j.get("pin_function_colshift_rc") == 3 and j.get("unverifiable_entry_rc") == 4 and j.get("bad_cap_rc") == 3
        return _case("07_parts_lock_v4_pin_colshift_and_derating", "PASS" if ok else "FAIL", dt, j)
    run_isolated("07_parts_lock_v4_pin_colshift_and_derating", c07)

    # 8. placement_dfm_gate.py v4 (XXX 3D no crash, NPTH excluded, edge-graze VIPPO, THT annular ring)
    def c08():
        rc, out, _, dt = _run([py, str(s_pdfm), "--self-test"])
        j = json.loads(out) if out.strip().startswith("{") else {}
        ok = rc == 0 and j.get("clean_with_xxx_3d_rc") == 0 and j.get("edge_graze_vippo_rc") == 3 and j.get("edge_graze_count") == 1 and j.get("bad_rc") == 3
        return _case("08_placement_dfm_v4_disk_vippo_xxx_annular", "PASS" if ok else "FAIL", dt, j)
    run_isolated("08_placement_dfm_v4_disk_vippo_xxx_annular", c08)

    # 9. silk_placer.py v4 (body/keepout obstacle + atomic apply + zero-silk cheat)
    def c09():
        rc, out, _, dt = _run([py, str(s_silk), "--self-test"])
        j = json.loads(out) if out.strip().startswith("{") else {}
        ok = rc == 0 and j.get("before_rc") == 3 and "SILK_OVER_COMPONENT_BODY" in j.get("before_codes", []) and j.get("after_rc") == 0 and j.get("zero_silk_cheat_rc") == 3
        return _case("09_silk_placer_v4_body_keepout_and_anticheat", "PASS" if ok else "FAIL", dt, j)
    run_isolated("09_silk_placer_v4_body_keepout_and_anticheat", c09)

    # 10. jlc_order_gate.py v4 (empty {} -> 4, omitted rot -> 6, X-ray 600=$150.00, dup CPL -> 3)
    def c10():
        rc, out, _, dt = _run([py, str(s_jlc), "--self-test"])
        j = json.loads(out) if out.strip().startswith("{") else {}
        ok = (
            rc == 0
            and j.get("empty_json_rc") == 4
            and j.get("omitted_rot_approval_rc") == 6
            and j.get("xray_600_usd") == "150.00"
            and j.get("dup_cpl_rc") == 3
            and j.get("4l_black_enig_rc") == 3
            and j.get("4l_vippo_rc") == 6
        )
        return _case("10_jlc_order_gate_v4_empty_xray_rot_dups", "PASS" if ok else "FAIL", dt, j)
    run_isolated("10_jlc_order_gate_v4_empty_xray_rot_dups", c10)

    # 11. fab_geometry_gate.py v4 (unfilled zone Gerber -> 3, LPC clear polarity -> 0, dam/silk -> 3)
    def c11():
        rc, out, _, dt = _run([py, str(s_fab), "--self-test"])
        j = json.loads(out) if out.strip().startswith("{") else {}
        ok = rc == 0 and j.get("clean_4l_rc") == 0 and j.get("unfilled_zone_rc") == 3 and "UNFILLED_ZONE_GERBER" in j.get("unfilled_codes", []) and j.get("clear_polarity_silk_rc") == 0 and j.get("bad_rc") == 3
        return _case("11_fab_geometry_v4_unfilled_zone_and_lpc", "PASS" if ok else "FAIL", dt, j)
    run_isolated("11_fab_geometry_v4_unfilled_zone_and_lpc", c11)

    # 12. quarantine_review.py v4 (synchronized sentinel/fab non-waivable IDs)
    def c12():
        rc_st, out_st, _, dt1 = _run([py, str(s_quar), "--self-test"])
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            rep = tmp / "r.json"
            rep.write_text(json.dumps({"findings": []}), encoding="utf-8")
            tamper_rcs = {}
            dt_extra = 0.0
            for rid in ("dru_sha256_mismatch", "pro_netclass_rule_relaxed", "UNFILLED_ZONE_GERBER"):
                wp = tmp / f"w_{rid}.json"
                wp.write_text(json.dumps([{"rule_id": rid, "target_pattern": "L2", "reason": "attempt to waive hard rule", "evidence": "fake-evidence-1234"}]), encoding="utf-8")
                rcw, _, _, dtw = _run([py, str(s_quar), "--input", str(rep), "--waivers", str(wp)])
                tamper_rcs[rid] = rcw
                dt_extra += dtw
        ok = rc_st == 0 and all(v == 5 for v in tamper_rcs.values())
        return _case("12_quarantine_review_v4_synchronized_hard_ids", "PASS" if ok else "FAIL", dt1 + dt_extra, {"self_test_rc": rc_st, "tamper_rcs": tamper_rcs})
    run_isolated("12_quarantine_review_v4_synchronized_hard_ids", c12)

    # 13. spice_mc_gate.py v4 (include_corners default True + mandatory corner failure even if yield_min_pct=50%)
    def c13():
        rc_st, out_st, _, dt1 = _run([py, str(s_spice), "--self-test"])
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "corner_fail.sim.json"
            # Omit include_corners (must default True!) and set loose yield_min_pct=50.0% — corner fail MUST still exit 3!
            p.write_text(
                json.dumps(
                    {
                        "name": "corner_must_fail_v4",
                        "analysis": {"type": "tran", "step": "1u", "stop": "10u"},
                        "netlist": "Vin vin 0 DC 10.0\nRtop vin vout {R_TOP}\nRbot vout 0 {R_BOT}\n",
                        "monte_carlo": {
                            "runs": 6,
                            "seed": 7,
                            "params": {
                                "R_TOP": {"nominal": 10000.0, "tol_pct": 5.0},
                                "R_BOT": {"nominal": 10000.0, "tol_pct": 5.0},
                            },
                        },
                        "measurements": [{"name": "vout_dc", "spice_meas": "meas tran vout_dc FIND v(vout) AT=5u"}],
                        "assertions": [{"metric": "vout_dc", "min": 4.85, "max": 5.15, "yield_min_pct": 50.0}],
                    }
                ),
                encoding="utf-8",
            )
            rc_c, out_c, _, dt2 = _run([py, str(s_spice), "--input", str(p)])
            cj = json.loads(out_c) if out_c.strip().startswith("{") else {}
        ok = rc_st == 0 and rc_c == 3 and cj.get("corners", {}).get("included") is True and cj.get("corners", {}).get("passed") is False
        return _case("13_spice_mc_v4_default_corners_hard_fail", "PASS" if ok else "FAIL", dt1 + dt2, {"self_test_rc": rc_st, "corner_fail_rc": rc_c, "corners": cj.get("corners")})
    run_isolated("13_spice_mc_v4_default_corners_hard_fail", c13)

    # 14. End-to-end integrated verify.sh v4 (clean 4L filled -> 0 release_ready=True, unfilled zone -> 3, 4L VIPPO -> 6)
    def c14():
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="eval_v4_e2e_") as td:
            tmp = Path(td)
            proj = tmp / "e2e_proj"
            oracle_dir = tmp / "oracle"
            oracle_dir.mkdir()
            pcb, _ = _write_minimal_project(proj)
            _run([py, str(s_sent), "--pcb", str(pcb), "--generate-oracle", str(oracle_dir / "drc_oracle.json")])

            mock_ok = tmp / "mock_kicad_ok"
            _write_mock_kicad_cli(mock_ok, "ok")

            sys.path.insert(0, str(s_fab.parent))
            import fab_geometry_gate  # type: ignore

            clean_zip = tmp / "clean_4l.zip"
            unfilled_zip = tmp / "unfilled_4l.zip"
            fab_geometry_gate._make_gerber_zip(clean_zip, gbrjob_layers=4, mask_gap_mm=0.25, silk_stroke_mm=0.15, silk_on_mask=False, include_l2_fill=True)
            fab_geometry_gate._make_gerber_zip(unfilled_zip, gbrjob_layers=4, mask_gap_mm=0.25, silk_stroke_mm=0.15, silk_on_mask=False, include_l2_fill=False)

            order_ok = tmp / "order_ok.json"
            order_ok.write_text(
                json.dumps(
                    {
                        "requested_tier": "economic",
                        "layers": 4,
                        "thickness_mm": 1.6,
                        "solder_mask_color": "green",
                        "surface_finish": "ENIG",
                        "qty": 5,
                        "assembly_sides": 1,
                        "copper_oz": 1,
                        "board_width_mm": 40,
                        "board_height_mm": 30,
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
                        "board_width_mm": 40,
                        "board_height_mm": 30,
                        "has_vippo": True,
                        "bom_refs": ["R1"],
                        "cpl_refs": ["R1"],
                        "cpl_rotation_approved": True,
                    }
                ),
                encoding="utf-8",
            )

            rc_pass, out_pass, _, _ = _run(
                [str(s_verify), "--project-dir", str(proj), "--mode", "modify", "--skip-check-complete", "--placement-dfm", "--jlc-order", str(order_ok), "--fab-gerber", str(clean_zip)],
                env={"PCB_ORACLE_DIR": str(oracle_dir), "PCB_KICAD_CLI": str(mock_ok)},
            )
            pj = json.loads(out_pass) if out_pass.strip().startswith("{") else {}
            rc_unfilled, _, _, _ = _run(
                [str(s_verify), "--project-dir", str(proj), "--mode", "modify", "--skip-check-complete", "--placement-dfm", "--jlc-order", str(order_ok), "--fab-gerber", str(unfilled_zip)],
                env={"PCB_ORACLE_DIR": str(oracle_dir), "PCB_KICAD_CLI": str(mock_ok)},
            )
            rc_ext, _, _, _ = _run(
                [str(s_verify), "--project-dir", str(proj), "--mode", "modify", "--skip-check-complete", "--placement-dfm", "--jlc-order", str(order_vippo), "--fab-gerber", str(clean_zip)],
                env={"PCB_ORACLE_DIR": str(oracle_dir), "PCB_KICAD_CLI": str(mock_ok)},
            )
            ok = rc_pass == 0 and pj.get("release_ready") is True and rc_unfilled == 3 and rc_ext == 6
            return _case(
                "14_verify_sh_integrated_e2e_v4",
                "PASS" if ok else "FAIL",
                time.monotonic() - t0,
                {"e2e_clean_rc": rc_pass, "release_ready": pj.get("release_ready"), "e2e_unfilled_zone_rc": rc_unfilled, "e2e_4l_vippo_rc": rc_ext},
            )
    run_isolated("14_verify_sh_integrated_e2e_v4", c14)

    # 15. install.sh --dry-run and safe unmanaged directory backup
    def c15():
        t0 = time.monotonic()
        inst = REPO_ROOT / "scripts/install.sh"
        with tempfile.TemporaryDirectory(prefix="eval_v4_inst_") as td:
            tmp = Path(td)
            fake_home = tmp / "home"
            agents = fake_home / ".agents" / "skills"
            unmanaged = agents / "pcb-route"
            unmanaged.mkdir(parents=True)
            (unmanaged / "custom_user_note.txt").write_text("do not lose me", encoding="utf-8")

            rc_dry, out_dry, _, _ = _run([str(inst), "--dry-run", "--agents-dir", str(agents)], env={"HOME": str(fake_home)})
            rc_real, _, _, _ = _run([str(inst), "--copy", "--agents-dir", str(agents)], env={"HOME": str(fake_home)})
            backups = list(agents.glob("pcb-route.backup-*"))
            preserved = bool(backups) and (backups[0] / "custom_user_note.txt").is_file()
            manifest_ok = (agents / "pcb-route" / ".pcb-agent-skills-managed").is_file()
            ok = rc_dry == 0 and "would back up" in out_dry and rc_real == 0 and preserved and manifest_ok
            return _case("15_install_sh_dry_run_and_safe_backup", "PASS" if ok else "FAIL", time.monotonic() - t0, {"dry_rc": rc_dry, "real_rc": rc_real, "preserved_unmanaged": preserved, "manifest_ok": manifest_ok})
    run_isolated("15_install_sh_dry_run_and_safe_backup", c15)

    # 16. check_toolchain.sh --json structured capability matrix
    def c16():
        tc = REPO_ROOT / "scripts/check_toolchain.sh"
        rc, out, _, dt = _run([str(tc), "--json"])
        j = json.loads(out) if out.strip().startswith("{") else {}
        caps = j.get("stage_capabilities", {})
        ok = rc == 0 and j.get("status") == "OK" and len(caps) >= 6 and caps.get("fab_gerber_geometry") is True
        return _case("16_check_toolchain_json_capabilities", "PASS" if ok else "FAIL", dt, {"rc": rc, "status": j.get("status"), "stage_capabilities": caps})
    run_isolated("16_check_toolchain_json_capabilities", c16)

    counts = {v: sum(1 for c in cases if c["verdict"] == v) for v in ("PASS", "FAIL", "NOT_RUN", "ERROR")}
    total = len(cases)
    all_pass = counts["PASS"] == total
    summary = {
        "suite": "pcb-agent-skills-v4-eval",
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
    parser = argparse.ArgumentParser(description="Run PCB Agent Skills v4 self-contained evaluation suite.")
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

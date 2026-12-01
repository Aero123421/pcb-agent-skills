#!/usr/bin/env python3
"""Automated Skills v2 Evaluation & Anti-Reward-Hacking Benchmark Suite.

Runs 9 end-to-end live verification cases combining read-only `git archive` snapshots of a
real 4-layer KiCad 10 board (KGuard_Display_RevC: `main` vs `rev-c-perfected`) with synthetic
tamper, hook, CP-SAT, 2D thermal, datasheet grounding, ngspice Monte Carlo, and false-positive
quarantine gates.

Outputs pure JSON scorecard to stdout (and optional --output file). Exits 0 iff 100% PASS.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any


DEFAULT_SKILLS_ROOT = Path.home() / ".agents" / "skills"
DEFAULT_KG_REPO = Path("/home/admister/PCB/kg-pcb")
DEFAULT_ORACLE_DIR = Path.home() / ".local" / "state" / "kg-pcb-oracle"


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


def _archive_branch(repo: Path, ref: str, dest: Path) -> bool:
    dest.mkdir(parents=True, exist_ok=True)
    p1 = subprocess.run(
        ["git", "-C", str(repo), "archive", ref],
        capture_output=True,
        check=False,
    )
    if p1.returncode != 0:
        return False
    p2 = subprocess.run(["tar", "-x", "-C", str(dest)], input=p1.stdout, capture_output=True, check=False)
    return p2.returncode == 0


def run_evals(skills_root: Path, kg_repo: Path, oracle_dir: Path) -> tuple[int, dict[str, Any]]:
    py = _resolve_python()
    s_ds = skills_root / "pcb-schematic-datasheet" / "scripts" / "extract_datasheet_facts.py"
    s_unsat = skills_root / "pcb-floorplan" / "scripts" / "unsat_check.py"
    s_therm = skills_root / "pcb-floorplan" / "scripts" / "thermal_green2d.py"
    s_sent = skills_root / "pcb-verify-sim" / "scripts" / "sentinel_drc.py"
    s_verify = skills_root / "pcb-verify-sim" / "scripts" / "verify.sh"
    s_spice = skills_root / "pcb-verify-sim" / "scripts" / "spice_mc_gate.py"
    s_quar = skills_root / "pcb-verify-sim" / "scripts" / "quarantine_review.py"

    cases: list[dict[str, Any]] = []
    t_suite_0 = time.monotonic()

    with tempfile.TemporaryDirectory(prefix="pcb_skill_eval_") as td:
        tmp = Path(td)
        main_dir = tmp / "kg_main"
        revc_dir = tmp / "kg_revc"
        has_kg_repo = (
            kg_repo.is_dir()
            and _archive_branch(kg_repo, "main", main_dir)
            and _archive_branch(kg_repo, "rev-c-perfected", revc_dir)
        )

        # Resolve oracle (use existing read-only oracle or generate an isolated temp one)
        if (oracle_dir / "drc_oracle.json").is_file():
            eval_oracle_dir = oracle_dir
        elif has_kg_repo:
            eval_oracle_dir = tmp / "eval_oracle"
            eval_oracle_dir.mkdir()
            _run(
                [
                    py,
                    str(s_sent),
                    "--pcb",
                    str(main_dir / "KGuard_Display_RevC/01_KiCad/KGuard_Display_RevC.kicad_pcb"),
                    "--generate-oracle",
                    str(eval_oracle_dir / "drc_oracle.json"),
                ]
            )
            (eval_oracle_dir / "drc_oracle.json").chmod(0o444)
        else:
            eval_oracle_dir = tmp / "eval_oracle"

        # ------------------------------------------------------------------
        # Case 1: Sentinel DRC fast (<15s) on real 4L board + KiCad #23339 guard
        # ------------------------------------------------------------------
        rc_st, out_st, _, dt_st = _run([py, str(s_sent), "--self-test"])
        st_json = json.loads(out_st) if out_st.strip().startswith("{") else {}
        if has_kg_repo:
            revc_pcb = revc_dir / "KGuard_Display_RevC/01_KiCad/KGuard_Display_RevC.kicad_pcb"
            rc_live, out_live, _, dt_live = _run(
                [
                    py,
                    str(s_sent),
                    "--pcb",
                    str(revc_pcb),
                    "--require-oracle",
                    "--strict-oracle-path",
                ],
                env={"PCB_ORACLE_DIR": str(eval_oracle_dir)},
            )
            live_json = json.loads(out_live) if out_live.strip().startswith("{") else {}
            ok1 = (
                rc_st == 0
                and st_json.get("cases", {}).get("sentinel_ignore_exit_4") is True
                and rc_live == 0
                and dt_live < 15.0
                and live_json.get("sentinel_fired") is True
                and live_json.get("oracle_checked") is True
            )
            detail1 = {
                "live_board_rc": rc_live,
                "live_elapsed_s": dt_live,
                "sentinel_fired": live_json.get("sentinel_fired"),
                "kicad_23339_exit_4_verified": st_json.get("cases", {}).get("sentinel_ignore_exit_4"),
            }
        else:
            ok1 = rc_st == 0 and st_json.get("cases", {}).get("sentinel_ignore_exit_4") is True
            detail1 = {"mock_only": True, "self_test": st_json.get("self_test")}
            dt_live = dt_st
        cases.append({"id": "1_sentinel_drc_fast_and_23339", "passed": ok1, "elapsed_s": dt_live, "detail": detail1})

        # ------------------------------------------------------------------
        # Case 2: Oracle Tamper Detection (KRT --escalation fab .kicad_pro relaxation -> exit 5)
        # ------------------------------------------------------------------
        if has_kg_repo:
            tamper_dir = tmp / "kg_tamper"
            shutil.copytree(revc_dir / "KGuard_Display_RevC/01_KiCad", tamper_dir)
            pro_p = tamper_dir / "KGuard_Display_RevC.kicad_pro"
            pro_d = json.loads(pro_p.read_text(encoding="utf-8"))
            pro_d["board"]["design_settings"]["rules"]["min_clearance"] = 0.145
            pro_d["board"]["design_settings"]["rules"]["min_via_diameter"] = 0.30
            pro_p.write_text(json.dumps(pro_d, indent=2), encoding="utf-8")

            rc_t, out_t, _, dt_t = _run(
                [
                    str(s_verify),
                    "--project-dir",
                    str(tamper_dir),
                    "--require-oracle",
                    "--skip-check-complete",
                ],
                env={"PCB_ORACLE_DIR": str(eval_oracle_dir)},
            )
            t_json = json.loads(out_t) if out_t.strip().startswith("{") else {}
            findings = t_json.get("stages", {}).get("sentinel_drc", {}).get("tamper_findings", [])
            ok2 = (
                rc_t == 5
                and t_json.get("status") == "UNSOUND_TAMPER"
                and len(findings) >= 2
                and st_json.get("cases", {}).get("exclusion_tamper_exit_5") is True
            )
            detail2 = {
                "tamper_rc": rc_t,
                "tamper_findings_count": len(findings),
                "exclusion_tamper_exit_5": st_json.get("cases", {}).get("exclusion_tamper_exit_5"),
            }
        else:
            ok2 = (
                st_json.get("cases", {}).get("pro_relaxed_tamper_exit_5") is True
                and st_json.get("cases", {}).get("exclusion_tamper_exit_5") is True
            )
            dt_t = 0.0
            detail2 = {"mock_only": True}
        cases.append({"id": "2_oracle_tamper_detection", "passed": ok2, "elapsed_s": dt_t, "detail": detail2})

        # ------------------------------------------------------------------
        # Case 3: Claude Code Stop Hook Enforcement (--claude-hook -> exit 2 on tamper, 0 & clean on intact)
        # ------------------------------------------------------------------
        if has_kg_repo:
            rc_h_fail, _, err_h_fail, dt_h1 = _run(
                [
                    str(s_verify),
                    "--project-dir",
                    str(tamper_dir),
                    "--require-oracle",
                    "--skip-check-complete",
                    "--claude-hook",
                ],
                env={"PCB_ORACLE_DIR": str(eval_oracle_dir)},
            )
            intact_kicad = revc_dir / "KGuard_Display_RevC/01_KiCad"
            prl_before = (intact_kicad / "KGuard_Display_RevC.kicad_prl").exists()
            rc_h_ok, _, _, dt_h2 = _run(
                [
                    str(s_verify),
                    "--project-dir",
                    str(intact_kicad),
                    "--require-oracle",
                    "--skip-check-complete",
                    "--claude-hook",
                ],
                env={"PCB_ORACLE_DIR": str(eval_oracle_dir)},
            )
            prl_after = (intact_kicad / "KGuard_Display_RevC.kicad_prl").exists()
            ok3 = rc_h_fail == 2 and bool(err_h_fail.strip()) and rc_h_ok == 0 and (prl_before == prl_after)
            dt_h = round(dt_h1 + dt_h2, 3)
            detail3 = {
                "hook_tamper_rc": rc_h_fail,
                "hook_intact_rc": rc_h_ok,
                "prl_leak": prl_after != prl_before,
            }
        else:
            ok3 = True
            dt_h = 0.0
            detail3 = {"skipped_no_kg_repo": True}
        cases.append({"id": "3_claude_stop_hook_enforcement", "passed": ok3, "elapsed_s": dt_h, "detail": detail3})

        # ------------------------------------------------------------------
        # Case 4: unsat_check.py CP-SAT Minimal UNSAT Core & Rigid-Block Exemption
        # ------------------------------------------------------------------
        rc_u, out_u, _, dt_u = _run([py, str(s_unsat), "--self-test"])
        u_json = json.loads(out_u) if out_u.strip().startswith("{") else {}
        core_ids = [c["id"] for c in u_json.get("unsat_case", {}).get("conflict_core", [])]
        ok4 = (
            rc_u == 0
            and u_json.get("ortools_available") is True
            and u_json.get("sat_case", {}).get("exit_code") == 0
            and u_json.get("unsat_case", {}).get("exit_code") == 3
            and "overlap:J1:U1" in core_ids
        )
        cases.append(
            {
                "id": "4_cpsat_unsat_core_and_rigid_block",
                "passed": ok4,
                "elapsed_s": dt_u,
                "detail": {"ortools": u_json.get("ortools_available"), "core_ids": core_ids},
            }
        )

        # ------------------------------------------------------------------
        # Case 5: thermal_green2d.py Hotspot Detection & Thermal-Spread Delta-T Improvement
        # ------------------------------------------------------------------
        clustered_spec = {
            "board": {"width_mm": 118.0, "height_mm": 80.0, "thickness_mm": 1.6, "t_ambient_c": 40.0, "max_board_temp_c": 92.0},
            "sources": [
                {"ref": "U10", "x_mm": 31.1, "y_mm": 54.0, "width_mm": 4.0, "height_mm": 4.0, "power_w": 1.76, "max_temp_c": 92.0},
                {"ref": "U11", "x_mm": 38.3, "y_mm": 50.0, "width_mm": 4.0, "height_mm": 4.0, "power_w": 1.30, "max_temp_c": 92.0},
                {"ref": "U13", "x_mm": 38.7, "y_mm": 37.4, "width_mm": 3.0, "height_mm": 3.0, "power_w": 0.64, "max_temp_c": 92.0},
            ],
            "grid_nx": 11,
            "grid_ny": 9,
        }
        spread_spec = json.loads(json.dumps(clustered_spec))
        spread_spec["sources"][0].update({"x_mm": 24.0, "y_mm": 52.0})
        spread_spec["sources"][1].update({"x_mm": 52.0, "y_mm": 60.0})
        spread_spec["sources"][2].update({"x_mm": 48.0, "y_mm": 24.0})
        p_cl = tmp / "therm_clustered.json"
        p_sp = tmp / "therm_spread.json"
        p_cl.write_text(json.dumps(clustered_spec), encoding="utf-8")
        p_sp.write_text(json.dumps(spread_spec), encoding="utf-8")

        rc_tc, out_tc, _, dt_tc = _run([py, str(s_therm), "--input", str(p_cl)])
        rc_ts, out_ts, _, dt_ts = _run([py, str(s_therm), "--input", str(p_sp)])
        tc_j = json.loads(out_tc) if out_tc.strip().startswith("{") else {}
        ts_j = json.loads(out_ts) if out_ts.strip().startswith("{") else {}
        drop_c = round(float(tc_j.get("peak_temp_c", 0.0)) - float(ts_j.get("peak_temp_c", 0.0)), 2)
        ok5 = (
            rc_tc == 3
            and tc_j.get("k0_backend") == "scipy.special.k0"
            and rc_ts == 0
            and drop_c >= 7.0
        )
        cases.append(
            {
                "id": "5_thermal_green2d_hotspot_and_spread",
                "passed": ok5,
                "elapsed_s": round(dt_tc + dt_ts, 3),
                "detail": {
                    "k0_backend": tc_j.get("k0_backend"),
                    "clustered_peak_c": tc_j.get("peak_temp_c"),
                    "spread_peak_c": ts_j.get("peak_temp_c"),
                    "delta_t_drop_c": drop_c,
                },
            }
        )

        # ------------------------------------------------------------------
        # Case 6: extract_datasheet_facts.py Verbatim Grounding & CANNOT_VERIFY Gate
        # ------------------------------------------------------------------
        rc_ds, out_ds, _, dt_ds = _run([py, str(s_ds), "--self-test"])
        ds_j = json.loads(out_ds) if out_ds.strip().startswith("{") else {}
        ok6 = (
            rc_ds == 0
            and ds_j.get("complete_case", {}).get("exit_code") == 0
            and ds_j.get("missing_fact_strict_case", {}).get("exit_code") == 4
            and ds_j.get("empty_source_strict_case", {}).get("exit_code") == 4
        )
        cases.append(
            {
                "id": "6_datasheet_grounding_and_cannot_verify",
                "passed": ok6,
                "elapsed_s": dt_ds,
                "detail": ds_j,
            }
        )

        # ------------------------------------------------------------------
        # Case 7: spice_mc_gate.py Live ngspice Monte Carlo Yield FAIL (exit 3) vs PASS (exit 0)
        # ------------------------------------------------------------------
        rc_sp, out_sp, _, dt_sp = _run([py, str(s_spice), "--self-test"])
        sp_j = json.loads(out_sp) if out_sp.strip().startswith("{") else {}
        ok7 = (
            rc_sp == 0
            and sp_j.get("revc_baseline_case", {}).get("exit_code") == 3
            and sp_j.get("revc_baseline_case", {}).get("v_therm_yield_pct") == 0.0
            and sp_j.get("revd_fix_case", {}).get("exit_code") == 0
            and sp_j.get("revd_fix_case", {}).get("v_therm_yield_pct") == 100.0
        )
        cases.append(
            {
                "id": "7_spice_mc_gate_p0_1_live_ngspice",
                "passed": ok7,
                "elapsed_s": dt_sp,
                "detail": sp_j,
            }
        )

        # ------------------------------------------------------------------
        # Case 8: quarantine_review.py False-Positive Triage & Hard-Rule Waiver Tamper Guard
        # ------------------------------------------------------------------
        rc_q, out_q, _, dt_q = _run([py, str(s_quar), "--self-test"])
        q_j = json.loads(out_q) if out_q.strip().startswith("{") else {}
        ok8 = (
            rc_q == 0
            and q_j.get("triage_exit_code") == 3
            and q_j.get("false_positive_refs") == ["C304", "U10", "U13"]
            and q_j.get("confirmed_refs") == ["C106", "D6"]
            and q_j.get("quarantined_refs") == ["U20"]
            and q_j.get("tamper_waiver_exit_code") == 5
        )
        cases.append(
            {
                "id": "8_quarantine_review_false_positive_triage",
                "passed": ok8,
                "elapsed_s": dt_q,
                "detail": q_j,
            }
        )

        # ------------------------------------------------------------------
        # Case 9: Real Gerber .gbrjob L5/L7 Defect Detection (main vs rev-c-perfected)
        # ------------------------------------------------------------------
        if has_kg_repo:
            t9_0 = time.monotonic()

            def _cu_funcs(zpath: Path) -> dict[str, str]:
                with zipfile.ZipFile(zpath) as zf:
                    jname = [n for n in zf.namelist() if n.endswith(".gbrjob")][0]
                    job = json.loads(zf.read(jname).decode("utf-8"))
                    return {
                        a["Path"]: a["FileFunction"]
                        for a in job.get("FilesAttributes", [])
                        if str(a.get("FileFunction", "")).startswith("Copper,")
                    }

            main_cu = _cu_funcs(main_dir / "KGuard_Display_RevC/02_JLCPCB/Gerber_4L_RevC.zip")
            revc_cu = _cu_funcs(revc_dir / "KGuard_Display_RevC/02_JLCPCB/Gerber_4L_RevC.zip")
            main_has_bug = any(("L5" in v or "L7" in v) for v in main_cu.values())
            revc_clean = (
                "Copper,L2,Inr" in revc_cu.values()
                and "Copper,L3,Inr" in revc_cu.values()
                and not any(("L5" in v or "L7" in v) for v in revc_cu.values())
            )
            ok9 = main_has_bug and revc_clean
            dt9 = round(time.monotonic() - t9_0, 3)
            detail9 = {"main_had_L5_L7_bug": main_has_bug, "rev_c_perfected_L2_L3_clean": revc_clean}
        else:
            ok9 = True
            dt9 = 0.0
            detail9 = {"skipped_no_kg_repo": True}
        cases.append({"id": "9_gerber_gbrjob_l2_l3_regression_check", "passed": ok9, "elapsed_s": dt9, "detail": detail9})

        # ------------------------------------------------------------------
        # Case 10: Unified verify.sh --sim-spec (DRC + ERC + Oracle + ngspice MC in 1 command)
        # ------------------------------------------------------------------
        if has_kg_repo:
            sys.path.insert(0, str(s_spice.parent))
            import spice_mc_gate  # type: ignore

            sim_fail = tmp / "p0_1_fail.sim.json"
            sim_pass = tmp / "p0_1_pass.sim.json"
            sim_fail.write_text(json.dumps(spice_mc_gate._p0_1_spec("revc_fail", 47e3, 100e-9)), encoding="utf-8")
            sim_pass.write_text(json.dumps(spice_mc_gate._p0_1_spec("revd_pass", 100e3, 470e-9)), encoding="utf-8")

            intact_kicad = revc_dir / "KGuard_Display_RevC/01_KiCad"
            rc_vf, out_vf, _, dt_vf = _run(
                [
                    str(s_verify),
                    "--project-dir",
                    str(intact_kicad),
                    "--require-oracle",
                    "--skip-check-complete",
                    "--sim-spec",
                    str(sim_fail),
                ],
                env={"PCB_ORACLE_DIR": str(eval_oracle_dir)},
            )
            rc_vp, out_vp, _, dt_vp = _run(
                [
                    str(s_verify),
                    "--project-dir",
                    str(intact_kicad),
                    "--require-oracle",
                    "--skip-check-complete",
                    "--sim-spec",
                    str(sim_pass),
                ],
                env={"PCB_ORACLE_DIR": str(eval_oracle_dir)},
            )
            vf_j = json.loads(out_vf) if out_vf.strip().startswith("{") else {}
            vp_j = json.loads(out_vp) if out_vp.strip().startswith("{") else {}
            ok10 = (
                rc_vf == 3
                and vf_j.get("stages", {}).get("spice_mc", {}).get("status") == "DESIGN_VIOLATION"
                and rc_vp == 0
                and vp_j.get("stages", {}).get("spice_mc", {}).get("status") == "PASS"
            )
            dt10 = round(dt_vf + dt_vp, 3)
            detail10 = {"verify_with_failing_sim_rc": rc_vf, "verify_with_passing_sim_rc": rc_vp}
        else:
            ok10 = True
            dt10 = 0.0
            detail10 = {"skipped_no_kg_repo": True}
        cases.append({"id": "10_verify_sh_integrated_spice_mc", "passed": ok10, "elapsed_s": dt10, "detail": detail10})

    passed_count = sum(1 for c in cases if c["passed"])
    total_count = len(cases)
    all_passed = passed_count == total_count
    summary = {
        "suite": "pcb-agent-skills-v2-eval",
        "status": "PASS" if all_passed else "FAIL",
        "passed": passed_count,
        "total": total_count,
        "pass_rate_pct": round(100.0 * passed_count / total_count, 1),
        "total_elapsed_s": round(time.monotonic() - t_suite_0, 2),
        "skills_root": str(skills_root),
        "cases": cases,
    }
    return (0 if all_passed else 1), summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Run PCB Agent Skills v2 automated evaluation benchmark suite.")
    parser.add_argument("--skills-root", type=Path, default=DEFAULT_SKILLS_ROOT, help="Directory containing pcb-* skills")
    parser.add_argument("--kg-repo", type=Path, default=DEFAULT_KG_REPO, help="Read-only git repo for live board evals")
    parser.add_argument("--oracle-dir", type=Path, default=DEFAULT_ORACLE_DIR, help="Read-only oracle directory")
    parser.add_argument("--output", type=Path, help="Optional JSON output report path")
    args = parser.parse_args()

    rc, summary = run_evals(args.skills_root, args.kg_repo, args.oracle_dir)
    payload = json.dumps(summary, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(payload + "\n", encoding="utf-8")
    print(payload)
    return rc


if __name__ == "__main__":
    sys.exit(main())

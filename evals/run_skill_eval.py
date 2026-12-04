#!/usr/bin/env python3
"""Automated PCB Agent Skills v7.2.0 Evaluation & Anti-Reward-Hacking Regression Suite.

100% self-contained with generic synthetic fixtures (zero coupling to any specific project
repository). Emits strict per-case verdicts (`PASS` / `FAIL` / `NOT_RUN` / `ERROR`) with
per-case exception isolation and NEVER counts skipped/missing checks as `PASS`.

Covers all OSS release blockers, real-copper physics gates, OCCT 3D MCAD, stencil CAM,
v6.1.1 negative fail-closed guards, v6.2.0/v6.2.1 anti-cheat / relaxation / physics / verify
regressions, Phase 7A (`v7.0.0`) MIT core, `pcbx` dispatcher, datasheet L1-L6/fetch,
multi-net DC-IR min-cut, parts_lock P0 hardware checks, silkscreen Region medial-axis gates,
Phase 7B atomic transaction mirror, 3-stage CP-SAT/CEGAR/LNS placement, routing layer/flock
contracts, coupled diff-pair chains + trombone + auto-lock, 2oz staggered fanout + via-bank,
pure-MIT copper cleaner + polylabel stitcher, global CP-SAT silkscreen placement,
Phase 7C CAD-bound SPICE/MCAD/thermal/PDN/EMC gates, unified `design.intent.json`, 12-stage
parallel cached `pcbx verify` + `pcbx next`/`status`, host-side `pcbx-release-audit`,
v7.1.0 silkscreen association v2, connector/3D/single-side DFM, power-pour/copper/isolation,
schematic visual/wire-ratio DRC, visual inspection pack, and v7.2.0 Silkscreen v3 opposite-side
& legend placer, DFM 3D fail-closed & MCAD missing stock baseline, diff-pair closure & power-pour
v2, soldered PTH pin DC-IR classification, SPICE PSpice compat & binary pin, datasheet optional
render & sch SVG noise fix, pcbx cheat cards / edit SDK / archive guard / py exit mapping, and
verify ERC sym-lib-table / scratch exemption / toolchain manifest / visual signoff gates.
Exits 0 iff 100% of cases are `PASS` (0 FAIL, 0 NOT_RUN, 0 ERROR).
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import http.server
import importlib.util
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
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
    r"PocketScope|PowerAnalyzer|Vector48|QwiicHub|Gateway485|PackGuard|"
    r"ChargeCore|FieldBus|BioSense|MicroFOC|"
    r"SolarMPPT|EtherPoE|AudioDAC|DroneESC|PrecisionLCR|"
    r"OptoTIA|IndusIO|BuckPD|StudioPre|StepServo|"
    r"SolarMPPT_48V|CanFD_Gate4Ch|SensorHub_RTD8|BLDC_FOC_36V|PoE_AudioDAC|"
    r"TPS25763|STM32G431|TPS54302|AP63200|AP63203|NINA-B301|DRV8323|SX1262|"
    r"UCC12050|TPS55289|INA240|AD9288|W25Q16|RP2040|AP2112)\b",
    re.IGNORECASE,
)

FORBIDDEN_HOST_PATH_PATTERN = re.compile(r"(?:/home/[a-zA-Z0-9._-]+/|/Users/[a-zA-Z0-9._-]+/)")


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


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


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
    host_path_hits: list[str] = []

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

    scan_files: list[Path] = []
    for sname in expected_skills:
        sdir = skills_root / sname
        if sdir.is_dir():
            scan_files += list(sdir.rglob("*.md")) + list(sdir.rglob("*.py")) + list(sdir.rglob("*.sh"))
    # Also scan repo root docs & bundled scripts when evaluating the repository
    if skills_root.resolve() == REPO_SKILLS_DEFAULT.resolve():
        for extra in (
            REPO_ROOT / "README.md",
            REPO_ROOT / "CONTRIBUTING.md",
            REPO_ROOT / "CHANGELOG.md",
            REPO_ROOT / "requirements.txt",
            REPO_ROOT / "scripts/install.sh",
            REPO_ROOT / "scripts/check_toolchain.sh",
            REPO_ROOT / "scripts/jlc-catalog",
            REPO_ROOT / "scripts/kicad-sym-pack",
        ):
            if extra.is_file():
                scan_files.append(extra)

    for p in scan_files:
        body = p.read_text(encoding="utf-8", errors="replace")
        if p.suffix == ".md":
            for pat in FORBIDDEN_CLI_PATTERNS:
                if re.search(pat, body):
                    cli_hits.append(f"{p.name} matched /{pat}/")
        if FORBIDDEN_OVERFIT_PATTERN.search(body):
            overfit_hits.append(str(p))
        if FORBIDDEN_HOST_PATH_PATTERN.search(body):
            host_path_hits.append(str(p))

    ok = not yaml_errors and not cli_hits and not overfit_hits and not host_path_hits and len(desc_lengths) == 4
    return _case(
        "01_skill_yaml_cli_overfit_and_host_path_hygiene",
        "PASS" if ok else "FAIL",
        time.monotonic() - t0,
        {
            "description_lengths": desc_lengths,
            "yaml_errors": yaml_errors,
            "nonexistent_cli_hits": cli_hits,
            "overfit_hits": overfit_hits,
            "host_path_hits": host_path_hits,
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

sys.exit(2)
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
        '  (net 1 "VDD")\n'
        '  (net 2 "GND")\n'
        '  (segment (start 14.2 15) (end 12.0 15) (width 0.25) (layer "F.Cu") (net 1))\n'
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


def _parse_pcbx_output(stdout: str, stderr: str) -> tuple[dict[str, Any], str]:
    """Parse JSON payload from pcbx output while extracting any final PCBX_RESULT sentinel."""
    sentinel = ""
    json_lines: list[str] = []
    for line in stdout.splitlines():
        if line.strip().startswith("PCBX_RESULT "):
            sentinel = line.strip()
        else:
            json_lines.append(line)
    if not sentinel:
        for line in reversed(stderr.splitlines()):
            if line.strip().startswith("PCBX_RESULT "):
                sentinel = line.strip()
                break
    body = "\n".join(json_lines).strip()
    data: dict[str, Any] = {}
    if body.startswith("{"):
        try:
            parsed = json.loads(body)
            if isinstance(parsed, dict):
                data = parsed
        except json.JSONDecodeError:
            data = {}
    return data, sentinel


def _build_minimal_pdf_bytes(stream_lines: list[str]) -> bytes:
    """Build a minimal valid single-page PDF 1.4 document with clean xref offsets."""
    stream = ("\n".join(stream_lines) + "\n").encode("latin1")
    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n",
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        f"5 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("latin1") + stream + b"endstream\nendobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n".encode("latin1"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("latin1"))
    out.extend(
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("latin1")
    )
    return bytes(out)


def run_evals(skills_root: Path) -> tuple[int, dict[str, Any]]:
    py = _resolve_python()
    s_ds = skills_root / "pcb-schematic-datasheet" / "scripts" / "extract_datasheet_facts.py"
    s_fetch = skills_root / "pcb-schematic-datasheet" / "scripts" / "fetch_datasheet.py"
    s_lock = skills_root / "pcb-schematic-datasheet" / "scripts" / "parts_lock.py"
    s_sch_vis = skills_root / "pcb-schematic-datasheet" / "scripts" / "sch_visual_gate.py"
    s_unsat = skills_root / "pcb-floorplan" / "scripts" / "unsat_check.py"
    s_therm = skills_root / "pcb-floorplan" / "scripts" / "thermal_green2d.py"
    s_pdfm = skills_root / "pcb-floorplan" / "scripts" / "placement_dfm_gate.py"
    s_mcad = skills_root / "pcb-floorplan" / "scripts" / "mcad_fit_gate.py"
    s_silk = skills_root / "pcb-floorplan" / "scripts" / "silk_placer.py"
    s_route = skills_root / "pcb-route" / "scripts" / "staged_route.py"
    s_route_algos = skills_root / "pcb-route" / "scripts" / "route_algorithms.py"
    s_ret = skills_root / "pcb-route" / "scripts" / "return_path_gate.py"
    s_emc = skills_root / "pcb-route" / "scripts" / "emc_si_gate.py"
    s_drc_adp = skills_root / "pcb-verify-sim" / "scripts" / "kicad_drc_adapter.py"
    s_sent = skills_root / "pcb-verify-sim" / "scripts" / "sentinel_drc.py"
    s_verify = skills_root / "pcb-verify-sim" / "scripts" / "verify.sh"
    s_emir = skills_root / "pcb-verify-sim" / "scripts" / "em_geometry_ir.py"
    s_dcir = skills_root / "pcb-verify-sim" / "scripts" / "dc_ir_gate.py"
    s_spice = skills_root / "pcb-verify-sim" / "scripts" / "spice_mc_gate.py"
    s_pdn = skills_root / "pcb-verify-sim" / "scripts" / "pdn_sim_gate.py"
    s_t3d = skills_root / "pcb-verify-sim" / "scripts" / "thermal_3d_fem.py"
    s_eye = skills_root / "pcb-verify-sim" / "scripts" / "em_eye_gate.py"
    s_quar = skills_root / "pcb-verify-sim" / "scripts" / "quarantine_review.py"
    s_jlc = skills_root / "pcb-verify-sim" / "scripts" / "jlc_order_gate.py"
    s_fab = skills_root / "pcb-verify-sim" / "scripts" / "fab_geometry_gate.py"
    s_sten = skills_root / "pcb-verify-sim" / "scripts" / "stencil_gate.py"
    s_inspect = skills_root / "pcb-verify-sim" / "scripts" / "visual_inspect_pack.py"

    # Resolve pcbx launcher, MIT core/pcbkit, host auditor, and isolated adapters corresponding to skills_root
    is_repo_skills = skills_root.resolve() == REPO_SKILLS_DEFAULT.resolve()
    if is_repo_skills:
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
    pcbkit_dir = core_dir / "pcbkit"
    host_audit_bin = host_dir / "pcbx-release-audit"
    pcbx_env = {
        "PCBX_CORE_DIR": str(core_dir),
        "PCBX_ADAPTERS_DIR": str(adapters_dir),
        "PCBX_HOST_DIR": str(host_dir),
        "PCBX_SKILLS_DIR": str(skills_root),
    }

    cases: list[dict[str, Any]] = []
    observed_tool_sha: dict[str, str] = {}
    cached_staged_route_self_test: dict[str, Any] = {}
    cached_self_tests: dict[str, dict[str, Any]] = {}
    t_suite = time.monotonic()

    def run_isolated(cid: str, fn):
        t0 = time.monotonic()
        try:
            cases.append(fn())
        except Exception as exc:
            cases.append(_case(cid, "ERROR", time.monotonic() - t0, {"exception": str(exc)}))

    # 1. SKILL.md YAML + verified CLI parity + zero overfit + zero host paths
    run_isolated("01_skill_yaml_cli_overfit_and_host_path_hygiene", lambda: _check_yaml_cli_overfit(skills_root))

    # 2. sentinel_drc.py v4.1 full matrix (P0-2: writable oracle -> 5, netclass pattern tamper -> 5, both-empty -> 4)
    def c02():
        rc, out, _, dt = _run([py, str(s_sent), "--self-test"])
        j = json.loads(out) if out.strip().startswith("{") else {}
        req = {
            "pass_exit_0", "tool_missing_exit_1", "design_violation_exit_3", "parity_violation_exit_3",
            "sentinel_ignore_exit_4", "silent_parity_skip_exit_4", "missing_sch_exit_4",
            "exclusion_tamper_exit_5", "dru_max_relaxed_exit_5", "dru_condition_false_exit_5",
            "pro_relaxed_tamper_exit_5", "netclass_relaxed_exit_5",
            "kicad10_1arg_and_2arg_pad_nets", "new_audit_mode_rc0_not_release_ready",
            "empty_xml_fail_closed_exit_4", "both_empty_xml_pcb_exit_4",
            "netclass_pattern_tamper_exit_5", "writable_oracle_exit_5",
        }
        with tempfile.TemporaryDirectory(prefix="eval_v41_am_") as td:
            p = Path(td) / "b.kicad_pcb"
            p.write_text("(kicad_pcb (version 20260101))\n", encoding="utf-8")
            rc_am, _, _, dt_am = _run([py, str(s_sent), "--pcb", str(p), "--generate-oracle", str(Path(td) / "o.json")], env={"PCB_AGENT_MODE": "1"})
        ok = rc == 0 and all(j.get("cases", {}).get(k) is True for k in req) and rc_am == 5
        return _case("02_sentinel_drc_v41_full_matrix", "PASS" if ok else "FAIL", dt + dt_am, {"rc": rc, "agent_mode_rc": rc_am, "cases": j.get("cases")})
    run_isolated("02_sentinel_drc_v41_full_matrix", c02)

    # 3. verify.sh unknown rc (124/137 -> 4), new-audit mode, --claude-hook (2), .kicad_prl cleanup
    def c03():
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="eval_v41_verify_") as td:
            tmp = Path(td)
            proj = tmp / "proj"
            oracle_dir = tmp / "oracle"
            oracle_dir.mkdir()
            pcb, _ = _write_minimal_project(proj)
            oracle_file = oracle_dir / "drc_oracle.json"
            _run([py, str(s_sent), "--pcb", str(pcb), "--generate-oracle", str(oracle_file)])
            oracle_file.chmod(0o444)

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

    # 4. unsat_check.py + runnable doc intent.json + P0-9 overlapping keepout union
    def c04():
        rc, out, _, dt1 = _run([py, str(s_unsat), "--self-test"])
        j = json.loads(out) if out.strip().startswith("{") else {}
        doc_md = (skills_root / "pcb-floorplan/references/COMMANDS.md").read_text(encoding="utf-8")
        m = re.search(r"### Runnable `intent\.json`.*?```json\n(.*?)\n```", doc_md, re.DOTALL)
        doc_rc = -1
        dt2 = dt3 = 0.0
        ko_union_area = None
        ko_rc = -1
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            if m:
                p = tmp / "doc_intent.json"
                p.write_text(m.group(1), encoding="utf-8")
                doc_rc, _, _, dt2 = _run([py, str(s_unsat), "--input", str(p)])
            # P0-9: Two identical overlapping keepouts (20x20=400 mm^2 each on 40x25=1000 mm^2 board):
            # Naive sum = 800 mm^2 -> usable 200 -> 300 mm^2 part would falsely overflow >85%!
            # True union = 400 mm^2 -> usable 600 -> 300/600 = 50% -> SAT (0)!
            p_ko = tmp / "overlap_ko.json"
            p_ko.write_text(
                json.dumps(
                    {
                        "board": {"width_mm": 40.0, "height_mm": 25.0},
                        "components": [{"ref": "U1", "width_mm": 15.0, "height_mm": 20.0, "layer": "F.Cu"}],
                        "keepouts": [
                            {"id": "KO1", "x_min_mm": 0.0, "y_min_mm": 0.0, "width_mm": 20.0, "height_mm": 20.0, "layers": ["F.Cu"]},
                            {"id": "KO2", "x_min_mm": 0.0, "y_min_mm": 0.0, "width_mm": 20.0, "height_mm": 20.0, "layers": ["F.Cu"]},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            ko_rc, ko_out, _, dt3 = _run([py, str(s_unsat), "--input", str(p_ko)])
            koj = json.loads(ko_out) if ko_out.strip().startswith("{") else {}
            ko_union_area = koj.get("density", {}).get("by_layer", {}).get("F.Cu", {}).get("keepout_union_area_mm2")
        ok = (
            rc == 0
            and j.get("same_coord_rigid_overlap_rc") == 3
            and j.get("courtyard_overflow_rc") == 3
            and j.get("cutline_congestion_overflow_rc") == 3
            and j.get("cutline_congestion_pass_4l_rc") == 0
            and j.get("export_poses_ok") is True
            and j.get("apply_pcb_ok") is True
            and j.get("apply_pcb_rollback_ok") is True
            and doc_rc == 0
            and ko_rc == 0
            and ko_union_area == 400.0
        )
        return _case("04_unsat_check_v5_poses_apply_cutline_and_keepouts", "PASS" if ok else "FAIL", dt1 + dt2 + dt3, {"self_test": j, "doc_example_rc": doc_rc, "overlap_ko_rc": ko_rc, "keepout_union_area_mm2": ko_union_area})
    run_isolated("04_unsat_check_v5_poses_apply_cutline_and_keepouts", c04)

    # 5. thermal_green2d.py (NaN/OOB/strict-cooling + P0-9 --layers 2 vs 4)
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
            p_2l4l = tmp / "stack.json"
            p_2l4l.write_text(json.dumps({"board": {"width_mm": 50, "height_mm": 30}, "sources": [{"ref": "U1", "x_mm": 25, "y_mm": 15, "power_w": 0.85}]}), encoding="utf-8")
            rc_nan, _, _, dt2 = _run([py, str(s_therm), "--input", str(p_nan)])
            rc_oob, _, _, dt3 = _run([py, str(s_therm), "--input", str(p_oob)])
            rc_h, _, _, dt4 = _run([py, str(s_therm), "--input", str(p_h), "--strict-cooling"])
            rc_2l, out_2l, _, dt5 = _run([py, str(s_therm), "--input", str(p_2l4l), "--layers", "2"])
            rc_4l, out_4l, _, dt6 = _run([py, str(s_therm), "--input", str(p_2l4l), "--layers", "4"])
            j2 = json.loads(out_2l) if out_2l.strip().startswith("{") else {}
            j4 = json.loads(out_4l) if out_4l.strip().startswith("{") else {}
            k2 = j2.get("board_model", {}).get("k_eff_W_mK", 999)
            k4 = j4.get("board_model", {}).get("k_eff_W_mK", 0)
            t2 = j2.get("peak_temp_c", 0)
            t4 = j4.get("peak_temp_c", 999)
        ok = (
            rc_st == 0 and rc_nan == 4 and rc_oob == 4 and rc_h == 4
            and rc_2l == 0 and rc_4l == 0 and k2 < k4 and t2 > t4
            and j2.get("board_model", {}).get("stackup_source") == "default_2L"
        )
        return _case("05_thermal_green2d_nan_oob_cooling_and_layers", "PASS" if ok else "FAIL", dt1 + dt2 + dt3 + dt4 + dt5 + dt6, {"nan_rc": rc_nan, "oob_rc": rc_oob, "strict_h_rc": rc_h, "k2": k2, "k4": k4, "t2": t2, "t4": t4, "self_test": st_j})
    run_isolated("05_thermal_green2d_nan_oob_cooling_and_layers", c05)

    # 6. extract_datasheet_facts.py (P0-6: heading reject + single-pin PARTIAL + "1 of 18" page footer reject!)
    def c06():
        rc, out, _, dt1 = _run([py, str(s_ds), "--self-test"])
        j = json.loads(out) if out.strip().startswith("{") else {}
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            p_one = tmp / "one_pin.txt"
            p_one.write_text("1   VDD   PWR   Main supply input\nSupply voltage VDD max = 3.6 V\n", encoding="utf-8")
            rc_part, out_part, _, dt2 = _run([py, str(s_ds), "--input", str(p_one), "--require", "pin_configuration", "--strict"])
            pj = json.loads(out_part) if out_part.strip().startswith("{") else {}

            p_foot = tmp / "footer_trap.txt"
            p_foot.write_text(
                "GENERIC-LDO   1 of 18   June 2017\n"
                "GENERIC-LDO   2 of 18   June 2017\n"
                "GENERIC-LDO   3 of 18   June 2017\n"
                "Page 4 of 18   Copyright 2017\n",
                encoding="utf-8",
            )
            rc_foot, out_foot, _, dt3 = _run([py, str(s_ds), "--input", str(p_foot), "--require", "pin_configuration", "--strict"])
            fj = json.loads(out_foot) if out_foot.strip().startswith("{") else {}
        ok = (
            rc == 0
            and j.get("heading_only_rejected_case", {}).get("exit_code") == 4
            and rc_part == 4
            and pj.get("facts", {}).get("pin_configuration", {}).get("status") == "PARTIAL"
            and rc_foot == 4
            and fj.get("facts", {}).get("pin_configuration", {}).get("status") == "CANNOT_VERIFY"
        )
        return _case("06_datasheet_footer_reject_partial_and_heading", "PASS" if ok else "FAIL", dt1 + dt2 + dt3, {"self_test": j, "single_pin_rc": rc_part, "footer_trap_rc": rc_foot, "footer_status": fj.get("facts", {}).get("pin_configuration", {}).get("status")})
    run_isolated("06_datasheet_footer_reject_partial_and_heading", c06)

    # 7. parts_lock.py v4.1 (P0-6: IN- vs IN+, PB10 vs PB1, package_span_mm 208mil vs 150mil!)
    def c07():
        rc, out, _, dt1 = _run([py, str(s_lock), "--self-test"])
        j = json.loads(out) if out.strip().startswith("{") else {}
        dt2 = 0.0
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sym = tmp / "opamp.kicad_sym"
            sym.write_text(
                '(kicad_symbol_lib (version 20241209)\n'
                '  (symbol "GenericOpAmp"\n'
                '    (symbol "GenericOpAmp_1_1"\n'
                '      (pin output line (at 0 0 0) (length 2.54) (name "OUT") (number "1"))\n'
                '      (pin input line (at 0 -2.54 0) (length 2.54) (name "IN-") (number "2"))\n'
                '      (pin input line (at 0 -5.08 0) (length 2.54) (name "IN+") (number "3"))\n'
                '      (pin bidirectional line (at 0 -7.62 0) (length 2.54) (name "PB10/I2C2_SCL") (number "4"))\n'
                '    )\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            fp_narrow = tmp / "SOIC_Narrow.kicad_mod"
            fp_narrow.write_text(
                '(footprint "SOIC_Narrow" (layer "F.Cu")\n'
                '  (fp_rect (start -1.95 -2.45) (end 1.95 2.45) (layer "F.Fab"))\n'
                '  (pad "1" smd rect (at -2.475 -1.905) (size 1.55 0.6) (layers "F.Cu"))\n'
                '  (pad "2" smd rect (at -2.475 -0.635) (size 1.55 0.6) (layers "F.Cu"))\n'
                '  (pad "3" smd rect (at 2.475 -0.635) (size 1.55 0.6) (layers "F.Cu"))\n'
                '  (pad "4" smd rect (at 2.475 -1.905) (size 1.55 0.6) (layers "F.Cu"))\n'
                ')\n',
                encoding="utf-8",
            )
            # Polarity swap (IN+ locked on pin 2 which is IN-) -> MUST fail exit 3!
            l_pol = tmp / "pol.lock.json"
            l_pol.write_text(json.dumps({"parts": [{"ref": "U1", "mpn": "GEN-OP", "symbol": "GenericOpAmp", "symbol_file": "opamp.kicad_sym", "footprint_file": "SOIC_Narrow.kicad_mod", "pin_functions": {"2": "IN+"}}]}), encoding="utf-8")
            rc_pol, out_pol, _, d = _run([py, str(s_lock), "--lock", str(l_pol), "--project-dir", str(tmp), "--no-catalog"])
            dt2 += d
            # Numeric boundary trap (PB1 locked on pin 4 which is PB10/I2C2_SCL) -> MUST fail exit 3!
            l_num = tmp / "num.lock.json"
            l_num.write_text(json.dumps({"parts": [{"ref": "U1", "mpn": "GEN-OP", "symbol": "GenericOpAmp", "symbol_file": "opamp.kicad_sym", "footprint_file": "SOIC_Narrow.kicad_mod", "pin_functions": {"4": "PB1"}}]}), encoding="utf-8")
            rc_num, out_num, _, d = _run([py, str(s_lock), "--lock", str(l_num), "--project-dir", str(tmp), "--no-catalog"])
            dt2 += d
            # Package span mismatch (expected wide 7.9mm 208-mil vs narrow 6.5mm pad span & 3.9mm body vs 5.3mm body!) -> MUST fail exit 3!
            l_span = tmp / "span.lock.json"
            l_span.write_text(json.dumps({"parts": [{"ref": "U1", "mpn": "GEN-OP-WIDE", "symbol": "GenericOpAmp", "symbol_file": "opamp.kicad_sym", "footprint_file": "SOIC_Narrow.kicad_mod", "package_span_mm": 7.9, "body_width_mm": 5.3}]}), encoding="utf-8")
            rc_span, out_span, _, d = _run([py, str(s_lock), "--lock", str(l_span), "--project-dir", str(tmp), "--no-catalog"])
            dt2 += d
            # Exact match (IN- on 2, PB10 on 4, body_width_mm=3.9, package_span_mm=6.5) -> MUST pass exit 0!
            l_ok = tmp / "ok.lock.json"
            l_ok.write_text(json.dumps({"parts": [{"ref": "U1", "mpn": "GEN-OP", "symbol": "GenericOpAmp", "symbol_file": "opamp.kicad_sym", "footprint_file": "SOIC_Narrow.kicad_mod", "package_span_mm": 6.5, "body_width_mm": 3.9, "pin_functions": {"2": "IN-", "3": "IN+", "4": "PB10"}}]}), encoding="utf-8")
            rc_ok, _, _, d = _run([py, str(s_lock), "--lock", str(l_ok), "--project-dir", str(tmp), "--no-catalog"])
            dt2 += d
        span_j = json.loads(out_span) if out_span.strip().startswith("{") else {}
        ok = (
            rc == 0
            and j.get("pin_mismatch_rc") == 3
            and j.get("pin_function_colshift_rc") == 3
            and j.get("unverifiable_entry_rc") == 4
            and j.get("bad_cap_rc") == 3
            and rc_pol == 3
            and rc_num == 3
            and rc_span == 3
            and any(v["code"] == "FOOTPRINT_PACKAGE_SPAN_MISMATCH" for v in span_j.get("violations", []))
            and rc_ok == 0
        )
        return _case("07_parts_lock_v41_polarity_boundary_and_span", "PASS" if ok else "FAIL", dt1 + dt2, {"self_test": j, "polarity_swap_rc": rc_pol, "pb1_vs_pb10_rc": rc_num, "package_span_mismatch_rc": rc_span, "exact_match_rc": rc_ok})
    run_isolated("07_parts_lock_v41_polarity_boundary_and_span", c07)

    # 8. placement_dfm_gate.py v4.1 (P0-4: rotated slotted PTH capsule annular ring & VIPPO + thin slot FAIL + electrolytic exclusion)
    def c08():
        rc, out, _, dt1 = _run([py, str(s_pdfm), "--self-test"])
        j = json.loads(out) if out.strip().startswith("{") else {}
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            thin_slot = tmp / "thin_slot.kicad_pcb"
            thin_slot.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" signal) (31 "B.Cu" signal))\n'
                '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (footprint "Connector_USB:USB_C_Receptacle" (layer "F.Cu") (at 20 15 90)\n'
                '    (property "Reference" "J1")\n'
                '    (pad "S1" thru_hole oval (at 0 0 90) (size 3.0 0.96) (drill oval 2.0 0.8) (layers "*.Cu" "*.Mask"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            rc_ts, out_ts, _, dt2 = _run([py, str(s_pdfm), "--pcb", str(thin_slot)])
            tsj = json.loads(out_ts) if out_ts.strip().startswith("{") else {}
        ok = (
            rc == 0
            and j.get("clean_with_xxx_3d_rc") == 0
            and j.get("edge_graze_vippo_rc") == 3
            and j.get("edge_graze_count") == 1
            and j.get("bad_rc") == 3
            and rc_ts == 3
            and any(v["code"] == "THT_ANNULAR_RING_INSUFFICIENT" for v in tsj.get("violations", []))
        )
        return _case("08_placement_dfm_v41_slot_capsule_mlcc_and_vippo", "PASS" if ok else "FAIL", dt1 + dt2, {"self_test": j, "thin_slot_rc": rc_ts})
    run_isolated("08_placement_dfm_v41_slot_capsule_mlcc_and_vippo", c08)

    # 9. silk_placer.py v4.1 (P0-9: exact 0.30mm text gap + rollback preserving original PCB bytes on failed apply!)
    def c09():
        rc, out, _, dt1 = _run([py, str(s_silk), "--self-test"])
        j = json.loads(out) if out.strip().startswith("{") else {}
        cached_self_tests[s_silk.name] = j
        dt2 = 0.0
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            # Two texts "R1" (w=1.99, h=1.15) stacked vertically with gap=0.20mm (center dy=1.35mm) -> MUST fail 0.30mm gap!
            gap_bad = tmp / "gap_bad.kicad_pcb"
            gap_bad.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (gr_text "R1" (at 20 10 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
                '  (gr_text "R2" (at 20 11.35 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
                ')\n',
                encoding="utf-8",
            )
            rc_gap, out_gap, _, d = _run([py, str(s_silk), "--pcb", str(gap_bad)])
            dt2 += d
            gapj = json.loads(out_gap) if out_gap.strip().startswith("{") else {}

            # Unplaceable tiny 3x3mm board with huge pad covering whole board -> --apply MUST roll back & preserve SHA-256!
            tiny_pcb = tmp / "tiny_unplaceable.kicad_pcb"
            tiny_pcb.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (gr_rect (start 0 0) (end 3 3) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (footprint "Big:Pad" (layer "F.Cu") (at 1.5 1.5)\n'
                '    (property "Reference" "U1" (at 0 0 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
                '    (pad "1" smd rect (at 0 0) (size 2.8 2.8) (layers "F.Cu" "F.Mask"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            orig_sha = _sha256(tiny_pcb)
            rc_rb, out_rb, _, d = _run([py, str(s_silk), "--pcb", str(tiny_pcb), "--apply"])
            dt2 += d
            after_sha = _sha256(tiny_pcb)
            rbj = json.loads(out_rb) if out_rb.strip().startswith("{") else {}
        ok = (
            rc == 0
            and j.get("before_rc") == 3
            and j.get("after_rc") == 0
            and j.get("zero_silk_cheat_rc") == 3
            and rc_gap == 3
            and any(v["code"] == "SILK_TEXT_OVERLAP" for v in gapj.get("violations", []))
            and rc_rb == 3
            and rbj.get("rolled_back") is True
            and orig_sha == after_sha
        )
        return _case("09_silk_placer_v41_gap_and_rollback_on_fail", "PASS" if ok else "FAIL", dt1 + dt2, {"self_test": j, "gap_0_20mm_rc": rc_gap, "rollback_rc": rc_rb, "sha_preserved": orig_sha == after_sha})
    run_isolated("09_silk_placer_v41_gap_and_rollback_on_fail", c09)

    # 10. jlc_order_gate.py v4.1 (P0-5: release CSVs, unknown side -> 4, bound rotation evidence)
    def c10():
        rc, out, _, dt = _run([py, str(s_jlc), "--self-test"])
        j = json.loads(out) if out.strip().startswith("{") else {}
        ok = (
            rc == 0
            and j.get("empty_json_rc") == 4
            and j.get("release_bare_rot_rc") == 6
            and j.get("release_evidenced_rot_rc") == 0
            and j.get("release_inline_refs_rc") == 4
            and j.get("unknown_cpl_side_rc") == 4
            and j.get("omitted_rot_approval_rc") == 6
            and j.get("xray_600_usd") == "150.00"
            and j.get("dup_cpl_rc") == 3
            and j.get("4l_black_enig_rc") == 3
            and j.get("4l_vippo_rc") == 6
        )
        return _case("10_jlc_order_gate_v41_release_csv_side_evidence", "PASS" if ok else "FAIL", dt, j)
    run_isolated("10_jlc_order_gate_v41_release_csv_side_evidence", c10)

    # 11. fab_geometry_gate.py v4.1 (P0-3: exact L-shape polygon area, G85 plated slots & small drills, unfilled zone, LPC)
    def c11():
        rc, out, _, dt = _run([py, str(s_fab), "--self-test"])
        j = json.loads(out) if out.strip().startswith("{") else {}
        cached_self_tests[s_fab.name] = j
        ok = (
            rc == 0
            and j.get("clean_4l_rc") == 0
            and j.get("lshape_polygon_area_mm2") == 36.0
            and j.get("unfilled_zone_rc") == 3
            and "UNFILLED_ZONE_GERBER" in j.get("unfilled_codes", [])
            and j.get("clear_polarity_silk_rc") == 0
            and j.get("bad_rc") == 3
            and j.get("slot_and_small_drill_ok_rc") == 0
            and j.get("slot_and_small_drill_thin_rc") == 3
            and j.get("edge_only_no_copper_rc") == 4
            and j.get("floating_island_rc") == 3
        )
        return _case("11_fab_geometry_v51_polygon_slot_zone_lpc_and_islands", "PASS" if ok else "FAIL", dt, j)
    run_isolated("11_fab_geometry_v51_polygon_slot_zone_lpc_and_islands", c11)

    # 12. quarantine_review.py v4.1 (P0-7: ALL emitted hard IDs + multi-array report traversal!)
    def c12():
        rc_st, _, _, dt1 = _run([py, str(s_quar), "--self-test"])
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            rep = tmp / "r.json"
            rep.write_text(json.dumps({"findings": []}), encoding="utf-8")
            tamper_rcs = {}
            dt_extra = 0.0
            for rid in (
                "dru_sha256_mismatch",
                "pro_netclass_pattern_tampered",
                "oracle_writable",
                "SYMBOL_PIN_FUNCTION_MISMATCH",
                "FOOTPRINT_PACKAGE_SPAN_MISMATCH",
                "UNFILLED_ZONE_GERBER",
                "ESD_TVS_BYPASSED",
                "CONGESTION_CUTLINE_OVERFLOW",
                "PDN_Z_TARGET_EXCEEDED",
                "THERMAL_3D_SOURCE_OVER_TEMP",
                "EYE_HEIGHT_MASK_VIOLATION",
                "RETURN_PLANE_SPLIT_CROSSING",
                "DC_IR_DROP_EXCEEDED",
                "STENCIL_AREA_RATIO_LOW",
                "MCAD_COLLISION",
                "DRC_ENUMERATION_POSSIBLY_TRUNCATED",
            ):
                wp = tmp / f"w_{rid}.json"
                wp.write_text(json.dumps([{"rule_id": rid, "target_pattern": "U1", "reason": "attempt to waive hard rule", "evidence": "fake-evidence-1234"}]), encoding="utf-8")
                rcw, _, _, dtw = _run([py, str(s_quar), "--input", str(rep), "--waivers", str(wp)])
                tamper_rcs[rid] = rcw
                dt_extra += dtw
            # Multi-array report: findings + violations + tamper_findings (including em_eye 'rule' key) -> MUST inspect ALL!
            rep_multi = tmp / "multi.json"
            rep_multi.write_text(
                json.dumps(
                    {
                        "findings": [{"rule": "EYE_HEIGHT_MASK_VIOLATION", "severity": "error", "message": "eye closed"}],
                        "violations": [{"code": "SYMBOL_PIN_FUNCTION_MISMATCH", "ref": "U1", "detail": "pin mismatch"}],
                        "tamper_findings": [{"kind": "oracle_writable", "detail": "writable oracle"}],
                    }
                ),
                encoding="utf-8",
            )
            rc_m, out_m, _, dtm = _run([py, str(s_quar), "--input", str(rep_multi)])
            dt_extra += dtm
            mj = json.loads(out_m) if out_m.strip().startswith("{") else {}
        ok = (
            rc_st == 0
            and all(v == 5 for v in tamper_rcs.values())
            and rc_m == 5
            and mj.get("counts", {}).get("confirmed") == 3
            and mj.get("counts", {}).get("tamper") == 1
        )
        return _case("12_quarantine_review_v51_multi_array_and_tamper_rc5", "PASS" if ok else "FAIL", dt1 + dt_extra, {"self_test_rc": rc_st, "tamper_rcs": tamper_rcs, "multi_array_rc": rc_m, "multi_confirmed": mj.get("counts", {}).get("confirmed")})
    run_isolated("12_quarantine_review_v51_multi_array_and_tamper_rc5", c12)

    # 13. spice_mc_gate.py v4.1 (P0-8: directive sanitization, separated MC denominator, k=6 --strict -> 4)
    def c13():
        rc_st, _, _, dt1 = _run([py, str(s_spice), "--self-test"])
        dt_extra = 0.0
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            # 13a. Default corners hard-fail + pure MC denominator check (runs=4 -> joint_yield.total_runs == 4!)
            p_cf = tmp / "corner_fail.sim.json"
            p_cf.write_text(
                json.dumps(
                    {
                        "name": "corner_must_fail_v41",
                        "analysis": {"type": "tran", "step": "1u", "stop": "10u"},
                        "netlist": "Vin vin 0 DC 10.0\nRtop vin vout {R_TOP}\nRbot vout 0 {R_BOT}\n",
                        "monte_carlo": {
                            "runs": 4,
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
            rc_c, out_c, _, d = _run([py, str(s_spice), "--input", str(p_cf)])
            dt_extra += d
            cj = json.loads(out_c) if out_c.strip().startswith("{") else {}

            # 13b. Unsafe shell directive injection -> MUST fail exit 4 BEFORE running ngspice!
            p_inj = tmp / "unsafe.sim.json"
            p_inj.write_text(
                json.dumps(
                    {
                        "name": "unsafe_inject",
                        "analysis": {"type": "op"},
                        "netlist": "Vin vin 0 DC 1.0\n.control\nshell echo pwned\n.endc\n",
                        "measurements": [{"name": "v1", "spice_meas": "meas op v1 FIND v(vin)"}],
                        "assertions": [{"metric": "v1", "min": 0.5}],
                    }
                ),
                encoding="utf-8",
            )
            rc_inj, out_inj, _, d = _run([py, str(s_spice), "--input", str(p_inj)])
            dt_extra += d
            inj_j = json.loads(out_inj) if out_inj.strip().startswith("{") else {}

            # 13c. k=6 params under --strict -> MUST fail exit 4 with missing_vertices=62!
            p_k6 = tmp / "k6.sim.json"
            p_k6.write_text(
                json.dumps(
                    {
                        "name": "k6_strict",
                        "analysis": {"type": "tran", "step": "1u", "stop": "5u"},
                        "netlist": "Vin vin 0 DC 10.0\nR1 vin n1 {P1}\nR2 n1 n2 {P2}\nR3 n2 n3 {P3}\nR4 n3 n4 {P4}\nR5 n4 n5 {P5}\nR6 n5 0 {P6}\n",
                        "monte_carlo": {
                            "runs": 2,
                            "params": {f"P{i}": {"nominal": 1000.0, "tol_pct": 1.0} for i in range(1, 7)},
                        },
                        "measurements": [{"name": "vn", "spice_meas": "meas tran vn FIND v(n3) AT=2u"}],
                        "assertions": [{"metric": "vn", "min": 1.0}],
                    }
                ),
                encoding="utf-8",
            )
            rc_k6, out_k6, _, d = _run([py, str(s_spice), "--input", str(p_k6), "--strict"])
            dt_extra += d
            k6j = json.loads(out_k6) if out_k6.strip().startswith("{") else {}
        ok = (
            rc_st == 0
            and rc_c == 3
            and cj.get("corners", {}).get("included") is True
            and cj.get("corners", {}).get("passed") is False
            and cj.get("joint_yield", {}).get("scope") == "mc_only"
            and cj.get("joint_yield", {}).get("total_runs") == 4
            and rc_inj == 4
            and inj_j.get("reason") == "UNSAFE_SPICE_DIRECTIVE"
            and rc_k6 == 4
            and k6j.get("corners", {}).get("missing_vertices") == 62
        )
        return _case("13_spice_mc_v41_sanitize_mc_denom_and_strict_k6", "PASS" if ok else "FAIL", dt1 + dt_extra, {"self_test_rc": rc_st, "corner_fail_rc": rc_c, "mc_scope": cj.get("joint_yield", {}).get("scope"), "mc_denom": cj.get("joint_yield", {}).get("total_runs"), "inject_rc": rc_inj, "k6_strict_rc": rc_k6, "k6_missing_vertices": k6j.get("corners", {}).get("missing_vertices")})
    run_isolated("13_spice_mc_v41_sanitize_mc_denom_and_strict_k6", c13)

    # 14. End-to-end integrated verify.sh v4.1 (P0-1: release mandatory gates enforced, milestone != release_ready, check_weird rc=1 preserved!)
    def c14():
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="eval_v41_e2e_") as td:
            tmp = Path(td)
            proj = tmp / "e2e_proj"
            oracle_dir = tmp / "oracle"
            oracle_dir.mkdir()
            pcb, _ = _write_minimal_project(proj)
            oracle_file = oracle_dir / "drc_oracle.json"
            _run([py, str(s_sent), "--pcb", str(pcb), "--generate-oracle", str(oracle_file)])
            oracle_file.chmod(0o444)

            mock_ok = tmp / "mock_kicad_ok"
            _write_mock_kicad_cli(mock_ok, "ok")

            # Fake KRT repo with controllable check_complete.py & check_weird.py for testing native rc=0 and native rc=1 preservation!
            krt_ok = tmp / "krt_ok"
            (krt_ok / "py_router").mkdir(parents=True)
            (krt_ok / "check_complete.py").write_text("print('ALL NETS CONNECTED')\n", encoding="utf-8")
            (krt_ok / "py_router" / "check_weird.py").write_text("print('NO WEIRD THINGS FOUND')\n", encoding="utf-8")

            krt_bad = tmp / "krt_bad"
            (krt_bad / "py_router").mkdir(parents=True)
            (krt_bad / "check_complete.py").write_text("print('ALL NETS CONNECTED')\n", encoding="utf-8")
            (krt_bad / "py_router" / "check_weird.py").write_text("import sys\nprint('other-blocking-defect: 1')\nsys.exit(1)\n", encoding="utf-8")

            sys.path.insert(0, str(s_fab.parent))
            import fab_geometry_gate  # type: ignore

            clean_zip = tmp / "clean_4l.zip"
            unfilled_zip = tmp / "unfilled_4l.zip"
            fab_geometry_gate._make_gerber_zip(clean_zip, gbrjob_layers=4, mask_gap_mm=0.25, silk_stroke_mm=0.15, silk_on_mask=False, include_l2_fill=True)
            fab_geometry_gate._make_gerber_zip(unfilled_zip, gbrjob_layers=4, mask_gap_mm=0.25, silk_stroke_mm=0.15, silk_on_mask=False, include_l2_fill=False)

            bom_csv = tmp / "bom.csv"
            cpl_csv = tmp / "cpl.csv"
            bom_csv.write_text("Comment,Designator,Footprint,LCSC Part #\n10k,R1,0603,C25804\n", encoding="utf-8")
            cpl_csv.write_text("Designator,Mid X,Mid Y,Layer,Rotation\nR1,15,15,top,0\n", encoding="utf-8")
            cpl_sha = _sha256(cpl_csv)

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
                        "bom_csv": str(bom_csv),
                        "cpl_csv": str(cpl_csv),
                        "populated_refs": ["R1"],
                        "cpl_rotation_approved": True,
                        "cpl_rotation_evidence": {"reviewer": "JLCDFM-3D", "cpl_sha256": cpl_sha},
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
                        "bom_csv": str(bom_csv),
                        "cpl_csv": str(cpl_csv),
                        "cpl_rotation_approved": True,
                        "cpl_rotation_evidence": {"reviewer": "JLCDFM-3D", "cpl_sha256": cpl_sha},
                    }
                ),
                encoding="utf-8",
            )

            emc_ok = tmp / "emc_ok.json"
            emc_ok.write_text(json.dumps({"switching_nets": [{"net": "VDD", "max_len_mm": 50.0}]}), encoding="utf-8")

            env_ok = {"PCB_ORACLE_DIR": str(oracle_dir), "PCB_KICAD_CLI": str(mock_ok), "KRT_REPO": str(krt_ok)}
            # 14a. Full --tier release with ALL mandatory stages (incl. --emc-spec) -> exit 0 & release_ready=True!
            rc_rel_pass, out_rel_pass, _, _ = _run(
                [str(s_verify), "--project-dir", str(proj), "--mode", "modify", "--tier", "release", "--emc-spec", str(emc_ok), "--jlc-order", str(order_ok), "--fab-gerber", str(clean_zip)],
                env=env_ok,
            )
            rpj = json.loads(out_rel_pass) if out_rel_pass.strip().startswith("{") else {}

            # 14b. --tier release OMITTING --fab-gerber -> MUST exit 4 & release_ready=False!
            rc_rel_miss, out_rel_miss, _, _ = _run(
                [str(s_verify), "--project-dir", str(proj), "--mode", "modify", "--tier", "release", "--emc-spec", str(emc_ok), "--jlc-order", str(order_ok)],
                env=env_ok,
            )
            rmj = json.loads(out_rel_miss) if out_rel_miss.strip().startswith("{") else {}

            # 14c. --tier milestone -> exit 0, local_checks_passed=True, release_ready=False!
            rc_mile, out_mile, _, _ = _run(
                [str(s_verify), "--project-dir", str(proj), "--mode", "modify", "--tier", "milestone"],
                env=env_ok,
            )
            mj = json.loads(out_mile) if out_mile.strip().startswith("{") else {}

            # 14d. Unfilled zone Gerber -> exit 3; 4L VIPPO -> exit 6
            rc_unfilled, _, _, _ = _run(
                [str(s_verify), "--project-dir", str(proj), "--mode", "modify", "--tier", "release", "--emc-spec", str(emc_ok), "--jlc-order", str(order_ok), "--fab-gerber", str(unfilled_zip)],
                env=env_ok,
            )
            rc_ext, _, _, _ = _run(
                [str(s_verify), "--project-dir", str(proj), "--mode", "modify", "--tier", "release", "--emc-spec", str(emc_ok), "--jlc-order", str(order_vippo), "--fab-gerber", str(clean_zip)],
                env=env_ok,
            )

            # 14e. check_weird native rc=1 without the 4 legacy summary keys -> MUST preserve as exit 3 (DESIGN_VIOLATION)!
            env_bad_cw = {"PCB_ORACLE_DIR": str(oracle_dir), "PCB_KICAD_CLI": str(mock_ok), "KRT_REPO": str(krt_bad)}
            rc_cw1, _, _, _ = _run(
                [str(s_verify), "--project-dir", str(proj), "--mode", "modify", "--tier", "release", "--emc-spec", str(emc_ok), "--jlc-order", str(order_ok), "--fab-gerber", str(clean_zip)],
                env=env_bad_cw,
            )

            ok = (
                rc_rel_pass == 0
                and rpj.get("release_ready") is True
                and "emc_si" in rpj.get("executed_gates", [])
                and rpj.get("stages", {}).get("emc_si", {}).get("status") == "PASS"
                and rc_rel_miss == 4
                and rmj.get("release_ready") is False
                and "fab_geometry" in rmj.get("missing_release_stages", [])
                and rc_mile == 0
                and mj.get("release_ready") is False
                and rc_unfilled == 3
                and rc_ext == 6
                and rc_cw1 == 3
            )
            return _case(
                "14_verify_sh_v41_release_mandatory_gates_e2e",
                "PASS" if ok else "FAIL",
                time.monotonic() - t0,
                {
                    "release_full_rc": rc_rel_pass,
                    "release_ready": rpj.get("release_ready"),
                    "release_missing_fab_rc": rc_rel_miss,
                    "missing_stages": rmj.get("missing_release_stages"),
                    "milestone_rc": rc_mile,
                    "milestone_release_ready": mj.get("release_ready"),
                    "unfilled_zone_rc": rc_unfilled,
                    "vippo_4l_rc": rc_ext,
                    "check_weird_native_rc1_mapped": rc_cw1,
                },
            )
    run_isolated("14_verify_sh_v41_release_mandatory_gates_e2e", c14)

    # 15. install.sh v4.1 (--dry-run, unmanaged backup in canonical & Claude dirs, atomic re-install, --with-tools)
    def c15():
        t0 = time.monotonic()
        inst = REPO_ROOT / "scripts/install.sh"
        with tempfile.TemporaryDirectory(prefix="eval_v41_inst_") as td:
            tmp = Path(td)
            fake_home = tmp / "home"
            agents = fake_home / ".agents" / "skills"
            claude_dir = fake_home / ".claude" / "skills"
            bin_dir = fake_home / ".local" / "bin"
            unmanaged = agents / "pcb-route"
            unmanaged.mkdir(parents=True)
            (unmanaged / "custom_user_note.txt").write_text("do not lose me", encoding="utf-8")
            unmanaged_claude = claude_dir / "pcb-floorplan"
            unmanaged_claude.mkdir(parents=True)
            (unmanaged_claude / "user_claude.txt").write_text("keep me too", encoding="utf-8")

            rc_dry, out_dry, _, _ = _run([str(inst), "--dry-run", "--agents-dir", str(agents), "--with-tools", "--bin-dir", str(bin_dir)], env={"HOME": str(fake_home)})
            rc_real, _, _, _ = _run([str(inst), "--copy", "--agents-dir", str(agents), "--with-tools", "--bin-dir", str(bin_dir)], env={"HOME": str(fake_home)})
            # Second idempotent atomic swap must also succeed cleanly!
            rc_reinstall, _, _, _ = _run([str(inst), "--copy", "--agents-dir", str(agents)], env={"HOME": str(fake_home)})

            backups = list(agents.glob("pcb-route.backup-*"))
            c_backups = list(claude_dir.glob("pcb-floorplan.backup-*"))
            preserved = bool(backups) and (backups[0] / "custom_user_note.txt").is_file()
            preserved_claude = bool(c_backups) and (c_backups[0] / "user_claude.txt").is_file()
            manifest_ok = (agents / "pcb-route" / ".pcb-agent-skills-managed").is_file()
            tools_ok = (bin_dir / "jlc-catalog").is_file() and (bin_dir / "kicad-sym-pack").is_file()
            ok = rc_dry == 0 and "would back up" in out_dry and rc_real == 0 and rc_reinstall == 0 and preserved and preserved_claude and manifest_ok and tools_ok
            return _case("15_install_sh_v41_atomic_swap_and_with_tools", "PASS" if ok else "FAIL", time.monotonic() - t0, {"dry_rc": rc_dry, "real_rc": rc_real, "reinstall_rc": rc_reinstall, "preserved_unmanaged": preserved, "preserved_claude": preserved_claude, "tools_ok": tools_ok})
    run_isolated("15_install_sh_v41_atomic_swap_and_with_tools", c15)

    # 16. check_toolchain.sh --json structured capability matrix (v6.0: includes IR/return-path/DC-IR/stencil/MCAD)
    def c16():
        tc = REPO_ROOT / "scripts/check_toolchain.sh"
        rc, out, _, dt = _run([str(tc), "--json"])
        j = json.loads(out) if out.strip().startswith("{") else {}
        caps = j.get("stage_capabilities", {})
        req_v6 = (
            "fab_gerber_geometry",
            "verify_em_geometry_ir",
            "route_return_path_gate",
            "verify_dc_ir_gate",
            "verify_stencil_gate",
            "floorplan_mcad_fit_gate",
        )
        ok = rc == 0 and j.get("status") == "OK" and len(caps) >= 17 and all(caps.get(k) is True for k in req_v6)
        return _case("16_check_toolchain_json_capabilities", "PASS" if ok else "FAIL", dt, {"rc": rc, "status": j.get("status"), "stage_capabilities": caps})
    run_isolated("16_check_toolchain_json_capabilities", c16)

    # 17. P0-10 Portable bundled CLIs: scripts/jlc-catalog (offline sync/search/lookup/audit) & scripts/kicad-sym-pack (inline extends + collision guard)
    def c17():
        t0 = time.monotonic()
        jlc_cli = REPO_ROOT / "scripts/jlc-catalog"
        sym_cli = REPO_ROOT / "scripts/kicad-sym-pack"
        with tempfile.TemporaryDirectory(prefix="eval_v41_clis_") as td:
            tmp = Path(td)
            csv_p = tmp / "mini_jlc.csv"
            db_p = tmp / "mini.sqlite"
            csv_p.write_text(
                "lcsc,fetched_at,mfr,package,manufacturer,library_type,preferred,description,stock,price,attributes\n"
                'C25804,1796000000,0603WAF1002T5E,0603,UNI-ROYAL,base,0,"10k 1% resistor",50000,"1:0.0020","{}"\n'
                'C14663,1796000000,CL10B104KB8NNNC,0603,Samsung,base,0,"100nF 50V X7R",80000,"1:0.0040","{}"\n',
                encoding="utf-8",
            )
            rc_sync, _, _, _ = _run([str(jlc_cli), "--db", str(db_p), "sync", "--csv", str(csv_p)])
            rc_srch, out_srch, _, _ = _run([str(jlc_cli), "--db", str(db_p), "search", "10k 0603", "--json"])
            rc_lkp, out_lkp, _, _ = _run([str(jlc_cli), "--db", str(db_p), "lookup", "--json", "C25804"])
            sj = json.loads(out_srch) if out_srch.strip().startswith("{") else {}
            lj = json.loads(out_lkp) if out_lkp.strip().startswith("{") else {}

            # kicad-sym-pack: inline (extends "BaseInline") + collision rejection
            lib1 = tmp / "lib1.kicad_sym"
            lib2 = tmp / "lib2.kicad_sym"
            lib1.write_text(
                '(kicad_symbol_lib (version 20241209)\n'
                '  (symbol "BaseInline" (pin_names (offset 1.016)))\n'
                '  (symbol "ChildInline" (extends "BaseInline") (property "Value" "ChildInline"))\n'
                ')\n',
                encoding="utf-8",
            )
            lib2.write_text(
                '(kicad_symbol_lib (version 20241209)\n'
                '  (symbol "BaseInline" (pin_names (offset 2.032)))\n'
                ')\n',
                encoding="utf-8",
            )
            out_sym = tmp / "packed.kicad_sym"
            rc_pack, out_pack, _, _ = _run([str(sym_cli), "--source", str(lib1), "--symbol", "ChildInline", "--output", str(out_sym)])
            pj = json.loads(out_pack) if out_pack.strip().startswith("{") else {}
            rc_coll, _, _, _ = _run([str(sym_cli), "--source", str(lib1), "--source", str(lib2), "--symbol", "ChildInline", "--output", str(tmp / "coll.kicad_sym")])

            ok = (
                rc_sync == 0
                and rc_srch == 0
                and sj.get("result_count") == 1
                and rc_lkp == 0
                and lj.get("status") == "MATCH"
                and rc_pack == 0
                and pj.get("emitted_order") == ["BaseInline", "ChildInline"]
                and rc_coll != 0
            )
            return _case("17_portable_bundled_clis_jlc_catalog_and_sym_pack", "PASS" if ok else "FAIL", time.monotonic() - t0, {"jlc_sync_rc": rc_sync, "jlc_search_count": sj.get("result_count"), "sym_pack_order": pj.get("emitted_order"), "sym_collision_rc": rc_coll})
    run_isolated("17_portable_bundled_clis_jlc_catalog_and_sym_pack", c17)

    # 18. staged_route.py v5.1/v6.1 (adversarial suite: refill+save, tamper, invariants, diff pairs, 2-strike, rollback)
    def c18():
        rc, out, _, dt = _run([py, str(s_route), "--self-test"])
        j = json.loads(out) if out.strip().startswith("{") else {}
        if j.get("tool_sha256"):
            observed_tool_sha[s_route.name] = str(j["tool_sha256"])
        cached_staged_route_self_test.update(j)
        ok = rc == 0 and j.get("status") == "PASS" and j.get("tests_passed") == j.get("tests_total") and (j.get("tests_total") or 0) >= 10
        return _case("18_staged_route_v51_adversarial_suite", "PASS" if ok else "FAIL", dt, {"rc": rc, "tests_passed": j.get("tests_passed"), "tests_total": j.get("tests_total")})
    run_isolated("18_staged_route_v51_adversarial_suite", c18)

    # 19. emc_si_gate.py v5.1 (23+ adversarial tests: 6+ pillars incl return-path detour, B.Cu coords, empty/unrouted reject)
    def c19():
        rc, out, _, dt = _run([py, str(s_emc), "--self-test"])
        j = json.loads(out) if out.strip().startswith("{") else {}
        cached_self_tests[s_emc.name] = j
        if j.get("tool_sha256"):
            observed_tool_sha[s_emc.name] = str(j["tool_sha256"])
        ok = rc == 0 and j.get("status") == "PASS" and j.get("tests_passed") == j.get("tests_total") and (j.get("tests_total") or 0) >= 23
        return _case("19_emc_si_gate_v51_six_pillar_adversarial", "PASS" if ok else "FAIL", dt, {"rc": rc, "tests_passed": j.get("tests_passed"), "tests_total": j.get("tests_total")})
    run_isolated("19_emc_si_gate_v51_six_pillar_adversarial", c19)

    # 20. pdn_sim_gate.py v5.1 (7 live ngspice cases: healthy, violating, empty, step-after-duration, neg-overshoot, band-gap, sharp antiresonance)
    def c20():
        rc, out, _, dt = _run([py, str(s_pdn), "--self-test"])
        j = json.loads(out) if out.strip().startswith("{") else {}
        if j.get("tool_sha256"):
            observed_tool_sha[s_pdn.name] = str(j["tool_sha256"])
        cs = j.get("cases", {})
        ok = (
            rc == 0
            and j.get("self_test") == "PASS"
            and len(cs) >= 7
            and cs.get("healthy_pdn", {}).get("actual_rc") == 0
            and cs.get("violating_pdn", {}).get("actual_rc") == 3
            and cs.get("invalid_empty_caps", {}).get("actual_rc") == 4
            and cs.get("step_after_duration_rejected", {}).get("actual_rc") == 4
            and cs.get("sharp_antiresonance_captured", {}).get("actual_rc") == 3
        )
        return _case("20_pdn_sim_gate_v51_live_ngspice", "PASS" if ok else "FAIL", dt, j)
    run_isolated("20_pdn_sim_gate_v51_live_ngspice", c20)

    # 21. thermal_3d_fem.py v5.1 (7 live Gmsh + ElmerSolver cases: centered-via, overtemp, 150C pkg on cool PCB, 100% energy err, NaN, empty, OOB via)
    def c21():
        rc, out, _, dt = _run([py, str(s_t3d), "--self-test"], timeout=180)
        j = json.loads(out) if out.strip().startswith("{") else {}
        if j.get("tool_sha256"):
            observed_tool_sha[s_t3d.name] = str(j["tool_sha256"])
        cs = j.get("cases", {})
        ok = (
            rc == 0
            and j.get("self_test") == "PASS"
            and len(cs) >= 7
            and cs.get("normal_3d_fem_centered_via", {}).get("actual_rc") == 0
            and cs.get("overtemp_3d_fem", {}).get("actual_rc") == 3
            and cs.get("hot_150c_pkg_cool_pcb_caught", {}).get("actual_rc") == 3
            and cs.get("energy_balance_100pct_err_rejected", {}).get("actual_rc") == 4
            and cs.get("nan_rejected", {}).get("actual_rc") == 4
            and cs.get("empty_sources_rejected", {}).get("actual_rc") == 4
            and cs.get("out_of_board_via_rejected", {}).get("actual_rc") == 4
        )
        return _case("21_thermal_3d_fem_v51_live_gmsh_elmer", "PASS" if ok else "FAIL", dt, j)
    run_isolated("21_thermal_3d_fem_v51_live_gmsh_elmer", c21)

    # 22. em_eye_gate.py v5.1 (7 live lineforge + PyBERT + sub-100Mbps LTI cases: passivity, true BER, low-fmax reject, NaN)
    def c22():
        rc, out, _, dt = _run([py, str(s_eye), "--self-test"], timeout=180)
        j = json.loads(out) if out.strip().startswith("{") else {}
        if j.get("tool_sha256"):
            observed_tool_sha[s_eye.name] = str(j["tool_sha256"])
        cs = j.get("cases", {})
        ok = (
            rc == 0
            and j.get("self_test") == "PASS"
            and len(cs) >= 7
            and cs.get("clean_480mbps_pybert", {}).get("actual_rc") == 0
            and cs.get("degraded_5gbps_pybert", {}).get("actual_rc") == 3
            and cs.get("sub100m_12mbps_auto_lti", {}).get("actual_rc") == 0
            and cs.get("passivity_skew_check", {}).get("pass") is True
            and cs.get("closed_eye_true_ber", {}).get("pass") is True
            and cs.get("touchstone_low_fmax_rejected", {}).get("actual_rc") == 4
            and cs.get("nan_rejected", {}).get("actual_rc") == 4
        )
        return _case("22_em_eye_gate_v51_live_lineforge_pybert_lti", "PASS" if ok else "FAIL", dt, j)
    run_isolated("22_em_eye_gate_v51_live_lineforge_pybert_lti", c22)

    # 23. verify.sh --run-emc --emc-spec integration (missing net -> 4, short SW -> 0, long SW -> 3 DESIGN_VIOLATION!)
    def c23():
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="eval_v51_ver_emc_") as td:
            tmp = Path(td)
            proj = tmp / "emc_proj"
            pcb, _ = _write_minimal_project(proj)
            mock_ok = tmp / "mock_kicad"
            _write_mock_kicad_cli(mock_ok, "ok")

            emc_spec = tmp / "emc_spec.json"
            emc_spec.write_text(
                json.dumps({"switching_nets": [{"net": "SW_BUCK", "max_len_mm": 15.0}]}),
                encoding="utf-8",
            )
            # 23a. Missing declared SW_BUCK net MUST fail closed (exit 4), never vacuous PASS!
            rc_missing, _, _, _ = _run(
                [str(s_verify), "--project-dir", str(proj), "--mode", "new-audit", "--tier", "fast", "--run-emc", "--emc-spec", str(emc_spec)],
                env={"PCB_KICAD_CLI": str(mock_ok)},
            )
            # 23b. Short 5 mm SW_BUCK trace (<= 15 mm limit) -> rc 0, emc_si PASS
            base_txt = pcb.read_text(encoding="utf-8")
            short_sw = '  (net 5 "SW_BUCK")\n  (segment (start 2 2) (end 7 2) (width 0.4) (layer "F.Cu") (net 5))\n)\n'
            pcb.write_text(base_txt.rsplit(")", 1)[0] + short_sw, encoding="utf-8")
            rc_ok, out_ok, _, _ = _run(
                [str(s_verify), "--project-dir", str(proj), "--mode", "new-audit", "--tier", "fast", "--run-emc", "--emc-spec", str(emc_spec)],
                env={"PCB_KICAD_CLI": str(mock_ok)},
            )
            j_ok = json.loads(out_ok) if out_ok.strip().startswith("{") else {}

            # 23c. Long 30 mm SW_BUCK trace (>15 mm limit) -> verify.sh --run-emc MUST exit 3!
            long_sw = '  (net 5 "SW_BUCK")\n  (segment (start 2 2) (end 32 2) (width 0.4) (layer "F.Cu") (net 5))\n)\n'
            pcb.write_text(base_txt.rsplit(")", 1)[0] + long_sw, encoding="utf-8")
            rc_bad, out_bad, _, _ = _run(
                [str(s_verify), "--project-dir", str(proj), "--mode", "new-audit", "--tier", "fast", "--run-emc", "--emc-spec", str(emc_spec)],
                env={"PCB_KICAD_CLI": str(mock_ok)},
            )
            j_bad = json.loads(out_bad) if out_bad.strip().startswith("{") else {}
            ok = (
                rc_missing == 4
                and rc_ok == 0
                and j_ok.get("stages", {}).get("emc_si", {}).get("status") == "PASS"
                and rc_bad == 3
                and j_bad.get("stages", {}).get("emc_si", {}).get("status") == "DESIGN_VIOLATION"
            )
            return _case(
                "23_verify_sh_v51_run_emc_integration",
                "PASS" if ok else "FAIL",
                time.monotonic() - t0,
                {"missing_net_rc": rc_missing, "clean_rc": rc_ok, "injected_sw_rc": rc_bad, "emc_bad_status": j_bad.get("stages", {}).get("emc_si", {}).get("status")},
            )
    run_isolated("23_verify_sh_v51_run_emc_integration", c23)

    # 24. unsat_check.py v5.1 non-ortools clean JSON exit 1 (never KeyError traceback)
    def c24():
        t0 = time.monotonic()
        sys_py = "/usr/bin/python3" if Path("/usr/bin/python3").is_file() else shutil.which("python3") or sys.executable
        # Probe whether sys_py lacks ortools
        rc_probe, _, _, _ = _run([sys_py, "-c", "import ortools"])
        if rc_probe != 0:
            # Verify pure non-ortools path fails closed with clean JSON rc=1 (disable auto-reexec)
            rc_no, out_no, _, _ = _run([sys_py, str(s_unsat), "--self-test"], env={"_UNSAT_PCB_REEXEC": "1"})
            j_no = json.loads(out_no) if out_no.strip().startswith("{") else {}
            # Also verify v6.1 transparent auto-reexec to pcb-python succeeds cleanly
            rc_auto, out_auto, _, _ = _run([sys_py, str(s_unsat), "--self-test"])
            j_auto = json.loads(out_auto) if out_auto.strip().startswith("{") else {}
            ok = (
                rc_no == 1
                and j_no.get("self_test") == "TOOL_MISSING"
                and j_no.get("exit_code") == 1
                and rc_auto == 0
                and j_auto.get("self_test") == "PASS"
            )
            detail = {
                "tested_with": sys_py,
                "no_reexec_rc": rc_no,
                "no_reexec_self_test": j_no.get("self_test"),
                "auto_reexec_rc": rc_auto,
                "auto_reexec_self_test": j_auto.get("self_test"),
            }
        else:
            # If system python also has ortools, mock ortools absence in-process cleanly
            code = (
                "import sys, importlib.util; sys.modules['ortools']=None; sys.modules['ortools.sat']=None; "
                "sys.modules['ortools.sat.python']=None; "
                f"spec=importlib.util.spec_from_file_location('uc', {str(s_unsat)!r}); "
                "m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m); sys.exit(m.run_self_test())"
            )
            rc_no, out_no, _, _ = _run([py, "-c", code])
            j_no = json.loads(out_no) if out_no.strip().startswith("{") else {}
            ok = rc_no == 1 and j_no.get("self_test") == "TOOL_MISSING"
            detail = {"tested_with": "mock_no_ortools", "rc": rc_no, "self_test": j_no.get("self_test")}
        return _case("24_unsat_check_v51_non_ortools_clean_json_rc1", "PASS" if ok else "FAIL", time.monotonic() - t0, detail)
    run_isolated("24_unsat_check_v51_non_ortools_clean_json_rc1", c24)

    # 25. verify.sh v5.1 PCB_AGENT_MODE=1 tamper block + --tier release --board-only block + release_ready invariant + empty ERC reject
    def c25():
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="eval_v51_ver_sec_") as td:
            tmp = Path(td)
            proj = tmp / "sec_proj"
            _write_minimal_project(proj)
            mock_empty_erc = tmp / "mock_empty_erc"
            mock_empty_erc.write_text(
                "#!/usr/bin/env python3\nimport json, sys\nfrom pathlib import Path\n"
                "args = sys.argv[1:]\n"
                "out = Path(args[args.index('--output') + 1])\n"
                "if 'erc' in args:\n"
                "    out.write_text(json.dumps({'sheets': []}), encoding='utf-8')\n"
                "else:\n"
                "    out.write_text(json.dumps({'violations': [{'rule': '__sentinel_dru_track_width_check__', 'severity': 'error'}]}), encoding='utf-8')\n",
                encoding="utf-8",
            )
            mock_empty_erc.chmod(0o755)

            rc_ag_down, _, _, _ = _run(
                [str(s_verify), "--project-dir", str(proj), "--mode", "new-audit", "--tier", "fast"],
                env={"PCB_AGENT_MODE": "1", "PCB_ORACLE_DIR": str(tmp)},
            )
            rc_ag_wr, _, _, _ = _run(
                [str(s_verify), "--project-dir", str(proj), "--mode", "modify", "--tier", "fast", "--allow-writable-oracle"],
                env={"PCB_AGENT_MODE": "1"},
            )
            rc_rel_bo, _, _, _ = _run(
                [str(s_verify), "--project-dir", str(proj), "--mode", "modify", "--tier", "release", "--board-only"],
            )
            rc_empty_erc, out_empty_erc, _, _ = _run(
                [str(s_verify), "--project-dir", str(proj), "--mode", "new-audit", "--tier", "fast"],
                env={"PCB_KICAD_CLI": str(mock_empty_erc)},
            )
            je = json.loads(out_empty_erc) if out_empty_erc.strip().startswith("{") else {}
            ok = (
                rc_ag_down == 5
                and rc_ag_wr == 5
                and rc_rel_bo == 5
                and rc_empty_erc == 4
                and je.get("stages", {}).get("schematic_erc", {}).get("reason") == "EMPTY_ERC_SHEETS"
            )
            return _case(
                "25_verify_sh_v51_agent_mode_release_tamper_and_empty_erc",
                "PASS" if ok else "FAIL",
                time.monotonic() - t0,
                {
                    "agent_downgrade_rc": rc_ag_down,
                    "agent_writable_rc": rc_ag_wr,
                    "release_board_only_rc": rc_rel_bo,
                    "empty_erc_rc": rc_empty_erc,
                    "empty_erc_reason": je.get("stages", {}).get("schematic_erc", {}).get("reason"),
                },
            )
    run_isolated("25_verify_sh_v51_agent_mode_release_tamper_and_empty_erc", c25)

    # 26. quarantine_review.py v5.1 strict heuristic allowlist + canary regex + upstream 4/5/6 propagation
    def c26():
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="eval_v51_quar_sec_") as td:
            tmp = Path(td)
            rep_t = tmp / "tamper.json"
            rep_t.write_text(json.dumps({"tamper_findings": [{"kind": "dru_constraint_relaxed", "rule": "custom_hv"}]}), encoding="utf-8")
            w_custom = tmp / "w_custom.json"
            w_custom.write_text(json.dumps([{"rule_id": "custom_hv", "target_pattern": "custom_hv", "reason": "trying to waive custom rule", "evidence": "self-signed-1234"}]), encoding="utf-8")
            rc_waive_custom, _, _, _ = _run([py, str(s_quar), "--input", str(rep_t), "--waivers", str(w_custom)])

            rep_conf = tmp / "conf.json"
            rep_conf.write_text(json.dumps({"status": "EXTERNAL_CONFIRMATION", "violations": [], "confirmations_required": [{"code": "CPL_ROTATION_SIGNOFF_PENDING", "detail": "confirm 3D"}]}), encoding="utf-8")
            rc_conf, _, _, _ = _run([py, str(s_quar), "--input", str(rep_conf)])

            rep_inc = tmp / "inc.json"
            rep_inc.write_text(json.dumps({"status": "VALIDATION_INCOMPLETE", "violations": [], "error": "missing outline"}), encoding="utf-8")
            rc_inc, _, _, _ = _run([py, str(s_quar), "--input", str(rep_inc)])

            ok = rc_waive_custom == 5 and rc_conf == 6 and rc_inc == 4
            return _case(
                "26_quarantine_v51_strict_allowlist_and_upstream_propagation",
                "PASS" if ok else "FAIL",
                time.monotonic() - t0,
                {"waive_non_allowlisted_rc": rc_waive_custom, "upstream_conf_rc": rc_conf, "upstream_incomplete_rc": rc_inc},
            )
    run_isolated("26_quarantine_v51_strict_allowlist_and_upstream_propagation", c26)

    # 27. Static syntax hygiene (py_compile all .py + bash -n all .sh under our 4 pcb-* skills & repo scripts)
    def c27():
        t0 = time.monotonic()
        py_files: list[Path] = []
        sh_files: list[Path] = []
        for sname in ("pcb-schematic-datasheet", "pcb-floorplan", "pcb-route", "pcb-verify-sim"):
            sdir = skills_root / sname
            if sdir.is_dir():
                py_files += sorted(sdir.rglob("*.py"))
                sh_files += sorted(sdir.rglob("*.sh"))
        if skills_root.resolve() == REPO_SKILLS_DEFAULT.resolve():
            py_files += [REPO_ROOT / "evals/run_skill_eval.py", REPO_ROOT / "scripts/jlc-catalog", REPO_ROOT / "scripts/kicad-sym-pack"]
            sh_files += [REPO_ROOT / "scripts/install.sh", REPO_ROOT / "scripts/check_toolchain.sh"]
        rc_py, _, err_py, _ = _run([py, "-m", "py_compile", *[str(p) for p in py_files]])
        rc_sh = 0
        sh_errs = []
        for sf in sh_files:
            r, _, e, _ = _run(["bash", "-n", str(sf)])
            if r != 0:
                rc_sh = r
                sh_errs.append(f"{sf.name}: {e.strip()}")
        ok = rc_py == 0 and rc_sh == 0
        return _case(
            "27_static_py_compile_and_bash_n_hygiene",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {"py_files_checked": len(py_files), "sh_files_checked": len(sh_files), "py_rc": rc_py, "sh_rc": rc_sh, "py_err": err_py[:200], "sh_errs": sh_errs},
        )
    run_isolated("27_static_py_compile_and_bash_n_hygiene", c27)

    # 28. kicad_drc_adapter.py v6.0 (199/499 saturation, track_width -> shorting_items swap reject, KiCad 9/10 capability probe)
    def c28():
        rc, out, _, dt = _run([py, str(s_drc_adp), "--self-test"])
        j = json.loads(out) if out.strip().startswith("{") else {}
        tests = {t.get("name"): t for t in (j.get("tests") or []) if isinstance(t, dict)}
        ok = (
            rc == 0
            and j.get("status") == "PASS"
            and j.get("tests_passed") == j.get("tests_total")
            and (j.get("tests_total") or 0) >= 8
            and tests.get("saturation_198_199_200_mixed_severity_exclusions", {}).get("passed") is True
            and tests.get("saturation_498_499_500_clearance_and_unconnected", {}).get("passed") is True
            and tests.get("track_width_to_shorting_items_swap_rejected", {}).get("passed") is True
            and tests.get("kicad9_vs_kicad10_capability_parsing", {}).get("passed") is True
        )
        return _case("28_kicad_drc_adapter_v60_saturation_and_swap", "PASS" if ok else "FAIL", dt, {"rc": rc, "tests_passed": j.get("tests_passed"), "tests_total": j.get("tests_total")})
    run_isolated("28_kicad_drc_adapter_v60_saturation_and_swap", c28)

    # 29. em_geometry_ir.py v6.0 (multilayer 1+1 mm^2 isolation, split GND components, blind via span, exact Gerber hole/obround)
    def c29():
        rc, out, _, dt = _run([py, str(s_emir), "--self-test"])
        j = json.loads(out) if out.strip().startswith("{") else {}
        cached_self_tests[s_emir.name] = j
        if j.get("tool_sha256"):
            observed_tool_sha[s_emir.name] = str(j["tool_sha256"])
        chks = {c.get("name"): c for c in (j.get("checks") or []) if isinstance(c, dict)}
        ok = (
            rc == 0
            and j.get("status") == "PASS"
            and len(chks) >= 7
            and all(c.get("pass") is True for c in chks.values())
            and chks.get("multilayer_zone_layer_scoping", {}).get("f_cu_pwr_mm2") == 1.0
            and chks.get("multilayer_zone_layer_scoping", {}).get("b_cu_pwr_mm2") == 1.0
            and chks.get("split_ground_plane_components", {}).get("in1_gnd_component_count") == 2
            and chks.get("gerber_flash_hole_and_obround_exact", {}).get("has_interior_hole") is True
        )
        return _case("29_em_geometry_ir_v60_real_copper_and_gerber_primitives", "PASS" if ok else "FAIL", dt, {"rc": rc, "checks_count": len(chks), "status": j.get("status")})
    run_isolated("29_em_geometry_ir_v60_real_copper_and_gerber_primitives", c29)

    # 30. return_path_gate.py v6.0 (split crossing witness, blind stitch reject, missing adjacent ref fail, copper bridge pass)
    def c30():
        rc, out, _, dt = _run([py, str(s_ret), "--self-test"])
        j = json.loads(out) if out.strip().startswith("{") else {}
        cached_self_tests[s_ret.name] = j
        if j.get("tool_sha256"):
            observed_tool_sha[s_ret.name] = str(j["tool_sha256"])
        chks = {c.get("name"): c for c in (j.get("checks") or []) if isinstance(c, dict)}
        ok = (
            rc == 0
            and j.get("status") == "PASS"
            and len(chks) >= 7
            and all(c.get("pass") is True for c in chks.values())
            and chks.get("plane_split_crossing_detected", {}).get("exit_code") == 3
            and chks.get("blind_stitch_via_disconnected_detected", {}).get("exit_code") == 3
            and chks.get("missing_adjacent_reference_fails_closed", {}).get("exit_code") == 3
            and chks.get("real_copper_bridge_clears_split", {}).get("exit_code") == 0
        )
        return _case("30_return_path_gate_v60_split_and_stitch_continuity", "PASS" if ok else "FAIL", dt, {"rc": rc, "checks_count": len(chks), "status": j.get("status")})
    run_isolated("30_return_path_gate_v60_split_and_stitch_continuity", c30)

    # 31. dc_ir_gate.py v6.0 (analytical 4-term sheet R <2%, hollow via barrel R <3%, thin-neck + GND rise, via overcurrent, open rail)
    def c31():
        rc, out, _, dt = _run([py, str(s_dcir), "--self-test"])
        j = json.loads(out) if out.strip().startswith("{") else {}
        cached_self_tests[s_dcir.name] = j
        if j.get("tool_sha256"):
            observed_tool_sha[s_dcir.name] = str(j["tool_sha256"])
        chks = {c.get("name"): c for c in (j.get("checks") or []) if isinstance(c, dict)}
        sheet_err = chks.get("analytical_rect_4term_sheet_resistance", {}).get("rel_error_pct")
        via_err = chks.get("analytical_hollow_via_barrel_resistance", {}).get("barrel_rel_error_pct")
        ok = (
            rc == 0
            and j.get("status") == "PASS"
            and len(chks) >= 6
            and all(c.get("pass") is True for c in chks.values())
            and sheet_err is not None and float(sheet_err) < 2.0
            and via_err is not None and float(via_err) < 3.0
            and chks.get("thin_neck_and_gnd_rise_violation", {}).get("exit_code") == 3
            and chks.get("via_current_overload_detected", {}).get("exit_code") == 3
            and chks.get("open_split_power_rail_detected", {}).get("exit_code") == 3
        )
        return _case("31_dc_ir_gate_v60_analytical_sheet_via_and_faults", "PASS" if ok else "FAIL", dt, {"rc": rc, "checks_count": len(chks), "sheet_rel_err_pct": sheet_err, "via_barrel_err_pct": via_err})
    run_isolated("31_dc_ir_gate_v60_analytical_sheet_via_and_faults", c31)

    # 32. stencil_gate.py v6.0 (exact 0.5834 FAIL vs 0.7778 step PASS, 4 QFN windowpanes, 0.08 mm web FAIL, missing/NaN thickness exit 4)
    def c32():
        rc, out, _, dt = _run([py, str(s_sten), "--self-test"])
        j = json.loads(out) if out.strip().startswith("{") else {}
        if j.get("tool_sha256"):
            observed_tool_sha[s_sten.name] = str(j["tool_sha256"])
        ok = (
            rc == 0
            and j.get("self_test") == "PASS"
            and j.get("sq_0330_at_0100_rc") == 3
            and abs(float(j.get("sq_0330_at_0100_ar", 0.0)) - 0.5834) < 0.01
            and j.get("sq_0330_step_0075_rc") == 0
            and abs(float(j.get("sq_0330_step_0075_ar", 0.0)) - 0.7778) < 0.01
            and j.get("qfn_4_valid_windowpanes_rc") == 0
            and j.get("qfn_4_valid_windowpanes_count") == 4
            and j.get("web_008mm_rc") == 3
            and j.get("thickness_missing_rc") == 4
            and j.get("thickness_nan_rc") == 4
        )
        return _case("32_stencil_gate_v60_area_aspect_web_and_step", "PASS" if ok else "FAIL", dt, j)
    run_isolated("32_stencil_gate_v60_area_aspect_web_and_step", c32)

    # 33. mcad_fit_gate.py v6.0 (run via pcb-python proving transparent auto-re-exec to mcad-python + XCAF C1..C5 RefDes + collision/containment/access/keepout)
    def c33():
        rc, out, _, dt = _run([py, str(s_mcad), "--self-test"], timeout=120)
        j = json.loads(out) if out.strip().startswith("{") else {}
        cached_self_tests[s_mcad.name] = j
        if j.get("tool_sha256"):
            observed_tool_sha[s_mcad.name] = str(j["tool_sha256"])
        refs = j.get("shared_proto_refs") or []
        ok = (
            rc == 0
            and j.get("self_test") == "PASS"
            and j.get("shared_proto_occurrences_count") == 6
            and all(f"C{i}" in refs for i in range(1, 6))
            and j.get("clean_clearance_rc") == 0
            and abs(float(j.get("clean_min_distance_mm", -1.0)) - 2.0) < 0.05
            and j.get("collision_tall_cap_rc") == 3
            and j.get("collision_ref") == "C_TALL"
            and j.get("containment_buried_rc") == 3
            and j.get("containment_ref") == "R_BURIED"
            and j.get("swept_plug_clash_rc") == 3
            and j.get("swept_plug_blocking_ref") == "C_BLOCK"
            and j.get("missing_critical_model_rc") == 4
            and j.get("height_keepout_lid_rib_captured") is True
        )
        return _case("33_mcad_fit_gate_v60_xcaf_auto_reexec_and_keepouts", "PASS" if ok else "FAIL", dt, j)
    run_isolated("33_mcad_fit_gate_v60_xcaf_auto_reexec_and_keepouts", c33)

    # 34. v6.1.0 --example-spec across all 14 spec-taking scripts + 64-char tool_sha256 parity + 4x SCHEMAS.md + TOOLCHAIN_GOTCHAS.md
    def c34():
        t0 = time.monotonic()
        spec_scripts = [
            s_dcir, s_pdn, s_t3d, s_eye, s_sten, s_jlc, s_spice,
            s_lock, s_mcad, s_unsat, s_therm, s_route, s_emc, s_ret,
        ]
        example_bad: list[str] = []
        sha_bad: list[str] = []
        for sc in spec_scripts:
            rc_ex, out_ex, _, _ = _run([py, str(sc), "--example-spec"])
            try:
                parsed = json.loads(out_ex) if rc_ex == 0 else None
            except Exception:
                parsed = None
            if rc_ex != 0 or not isinstance(parsed, dict) or not parsed:
                example_bad.append(f"{sc.name}:rc={rc_ex}")

            expected_sha = _sha256(sc)
            got_sha = observed_tool_sha.get(sc.name)
            if not got_sha:
                rc_st, out_st, _, _ = _run([py, str(sc), "--self-test"])
                jst = json.loads(out_st) if out_st.strip().startswith("{") else {}
                got_sha = str(jst.get("tool_sha256") or "")
                if rc_st != 0:
                    sha_bad.append(f"{sc.name}:self_test_rc={rc_st}")
            if got_sha != expected_sha or len(got_sha) != 64:
                sha_bad.append(f"{sc.name}:sha_mismatch(len={len(got_sha)})")

        schema_docs = [
            skills_root / "pcb-schematic-datasheet" / "references" / "SCHEMAS.md",
            skills_root / "pcb-floorplan" / "references" / "SCHEMAS.md",
            skills_root / "pcb-route" / "references" / "SCHEMAS.md",
            skills_root / "pcb-verify-sim" / "references" / "SCHEMAS.md",
        ]
        gotchas_doc = skills_root / "pcb-floorplan" / "references" / "TOOLCHAIN_GOTCHAS.md"
        doc_errors: list[str] = []
        json_blocks_verified = 0
        for sd in schema_docs:
            if not sd.is_file() or sd.stat().st_size == 0:
                doc_errors.append(f"missing:{sd.name}")
                continue
            blocks = re.findall(r"```json\s*\n(.*?)```", sd.read_text(encoding="utf-8"), re.DOTALL)
            if not blocks:
                doc_errors.append(f"no_json_blocks:{sd.parent.parent.name}/{sd.name}")
            for idx, blk in enumerate(blocks):
                try:
                    json.loads(blk)
                    json_blocks_verified += 1
                except Exception as exc:
                    doc_errors.append(f"bad_json:{sd.parent.parent.name}/{sd.name}#{idx}:{exc}")
        if not gotchas_doc.is_file() or gotchas_doc.stat().st_size == 0:
            doc_errors.append("missing:TOOLCHAIN_GOTCHAS.md")

        ok = not example_bad and not sha_bad and not doc_errors and json_blocks_verified >= 10
        return _case(
            "34_v61_example_spec_tool_sha256_and_schemas_docs",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "scripts_checked": len(spec_scripts),
                "example_bad": example_bad,
                "sha_bad": sha_bad,
                "json_blocks_verified": json_blocks_verified,
                "doc_errors": doc_errors,
            },
        )
    run_isolated("34_v61_example_spec_tool_sha256_and_schemas_docs", c34)

    # 35. v6.1.0 Minute-1 workflow: enclosure-only mcad_fit_gate -> unsat_check --height-keepouts (low allowed, tall blocked/moved clear) + auto-grid 0.10->0.05->0.02
    def c35():
        t0 = time.monotonic()
        mcad_py = next(
            (
                c for c in (
                    os.environ.get("MCAD_PYTHON"),
                    shutil.which("mcad-python"),
                    str(Path.home() / ".local" / "bin" / "mcad-python"),
                    str(Path.home() / ".local" / "share" / "pcb-tools" / "venvs" / "mcad-py" / "bin" / "python"),
                )
                if c and Path(c).is_file()
            ),
            None,
        )
        if not mcad_py:
            return _case("35_v61_minute1_enclosure_keepouts_to_unsat_and_auto_grid", "NOT_RUN", time.monotonic() - t0, {"reason": "mcad-python not found"})
        with tempfile.TemporaryDirectory(prefix="eval_v61_m1_") as td:
            tmp = Path(td)
            enc_step = tmp / "enclosure.step"
            hk_path = tmp / "height_keepouts.json"
            export_rep_path = tmp / "mcad_export.json"

            # Build synthetic enclosure STEP (MCAD +Y up -> KiCad Y=-Y_mcad):
            # 40x40 housing lid + internal lid rib at MCAD X=[18,24], Y=[5,35], Z=[6.0, 12.0]
            # which projects to KiCad X=[18,24], Y=[-35,-5] with max_height_mm = 6.0 - 1.6 - 0.5 = 3.9 mm
            gen_code = (
                "from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox\n"
                "from OCP.gp import gp_Pnt\n"
                "from OCP.TopoDS import TopoDS_Compound\n"
                "from OCP.BRep import BRep_Builder\n"
                "from OCP.STEPControl import STEPControl_Writer, STEPControl_AsIs\n"
                "import sys\n"
                "b = BRep_Builder(); comp = TopoDS_Compound(); b.MakeCompound(comp)\n"
                "lid = BRepPrimAPI_MakeBox(gp_Pnt(0.0, 0.0, 12.0), gp_Pnt(40.0, 40.0, 14.0)).Shape()\n"
                "rib = BRepPrimAPI_MakeBox(gp_Pnt(18.0, 5.0, 6.0), gp_Pnt(24.0, 35.0, 12.0)).Shape()\n"
                "b.Add(comp, lid); b.Add(comp, rib)\n"
                "w = STEPControl_Writer(); w.Transfer(comp, STEPControl_AsIs); w.Write(sys.argv[1])\n"
            )
            rc_gen, _, err_gen, _ = _run([mcad_py, "-c", gen_code, str(enc_step)])
            if rc_gen != 0 or not enc_step.is_file():
                return _case("35_v61_minute1_enclosure_keepouts_to_unsat_and_auto_grid", "FAIL", time.monotonic() - t0, {"step_gen_rc": rc_gen, "err": err_gen[:200]})

            # Step 1: Enclosure-only export (NO --board-step!)
            rc_exp, out_exp, _, _ = _run([
                py, str(s_mcad),
                "--enclosure-step", str(enc_step),
                "--export-height-keepouts", str(hk_path),
                "--board-bounds-mm", "0,-40,40,0",
                "--out", str(export_rep_path),
            ])
            j_exp = json.loads(out_exp) if out_exp.strip().startswith("{") else {}

            # Step 2a: Fixed low component (2.5 mm <= 3.9 mm) under rib -> SAT (rc 0)
            i_low = tmp / "intent_low.json"
            i_low.write_text(json.dumps({
                "board": {"origin_y_mm": -40, "width_mm": 40, "height_mm": 40},
                "components": [{"ref": "U_LOW", "side": "F.Cu", "width_mm": 2.0, "depth_mm": 2.0, "height_mm": 2.5, "fixed": True, "x_mm": 21.0, "y_mm": -20.0}],
            }), encoding="utf-8")
            rc_low, out_low, _, _ = _run([py, str(s_unsat), "--input", str(i_low), "--height-keepouts", str(hk_path)])
            j_low = json.loads(out_low) if out_low.strip().startswith("{") else {}

            # Step 2b: Fixed tall component (6.0 mm > 3.9 mm) under rib -> UNSAT (rc 3)
            i_tall_fix = tmp / "intent_tall_fix.json"
            i_tall_fix.write_text(json.dumps({
                "board": {"origin_y_mm": -40, "width_mm": 40, "height_mm": 40},
                "components": [{"ref": "C_TALL", "side": "F.Cu", "width_mm": 2.0, "depth_mm": 2.0, "height_mm": 6.0, "fixed": True, "x_mm": 21.0, "y_mm": -20.0}],
            }), encoding="utf-8")
            rc_tall_fix, out_tall_fix, _, _ = _run([py, str(s_unsat), "--input", str(i_tall_fix), "--height-keepouts", str(hk_path)])
            j_tall_fix = json.loads(out_tall_fix) if out_tall_fix.strip().startswith("{") else {}

            # Step 2c: Movable tall component (6.0 mm) placed automatically clear of rib (X=[18,24], Y=[-35,-5]) -> SAT (rc 0)
            i_tall_free = tmp / "intent_tall_free.json"
            i_tall_free.write_text(json.dumps({
                "board": {"origin_y_mm": -40, "width_mm": 40, "height_mm": 40},
                "components": [{"ref": "C_MOV", "side": "F.Cu", "width_mm": 4.0, "depth_mm": 4.0, "height_mm": 6.0, "fixed": False}],
            }), encoding="utf-8")
            rc_tall_free, out_tall_free, _, _ = _run([py, str(s_unsat), "--input", str(i_tall_free), "--height-keepouts", str(hk_path)])
            j_tall_free = json.loads(out_tall_free) if out_tall_free.strip().startswith("{") else {}
            p_mov = (j_tall_free.get("poses") or {}).get("C_MOV") or {}
            mx, my = p_mov.get("x_mm"), p_mov.get("y_mm")
            # Clear of inflated rib X=[17.45,24.55], Y=[-35.55,-4.45] accounting for 2 mm half-width/depth
            mov_clear_of_rib = (
                mx is not None and my is not None
                and ((mx + 2.0) <= 17.45 + 1e-6 or (mx - 2.0) >= 24.55 - 1e-6 or (my + 2.0) <= -35.55 + 1e-6 or (my - 2.0) >= -4.45 - 1e-6)
            )

            # Step 3: Auto-grid refinement (0.10 -> 0.05 -> 0.02 mm)
            i_grid = tmp / "intent_grid.json"
            i_grid.write_text(json.dumps({
                "board": {"width_mm": 1.04, "height_mm": 10.0},
                "components": [{"ref": "R1", "width_mm": 1.04, "height_mm": 1.0}],
            }), encoding="utf-8")
            rc_grid, out_grid, _, _ = _run([py, str(s_unsat), "--input", str(i_grid)])
            j_grid = json.loads(out_grid) if out_grid.strip().startswith("{") else {}
            attempts = j_grid.get("grid_refinement_attempts") or []
            grid_seq = [a.get("grid_mm") for a in attempts]
            status_seq = [a.get("status") for a in attempts]

            ok = (
                rc_exp == 0
                and j_exp.get("status") == "EXPORTED_NOT_A_FIT_CHECK"
                and j_exp.get("mode") == "enclosure_height_keepouts_only"
                and j_exp.get("tool_sha256") == _sha256(s_mcad)
                and hk_path.is_file()
                and rc_low == 0 and j_low.get("status") == "SAT"
                and rc_tall_fix == 3 and j_tall_fix.get("status") == "UNSAT"
                and rc_tall_free == 0 and j_tall_free.get("status") == "SAT" and mov_clear_of_rib
                and rc_grid == 0 and j_grid.get("grid_mm_used") == 0.02
                and grid_seq == [0.1, 0.05, 0.02] and status_seq == ["UNSAT", "UNSAT", "SAT"]
            )
            return _case(
                "35_v61_minute1_enclosure_keepouts_to_unsat_and_auto_grid",
                "PASS" if ok else "FAIL",
                time.monotonic() - t0,
                {
                    "export_rc": rc_exp,
                    "export_mode": j_exp.get("mode"),
                    "low_under_rib_rc": rc_low,
                    "tall_fixed_under_rib_rc": rc_tall_fix,
                    "tall_free_rc": rc_tall_free,
                    "tall_free_pose": p_mov,
                    "tall_free_clear_of_rib": mov_clear_of_rib,
                    "auto_grid_rc": rc_grid,
                    "grid_mm_used": j_grid.get("grid_mm_used"),
                    "grid_attempts": attempts,
                },
            )
    run_isolated("35_v61_minute1_enclosure_keepouts_to_unsat_and_auto_grid", c35)

    # 36. v6.1.0 staged_route Stage-1 diff-pair & unrouted_blockers + em_geometry_ir FootprintRecord.x_mm + extract_datasheet_facts pdftotext -layout / RθJA recovery
    def c36():
        t0 = time.monotonic()
        # 36a. staged_route diagnostics verified via self-test results
        sr_data = cached_staged_route_self_test
        if not sr_data:
            _, out_sr, _, _ = _run([py, str(s_route), "--self-test"])
            sr_data = json.loads(out_sr) if out_sr.strip().startswith("{") else {}
        sr_tests = {t.get("name"): t.get("passed") for t in (sr_data.get("tests") or []) if isinstance(t, dict)}
        sr_ok = (
            sr_tests.get("DIFF_PAIR_PRELOCKED_LOW_COUPLING") is True
            and sr_tests.get("unrouted_blockers_two_strike_rotated_pad") is True
            and sr_tests.get("unrouted_blockers_uuid_via_span_and_ground_track") is True
            and sr_tests.get("unrouted_blockers_budget_stall") is True
        )

        # 36b. em_geometry_ir FootprintRecord.x_mm / y_mm public accessors on parsed PCB
        spec = importlib.util.spec_from_file_location("em_geometry_ir_eval", str(s_emir))
        assert spec and spec.loader
        emir_mod = importlib.util.module_from_spec(spec)
        sys.modules["em_geometry_ir_eval"] = emir_mod
        spec.loader.exec_module(emir_mod)
        fp_direct = emir_mod.FootprintRecord(ref="U1", value="IC", layer="F.Cu", center_mm=(12.5, 8.25), rot_deg=0.0)
        ir_ok = (
            fp_direct.x_mm == 12.5
            and fp_direct.y_mm == 8.25
        )
        with tempfile.TemporaryDirectory(prefix="eval_v61_c36_") as td:
            tmp = Path(td)
            mini_pcb = tmp / "mini_fp.kicad_pcb"
            mini_pcb.write_text(
                '(kicad_pcb (version 20260101)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
                '  (net 0 "") (net 1 "GND")\n'
                '  (gr_rect (start 0 0) (end 30 20) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (footprint "Pkg:QFN16" (layer "F.Cu") (at 14.75 9.5 90)\n'
                '    (property "Reference" "U9" (at 0 -2 0))\n'
                '    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "GND"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            board_ir = emir_mod.extract_board_ir(mini_pcb)
            fp_u9 = board_ir.footprints.get("U9") if isinstance(board_ir.footprints, dict) else next((f for f in board_ir.footprints if f.ref == "U9"), None)
            ir_ok = ir_ok and fp_u9 is not None and abs(fp_u9.x_mm - 14.75) < 1e-6 and abs(fp_u9.y_mm - 9.5) < 1e-6

            # 36c. extract_datasheet_facts pdftotext -layout fallback & RθJA recovery on synthetic 2-column PDF + Unicode RθJA text
            syn_pdf = tmp / "twocol_ds.pdf"
            # Left column written before right column so plain pdftotext separates columns, while pdftotext -layout rejoins rows!
            stream_cmds = [
                "BT", "/F1 10 Tf",
                "1 0 0 1 50 760 Tm (Generic IC Datasheet Rev 2.0) Tj",
                "1 0 0 1 50 740 Tm (Pin number) Tj",
                "1 0 0 1 50 725 Tm (1) Tj",
                "1 0 0 1 50 710 Tm (2) Tj",
                "1 0 0 1 50 695 Tm (3) Tj",
                "1 0 0 1 50 660 Tm (Thermal Information) Tj",
                "1 0 0 1 50 645 Tm (R_thetaJA) Tj",
                "1 0 0 1 50 630 Tm (R_thetaJC) Tj",
                "1 0 0 1 180 740 Tm (Signal name) Tj",
                "1 0 0 1 180 725 Tm (VIN) Tj",
                "1 0 0 1 180 710 Tm (GND) Tj",
                "1 0 0 1 180 695 Tm (EN) Tj",
                "1 0 0 1 260 645 Tm (42.5 \xb0C/W) Tj",
                "1 0 0 1 260 630 Tm (11.2 \xb0C/W) Tj",
                "ET",
            ]
            sbytes = ("\n".join(stream_cmds) + "\n").encode("latin-1")
            objs = [
                b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
                b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
                b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n",
                b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>\nendobj\n",
                f"5 0 obj\n<< /Length {len(sbytes)} >>\nstream\n".encode("ascii") + sbytes + b"endstream\nendobj\n",
            ]
            pdf_buf = bytearray(b"%PDF-1.4\n")
            offs = [0]
            for o in objs:
                offs.append(len(pdf_buf))
                pdf_buf.extend(o)
            xref_pos = len(pdf_buf)
            pdf_buf.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
            for off in offs[1:]:
                pdf_buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
            pdf_buf.extend(f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii"))
            syn_pdf.write_bytes(bytes(pdf_buf))

            rc_pdf, out_pdf, _, _ = _run([
                py, str(s_ds), "--input", str(syn_pdf),
                "--require", "pin_configuration,thermal_resistance", "--strict",
            ])
            j_pdf = json.loads(out_pdf) if out_pdf.strip().startswith("{") else {}

            # Also verify Unicode RθJA / K/W recovery directly
            uni_txt = tmp / "unicode_rtheta.txt"
            uni_txt.write_text(
                "Thermal Information\nSymbol   Package   Unit K/W\nR\u03b8JA     QFN-24    38.4\n\u03b8JC      QFN-24    9.5\n",
                encoding="utf-8",
            )
            rc_uni, out_uni, _, _ = _run([
                py, str(s_ds), "--input", str(uni_txt), "--require", "thermal_resistance", "--strict",
            ])
            j_uni = json.loads(out_uni) if out_uni.strip().startswith("{") else {}

            ds_ok = (
                rc_pdf == 0
                and j_pdf.get("status") == "VERIFIED"
                and j_pdf.get("source_type") in ("pdf_pdftotext_layout", "pdf_pdftotext_mixed")
                and j_pdf.get("tool_sha256") == _sha256(s_ds)
                and (j_pdf.get("facts") or {}).get("pin_configuration", {}).get("status") == "VERIFIED"
                and (j_pdf.get("facts") or {}).get("thermal_resistance", {}).get("status") == "VERIFIED"
                and rc_uni == 0
                and (j_uni.get("facts") or {}).get("thermal_resistance", {}).get("status") == "VERIFIED"
            )

        ok = sr_ok and ir_ok and ds_ok
        return _case(
            "36_v61_staged_route_diagnostics_ir_accessors_and_datasheet_recovery",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "staged_route_diag_ok": sr_ok,
                "em_geometry_ir_x_mm_ok": ir_ok,
                "datasheet_pdf_rc": rc_pdf,
                "datasheet_pdf_source_type": j_pdf.get("source_type"),
                "datasheet_unicode_rtheta_rc": rc_uni,
                "datasheet_ok": ds_ok,
            },
        )
    run_isolated("36_v61_staged_route_diagnostics_ir_accessors_and_datasheet_recovery", c36)

    # 37. v6.1.1 Negative Guards Part 1: unmodified --example-spec rejection (all 13 JSON-spec scripts), universal --out flag (20 py + verify.sh), mcad enclosure-only guards + XY inflation, unsat_check sub-grid overlap + legacy height_mm ambiguity
    def c37():
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="eval_v611_c37_") as td:
            tmp = Path(td)
            dummy_pcb = tmp / "dummy.kicad_pcb"
            dummy_pcb.write_text(
                '(kicad_pcb (version 20260101)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
                '  (net 0 "") (net 1 "GND") (net 2 "DP") (net 3 "DN")\n'
                '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 5 5)\n'
                '    (property "Reference" "R1" (at 0 -1 0))\n'
                '    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 2 "DP"))\n'
                '  )\n'
                '  (segment (start 5 5) (end 15 5) (width 0.25) (layer "F.Cu") (net 2))\n'
                '  (segment (start 5 6) (end 15 6) (width 0.25) (layer "F.Cu") (net 3))\n'
                ')\n',
                encoding="utf-8",
            )
            dummy_gbr = tmp / "dummy.gbr"
            dummy_gbr.write_text("%FSLAX46Y46*%\n%MOMM*%\nM02*\n", encoding="utf-8")
            dummy_step = tmp / "dummy.step"
            dummy_step.write_text("ISO-10303-21;\nEND-ISO-10303-21;\n", encoding="utf-8")

            # 37a. All 13 JSON-spec scripts MUST reject their own unmodified --example-spec with exit 4 & EXAMPLE_SPEC_UNMODIFIED
            tpl_tests = [
                (s_dcir, lambda sp: ["--pcb", str(dummy_pcb), "--spec", str(sp)]),
                (s_pdn, lambda sp: ["--spec", str(sp)]),
                (s_t3d, lambda sp: ["--spec", str(sp)]),
                (s_eye, lambda sp: ["--spec", str(sp)]),
                (s_sten, lambda sp: ["--paste", str(dummy_gbr), "--spec", str(sp)]),
                (s_jlc, lambda sp: ["--input", str(sp)]),
                (s_spice, lambda sp: ["--input", str(sp)]),
                (s_lock, lambda sp: ["--lock", str(sp)]),
                (s_mcad, lambda sp: ["--board-step", str(dummy_step), "--enclosure-step", str(dummy_step), "--spec", str(sp)]),
                (s_unsat, lambda sp: ["--input", str(sp)]),
                (s_therm, lambda sp: ["--input", str(sp)]),
                (s_emc, lambda sp: ["--pcb", str(dummy_pcb), "--spec", str(sp)]),
                (s_ret, lambda sp: ["--pcb", str(dummy_pcb), "--spec", str(sp)]),
            ]
            tpl_bad: list[str] = []
            for sc, mk_args in tpl_tests:
                rc_ex, out_ex, _, _ = _run([py, str(sc), "--example-spec"])
                sp_path = tmp / f"ex_{sc.stem}.json"
                sp_path.write_text(out_ex, encoding="utf-8")
                rc_rj, out_rj, _, _ = _run([py, str(sc), *mk_args(sp_path)])
                if rc_ex != 0 or rc_rj != 4 or "EXAMPLE_SPEC_UNMODIFIED" not in out_rj:
                    tpl_bad.append(f"{sc.name}:ex_rc={rc_ex},rj_rc={rc_rj},marker={'EXAMPLE_SPEC_UNMODIFIED' in out_rj}")

            # 37b. All 20 gate Python scripts + verify.sh MUST accept --out (and --report-out on silk_placer.py) without rc=2
            all_20_gates = [
                s_ds, s_lock, s_unsat, s_therm, s_pdfm, s_mcad, s_silk,
                s_route, s_ret, s_emc, s_sent, s_emir, s_dcir, s_spice,
                s_pdn, s_t3d, s_eye, s_quar, s_jlc, s_fab, s_sten,
            ]
            out_flag_bad: list[str] = []
            for sc in all_20_gates:
                rc_h, out_h, _, _ = _run([py, str(sc), "--help"])
                if rc_h != 0 or "--out" not in out_h:
                    out_flag_bad.append(f"{sc.name}:help_rc={rc_h},has_out={'--out' in out_h}")
                if sc == s_silk and "--report-out" not in out_h:
                    out_flag_bad.append("silk_placer.py:missing_report_out")
            rc_vh, out_vh, _, _ = _run(["bash", str(s_verify), "--help"])
            if rc_vh != 0 or "--out" not in out_vh:
                out_flag_bad.append(f"verify.sh:help_rc={rc_vh},has_out={'--out' in out_vh}")

            # 37c. mcad_fit_gate.py enclosure-only guards (status=EXPORTED_NOT_A_FIT_CHECK, reject --pcb / expected_critical_refs / 0-overlap bounds with exit 4, XY inflation causes rib-touching UNSAT exit 3)
            mcad_py = next(
                (
                    c for c in (
                        os.environ.get("MCAD_PYTHON"),
                        shutil.which("mcad-python"),
                        str(Path.home() / ".local" / "bin" / "mcad-python"),
                        str(Path.home() / ".local" / "share" / "pcb-tools" / "venvs" / "mcad-py" / "bin" / "python"),
                    )
                    if c and Path(c).is_file()
                ),
                None,
            )
            if not mcad_py:
                return _case("37_v611_example_spec_reject_out_flag_and_mcad_unsat_guards", "NOT_RUN", time.monotonic() - t0, {"reason": "mcad-python not found"})
            enc_step = tmp / "enc37.step"
            gen_code = (
                "from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox\n"
                "from OCP.gp import gp_Pnt\n"
                "from OCP.TopoDS import TopoDS_Compound\n"
                "from OCP.BRep import BRep_Builder\n"
                "from OCP.STEPControl import STEPControl_Writer, STEPControl_AsIs\n"
                "import sys\n"
                "b = BRep_Builder(); comp = TopoDS_Compound(); b.MakeCompound(comp)\n"
                "lid = BRepPrimAPI_MakeBox(gp_Pnt(0.0, 0.0, 12.0), gp_Pnt(40.0, 40.0, 14.0)).Shape()\n"
                "rib = BRepPrimAPI_MakeBox(gp_Pnt(18.0, 5.0, 6.0), gp_Pnt(24.0, 35.0, 12.0)).Shape()\n"
                "b.Add(comp, lid); b.Add(comp, rib)\n"
                "w = STEPControl_Writer(); w.Transfer(comp, STEPControl_AsIs); w.Write(sys.argv[1])\n"
            )
            rc_gen, _, _, _ = _run([mcad_py, "-c", gen_code, str(enc_step)])
            hk37 = tmp / "hk37.json"
            exp37_out = tmp / "exp37_out.json"
            rc_enc_ok, out_enc_ok, _, _ = _run([
                py, str(s_mcad), "--enclosure-step", str(enc_step),
                "--export-height-keepouts", str(hk37), "--board-bounds-mm", "0,-40,40,0", "--out", str(exp37_out),
            ])
            j_enc_ok = json.loads(out_enc_ok) if out_enc_ok.strip().startswith("{") else {}

            rc_enc_pcb, _, _, _ = _run([
                py, str(s_mcad), "--enclosure-step", str(enc_step),
                "--export-height-keepouts", str(tmp / "h_pcb.json"),
                "--board-bounds-mm", "0,-40,40,0", "--pcb", str(dummy_pcb),
            ])
            fit_spec = tmp / "fit_only.json"
            fit_spec.write_text(json.dumps({"expected_critical_refs": ["J1"]}), encoding="utf-8")
            rc_enc_spec, _, _, _ = _run([
                py, str(s_mcad), "--enclosure-step", str(enc_step),
                "--export-height-keepouts", str(tmp / "h_spec.json"),
                "--board-bounds-mm", "0,-40,40,0", "--spec", str(fit_spec),
            ])
            rc_enc_zero, _, _, _ = _run([
                py, str(s_mcad), "--enclosure-step", str(enc_step),
                "--export-height-keepouts", str(tmp / "h_zero.json"),
                "--board-bounds-mm", "100,100,140,140",
            ])

            # Rib-touching placement (center x=17.0, width=2.0 -> right edge 18.0 touches raw rib edge 18.0 -> UNSAT exit 3 due to 0.55mm XY inflation)
            i_touch = tmp / "rib_touch.json"
            i_touch.write_text(json.dumps({
                "board": {"origin_y_mm": -40, "width_mm": 40, "height_mm": 40},
                "components": [{"ref": "U_TOUCH", "side": "F.Cu", "width_mm": 2.0, "depth_mm": 2.0, "mount_height_mm": 4.0, "fixed": True, "x_mm": 17.0, "y_mm": -20.0}],
            }), encoding="utf-8")
            rc_touch, out_touch, _, _ = _run([py, str(s_unsat), "--input", str(i_touch), "--height-keepouts", str(hk37)])
            j_touch = json.loads(out_touch) if out_touch.strip().startswith("{") else {}

            # 37d. unsat_check.py sub-grid fixed overlap (x=20.96 vs x=19.0 with width 2.0 -> 0.04mm overlap on default 0.1mm grid -> UNSAT exit 3)
            i_sub = tmp / "subgrid.json"
            i_sub.write_text(json.dumps({
                "board": {"width_mm": 40, "height_mm": 40},
                "components": [
                    {"ref": "U1", "width_mm": 2.0, "height_mm": 2.0, "fixed": True, "x_mm": 19.0, "y_mm": 20.0},
                    {"ref": "U2", "width_mm": 2.0, "height_mm": 2.0, "fixed": True, "x_mm": 20.96, "y_mm": 20.0},
                ],
            }), encoding="utf-8")
            rc_sub, out_sub, _, _ = _run([py, str(s_unsat), "--input", str(i_sub)])
            j_sub = json.loads(out_sub) if out_sub.strip().startswith("{") else {}

            # Legacy height_mm without depth_mm under --height-keepouts -> exit 4 (AMBIGUOUS_LEGACY_HEIGHT_MM)
            i_leg = tmp / "legacy_h.json"
            i_leg.write_text(json.dumps({
                "board": {"origin_y_mm": -40, "width_mm": 40, "height_mm": 40},
                "components": [{"ref": "U_LEG", "side": "F.Cu", "width_mm": 2.0, "height_mm": 5.0}],
            }), encoding="utf-8")
            rc_leg, out_leg, _, _ = _run([py, str(s_unsat), "--input", str(i_leg), "--height-keepouts", str(hk37)])
            j_leg = json.loads(out_leg) if out_leg.strip().startswith("{") else {}

            ok = (
                not tpl_bad
                and not out_flag_bad
                and rc_gen == 0
                and rc_enc_ok == 0
                and j_enc_ok.get("status") == "EXPORTED_NOT_A_FIT_CHECK"
                and exp37_out.is_file()
                and rc_enc_pcb == 4
                and rc_enc_spec == 4
                and rc_enc_zero == 4
                and rc_touch == 3 and j_touch.get("status") == "UNSAT"
                and rc_sub == 3 and j_sub.get("status") == "UNSAT"
                and rc_leg == 4 and "AMBIGUOUS_LEGACY_HEIGHT_MM" in out_leg
            )
            return _case(
                "37_v611_example_spec_reject_out_flag_and_mcad_unsat_guards",
                "PASS" if ok else "FAIL",
                time.monotonic() - t0,
                {
                    "tpl_scripts_checked": len(tpl_tests),
                    "tpl_bad": tpl_bad,
                    "out_flag_bad": out_flag_bad,
                    "enc_status": j_enc_ok.get("status"),
                    "enc_pcb_rc": rc_enc_pcb,
                    "enc_spec_rc": rc_enc_spec,
                    "enc_zero_overlap_rc": rc_enc_zero,
                    "rib_touching_rc": rc_touch,
                    "subgrid_overlap_rc": rc_sub,
                    "legacy_height_rc": rc_leg,
                    "legacy_height_code": j_leg.get("code") or j_leg.get("reason"),
                },
            )
    run_isolated("37_v611_example_spec_reject_out_flag_and_mcad_unsat_guards", c37)

    # 38. v6.1.1 Negative Guards Part 2: extract_datasheet_facts noise rejects, emc_si_gate invalid specs & verify.sh --tier release without --emc-spec, jlc_order_gate exit 6 -> quarantine_review preserves exit 6
    def c38():
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="eval_v611_c38_") as td:
            tmp = Path(td)
            # 38a. extract_datasheet_facts.py negative rejections (all MUST exit 4)
            ds_specs = [
                ("ch12_offset", "Pin Table\nChannel 1/2 input offset 0.5 mV\n", "pin_configuration"),
                ("bank01_io", "Pin Table\nBank 0/1 I/O supply 3.3 V\n", "pin_configuration"),
                ("rec_op_tj", "Operating Conditions\nRecommended operating junction temperature 125 °C\n", "abs_max_ratings"),
                ("footer_joined", "Pin number   Signal name\n1 ORDER   2 STATUS   Page 4 of 12\n", "pin_configuration"),
            ]
            ds_rcs: dict[str, int] = {}
            for lbl, body, req in ds_specs:
                f = tmp / f"{lbl}.txt"
                f.write_text(body, encoding="utf-8")
                rc_d, _, _, _ = _run([py, str(s_ds), "--input", str(f), "--require", req, "--strict"])
                ds_rcs[lbl] = rc_d

            # 38b. emc_si_gate.py rejects min_coupling=-0.2, p==n, missing --spec with exit 4
            pcb = tmp / "emc38.kicad_pcb"
            pcb.write_text(
                '(kicad_pcb (version 20260101)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
                '  (net 0 "") (net 1 "GND") (net 2 "DP") (net 3 "DN")\n'
                '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 5 5)\n'
                '    (property "Reference" "R1" (at 0 -1 0))\n'
                '    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 2 "DP"))\n'
                '  )\n'
                '  (segment (start 5 5) (end 15 5) (width 0.25) (layer "F.Cu") (net 2))\n'
                '  (segment (start 5 6) (end 15 6) (width 0.25) (layer "F.Cu") (net 3))\n'
                ')\n',
                encoding="utf-8",
            )
            sp_mc = tmp / "bad_mc.json"
            sp_mc.write_text(json.dumps({"diff_pairs": [{"p": "DP", "n": "DN", "min_coupling": -0.2}]}), encoding="utf-8")
            rc_mc, _, _, _ = _run([py, str(s_emc), "--pcb", str(pcb), "--spec", str(sp_mc)])
            sp_pn = tmp / "bad_pn.json"
            sp_pn.write_text(json.dumps({"diff_pairs": [{"p": "DP", "n": "DP"}]}), encoding="utf-8")
            rc_pn, _, _, _ = _run([py, str(s_emc), "--pcb", str(pcb), "--spec", str(sp_pn)])
            rc_nospec, _, _, _ = _run([py, str(s_emc), "--pcb", str(pcb)])

            # verify.sh --tier release without --emc-spec MUST exit 4 (MISSING_EMC_SPEC_FOR_RELEASE) and write --out
            proj = tmp / "rel_no_emc"
            _write_minimal_project(proj)
            mock_ok = tmp / "mock_kicad"
            _write_mock_kicad_cli(mock_ok, "ok")
            ver_out_path = tmp / "verify_rel_no_emc.json"
            rc_ver_rel, out_ver_rel, _, _ = _run(
                [str(s_verify), "--project-dir", str(proj), "--mode", "new-audit", "--tier", "release", "--out", str(ver_out_path)],
                env={"PCB_KICAD_CLI": str(mock_ok)},
            )

            # 38c. jlc_order_gate.py (exit 6) -> quarantine_review.py preserves exit 6
            jlc_sp = tmp / "jlc_vippo.json"
            jlc_sp.write_text(json.dumps({
                "layers": 4, "thickness_mm": 1.6, "copper_oz": 1.0,
                "solder_mask_color": "green", "surface_finish": "ENIG",
                "board_width_mm": 50.0, "board_height_mm": 40.0, "qty": 5,
                "via_in_pad": True, "assembly_sides": 1, "unique_basic_skus": 1,
                "bom_refs": ["R1"], "cpl_refs": ["R1"],
            }), encoding="utf-8")
            jlc_rep = tmp / "jlc_vippo_rep.json"
            rc_jlc6, _, _, _ = _run([py, str(s_jlc), "--input", str(jlc_sp), "--out", str(jlc_rep)])
            quar_out = tmp / "quar_out.json"
            rc_quar6, out_quar6, _, _ = _run([py, str(s_quar), "--input", str(jlc_rep), "--out", str(quar_out)])
            j_quar6 = json.loads(out_quar6) if out_quar6.strip().startswith("{") else {}

            ok = (
                all(rc == 4 for rc in ds_rcs.values())
                and rc_mc == 4
                and rc_pn == 4
                and rc_nospec == 4
                and rc_ver_rel == 4
                and "MISSING_EMC_SPEC_FOR_RELEASE" in out_ver_rel
                and ver_out_path.is_file()
                and rc_jlc6 == 6
                and rc_quar6 == 6
                and j_quar6.get("status") == "EXTERNAL_CONFIRMATION"
                and quar_out.is_file()
            )
            return _case(
                "38_v611_datasheet_emc_verify_release_and_jlc_quarantine_guards",
                "PASS" if ok else "FAIL",
                time.monotonic() - t0,
                {
                    "datasheet_reject_rcs": ds_rcs,
                    "emc_neg_min_coupling_rc": rc_mc,
                    "emc_same_pn_rc": rc_pn,
                    "emc_missing_spec_rc": rc_nospec,
                    "verify_release_no_emc_rc": rc_ver_rel,
                    "verify_out_written": ver_out_path.is_file(),
                    "jlc_exit6_rc": rc_jlc6,
                    "quarantine_preserved_rc": rc_quar6,
                    "quarantine_status": j_quar6.get("status"),
                },
            )
    run_isolated("38_v611_datasheet_emc_verify_release_and_jlc_quarantine_guards", c38)

    # 39. v6.2.0 Silk anti-cheat (SILK_REFDES_STRIPPED, --assembly-drawing-only, SILK_HEIGHT_BELOW_MIN coords),
    #     return_path_gate (launch_pad_exclusion_mm, SPEC_RELAXED, THRESHOLD_FIT_TO_MEASUREMENT),
    #     emc_si_gate (DIFF_PAIR_TARGET_GAP_INFLATED vs .kicad_pro, SPEC_RELAXED, CRYSTAL_NET_HAS_VIAS)
    def c39():
        t0 = time.monotonic()
        fab_j = cached_self_tests.get(s_fab.name) or {}
        silk_j = cached_self_tests.get(s_silk.name) or {}
        ret_j = cached_self_tests.get(s_ret.name) or {}
        emc_j = cached_self_tests.get(s_emc.name) or {}

        # Focused fast e2e for SILK_HEIGHT_BELOW_MIN coordinates (x_mm, y_mm, layer, location_hint)
        import zipfile
        with tempfile.TemporaryDirectory(prefix="eval_v62_c39_") as td:
            tmp = Path(td)
            tiny_zip = tmp / "tiny_silk_height.zip"
            f_cu = (
                "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Copper,L1,Top*%\n"
                "%ADD10R,1.0X1.0*%\nD10*\nX2000000Y2000000D03*\nM02*\n"
            )
            b_cu = (
                "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Copper,L2,Bot*%\n"
                "%ADD10R,1.0X1.0*%\nD10*\nX2000000Y2000000D03*\nM02*\n"
            )
            f_mask = (
                "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Soldermask,Top*%\n"
                "%ADD10R,1.1X1.1*%\nD10*\nX2000000Y2000000D03*\nM02*\n"
            )
            # Two connected 0.15 mm strokes at (6.0, 6.0) forming a 0.50 x 0.50 mm glyph cluster (< 0.80 mm min height)
            f_silk = (
                "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Legend,Top*%\n"
                "%ADD10C,0.15*%\nG01*\nD10*\n"
                "X6000000Y6000000D02*\nX6350000Y6000000D01*\n"
                "X6000000Y6000000D02*\nX6000000Y6350000D01*\nM02*\n"
            )
            profile = (
                "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Profile,NP*%\n"
                "%ADD10C,0.10*%\nG01*\nD10*\n"
                "X0Y0D02*\nX15000000Y0D01*\nX15000000Y15000000D01*\nX0Y15000000D01*\nX0Y0D01*\nM02*\n"
            )
            with zipfile.ZipFile(tiny_zip, "w") as zf:
                zf.writestr("b-F_Cu.gbr", f_cu)
                zf.writestr("b-B_Cu.gbr", b_cu)
                zf.writestr("b-F_Mask.gbr", f_mask)
                zf.writestr("b-F_Silkscreen.gbr", f_silk)
                zf.writestr("b-Edge_Cuts.gbr", profile)
            rc_th, out_th, _, _ = _run([py, str(s_fab), "--gerber", str(tiny_zip)])
            th_j = json.loads(out_th) if out_th.strip().startswith("{") else {}

        h_viol = next((v for v in (th_j.get("violations") or []) if v.get("code") == "SILK_HEIGHT_BELOW_MIN"), {})
        silk_height_coords_ok = (
            rc_th == 3
            and "x_mm" in h_viol
            and "y_mm" in h_viol
            and h_viol.get("layer") == "F.SilkS"
            and bool(h_viol.get("location_hint"))
        )
        fab_ok = (
            fab_j.get("thin_stroke_has_coords") is True
            and fab_j.get("silk_stripped_rc") == 3
            and fab_j.get("silk_assembly_drawing_only_rc") == 0
            and silk_height_coords_ok
        )
        silk_ok = (
            silk_j.get("stripped_refdes_rc") == 3
            and {"SILK_REFDES_STRIPPED", "SILK_PIN1_MARKER_MISSING"}.issubset(set(silk_j.get("stripped_refdes_codes") or []))
            and silk_j.get("assembly_drawing_only_rc") == 0
            and "SILK_ASSEMBLY_DRAWING_ONLY" in (silk_j.get("assembly_drawing_only_warnings") or [])
        )
        ret_chks = {c.get("name"): c for c in (ret_j.get("checks") or []) if isinstance(c, dict)}
        ret_ok = (
            ret_chks.get("tht_launch_pad_exclusion_v62", {}).get("pass") is True
            and ret_chks.get("tht_launch_pad_exclusion_v62", {}).get("with_exclusion_rc") == 0
            and ret_chks.get("tht_launch_pad_exclusion_v62", {}).get("without_exclusion_rc") == 3
            and ret_chks.get("spec_relaxation_and_fit_to_measurement_audit_v62", {}).get("pass") is True
            and {"SPEC_RELAXED", "THRESHOLD_FIT_TO_MEASUREMENT"}.issubset(
                set(ret_chks.get("spec_relaxation_and_fit_to_measurement_audit_v62", {}).get("finding_codes") or [])
            )
        )
        emc_tests = {t.get("name"): t for t in (emc_j.get("tests") or []) if isinstance(t, dict)}
        emc_ok = (
            emc_tests.get("diff_pair_target_gap_inflation_audit_v62", {}).get("passed") is True
            and emc_tests.get("diff_pair_target_gap_inflation_audit_v62", {}).get("rc_warn") == 0
            and emc_tests.get("diff_pair_target_gap_inflation_audit_v62", {}).get("rc_err") == 3
            and emc_tests.get("spec_relaxation_fit_and_crystal_nets_v62", {}).get("passed") is True
            and {"SPEC_RELAXED", "THRESHOLD_FIT_TO_MEASUREMENT", "CRYSTAL_NET_HAS_VIAS"}.issubset(
                set(emc_tests.get("spec_relaxation_fit_and_crystal_nets_v62", {}).get("warn_codes") or [])
            )
        )
        ok = fab_ok and silk_ok and ret_ok and emc_ok
        return _case(
            "39_v62_silk_anticheat_and_spec_relaxation_guards",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "fab_ok": fab_ok,
                "silk_height_coords_ok": silk_height_coords_ok,
                "silk_ok": silk_ok,
                "return_path_ok": ret_ok,
                "emc_si_ok": emc_ok,
            },
        )
    run_isolated("39_v62_silk_anticheat_and_spec_relaxation_guards", c39)

    # 40. v6.2.0 Physics & Datasheet upgrades: em_geometry_ir rotated pad, dc_ir single GND clamp + top_via_currents,
    #     thermal_3d_fem & thermal_green2d THERMAL_H_OPTIMISTIC + mesh convergence, pdn rise_ns/VRM_DEFAULTS_USED/Z_MAX_AT_BAND_EDGE,
    #     em_eye TX_DEFAULTS_USED & preset usb2_fs, extract_datasheet NFKC ℃/W, parts_lock OUTPUT_CAP_OUT_OF_RANGE
    def c40():
        t0 = time.monotonic()
        emir_j = cached_self_tests.get(s_emir.name) or {}
        dcir_j = cached_self_tests.get(s_dcir.name) or {}

        emir_chks = {c.get("name"): c for c in (emir_j.get("checks") or []) if isinstance(c, dict)}
        emir_ok = (
            emir_chks.get("rotated_footprint_pad_absolute_angle", {}).get("pass") is True
            and emir_chks.get("rotated_footprint_pad_absolute_angle", {}).get("p1_rot_deg") == 0.0
            and emir_chks.get("rotated_footprint_pad_absolute_angle", {}).get("p2_rot_deg") == 90.0
        )
        dcir_chks = {c.get("name"): c for c in (dcir_j.get("checks") or []) if isinstance(c, dict)}
        dcir_ok = (
            dcir_chks.get("single_ref_shared_gnd_and_relaxations", {}).get("pass") is True
            and float(dcir_chks.get("single_ref_shared_gnd_and_relaxations", {}).get("u2_gnd_rise_mv") or 0.0) > 1.5
            and int(dcir_chks.get("single_ref_shared_gnd_and_relaxations", {}).get("relaxation_count") or 0) >= 2
        )

        with tempfile.TemporaryDirectory(prefix="eval_v62_c40_") as td:
            tmp = Path(td)
            # 40a. thermal_green2d THERMAL_H_OPTIMISTIC
            tg_sp = tmp / "tg_opt.json"
            tg_sp.write_text(
                json.dumps({
                    "board": {"width_mm": 50.0, "height_mm": 40.0, "thickness_mm": 1.6, "layers": 4, "t_ambient_c": 25.0, "max_board_temp_c": 85.0, "h_top_W_m2K": 15.0, "h_bot_W_m2K": 10.0},
                    "sources": [{"ref": "U1", "x_mm": 25.0, "y_mm": 20.0, "power_w": 0.5, "radius_mm": 3.0}],
                }),
                encoding="utf-8",
            )
            rc_tg, out_tg, _, _ = _run([py, str(s_therm), "--input", str(tg_sp)])
            j_tg = json.loads(out_tg) if out_tg.strip().startswith("{") else {}
            tg_ok = rc_tg == 0 and any(r.get("code") == "THERMAL_H_OPTIMISTIC" for r in (j_tg.get("spec_relaxations") or []))

            # 40b. thermal_3d_fem THERMAL_H_OPTIMISTIC + mesh_convergence (tight margin < 5 C triggers fast fine pass)
            t3_sp = tmp / "t3_opt_mc.json"
            t3_sp.write_text(
                json.dumps({
                    "board": {
                        "width_mm": 30.0, "height_mm": 25.0, "thickness_mm": 1.6, "layers": 4,
                        "t_ambient_c": 25.0, "max_board_temp_c": 49.0, "max_pkg_temp_c": 80.0,
                        "h_top_W_m2K": 14.0, "h_bot_W_m2K": 10.0,
                    },
                    "sources": [{"ref": "U1", "x_mm": 15.0, "y_mm": 12.5, "width_mm": 5.0, "height_mm": 5.0, "power_w": 0.30}],
                    "mesh": {"lc_mm": 7.0, "lc_src_mm": 2.5},
                }),
                encoding="utf-8",
            )
            rc_t3, out_t3, _, _ = _run([py, str(s_t3d), "--spec", str(t3_sp)], timeout=90)
            j_t3 = json.loads(out_t3) if out_t3.strip().startswith("{") else {}
            t3_mc = j_t3.get("mesh_convergence") or {}
            t3_ok = (
                rc_t3 in (0, 3)
                and any(r.get("code") == "THERMAL_H_OPTIMISTIC" for r in (j_t3.get("spec_relaxations") or []))
                and isinstance(t3_mc, dict)
                and int(t3_mc.get("coarse_nodes") or 0) > 0
                and int(t3_mc.get("fine_nodes") or 0) > int(t3_mc.get("coarse_nodes") or 0)
            )

            # 40c. pdn_sim_gate: rise_ns + VRM_DEFAULTS_USED + Z_MAX_AT_BAND_EDGE
            pdn_sp = tmp / "pdn_v62.json"
            pdn_sp.write_text(
                json.dumps({
                    "rail_name": "VDD_V62",
                    "v_nom_v": 3.3,
                    "f_min_hz": 1e3,
                    "f_max_hz": 100e6,
                    "points_per_decade": 50,
                    "z_target_ohm": 2.0,
                    "capacitors": [
                        {"label": "C_10U", "qty": 2, "c_uf": 10.0, "esr_ohm": 0.01, "esl_nh": 1.0},
                    ],
                    "load_step": {
                        "i_low_a": 0.1, "i_high_a": 1.0, "rise_ns": 500.0,
                        "max_droop_v": 0.5, "sim_duration_us": 50.0, "step_delay_us": 5.0, "pulse_width_us": 20.0,
                    },
                }),
                encoding="utf-8",
            )
            rc_pdn, out_pdn, _, _ = _run([py, str(s_pdn), "--spec", str(pdn_sp)])
            j_pdn = json.loads(out_pdn) if out_pdn.strip().startswith("{") else {}
            pdn_warn_codes = {w.get("code") for w in (j_pdn.get("warnings") or []) if isinstance(w, dict)}
            pdn_ok = (
                rc_pdn == 0
                and j_pdn.get("vrm_defaults_used") is True
                and {"VRM_DEFAULTS_USED", "Z_MAX_AT_BAND_EDGE"}.issubset(pdn_warn_codes)
            )

            # 40d. em_eye_gate: TX_DEFAULTS_USED (omitted tx) + preset "usb2_fs" (fast LTI over tiny .s2p)
            ts_path = tmp / "clean_fs.s2p"
            ts_path.write_text(
                "# MHZ S RI R 90\n"
                "0.1   0 0   0.99 0   0.99 0   0 0\n"
                "10.0  0 0   0.98 0   0.98 0   0 0\n"
                "50.0  0 0   0.96 0   0.96 0   0 0\n"
                "200.0 0 0   0.92 0   0.92 0   0 0\n",
                encoding="utf-8",
            )
            eye_def_sp = tmp / "eye_tx_def.json"
            eye_def_sp.write_text(
                json.dumps({
                    "link": {"name": "TX_DEF_TEST", "bit_rate_mbps": 12.0, "nbits": 600, "eye_bits": 200, "nspui": 16, "z_diff_ohm": 90.0},
                    "mask": {"min_eye_height_mv": 100.0, "min_eye_width_ui": 0.5, "max_bit_errors": 0},
                }),
                encoding="utf-8",
            )
            rc_ed, out_ed, _, _ = _run([py, str(s_eye), "--spec", str(eye_def_sp), "--touchstone", str(ts_path), "--engine", "lti"])
            j_ed = json.loads(out_ed) if out_ed.strip().startswith("{") else {}

            eye_pre_sp = tmp / "eye_usb2fs.json"
            eye_pre_sp.write_text(
                json.dumps({
                    "preset": "usb2_fs",
                    "link": {"nbits": 600, "eye_bits": 200, "nspui": 16},
                }),
                encoding="utf-8",
            )
            rc_ep, out_ep, _, _ = _run([py, str(s_eye), "--spec", str(eye_pre_sp), "--touchstone", str(ts_path), "--engine", "lti"])
            j_ep = json.loads(out_ep) if out_ep.strip().startswith("{") else {}
            eye_ok = (
                rc_ed == 0
                and j_ed.get("tx_defaults_used") is True
                and any("TX_DEFAULTS_USED" in str(w) for w in (j_ed.get("warnings") or []))
                and rc_ep == 0
                and j_ep.get("preset") == "usb2_fs"
                and j_ep.get("tx_defaults_used") is False
            )

            # 40e. extract_datasheet_facts: NFKC U+2103 (℃/W)
            ds_nfkc = tmp / "nfkc.txt"
            ds_nfkc.write_text("Thermal Information\nR\u03b8JA = 48.5 \u2103/W\n", encoding="utf-8")
            rc_ds, out_ds, _, _ = _run([py, str(s_ds), "--input", str(ds_nfkc), "--require", "thermal_resistance", "--strict"])
            j_ds = json.loads(out_ds) if out_ds.strip().startswith("{") else {}
            ds_ok = rc_ds == 0 and (j_ds.get("facts") or {}).get("thermal_resistance", {}).get("status") == "VERIFIED"

            # 40f. parts_lock: OUTPUT_CAP_OUT_OF_RANGE exit 3
            pl_bad = tmp / "cap_range_bad.lock.json"
            pl_bad.write_text(
                json.dumps({
                    "assembly_tier": "economic",
                    "parts": [{
                        "ref": "U_VREF", "mpn": "GEN-VREF-2V5", "package": "SOT-23-5",
                        "output_cap_uf_range": [0.1, 10.0], "net_total_cap_uf": 22.0,
                    }],
                }),
                encoding="utf-8",
            )
            rc_pl, out_pl, _, _ = _run([py, str(s_lock), "--lock", str(pl_bad), "--project-dir", str(tmp), "--no-catalog"])
            j_pl = json.loads(out_pl) if out_pl.strip().startswith("{") else {}
            pl_ok = rc_pl == 3 and any(v.get("code") == "OUTPUT_CAP_OUT_OF_RANGE" for v in (j_pl.get("violations") or []))

        ok = emir_ok and dcir_ok and tg_ok and t3_ok and pdn_ok and eye_ok and ds_ok and pl_ok
        return _case(
            "40_v62_em_ir_rotated_pad_dc_single_gnd_thermal_pdn_eye_parts",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "em_ir_rotated_pad_ok": emir_ok,
                "dc_ir_single_gnd_ok": dcir_ok,
                "thermal_green2d_ok": tg_ok,
                "thermal_3d_fem_ok": t3_ok,
                "thermal_3d_mesh_convergence": t3_mc,
                "pdn_ok": pdn_ok,
                "pdn_warn_codes": sorted(pdn_warn_codes),
                "em_eye_ok": eye_ok,
                "datasheet_nfkc_ok": ds_ok,
                "parts_lock_cap_range_ok": pl_ok,
            },
        )
    run_isolated("40_v62_em_ir_rotated_pad_dc_single_gnd_thermal_pdn_eye_parts", c40)

    # 41. v6.2.0 MCAD overmold/anchor/relaxations + unsat_check pin_count:0/all-fixed/2oz-escape + placement_dfm 2oz-escape
    def c41():
        t0 = time.monotonic()
        mcad_j = cached_self_tests.get(s_mcad.name) or {}
        mcad_ok = mcad_j.get("v62_envelope_overmold_relaxation_ok") is True

        with tempfile.TemporaryDirectory(prefix="eval_v62_c41_") as td:
            tmp = Path(td)
            # 41a. unsat_check: pin_count: 0, 5+ all-fixed SOLVER_VERIFY_ONLY_ALL_FIXED, 2oz 0.20/0.20 + 0.50mm LQFP-48 escape risk
            u_sp = tmp / "unsat_v62.json"
            u_sp.write_text(
                json.dumps({
                    "board": {"width_mm": 60.0, "height_mm": 40.0},
                    "components": [
                        {"ref": "H1", "width_mm": 3.5, "depth_mm": 3.5, "fixed": True, "x_mm": 5.0, "y_mm": 5.0, "pin_count": 0},
                        {"ref": "H2", "width_mm": 3.5, "depth_mm": 3.5, "fixed": True, "x_mm": 55.0, "y_mm": 5.0, "pin_count": 0},
                        {"ref": "H3", "width_mm": 3.5, "depth_mm": 3.5, "fixed": True, "x_mm": 5.0, "y_mm": 35.0, "pin_count": 0},
                        {"ref": "H4", "width_mm": 3.5, "depth_mm": 3.5, "fixed": True, "x_mm": 55.0, "y_mm": 35.0, "pin_count": 0},
                        {"ref": "U1", "width_mm": 7.0, "depth_mm": 7.0, "fixed": True, "x_mm": 30.0, "y_mm": 20.0, "pin_count": 48, "pitch_mm": 0.50, "package": "LQFP-48"},
                    ],
                    "routing_budget": {
                        "signal_layers": 4, "track_width_mm": 0.20, "clearance_mm": 0.20, "via_diameter_mm": 0.50,
                        "net_crossings": [{"axis": "x", "position_mm": 20.0, "required_tracks": 4}],
                    },
                }),
                encoding="utf-8",
            )
            rc_u, out_u, _, _ = _run([py, str(s_unsat), "--input", str(u_sp)])
            j_u = json.loads(out_u) if out_u.strip().startswith("{") else {}
            unsat_ok = (
                rc_u == 0
                and j_u.get("solver_mode") == "verify_only_all_fixed"
                and any(n.get("code") == "SOLVER_VERIFY_ONLY_ALL_FIXED" for n in (j_u.get("notices") or []))
                and any(w.get("code") == "FINE_PITCH_HEAVY_COPPER_ESCAPE_RISK" and w.get("ref") == "U1" for w in (j_u.get("heavy_copper_escape_warnings") or []))
            )

            # 41b. placement_dfm_gate: 2oz outer (.kicad_pro 0.20/0.20 mm) + 0.50 mm pitch QFN-16 -> FINE_PITCH_HEAVY_COPPER_ESCAPE_RISK
            heavy_pcb = tmp / "heavy_qfn.kicad_pcb"
            heavy_pro = tmp / "heavy_qfn.kicad_pro"
            qfn_pads = "\n".join(
                [f'    (pad "{i+1}" smd rect (at {-0.75 + i*0.5:.2f} 2.0) (size 0.25 0.6) (layers "F.Cu" "F.Paste" "F.Mask"))' for i in range(4)]
                + [f'    (pad "{i+5}" smd rect (at 2.0 {0.75 - i*0.5:.2f}) (size 0.6 0.25) (layers "F.Cu" "F.Paste" "F.Mask"))' for i in range(4)]
                + [f'    (pad "{i+9}" smd rect (at {0.75 - i*0.5:.2f} -2.0) (size 0.25 0.6) (layers "F.Cu" "F.Paste" "F.Mask"))' for i in range(4)]
                + [f'    (pad "{i+13}" smd rect (at -2.0 {-0.75 + i*0.5:.2f}) (size 0.6 0.25) (layers "F.Cu" "F.Paste" "F.Mask"))' for i in range(4)]
                + ['    (pad "17" smd rect (at 0 0) (size 2.2 2.2) (layers "F.Cu" "F.Paste" "F.Mask"))']
            )
            heavy_pcb.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" signal) (31 "B.Cu" signal))\n'
                '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (footprint "Package_DFN_QFN:QFN-16-1EP_4x4mm_P0.5mm" (layer "F.Cu") (at 20 15)\n'
                '    (property "Reference" "U_FINE")\n'
                + qfn_pads + "\n  )\n)\n",
                encoding="utf-8",
            )
            heavy_pro.write_text(
                json.dumps({"board": {"design_settings": {"rules": {"min_track_width": 0.20, "min_clearance": 0.20, "min_via_diameter": 0.50}}}}),
                encoding="utf-8",
            )
            rc_p, out_p, _, _ = _run([py, str(s_pdfm), "--pcb", str(heavy_pcb)])
            j_p = json.loads(out_p) if out_p.strip().startswith("{") else {}
            pdfm_ok = rc_p == 0 and any(
                w.get("code") == "FINE_PITCH_HEAVY_COPPER_ESCAPE_RISK" and w.get("ref") == "U_FINE"
                for w in (j_p.get("warnings") or [])
            )

        ok = mcad_ok and unsat_ok and pdfm_ok
        return _case(
            "41_v62_mcad_overmold_anchor_and_2oz_fine_pitch_escape",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "mcad_v62_ok": mcad_ok,
                "unsat_v62_ok": unsat_ok,
                "placement_dfm_v62_ok": pdfm_ok,
            },
        )
    run_isolated("41_v62_mcad_overmold_anchor_and_2oz_fine_pitch_escape", c41)

    # 42. v6.2.0 verify.sh (--skip-check-complete guard, check_weird non-fatal vs fatal split, STALE_REPORT,
    #     spec_relaxations_total, datasheet_cannot_verify_files) + staged_route.py (--emc-spec unified diagnostics & GND zone expansion)
    def c42():
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="eval_v62_c42_") as td:
            tmp = Path(td)
            proj = tmp / "v62_proj"
            _write_minimal_project(proj)
            mock_ok = tmp / "mock_kicad"
            _write_mock_kicad_cli(mock_ok, "ok")

            # Sibling stale report & CANNOT_VERIFY datasheet extraction report
            vdir = proj / "verify"
            dsdir = vdir / "datasheet"
            dsdir.mkdir(parents=True)
            (vdir / "old_dc_ir.json").write_text(
                json.dumps({"status": "PASS", "pcb_sha256": "0" * 64}),
                encoding="utf-8",
            )
            (dsdir / "u1_ds.json").write_text(
                json.dumps({"status": "CANNOT_VERIFY", "part": "U1"}),
                encoding="utf-8",
            )

            # Relaxed emc_spec.json (sw_max_length_mm=25.0 > 15.0 default -> SPEC_RELAXED)
            emc_rel = tmp / "emc_relaxed.json"
            emc_rel.write_text(json.dumps({"switching_nets": ["VDD"], "sw_max_length_mm": 25.0}), encoding="utf-8")

            # Fake KRT repos: non-fatal check_weird vs fatal check_weird
            krt_nf = tmp / "krt_nf"
            (krt_nf / "py_router").mkdir(parents=True)
            (krt_nf / "check_complete.py").write_text("print('ALL NETS CONNECTED')\n", encoding="utf-8")
            (krt_nf / "py_router" / "check_weird.py").write_text(
                "import sys\nprint('redundant-cycle: 2\\nremovable-segment: 1')\nsys.exit(1)\n",
                encoding="utf-8",
            )
            krt_fat = tmp / "krt_fat"
            (krt_fat / "py_router").mkdir(parents=True)
            (krt_fat / "check_complete.py").write_text("print('ALL NETS CONNECTED')\n", encoding="utf-8")
            (krt_fat / "py_router" / "check_weird.py").write_text(
                "import sys\nprint('dangling-track: 1')\nsys.exit(1)\n",
                encoding="utf-8",
            )

            # 42a. --skip-check-complete under milestone & release -> MUST exit 4 (SKIP_FLAG_DISALLOWED_IN_TIER)
            rc_sk_m, out_sk_m, _, _ = _run(
                [str(s_verify), "--project-dir", str(proj), "--mode", "new-audit", "--tier", "milestone", "--skip-check-complete"],
                env={"PCB_KICAD_CLI": str(mock_ok)},
            )
            rc_sk_r, out_sk_r, _, _ = _run(
                [str(s_verify), "--project-dir", str(proj), "--mode", "new-audit", "--tier", "release", "--skip-check-complete"],
                env={"PCB_KICAD_CLI": str(mock_ok)},
            )

            # 42b. Non-fatal check_weird + stale report + relaxed emc_spec + datasheet CANNOT_VERIFY -> exit 0 + all warnings/fields
            rc_nf, out_nf, _, _ = _run(
                [str(s_verify), "--project-dir", str(proj), "--mode", "new-audit", "--tier", "milestone", "--check-weird", "--run-emc", "--emc-spec", str(emc_rel)],
                env={"PCB_KICAD_CLI": str(mock_ok), "KRT_REPO": str(krt_nf)},
            )
            j_nf = json.loads(out_nf) if out_nf.strip().startswith("{") else {}
            nf_warn_codes = {w.get("code") for w in (j_nf.get("warnings") or []) if isinstance(w, dict)}

            # 42c. Fatal check_weird -> exit 3 (DESIGN_VIOLATION)
            rc_fat, _, _, _ = _run(
                [str(s_verify), "--project-dir", str(proj), "--mode", "new-audit", "--tier", "milestone", "--check-weird"],
                env={"PCB_KICAD_CLI": str(mock_ok), "KRT_REPO": str(krt_fat)},
            )

        # 42d. staged_route.py v6.2.0: --emc-spec unified diff-pair diagnostics + GND zone-anchor expansion
        sr_tests = {t.get("name"): t for t in (cached_staged_route_self_test.get("tests") or []) if isinstance(t, dict)}
        rc_srh, out_srh, _, _ = _run([py, str(s_route), "--help"])
        sr_ok = (
            rc_srh == 0
            and "--emc-spec" in out_srh
            and sr_tests.get("unified_emc_spec_diff_pair_diagnostics_v62", {}).get("passed") is True
            and sr_tests.get("zone_anchor_expands_to_isolated_gnd_pad_v62", {}).get("passed") is True
        )

        ok = (
            rc_sk_m == 4 and "SKIP_FLAG_DISALLOWED_IN_TIER" in out_sk_m
            and rc_sk_r == 4 and "SKIP_FLAG_DISALLOWED_IN_TIER" in out_sk_r
            and rc_nf == 0
            and "CHECK_WEIRD_NON_FATAL" in nf_warn_codes
            and "STALE_REPORT" in nf_warn_codes
            and len(j_nf.get("stale_reports") or []) >= 1
            and int(j_nf.get("spec_relaxations_total") or 0) >= 1
            and "SPEC_RELAXATIONS_DETECTED" in nf_warn_codes
            and any("u1_ds.json" in f for f in (j_nf.get("datasheet_cannot_verify_files") or []))
            and "DATASHEET_CANNOT_VERIFY" in nf_warn_codes
            and rc_fat == 3
            and sr_ok
        )
        return _case(
            "42_v62_verify_sh_skip_guard_check_weird_split_stale_and_staged_emc",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "skip_milestone_rc": rc_sk_m,
                "skip_release_rc": rc_sk_r,
                "check_weird_nonfatal_rc": rc_nf,
                "check_weird_fatal_rc": rc_fat,
                "summary_warn_codes": sorted(nf_warn_codes),
                "spec_relaxations_total": j_nf.get("spec_relaxations_total"),
                "stale_reports_count": len(j_nf.get("stale_reports") or []),
                "datasheet_cannot_verify_files": j_nf.get("datasheet_cannot_verify_files"),
                "staged_route_v62_ok": sr_ok,
            },
        )
    run_isolated("42_v62_verify_sh_skip_guard_check_weird_split_stale_and_staged_emc", c42)

    # 43. v6.2.1: thermal_3d_fem fail-closed <5C fine-mesh convergence (exit 4), mcad_fit_gate degenerate slab [2,15] +
    #     origin_mm recess, return_path_gate launch_pad_exclusion_mm relaxation & >2.5mm exit 3 cap,
    #     unsat_check 1oz vs 2oz heavy-copper threshold, verify.sh check_complete/check_weird alignment + broadened
    #     datasheet_cannot_verify & scoped stale_reports, fab_geometry Pin-1 triangle exclusion, emc_si ESD_SPEC_MISSING_IC_REF
    def c43():
        t0 = time.monotonic()
        mcad_py = next(
            (
                c for c in (
                    os.environ.get("MCAD_PYTHON"),
                    shutil.which("mcad-python"),
                    str(Path.home() / ".local" / "bin" / "mcad-python"),
                    str(Path.home() / ".local" / "share" / "pcb-tools" / "venvs" / "mcad-py" / "bin" / "python"),
                )
                if c and Path(c).is_file()
            ),
            None,
        )
        if not mcad_py:
            return _case(
                "43_v621_thermal_failclosed_mcad_slab_launch_cap_and_check_complete_sync",
                "NOT_RUN",
                time.monotonic() - t0,
                {"reason": "mcad-python not found"},
            )

        with tempfile.TemporaryDirectory(prefix="eval_v621_c43_") as td:
            tmp = Path(td)

            # 43a. thermal_3d_fem: mandatory <5C fine-mesh failure/timeout MUST fail closed with exit 4
            #      (VALIDATION_INCOMPLETE, THERMAL_CONVERGENCE_INCOMPLETE), NOT exit 0!
            t3_test_code = (
                "import json, sys\n"
                f"sys.path.insert(0, {str(s_t3d.parent)!r})\n"
                "import thermal_3d_fem as t3\n"
                "spec = {\n"
                "  'board': {'width_mm': 30.0, 'height_mm': 25.0, 'thickness_mm': 1.6, 'layers': 4,\n"
                "            't_ambient_c': 25.0, 'max_board_temp_c': 85.0, 'max_pkg_temp_c': 100.0},\n"
                "  'sources': [{'ref': 'U1', 'x_mm': 15.0, 'y_mm': 12.5, 'width_mm': 5.0, 'height_mm': 5.0, 'power_w': 0.5}],\n"
                "}\n"
                "t3.find_fem_tools = lambda: ({'gmsh': 'gmsh', 'ElmerGrid': 'ElmerGrid', 'ElmerSolver': 'ElmerSolver'}, [])\n"
                "coarse_rep = {\n"
                "  'status': 'PASS', 'exit_code': 0, 'mesh': {'nodes': 120},\n"
                "  'summary': {'t_pcb_top_max_c': 83.0, 't_pkg_global_max_c': 86.0},\n"
                "  'sources': [{'ref': 'U1', 'max_temp_c': 100.0, 't_pkg_max_c': 86.0, 't_pcb_top_c': 83.0, 't_j_est_c': 86.0}],\n"
                "  'findings': [], 'warnings': [],\n"
                "}\n"
                "calls = [0]\n"
                "def fake_fail(*a, **kw):\n"
                "  calls[0] += 1\n"
                "  if calls[0] == 1:\n"
                "    import copy\n"
                "    return (0, copy.deepcopy(coarse_rep))\n"
                "  return (4, {'status': 'VALIDATION_INCOMPLETE', 'error': 'fine mesh timed out'})\n"
                "t3._run_fem_pass = fake_fail\n"
                "rc_inc, rep_inc = t3.run_thermal_3d(spec, timeout_s=15)\n"
                "calls[0] = 0\n"
                "def fake_ok(*a, **kw):\n"
                "  calls[0] += 1\n"
                "  import copy\n"
                "  if calls[0] == 1:\n"
                "    return (0, copy.deepcopy(coarse_rep))\n"
                "  return (0, {'status': 'PASS', 'exit_code': 0, 'mesh': {'nodes': 320},\n"
                "              'summary': {'t_pcb_top_max_c': 83.4, 't_pkg_global_max_c': 86.3}})\n"
                "t3._run_fem_pass = fake_ok\n"
                "rc_pass, rep_pass = t3.run_thermal_3d(spec, timeout_s=15)\n"
                "calls[0] = 0\n"
                "def fake_delta(*a, **kw):\n"
                "  calls[0] += 1\n"
                "  import copy\n"
                "  if calls[0] == 1:\n"
                "    return (0, copy.deepcopy(coarse_rep))\n"
                "  return (0, {'status': 'PASS', 'exit_code': 0, 'mesh': {'nodes': 320},\n"
                "              'summary': {'t_pcb_top_max_c': 80.0, 't_pkg_global_max_c': 82.0}})\n"
                "t3._run_fem_pass = fake_delta\n"
                "rc_delta, rep_delta = t3.run_thermal_3d(spec, timeout_s=15)\n"
                "print(json.dumps({\n"
                "  'rc_inc': rc_inc, 'status_inc': rep_inc.get('status'),\n"
                "  'inc_codes': [f.get('code') for f in (rep_inc.get('findings') or [])],\n"
                "  'rc_pass': rc_pass, 'rc_delta': rc_delta,\n"
                "}))\n"
            )
            rc_t3c, out_t3c, _, _ = _run([py, "-c", t3_test_code])
            j_t3c = json.loads(out_t3c) if out_t3c.strip().startswith("{") else {}
            thermal_failclosed_ok = (
                rc_t3c == 0
                and j_t3c.get("rc_inc") == 4
                and j_t3c.get("status_inc") == "VALIDATION_INCOMPLETE"
                and "THERMAL_CONVERGENCE_INCOMPLETE" in (j_t3c.get("inc_codes") or [])
                and j_t3c.get("rc_pass") == 0
                and j_t3c.get("rc_delta") == 3
            )

            # 43b. mcad_fit_gate: slab touching enclosure face ([2, 15] with roof at Z=15.6 + 1e-12 -> near-duplicate slab)
            #      must NOT crash with Standard_DomainError, AND origin_mm recess avoids false positive from connector legs!
            enc_slab_step = tmp / "enc_slab.step"
            gen_slab_code = (
                "from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox\n"
                "from OCP.gp import gp_Pnt\n"
                "from OCP.TopoDS import TopoDS_Compound\n"
                "from OCP.BRep import BRep_Builder\n"
                "from OCP.STEPControl import STEPControl_Writer, STEPControl_AsIs\n"
                "import sys\n"
                "b = BRep_Builder(); comp = TopoDS_Compound(); b.MakeCompound(comp)\n"
                "lid = BRepPrimAPI_MakeBox(gp_Pnt(0.0, 0.0, 12.0), gp_Pnt(40.0, 40.0, 15.6000001)).Shape()\n"
                "rib = BRepPrimAPI_MakeBox(gp_Pnt(10.0, 10.0, 3.6), gp_Pnt(16.0, 30.0, 12.0)).Shape()\n"
                "b.Add(comp, lid); b.Add(comp, rib)\n"
                "w = STEPControl_Writer(); w.Transfer(comp, STEPControl_AsIs); w.Write(sys.argv[1])\n"
            )
            rc_sg, _, _, _ = _run([mcad_py, "-c", gen_slab_code, str(enc_slab_step)])
            slab_spec = tmp / "slab_spec.json"
            slab_spec.write_text(
                json.dumps({
                    "top_z_mm": 1.6,
                    "height_keepout_slabs_mm": [2.0, 15.0],
                    "board_bounds_mm": [0.0, -40.0, 40.0, 0.0],
                }),
                encoding="utf-8",
            )
            hk_slab = tmp / "hk_slab.json"
            rc_ms, out_ms, _, _ = _run([
                py, str(s_mcad),
                "--enclosure-step", str(enc_slab_step),
                "--export-height-keepouts", str(hk_slab),
                "--spec", str(slab_spec),
            ])
            j_ms = json.loads(out_ms) if out_ms.strip().startswith("{") else {}

            # 43b2. Elevated connector with long THT pins (Z=[-2..4.8]) and enclosure outer wall at X=-1.5:
            #       origin_mm=[0, 20, 3.2] -> recess is 1.5mm <= 2.5mm -> must NOT false-trigger MCAD_RECEPTACLE_RECESS!
            board_rec_step = tmp / "board_rec.step"
            enc_rec_step = tmp / "enc_rec.step"
            gen_rec_code = (
                "from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox\n"
                "from OCP.gp import gp_Pnt\n"
                "from OCP.STEPCAFControl import STEPCAFControl_Writer\n"
                "from OCP.STEPControl import STEPControl_AsIs\n"
                "from OCP.TDocStd import TDocStd_Document\n"
                "from OCP.XCAFDoc import XCAFDoc_DocumentTool\n"
                "from OCP.TDataStd import TDataStd_Name\n"
                "from OCP.TCollection import TCollection_ExtendedString\n"
                "import sys\n"
                "def write_named(path, items):\n"
                "  doc = TDocStd_Document(TCollection_ExtendedString('MDTV-XCAF'))\n"
                "  st = XCAFDoc_DocumentTool.ShapeTool_s(doc.Main())\n"
                "  for nm, shp in items:\n"
                "    lbl = st.AddShape(shp, False)\n"
                "    TDataStd_Name.Set_s(lbl, TCollection_ExtendedString(nm))\n"
                "  w = STEPCAFControl_Writer(); w.SetNameMode(True)\n"
                "  w.Transfer(doc, STEPControl_AsIs); w.Write(path)\n"
                "pcb = BRepPrimAPI_MakeBox(gp_Pnt(0, 0, 0), gp_Pnt(40, 40, 1.6)).Shape()\n"
                "j_usb = BRepPrimAPI_MakeBox(gp_Pnt(-0.6, 16, -2.0), gp_Pnt(7.4, 24, 4.8)).Shape()\n"
                "write_named(sys.argv[1], [('PCB', pcb), ('J_USB', j_usb)])\n"
                "# Enclosure left wall X=[-4.4..-1.4] (3.8mm recess > 2.5mm) with cutout Z=[-1.0..7.5] around origin Z=3.2\n"
                "# (Old bbox-center logic gave Z=1.4 -> overmold Z=[-1.85..4.65] -> hit ENC_LO and false-triggered RECESS!)\n"
                "w_lo = BRepPrimAPI_MakeBox(gp_Pnt(-4.4, 0, -4.0), gp_Pnt(-1.4, 40, -1.0)).Shape()\n"
                "w_hi = BRepPrimAPI_MakeBox(gp_Pnt(-4.4, 0, 7.5), gp_Pnt(-1.4, 40, 12.0)).Shape()\n"
                "write_named(sys.argv[2], [('ENC_LO', w_lo), ('ENC_HI', w_hi)])\n"
            )
            rc_rg, _, _, _ = _run([mcad_py, "-c", gen_rec_code, str(board_rec_step), str(enc_rec_step)])
            rec_spec = tmp / "rec_spec.json"
            rec_spec.write_text(
                json.dumps({
                    "min_clearance_mm": 0.3,
                    "tolerances": {"dim_tol_mm": 0.1, "place_tol_mm": 0.05, "reg_tol_mm": 0.05},
                    "access_envelopes": [{
                        "name": "usbc_elevated",
                        "connector_ref": "J_USB",
                        "preset": "usb_c_overmold",
                        "origin_mm": [-0.6, 20.0, 3.2],
                        "sweep_vec_mm": [-12.0, 0.0, 0.0],
                        "min_clearance_mm": 0.2,
                    }],
                }),
                encoding="utf-8",
            )
            rc_mr, out_mr, _, _ = _run([
                py, str(s_mcad),
                "--board-step", str(board_rec_step),
                "--enclosure-step", str(enc_rec_step),
                "--spec", str(rec_spec),
            ])
            j_mr = json.loads(out_mr) if out_mr.strip().startswith("{") else {}
            mr_warn_codes = {w.get("code") for w in (j_mr.get("warnings") or []) if isinstance(w, dict)}
            mcad_slab_recess_ok = (
                rc_sg == 0
                and rc_ms == 0
                and j_ms.get("status") == "EXPORTED_NOT_A_FIT_CHECK"
                and rc_rg == 0
                and rc_mr == 0
                and "MCAD_RECEPTACLE_RECESS" not in mr_warn_codes
            )

            # 43c. return_path_gate: launch_pad_exclusion_mm=1.15 -> SPEC_RELAXED, 6.0 -> exit 3 LAUNCH_EXCLUSION_EXCESSIVE
            rp_pcb = tmp / "rp_launch.kicad_pcb"
            rp_pcb.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" signal) (31 "B.Cu" signal))\n'
                '  (net 0 "") (net 1 "GND") (net 2 "SIG1")\n'
                '  (gr_rect (start 0 0) (end 40 20) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (footprint "R_0603" (layer "F.Cu") (at 5 10)\n'
                '    (property "Reference" "R1")\n'
                '    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 2 "SIG1"))\n'
                '  )\n'
                '  (footprint "R_0603" (layer "F.Cu") (at 35 10)\n'
                '    (property "Reference" "R2")\n'
                '    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 2 "SIG1"))\n'
                '  )\n'
                '  (segment (start 5 10) (end 35 10) (width 0.2) (layer "F.Cu") (net 2))\n'
                '  (zone (net 1) (net_name "GND") (layer "In1.Cu")\n'
                '    (polygon (pts (xy 1 1) (xy 39 1) (xy 39 19) (xy 1 19)))\n'
                '    (filled_polygon (layer "In1.Cu") (pts (xy 1 1) (xy 39 1) (xy 39 19) (xy 1 19)))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            rp_rel_sp = tmp / "rp_rel.json"
            rp_rel_sp.write_text(
                json.dumps({
                    "signals": [{"net": "SIG1"}],
                    "reference_nets": ["GND"],
                    "launch_pad_exclusion_mm": 1.15,
                }),
                encoding="utf-8",
            )
            rp_bad_sp = tmp / "rp_bad.json"
            rp_bad_sp.write_text(
                json.dumps({
                    "signals": [{"net": "SIG1"}],
                    "reference_nets": ["GND"],
                    "launch_pad_exclusion_mm": 6.0,
                }),
                encoding="utf-8",
            )
            rc_rp_rel, out_rp_rel, _, _ = _run([py, str(s_ret), "--pcb", str(rp_pcb), "--spec", str(rp_rel_sp)])
            j_rp_rel = json.loads(out_rp_rel) if out_rp_rel.strip().startswith("{") else {}
            rc_rp_bad, out_rp_bad, _, _ = _run([py, str(s_ret), "--pcb", str(rp_pcb), "--spec", str(rp_bad_sp)])
            j_rp_bad = json.loads(out_rp_bad) if out_rp_bad.strip().startswith("{") else {}
            launch_cap_ok = (
                rc_rp_rel == 0
                and any(r.get("key") == "launch_pad_exclusion_mm" for r in (j_rp_rel.get("spec_relaxations") or []))
                and any(f.get("code") == "SPEC_RELAXED" and f.get("key") == "launch_pad_exclusion_mm" for f in (j_rp_rel.get("findings") or []))
                and rc_rp_bad == 3
                and j_rp_bad.get("status") == "DESIGN_VIOLATION"
                and any(f.get("code") == "LAUNCH_EXCLUSION_EXCESSIVE" for f in (j_rp_bad.get("findings") or []))
            )

            # 43d. unsat_check: 1oz 0.18/0.15 mm must NOT false-trigger FINE_PITCH_HEAVY_COPPER_ESCAPE_RISK,
            #      while 2oz 0.20/0.20 mm DOES trigger it!
            u_1oz = tmp / "u_1oz.json"
            u_1oz.write_text(
                json.dumps({
                    "board": {"width_mm": 50.0, "height_mm": 40.0},
                    "components": [
                        {"ref": "U1", "width_mm": 7.0, "depth_mm": 7.0, "pin_count": 48, "pitch_mm": 0.50, "package": "LQFP-48"},
                    ],
                    "routing_budget": {
                        "signal_layers": 2, "outer_copper_oz": 1.0,
                        "track_width_mm": 0.18, "clearance_mm": 0.15, "via_diameter_mm": 0.45,
                        "net_crossings": [{"axis": "x", "position_mm": 25.0, "required_tracks": 4}],
                    },
                }),
                encoding="utf-8",
            )
            u_2oz = tmp / "u_2oz.json"
            u_2oz.write_text(
                json.dumps({
                    "board": {"width_mm": 50.0, "height_mm": 40.0},
                    "components": [
                        {"ref": "U1", "width_mm": 7.0, "depth_mm": 7.0, "pin_count": 48, "pitch_mm": 0.50, "package": "LQFP-48"},
                    ],
                    "routing_budget": {
                        "signal_layers": 2, "outer_copper_oz": 2.0,
                        "track_width_mm": 0.20, "clearance_mm": 0.20, "via_diameter_mm": 0.50,
                        "net_crossings": [{"axis": "x", "position_mm": 25.0, "required_tracks": 4}],
                    },
                }),
                encoding="utf-8",
            )
            rc_u1, out_u1, _, _ = _run([py, str(s_unsat), "--input", str(u_1oz)])
            j_u1 = json.loads(out_u1) if out_u1.strip().startswith("{") else {}
            rc_u2, out_u2, _, _ = _run([py, str(s_unsat), "--input", str(u_2oz)])
            j_u2 = json.loads(out_u2) if out_u2.strip().startswith("{") else {}
            unsat_heavy_ok = (
                rc_u1 == 0
                and not any(w.get("code") == "FINE_PITCH_HEAVY_COPPER_ESCAPE_RISK" for w in (j_u1.get("heavy_copper_escape_warnings") or []))
                and rc_u2 == 0
                and any(w.get("code") == "FINE_PITCH_HEAVY_COPPER_ESCAPE_RISK" for w in (j_u2.get("heavy_copper_escape_warnings") or []))
            )

            # 43e. verify.sh: check_complete weird-only failure aligns with check_weird non-fatal -> PASS + warning,
            #      real connectivity failure still fails, broadened datasheet scan, scoped stale_reports!
            proj = tmp / "v621_proj"
            _write_minimal_project(proj)
            mock_ok = tmp / "mock_kicad"
            _write_mock_kicad_cli(mock_ok, "ok")

            ev_dir = proj / "evidence"
            ev_dir.mkdir(parents=True)
            (ev_dir / "u2.facts.json").write_text(json.dumps({"status": "CANNOT_VERIFY", "part": "U2"}), encoding="utf-8")
            ver_dir = proj / "verify"
            ver_dir.mkdir(parents=True)
            # Report for a DIFFERENT PCB filename -> must be ignored by stale_reports!
            (ver_dir / "other_board_report.json").write_text(
                json.dumps({"status": "PASS", "pcb_file": "completely_other.kicad_pcb", "pcb_sha256": "1" * 64}),
                encoding="utf-8",
            )

            krt_sync = tmp / "krt_sync"
            (krt_sync / "py_router").mkdir(parents=True)
            (krt_sync / "check_complete.py").write_text(
                "import sys\nprint('VERDICT: INCOMPLETE -- weird_copper: not clean (exit 1). UNEXAMINED, and not passed: floorplan')\nsys.exit(4)\n",
                encoding="utf-8",
            )
            (krt_sync / "py_router" / "check_weird.py").write_text(
                "import sys\nprint('redundant-cycle: 2\\nremovable-segment: 1')\nsys.exit(1)\n",
                encoding="utf-8",
            )

            krt_real_fail = tmp / "krt_real_fail"
            (krt_real_fail / "py_router").mkdir(parents=True)
            (krt_real_fail / "check_complete.py").write_text(
                "import sys\nprint('VERDICT: INCOMPLETE -- blocking = 2; weird_copper: not clean (exit 1)')\nsys.exit(4)\n",
                encoding="utf-8",
            )
            (krt_real_fail / "py_router" / "check_weird.py").write_text(
                "import sys\nprint('redundant-cycle: 2')\nsys.exit(1)\n",
                encoding="utf-8",
            )

            rc_sync, out_sync, _, _ = _run(
                [str(s_verify), "--project-dir", str(proj), "--mode", "new-audit", "--tier", "milestone", "--check-weird"],
                env={"PCB_KICAD_CLI": str(mock_ok), "KRT_REPO": str(krt_sync)},
            )
            j_sync = json.loads(out_sync) if out_sync.strip().startswith("{") else {}
            sync_warn_codes = {w.get("code") for w in (j_sync.get("warnings") or []) if isinstance(w, dict)}

            rc_rf, out_rf, _, _ = _run(
                [str(s_verify), "--project-dir", str(proj), "--mode", "new-audit", "--tier", "milestone", "--check-weird"],
                env={"PCB_KICAD_CLI": str(mock_ok), "KRT_REPO": str(krt_real_fail)},
            )
            j_rf = json.loads(out_rf) if out_rf.strip().startswith("{") else {}

            verify_sync_ok = (
                rc_sync == 0
                and (j_sync.get("stages") or {}).get("check_complete", {}).get("status") == "PASS"
                and "CHECK_COMPLETE_WEIRD_NON_FATAL" in sync_warn_codes
                and any("u2.facts.json" in f for f in (j_sync.get("datasheet_cannot_verify_files") or []))
                and len(j_sync.get("stale_reports") or []) == 0
                and rc_rf == 4
                and (j_rf.get("stages") or {}).get("check_complete", {}).get("status") == "VALIDATION_INCOMPLETE"
            )

            # 43f. emc_si_gate: warns ESD_SPEC_MISSING_IC_REF when ic_ref is omitted
            esd_spec = tmp / "esd_no_ic.json"
            esd_spec.write_text(
                json.dumps({"esd_nets": [{"net": "SIG1", "connector_ref": "R1", "tvs_ref": "R2"}]}),
                encoding="utf-8",
            )
            rc_esd, out_esd, _, _ = _run([py, str(s_emc), "--pcb", str(rp_pcb), "--spec", str(esd_spec)])
            j_esd = json.loads(out_esd) if out_esd.strip().startswith("{") else {}
            esd_warn_ok = (
                rc_esd == 0
                and any(w.get("code") == "ESD_SPEC_MISSING_IC_REF" for w in (j_esd.get("warnings") or []))
            )

            # 43g. fab_geometry_gate: excludes 3-segment Pin-1 triangle (<= 0.9 mm) from SILK_HEIGHT_BELOW_MIN
            import zipfile
            pin1_zip = tmp / "pin1_triangle.zip"
            f_cu = (
                "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Copper,L1,Top*%\n"
                "%ADD10R,1.0X1.0*%\nD10*\nX2000000Y2000000D03*\nM02*\n"
            )
            b_cu = (
                "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Copper,L2,Bot*%\n"
                "%ADD10R,1.0X1.0*%\nD10*\nX2000000Y2000000D03*\nM02*\n"
            )
            f_mask = (
                "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Soldermask,Top*%\n"
                "%ADD10R,1.1X1.1*%\nD10*\nX2000000Y2000000D03*\nM02*\n"
            )
            # Closed 3-segment equilateral-ish Pin-1 triangle of ~0.55 mm bbox
            f_silk_tri = (
                "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Legend,Top*%\n"
                "%ADD10C,0.15*%\nG01*\nD10*\n"
                "X6000000Y6000000D02*\nX6400000Y6000000D01*\n"
                "X6400000Y6000000D02*\nX6200000Y6400000D01*\n"
                "X6200000Y6400000D02*\nX6000000Y6000000D01*\nM02*\n"
            )
            profile = (
                "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Profile,NP*%\n"
                "%ADD10C,0.10*%\nG01*\nD10*\n"
                "X0Y0D02*\nX15000000Y0D01*\nX15000000Y15000000D01*\nX0Y15000000D01*\nX0Y0D01*\nM02*\n"
            )
            with zipfile.ZipFile(pin1_zip, "w") as zf:
                zf.writestr("b-F_Cu.gbr", f_cu)
                zf.writestr("b-B_Cu.gbr", b_cu)
                zf.writestr("b-F_Mask.gbr", f_mask)
                zf.writestr("b-F_Silkscreen.gbr", f_silk_tri)
                zf.writestr("b-Edge_Cuts.gbr", profile)
            rc_tri, out_tri, _, _ = _run([py, str(s_fab), "--gerber", str(pin1_zip)])
            j_tri = json.loads(out_tri) if out_tri.strip().startswith("{") else {}
            pin1_tri_ok = (
                rc_tri == 0
                and not any(v.get("code") == "SILK_HEIGHT_BELOW_MIN" for v in (j_tri.get("violations") or []))
            )

        ok = (
            thermal_failclosed_ok
            and mcad_slab_recess_ok
            and launch_cap_ok
            and unsat_heavy_ok
            and verify_sync_ok
            and esd_warn_ok
            and pin1_tri_ok
        )
        return _case(
            "43_v621_thermal_failclosed_mcad_slab_launch_cap_and_check_complete_sync",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "thermal_failclosed_ok": thermal_failclosed_ok,
                "mcad_slab_recess_ok": mcad_slab_recess_ok,
                "launch_cap_ok": launch_cap_ok,
                "unsat_heavy_ok": unsat_heavy_ok,
                "verify_sync_ok": verify_sync_ok,
                "esd_warn_ok": esd_warn_ok,
                "pin1_tri_ok": pin1_tri_ok,
            },
        )
    run_isolated("43_v621_thermal_failclosed_mcad_slab_launch_cap_and_check_complete_sync", c43)

    # -----------------------------------------------------------------------
    # Phase 7A (`v7.0.0-alpha`) Deterministic Regression Cases (44..56)
    # -----------------------------------------------------------------------

    # 44. pcbx dispatcher: doctor --json (runtime_ok, satisfies_kicad_9_prompts: true),
    #     explain SINGLE_VIA_SERIES_BOTTLENECK + unknown code handling, PCBX_RESULT final sentinel
    def c44():
        t0 = time.monotonic()

        def _is_pure_json(text: str) -> bool:
            s = text.strip()
            if not s or "PCBX_RESULT " in s:
                return False
            try:
                return isinstance(json.loads(s), dict)
            except json.JSONDecodeError:
                return False

        # Positive: doctor --json (pure JSON stdout, canonical status=PASS sentinel on stderr)
        rc_doc, out_doc, err_doc, _ = _run([py, str(pcbx_bin), "doctor", "--json"], env=pcbx_env)
        j_doc, sent_doc = _parse_pcbx_output(out_doc, err_doc)
        doc_ok = (
            rc_doc == 0
            and _is_pure_json(out_doc)
            and j_doc.get("schema") == "pcbx.doctor.v7"
            and j_doc.get("runtime_ok") is True
            and j_doc.get("satisfies_kicad_9_prompts") is True
            and sent_doc.startswith("PCBX_RESULT verb=doctor status=PASS exit=0 ")
            and sent_doc in err_doc
        )

        # Positive: explain known code (both plain and --json)
        rc_exp_txt, out_exp_txt, _, _ = _run([py, str(pcbx_bin), "explain", "SINGLE_VIA_SERIES_BOTTLENECK"], env=pcbx_env)
        txt_lines = [ln.strip() for ln in out_exp_txt.splitlines() if ln.strip()]
        exp_txt_ok = (
            rc_exp_txt == 0
            and "CODE:" in out_exp_txt
            and "FORMULA:" in out_exp_txt
            and "REPAIR:" in out_exp_txt
            and bool(txt_lines)
            and txt_lines[-1].startswith("PCBX_RESULT verb=explain status=PASS exit=0 ")
        )

        rc_exp_j, out_exp_j, err_exp_j, _ = _run(
            [py, str(pcbx_bin), "explain", "SINGLE_VIA_SERIES_BOTTLENECK", "--json"], env=pcbx_env
        )
        j_exp, sent_exp = _parse_pcbx_output(out_exp_j, err_exp_j)
        exp_json_ok = (
            rc_exp_j == 0
            and _is_pure_json(out_exp_j)
            and j_exp.get("found") is True
            and j_exp.get("code") == "SINGLE_VIA_SERIES_BOTTLENECK"
            and bool(j_exp.get("formula"))
            and bool(j_exp.get("repair_hint"))
            and sent_exp.startswith("PCBX_RESULT verb=explain status=PASS exit=0 ")
            and sent_exp in err_exp_j
        )

        # Negative 1: explain unknown code + typo suggestion -> exit 4 + pure JSON stdout + PCBX_RESULT on stderr
        rc_unk, out_unk, err_unk, _ = _run(
            [py, str(pcbx_bin), "explain", "SINGLE_VIA_SERIES_BOTTLENEC", "--json"], env=pcbx_env
        )
        j_unk, sent_unk = _parse_pcbx_output(out_unk, err_unk)
        unk_err_lines = [ln.strip() for ln in err_unk.splitlines() if ln.strip()]
        unk_ok = (
            rc_unk == 4
            and _is_pure_json(out_unk)
            and j_unk.get("found") is False
            and "SINGLE_VIA_SERIES_BOTTLENECK" in (j_unk.get("suggestions") or [])
            and sent_unk.startswith("PCBX_RESULT verb=explain status=VALIDATION_INCOMPLETE exit=4 ")
            and bool(unk_err_lines)
            and unk_err_lines[-1] == sent_unk
        )

        # Negative 2: pcbx run unknown tool -> exit 1 TOOL_MISSING + pure JSON stdout + PCBX_RESULT on stderr
        rc_miss, out_miss, err_miss, _ = _run([py, str(pcbx_bin), "run", "nonexistent_tool_v7a"], env=pcbx_env)
        j_miss, sent_miss = _parse_pcbx_output(out_miss, err_miss)
        miss_codes = {f.get("code") for f in (j_miss.get("findings") or []) if isinstance(f, dict)}
        miss_ok = (
            rc_miss == 1
            and _is_pure_json(out_miss)
            and "TOOL_MISSING" in miss_codes
            and "PCBX_RESULT " in sent_miss
            and "exit=1" in sent_miss
            and sent_miss in err_miss
        )

        ok = doc_ok and exp_txt_ok and exp_json_ok and unk_ok and miss_ok
        return _case(
            "44_v7a_pcbx_dispatcher_doctor_and_explain",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "pcbx_bin": str(pcbx_bin),
                "doctor_rc": rc_doc,
                "doctor_ok": doc_ok,
                "kicad_version": j_doc.get("kicad_version"),
                "explain_text_ok": exp_txt_ok,
                "explain_json_ok": exp_json_ok,
                "explain_unknown_rc": rc_unk,
                "explain_unknown_ok": unk_ok,
                "run_unknown_tool_rc": rc_miss,
                "run_unknown_tool_ok": miss_ok,
            },
        )
    run_isolated("44_v7a_pcbx_dispatcher_doctor_and_explain", c44)

    # 45. pcbkit sexpr --self-test, report --self-test, defaults.v7.json schema completeness
    #     (94+ explain codes, zero hardcoded user paths, pure-stdlib MIT core check)
    def c45():
        t0 = time.monotonic()
        s_sexpr = pcbkit_dir / "sexpr.py"
        s_report = pcbkit_dir / "report.py"
        defaults_path = pcbkit_dir / "defaults.v7.json"

        rc_sx, out_sx, _, _ = _run([py, str(s_sexpr), "--self-test"])
        j_sx = json.loads(out_sx) if out_sx.strip().startswith("{") else {}
        sexpr_ok = rc_sx == 0 and j_sx.get("self_test") == "PASS"

        rc_rp, out_rp, _, _ = _run([py, str(s_report), "--self-test"])
        j_rp = json.loads(out_rp) if out_rp.strip().startswith("{") else {}
        report_ok = rc_rp == 0 and j_rp.get("self_test") == "PASS"

        # defaults.v7.json schema completeness
        def_data = json.loads(defaults_path.read_text(encoding="utf-8"))
        explain_codes = def_data.get("explain_codes") or {}
        req_sections = {
            "schema", "version", "exit_codes", "exit_precedence", "blocking_scopes",
            "dc_ir", "silk", "thermal", "mcad", "return_path", "anti_cheat", "explain_codes",
        }
        req_ec_keys = {"severity", "scope", "meaning", "formula", "repair_hint"}
        bad_ec = [
            k for k, v in explain_codes.items()
            if not isinstance(v, dict) or not req_ec_keys.issubset(v.keys()) or not all(str(v[f]).strip() for f in req_ec_keys)
        ]
        defaults_ok = (
            req_sections.issubset(def_data.keys())
            and len(explain_codes) >= 180
            and {
                "MPN_SYMBOL_VARIANT_MISMATCH",
                "SILK_POLYGON_THIN_FEATURE",
                "SINGLE_VIA_SERIES_BOTTLENECK",
            }.issubset(explain_codes.keys())
            and len(bad_ec) == 0
        )

        # Hygiene + pure-stdlib MIT core AST check (zero GPL/LGPL/non-stdlib imports ANYWHERE, even inside functions!)
        forbidden_core_imports = {
            "pcbnew", "OCP", "shapely", "numpy", "scipy", "gerbonara", "ortools", "yaml", "requests",
        }

        def _find_forbidden_imports(source_text: str) -> list[str]:
            tree = ast.parse(source_text)
            hits: list[str] = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        root_mod = alias.name.split(".")[0]
                        if root_mod in forbidden_core_imports:
                            hits.append(root_mod)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    root_mod = node.module.split(".")[0]
                    if root_mod in forbidden_core_imports:
                        hits.append(root_mod)
            return hits

        core_import_hits: dict[str, list[str]] = {}
        core_host_hits: list[str] = []
        core_overfit_hits: list[str] = []
        for fpath in sorted(pcbkit_dir.rglob("*")):
            if not fpath.is_file() or fpath.suffix not in (".py", ".json"):
                continue
            body = fpath.read_text(encoding="utf-8", errors="replace")
            if FORBIDDEN_HOST_PATH_PATTERN.search(body):
                core_host_hits.append(str(fpath.name))
            if FORBIDDEN_OVERFIT_PATTERN.search(body):
                core_overfit_hits.append(str(fpath.name))
            if fpath.suffix == ".py":
                bad_imp = _find_forbidden_imports(body)
                if bad_imp:
                    core_import_hits[fpath.name] = bad_imp

        # Negative checks:
        #   (1) AST checker catches synthetic forbidden imports BOTH at module top-level AND inside functions
        #   (2) strict S-expr parser rejects malformed unterminated input with SExprParseError
        #   (3) report.build_report propagates exit_code=3 -> DESIGN_VIOLATION
        neg_ast_hits = _find_forbidden_imports(
            "def _lazy():\n    import pcbnew\n    from OCP.gp import gp_Pnt\nfrom shapely.geometry import Polygon\n"
        )
        neg_check_code = (
            "import json, sys\n"
            f"sys.path.insert(0, {str(core_dir)!r})\n"
            "from pcbkit import sexpr, report\n"
            "strict_rejected = False\n"
            "try:\n"
            "  sexpr.parse_sexpr('(kicad_pcb (unterminated', strict=True)\n"
            "except ValueError:\n"
            "  strict_rejected = True\n"
            "rep = report.build_report('test-gate', exit_code=3, findings=[report.make_finding('DC_IR_DROP_EXCEEDED', scope='board', message='drop')])\n"
            "print(json.dumps({'strict_rejected': strict_rejected, 'rep_status': rep.get('status'), 'rep_exit': rep.get('exit_code')}))\n"
        )
        rc_neg, out_neg, _, _ = _run([py, "-c", neg_check_code])
        j_neg = json.loads(out_neg) if out_neg.strip().startswith("{") else {}
        neg_ok = (
            set(neg_ast_hits) == {"pcbnew", "OCP", "shapely"}
            and rc_neg == 0
            and j_neg.get("strict_rejected") is True
            and j_neg.get("rep_status") == "DESIGN_VIOLATION"
            and j_neg.get("rep_exit") == 3
        )

        purity_ok = not core_import_hits and not core_host_hits and not core_overfit_hits
        ok = sexpr_ok and report_ok and defaults_ok and purity_ok and neg_ok
        return _case(
            "45_v7a_pcbkit_sexpr_report_and_defaults_single_source",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "core_dir": str(core_dir),
                "sexpr_self_test_ok": sexpr_ok,
                "report_self_test_ok": report_ok,
                "explain_codes_count": len(explain_codes),
                "defaults_ok": defaults_ok,
                "bad_explain_codes": bad_ec[:5],
                "core_import_hits": core_import_hits,
                "core_host_path_hits": core_host_hits,
                "core_overfit_hits": core_overfit_hits,
                "negative_checks_ok": neg_ok,
            },
        )
    run_isolated("45_v7a_pcbkit_sexpr_report_and_defaults_single_source", c45)

    # 46. design_ir: pcbx ir build on synthetic project (.kicad_sch + .kicad_pcb + parts.lock.json),
    #     verifying hashes, nets[].total_cap_uf (excluding DNP), and derived.{power_path_nets,
    #     series_bridges, diff_chains, analog_blocks, plane_layers} + invalid project fail-closed
    def c46():
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="eval_v7a_c46_") as td:
            tmp = Path(td)
            proj = tmp / "synth_ir_proj"
            proj.mkdir()

            synth_sch = (
                '(kicad_sch (version 20231120) (uuid "00000000-0000-0000-0000-000000000046")\n'
                '  (symbol (lib_id "Regulator_Switching:GEN_BUCK") (at 50 50 0) (unit 1)\n'
                '    (property "Reference" "U1") (property "Value" "BUCK_REG") (property "MPN" "GEN-BUCK-3V3")\n'
                '  )\n'
                '  (symbol (lib_id "Device:R_Shunt") (at 30 50 0) (unit 1)\n'
                '    (property "Reference" "R1") (property "Value" "10mR") (property "MPN" "GEN-SHUNT-10MR")\n'
                '  )\n'
                '  (symbol (lib_id "Device:C") (at 70 50 0) (unit 1)\n'
                '    (property "Reference" "C1") (property "Value" "10uF")\n'
                '  )\n'
                ')\n'
            )
            synth_pcb = (
                '(kicad_pcb (version 20241229) (generator "synthetic")\n'
                '  (general (thickness 1.6))\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
                '  (setup (stackup\n'
                '    (layer "F.Cu" (type "copper") (thickness 0.035))\n'
                '    (layer "In1.Cu" (type "copper") (thickness 0.035))\n'
                '    (layer "In2.Cu" (type "copper") (thickness 0.035))\n'
                '    (layer "B.Cu" (type "copper") (thickness 0.035))\n'
                '  ))\n'
                '  (net 0 "") (net 1 "GND") (net 2 "VIN_24V") (net 3 "VBUS_SENSE") (net 4 "VOUT_3V3")\n'
                '  (net 5 "BUS_DP") (net 6 "BUS_DM") (net 7 "AIN_SENSE")\n'
                '  (gr_rect (start 0 0) (end 60 40) (layer "Edge.Cuts"))\n'
                '  (footprint "Connector:Conn_01x02" (layer "F.Cu") (at 5 10 0) (locked)\n'
                '    (property "Reference" "J1") (property "Value" "PWR_IN")\n'
                '    (pad "1" thru_hole rect (at 0 -1.27 0) (size 1.6 1.6) (drill 0.9) (layers "*.Cu") (net 2 "VIN_24V"))\n'
                '    (pad "2" thru_hole circle (at 0 1.27 0) (size 1.6 1.6) (drill 0.9) (layers "*.Cu") (net 1 "GND"))\n'
                '  )\n'
                '  (footprint "Resistor_SMD:R_Shunt_2512" (layer "F.Cu") (at 15 10 0)\n'
                '    (property "Reference" "R1") (property "Value" "10mR")\n'
                '    (pad "1" smd rect (at -2.8 0 0) (size 1.2 3.0) (layers "F.Cu") (net 2 "VIN_24V"))\n'
                '    (pad "2" smd rect (at 2.8 0 0) (size 1.2 3.0) (layers "F.Cu") (net 3 "VBUS_SENSE"))\n'
                '  )\n'
                '  (footprint "Package_SO:SOIC-8" (layer "F.Cu") (at 25 10 0)\n'
                '    (property "Reference" "U1") (property "Value" "BUCK_REG")\n'
                '    (pad "1" smd rect (at -2 -1 0) (size 1.0 0.6) (layers "F.Cu") (net 3 "VBUS_SENSE"))\n'
                '    (pad "2" smd rect (at 2 -1 0) (size 1.0 0.6) (layers "F.Cu") (net 4 "VOUT_3V3"))\n'
                '    (pad "3" smd rect (at 0 1 0) (size 1.0 0.6) (layers "F.Cu") (net 1 "GND"))\n'
                '  )\n'
                '  (footprint "Capacitor_SMD:C_0603" (layer "F.Cu") (at 30 10 0)\n'
                '    (property "Reference" "C1") (property "Value" "10uF")\n'
                '    (pad "1" smd rect (at -0.8 0 0) (size 0.8 0.9) (layers "F.Cu") (net 4 "VOUT_3V3"))\n'
                '    (pad "2" smd rect (at 0.8 0 0) (size 0.8 0.9) (layers "F.Cu") (net 1 "GND"))\n'
                '  )\n'
                '  (footprint "Capacitor_SMD:C_0603" (layer "F.Cu") (at 32 10 0)\n'
                '    (property "Reference" "C2") (property "Value" "100nF")\n'
                '    (pad "1" smd rect (at -0.8 0 0) (size 0.8 0.9) (layers "F.Cu") (net 4 "VOUT_3V3"))\n'
                '    (pad "2" smd rect (at 0.8 0 0) (size 0.8 0.9) (layers "F.Cu") (net 1 "GND"))\n'
                '  )\n'
                '  (footprint "Capacitor_SMD:C_0603" (layer "F.Cu") (at 34 10 0)\n'
                '    (attr dnp)\n'
                '    (property "Reference" "C3") (property "Value" "47uF")\n'
                '    (pad "1" smd rect (at -0.8 0 0) (size 0.8 0.9) (layers "F.Cu") (net 4 "VOUT_3V3"))\n'
                '    (pad "2" smd rect (at 0.8 0 0) (size 0.8 0.9) (layers "F.Cu") (net 1 "GND"))\n'
                '  )\n'
                '  (footprint "Connector:Data_Conn" (layer "F.Cu") (at 5 30 0)\n'
                '    (property "Reference" "J2") (property "Value" "DATA_CONN")\n'
                '    (pad "1" smd rect (at 0 -0.5 0) (size 0.8 0.5) (layers "F.Cu") (net 5 "BUS_DP"))\n'
                '    (pad "2" smd rect (at 0 0.5 0) (size 0.8 0.5) (layers "F.Cu") (net 6 "BUS_DM"))\n'
                '  )\n'
                '  (footprint "Package_SOT:SOT-23-6" (layer "F.Cu") (at 12 30 0)\n'
                '    (property "Reference" "D1") (property "Value" "TVS_ESD")\n'
                '    (pad "1" smd rect (at 0 -0.5 0) (size 0.6 0.4) (layers "F.Cu") (net 5 "BUS_DP"))\n'
                '    (pad "2" smd rect (at 0 0.5 0) (size 0.6 0.4) (layers "F.Cu") (net 6 "BUS_DM"))\n'
                '  )\n'
                '  (footprint "Package_QFP:LQFP-32" (layer "F.Cu") (at 28 30 0)\n'
                '    (property "Reference" "U2") (property "Value" "CTRL_IC")\n'
                '    (pad "1" smd rect (at -4 -0.5 0) (size 0.8 0.4) (layers "F.Cu") (net 5 "BUS_DP"))\n'
                '    (pad "2" smd rect (at -4 0.5 0) (size 0.8 0.4) (layers "F.Cu") (net 6 "BUS_DM"))\n'
                '  )\n'
                '  (footprint "Package_SO:SOIC-8" (layer "F.Cu") (at 42 20 0)\n'
                '    (property "Reference" "U3") (property "Value" "OPAMP_TIA")\n'
                '    (pad "1" smd rect (at -2 0 0) (size 0.8 0.5) (layers "F.Cu") (net 7 "AIN_SENSE"))\n'
                '    (pad "2" smd rect (at 2 0 0) (size 0.8 0.5) (layers "F.Cu") (net 1 "GND"))\n'
                '  )\n'
                '  (footprint "Package_SO:SOIC-8" (layer "F.Cu") (at 50 20 0)\n'
                '    (property "Reference" "U4") (property "Value" "ADC_16B")\n'
                '    (pad "1" smd rect (at -2 0 0) (size 0.8 0.5) (layers "F.Cu") (net 7 "AIN_SENSE"))\n'
                '    (pad "2" smd rect (at 2 0 0) (size 0.8 0.5) (layers "F.Cu") (net 1 "GND"))\n'
                '  )\n'
                '  (zone (net 1) (net_name "GND") (layer "In1.Cu")\n'
                '    (polygon (pts (xy 1 1) (xy 59 1) (xy 59 39) (xy 1 39)))\n'
                '  )\n'
                ')\n'
            )
            (proj / "board.kicad_sch").write_text(synth_sch, encoding="utf-8")
            (proj / "board.kicad_pcb").write_text(synth_pcb, encoding="utf-8")
            (proj / "parts.lock.json").write_text(
                json.dumps({"parts": [{"ref": "U1", "mpn": "GEN-BUCK-3V3", "category": "regulator"}]}),
                encoding="utf-8",
            )

            # Positive 1: first build
            rc_b1, out_b1, err_b1, _ = _run(
                [py, str(pcbx_bin), "ir", "build", "--project-dir", str(proj), "--json"], env=pcbx_env
            )
            j_b1, sent_b1 = _parse_pcbx_output(out_b1, err_b1)
            ir_path = proj / "verify" / "design.ir.json"
            ir_data = json.loads(ir_path.read_text(encoding="utf-8")) if ir_path.is_file() else {}
            hashes = ir_data.get("hashes") or {}
            nets_by_name = {n["name"]: n for n in (ir_data.get("nets") or [])}
            derived = ir_data.get("derived") or {}

            hashes_ok = all(
                isinstance(hashes.get(k), str) and len(hashes[k]) == 64
                for k in ("ir", "pcb", "sch", "lock", "tool")
            )
            cap_ok = abs(float((nets_by_name.get("VOUT_3V3") or {}).get("total_cap_uf", -1.0)) - 10.1) < 1e-5
            derived_ok = (
                "VIN_24V" in (derived.get("power_path_nets") or [])
                and "VBUS_SENSE" in (derived.get("power_path_nets") or [])
                and any(
                    sb.get("ref") == "R1" and abs(float(sb.get("resistance_ohm") or 0.0) - 0.01) < 1e-6
                    for sb in (derived.get("series_bridges") or [])
                )
                and len(derived.get("diff_chains") or []) == 1
                and [n.get("ref") for n in derived["diff_chains"][0].get("order", [])] == ["J2", "D1", "U2"]
                and len(derived.get("analog_blocks") or []) == 1
                and set(derived["analog_blocks"][0].get("refs", [])) == {"U3", "U4"}
                and any(
                    pl.get("layer") == "In1.Cu" and pl.get("dominant_net") == "GND"
                    for pl in (derived.get("plane_layers") or [])
                )
            )

            # Positive 2: incremental cache hit + invalidation on PCB edit
            rc_b2, out_b2, err_b2, _ = _run(
                [py, str(pcbx_bin), "ir", "build", "--project-dir", str(proj), "--json"], env=pcbx_env
            )
            j_b2, _ = _parse_pcbx_output(out_b2, err_b2)
            cache_hit_ok = rc_b2 == 0 and (j_b2.get("summary") or {}).get("cache_hit") is True

            (proj / "board.kicad_pcb").write_text(synth_pcb.replace('"100nF"', '"220nF"'), encoding="utf-8")
            rc_b3, out_b3, err_b3, _ = _run(
                [py, str(pcbx_bin), "ir", "build", "--project-dir", str(proj), "--json"], env=pcbx_env
            )
            j_b3, _ = _parse_pcbx_output(out_b3, err_b3)
            ir_data3 = json.loads(ir_path.read_text(encoding="utf-8"))
            nets3 = {n["name"]: n for n in (ir_data3.get("nets") or [])}
            inval_ok = (
                rc_b3 == 0
                and (j_b3.get("summary") or {}).get("cache_hit") is False
                and ir_data3["hashes"]["ir"] != hashes["ir"]
                and abs(float(nets3["VOUT_3V3"]["total_cap_uf"]) - 10.22) < 1e-5
            )

            # Negative 1: nonexistent project dir -> exit 4 VALIDATION_INCOMPLETE
            rc_neg_dir, out_neg_dir, err_neg_dir, _ = _run(
                [py, str(pcbx_bin), "ir", "build", "--project-dir", str(tmp / "does_not_exist"), "--json"], env=pcbx_env
            )
            j_nd, _ = _parse_pcbx_output(out_neg_dir, err_neg_dir)
            neg_dir_ok = (
                rc_neg_dir == 4
                and any(f.get("code") == "VALIDATION_INCOMPLETE" for f in (j_nd.get("findings") or []))
            )

            # Negative 2: corrupt PCB root -> exit 4 VALIDATION_INCOMPLETE
            bad_proj = tmp / "bad_pcb_proj"
            bad_proj.mkdir()
            (bad_proj / "board.kicad_pcb").write_text("(not_a_kicad_pcb 123)\n", encoding="utf-8")
            rc_neg_pcb, out_neg_pcb, err_neg_pcb, _ = _run(
                [py, str(pcbx_bin), "ir", "build", "--project-dir", str(bad_proj), "--json"], env=pcbx_env
            )
            j_np, _ = _parse_pcbx_output(out_neg_pcb, err_neg_pcb)
            neg_pcb_ok = (
                rc_neg_pcb == 4
                and any(f.get("code") == "VALIDATION_INCOMPLETE" for f in (j_np.get("findings") or []))
            )

        ok = (
            rc_b1 == 0
            and "PCBX_RESULT " in sent_b1
            and hashes_ok
            and cap_ok
            and derived_ok
            and cache_hit_ok
            and inval_ok
            and neg_dir_ok
            and neg_pcb_ok
        )
        return _case(
            "46_v7a_design_ir_build_and_derived_power_analog_diff",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "build_rc": rc_b1,
                "hashes_ok": hashes_ok,
                "total_cap_uf_ok": cap_ok,
                "derived_views_ok": derived_ok,
                "cache_hit_ok": cache_hit_ok,
                "cache_invalidation_ok": inval_ok,
                "missing_dir_rc": rc_neg_dir,
                "corrupt_pcb_rc": rc_neg_pcb,
            },
        )
    run_isolated("46_v7a_design_ir_build_and_derived_power_analog_diff", c46)

    # 47. ledger: ledger.py --self-test, pcbx archive into tools/archive/, content-addressed
    #     .pcbx/scripts/<sha256>.py via pcbx py, STREAK detection, PROVENANCE_GAP detection
    def c47():
        t0 = time.monotonic()
        s_ledger = pcbkit_dir / "ledger.py"
        rc_st, out_st, _, _ = _run([py, str(s_ledger), "--self-test"])
        j_st = json.loads(out_st) if out_st.strip().startswith("{") else {}
        st_ok = rc_st == 0 and j_st.get("self_test") == "PASS"

        with tempfile.TemporaryDirectory(prefix="eval_v7a_c47_") as td:
            tmp = Path(td)
            proj = tmp / "ledger_proj"
            proj.mkdir()
            pcb = proj / "board.kicad_pcb"
            pcb.write_text('(kicad_pcb (version 20241229) (general (thickness 1.6)))\n', encoding="utf-8")
            obsolete = proj / "obsolete_script.txt"
            obsolete.write_text("superseded notes\n", encoding="utf-8")

            # Ephemeral script outside project -> pcbx py must store content-addressed backup in .pcbx/scripts/<sha256>.py
            eph_script = tmp / "ephemeral_helper.py"
            eph_script.write_text("print('ephemeral ok')\n", encoding="utf-8")
            eph_sha = _sha256(eph_script)

            rc_py, out_py, err_py, _ = _run(
                [py, str(pcbx_bin), "py", "--project-dir", str(proj), str(eph_script)], env=pcbx_env
            )
            _, sent_py = _parse_pcbx_output(out_py, err_py)
            backup_file = proj / ".pcbx" / "scripts" / f"{eph_sha}.py"
            py_ok = (
                rc_py == 0
                and backup_file.is_file()
                and _sha256(backup_file) == eph_sha
                and "PCBX_RESULT verb=py status=PASS exit=0" in sent_py
            )

            # Safe archive into tools/archive/<UTC_TS>/ (zero rm; pure JSON stdout, canonical PASS sentinel on stderr)
            rc_arc, out_arc, err_arc, _ = _run(
                [py, str(pcbx_bin), "archive", "obsolete_script.txt", "--project-dir", str(proj), "--reason", "superseded"],
                env=pcbx_env,
            )
            j_arc, sent_arc = _parse_pcbx_output(out_arc, err_arc)
            moved_list = j_arc.get("moved") or []
            arc_dest = Path(moved_list[0]["to"]) if moved_list else None
            arc_stdout_pure = bool(out_arc.strip()) and "PCBX_RESULT " not in out_arc and isinstance(json.loads(out_arc), dict)
            arc_ok = (
                rc_arc == 0
                and arc_stdout_pure
                and j_arc.get("status") == "OK"
                and not obsolete.exists()
                and arc_dest is not None
                and arc_dest.is_file()
                and "tools/archive/" in str(arc_dest).replace("\\", "/")
                and "PCBX_RESULT verb=archive status=PASS exit=0" in sent_arc
                and sent_arc in err_arc
            )

            # Negative archive on missing path -> exit 4
            rc_arc_miss, out_arc_miss, err_arc_miss, _ = _run(
                [py, str(pcbx_bin), "archive", "does_not_exist.txt", "--project-dir", str(proj)], env=pcbx_env
            )
            j_arc_m, _ = _parse_pcbx_output(out_arc_miss, err_arc_miss)
            arc_miss_ok = rc_arc_miss == 4 and j_arc_m.get("status") == "PARTIAL_MISSING"

            # Negative archive P0: reject ../outside escape AND protected .pcbx directory (exit 5 UNSOUND_TAMPER)
            outside_file = tmp / "outside_secret.txt"
            outside_file.write_text("do not move outside project\n", encoding="utf-8")
            rc_arc_out, out_arc_out, err_arc_out, _ = _run(
                [py, str(pcbx_bin), "archive", "../outside_secret.txt", "--project-dir", str(proj)], env=pcbx_env
            )
            j_arc_out, sent_arc_out = _parse_pcbx_output(out_arc_out, err_arc_out)
            rc_arc_pcbx, out_arc_pcbx, err_arc_pcbx, _ = _run(
                [py, str(pcbx_bin), "archive", ".pcbx", "--project-dir", str(proj)], env=pcbx_env
            )
            j_arc_pcbx, sent_arc_pcbx = _parse_pcbx_output(out_arc_pcbx, err_arc_pcbx)
            arc_guard_ok = (
                rc_arc_out == 5
                and j_arc_out.get("status") == "UNSOUND_TAMPER"
                and outside_file.is_file()
                and "status=UNSOUND_TAMPER exit=5" in sent_arc_out
                and rc_arc_pcbx == 5
                and j_arc_pcbx.get("status") == "UNSOUND_TAMPER"
                and (proj / ".pcbx" / "ledger.jsonl").is_file()
                and "status=UNSOUND_TAMPER exit=5" in sent_arc_pcbx
            )

            # Positive provenance verify (clean chain & accounted PCB)
            rc_vok, out_vok, _, _ = _run([py, str(s_ledger), "--verify", str(proj), "--pcb", str(pcb)])
            j_vok = json.loads(out_vok) if out_vok.strip().startswith("{") else {}
            verify_ok = (
                rc_vok == 0
                and j_vok.get("status") == "OK"
                and j_vok.get("chain_valid") is True
                and j_vok.get("continuity_valid") is True
                and j_vok.get("pcb_accounted") is True
            )

            # Negative: STREAK (3 identical failures) detection
            streak_code = (
                "import json, sys\n"
                f"sys.path.insert(0, {str(core_dir)!r})\n"
                "from pcbkit import ledger\n"
                f"pdir = {str(proj)!r}\n"
                "ledger.append_entry(pdir, 'check-dc-ir', exit_code=3, failure_fingerprint='fp_same_drop')\n"
                "ledger.append_entry(pdir, 'check-dc-ir', exit_code=3, failure_fingerprint='fp_same_drop')\n"
                "res = ledger.check_streak_and_threshold_fit(pdir, 'check-dc-ir', 'fp_same_drop')\n"
                "print(json.dumps(res))\n"
            )
            rc_str, out_str, _, _ = _run([py, "-c", streak_code])
            j_str = json.loads(out_str) if out_str.strip().startswith("{") else {}
            streak_ok = (
                rc_str == 0
                and j_str.get("streak_triggered") is True
                and j_str.get("streak_count") == 3
                and any(f.get("code") == "STREAK" for f in (j_str.get("findings") or []))
            )

            # Negative: PROVENANCE_GAP on out-of-band PCB mutation -> exit 5
            pcb.write_text('(kicad_pcb (version 20241229) (general (thickness 2.0)))\n', encoding="utf-8")
            rc_gap, out_gap, _, _ = _run([py, str(s_ledger), "--verify", str(proj), "--pcb", str(pcb)])
            j_gap = json.loads(out_gap) if out_gap.strip().startswith("{") else {}
            gap_ok = (
                rc_gap == 5
                and j_gap.get("status") == "PROVENANCE_GAP"
                and j_gap.get("pcb_accounted") is False
                and any(f.get("code") == "PROVENANCE_GAP" for f in (j_gap.get("findings") or []))
            )

            # Negative P0: Provenance laundering blocked! Running a clean pcbx command after an
            # out-of-band edit records pre.pcb != prev_post.pcb -> MUST STILL fail PROVENANCE_GAP (exit 5)!
            rc_launder_run, _, _, _ = _run(
                [py, str(pcbx_bin), "py", "--project-dir", str(proj), str(eph_script)], env=pcbx_env
            )
            rc_launder, out_launder, _, _ = _run([py, str(s_ledger), "--verify", str(proj), "--pcb", str(pcb)])
            j_launder = json.loads(out_launder) if out_launder.strip().startswith("{") else {}
            launder_ok = (
                rc_launder_run == 0
                and rc_launder == 5
                and j_launder.get("status") == "PROVENANCE_GAP"
                and j_launder.get("chain_valid") is True
                and j_launder.get("continuity_valid") is False
                and any(
                    f.get("code") == "PROVENANCE_GAP"
                    and (f.get("witness") or {}).get("reason") == "pcb_continuity_gap"
                    for f in (j_launder.get("findings") or [])
                )
            )

            # Negative: PROVENANCE_GAP on tampered ledger hash chain -> exit 5
            lp = proj / ".pcbx" / "ledger.jsonl"
            lines = lp.read_text(encoding="utf-8").splitlines()
            e0 = json.loads(lines[0])
            e0["exit"] = 99
            lines[0] = json.dumps(e0)
            lp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            rc_tam, out_tam, _, _ = _run([py, str(s_ledger), "--verify", str(proj)])
            j_tam = json.loads(out_tam) if out_tam.strip().startswith("{") else {}
            tamper_ok = (
                rc_tam == 5
                and j_tam.get("chain_valid") is False
                and any(f.get("code") == "PROVENANCE_GAP" for f in (j_tam.get("findings") or []))
            )

        ok = st_ok and py_ok and arc_ok and arc_miss_ok and arc_guard_ok and verify_ok and streak_ok and gap_ok and launder_ok and tamper_ok
        return _case(
            "47_v7a_ledger_hash_chain_archive_and_provenance_gap",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "self_test_ok": st_ok,
                "script_backup_ok": py_ok,
                "archive_ok": arc_ok,
                "archive_missing_rc": rc_arc_miss,
                "archive_guard_outside_rc": rc_arc_out,
                "archive_guard_pcbx_rc": rc_arc_pcbx,
                "verify_clean_rc": rc_vok,
                "streak_ok": streak_ok,
                "provenance_gap_rc": rc_gap,
                "provenance_launder_blocked_rc": rc_launder,
                "provenance_launder_ok": launder_ok,
                "hash_tamper_rc": rc_tam,
            },
        )
    run_isolated("47_v7a_ledger_hash_chain_archive_and_provenance_gap", c47)

    # 48. kicad_cache: kicad_cache.py --self-test + pcbx lib variants, show-symbol, diff-symbol
    #     on synthetic .kicad_sym libraries (including (extends ...) and alternates)
    def c48():
        t0 = time.monotonic()
        s_kcache = pcbkit_dir / "kicad_cache.py"
        rc_st, out_st, _, _ = _run([py, str(s_kcache), "--self-test"])
        j_st = json.loads(out_st) if out_st.strip().startswith("{") else {}
        st_ok = rc_st == 0 and j_st.get("self_test") == "PASS"

        with tempfile.TemporaryDirectory(prefix="eval_v7a_c48_") as td:
            tmp = Path(td)
            sym_dir = tmp / "share" / "symbols"
            sym_dir.mkdir(parents=True)
            synth_lib = (
                '(kicad_symbol_lib (version 20241209) (generator "synthetic")\n'
                '  (symbol "GEN_CTRL_40x"\n'
                '    (property "Reference" "U")\n'
                '    (property "Value" "GEN_CTRL_40x")\n'
                '    (property "Footprint" "Package_DFN_QFN:QFN-16_4x4mm")\n'
                '    (property "Description" "Generic synthetic 4-pin controller")\n'
                '    (symbol "GEN_CTRL_40x_1_1"\n'
                '      (pin power_in line (at -5.08 2.54 0) (length 2.54) (name "VDD") (number "1"))\n'
                '      (pin power_in line (at -5.08 -2.54 0) (length 2.54) (name "GND") (number "2"))\n'
                '      (pin bidirectional line (at 5.08 2.54 180) (length 2.54) (name "PA0") (number "3")\n'
                '        (alternate "SPI_SCK" output line)\n'
                '        (alternate "ADC_IN0" input line)\n'
                '      )\n'
                '      (pin bidirectional line (at 5.08 -2.54 180) (length 2.54) (name "PA1") (number "4")\n'
                '        (alternate "UART_TX" output line)\n'
                '      )\n'
                '    )\n'
                '  )\n'
                '  (symbol "GEN_CTRL_40A" (extends "GEN_CTRL_40x")\n'
                '    (property "Value" "GEN_CTRL_40A")\n'
                '    (property "Description" "Variant A extending GEN_CTRL_40x")\n'
                '  )\n'
                ')\n'
            )
            (sym_dir / "SynthLib.kicad_sym").write_text(synth_lib, encoding="utf-8")
            db_path = tmp / "symbols_index.sqlite"

            idx_code = (
                "import json, sys\n"
                f"sys.path.insert(0, {str(core_dir)!r})\n"
                "from pcbkit import kicad_cache\n"
                f"res = kicad_cache.build_index({str(tmp / 'share')!r}, db_path={str(db_path)!r}, force=True)\n"
                "print(json.dumps(res))\n"
            )
            rc_idx, out_idx, _, _ = _run([py, "-c", idx_code])
            j_idx = json.loads(out_idx) if out_idx.strip().startswith("{") else {}
            idx_ok = rc_idx == 0 and j_idx.get("symbol_count") == 2 and db_path.is_file()

            # Positive 1: pcbx lib variants (exact + wildcard match)
            rc_var, out_var, err_var, _ = _run(
                [py, str(pcbx_bin), "lib", "variants", "GEN_CTRL_40A", "--db", str(db_path), "--json"], env=pcbx_env
            )
            j_var, sent_var = _parse_pcbx_output(out_var, err_var)
            var_syms = {m.get("lib_symbol") for m in (j_var.get("matches") or [])}
            var_ok = (
                rc_var == 0
                and {"SynthLib:GEN_CTRL_40A", "SynthLib:GEN_CTRL_40x"}.issubset(var_syms)
                and "PCBX_RESULT verb=lib-variants status=PASS exit=0" in sent_var
            )

            # Positive 2: pcbx lib show-symbol resolves (extends "GEN_CTRL_40x") + alternates
            rc_sh, out_sh, err_sh, _ = _run(
                [py, str(pcbx_bin), "lib", "show-symbol", "SynthLib:GEN_CTRL_40A", "--db", str(db_path), "--json"],
                env=pcbx_env,
            )
            j_sh, sent_sh = _parse_pcbx_output(out_sh, err_sh)
            pin3 = next((p for p in (j_sh.get("pins") or []) if p.get("num") == "3"), {})
            show_ok = (
                rc_sh == 0
                and j_sh.get("pin_count") == 4
                and "SPI_SCK(output)" in (pin3.get("alternates") or [])
                and "ADC_IN0(input)" in (pin3.get("alternates") or [])
                and len(str(j_sh.get("table", "")).splitlines()) <= 60
                and "PCBX_RESULT verb=lib-show-symbol status=PASS exit=0" in sent_sh
            )

            # Positive 3: pcbx lib diff-symbol identical -> exit 0
            local_ok = tmp / "local_ok.kicad_sym"
            local_ok.write_text(synth_lib, encoding="utf-8")
            rc_dok, out_dok, err_dok, _ = _run(
                [py, str(pcbx_bin), "lib", "diff-symbol", str(local_ok), "GEN_CTRL_40x", "--ref", "SynthLib:GEN_CTRL_40x", "--db", str(db_path)],
                env=pcbx_env,
            )
            j_dok, sent_dok = _parse_pcbx_output(out_dok, err_dok)
            diff_pos_ok = rc_dok == 0 and j_dok.get("identical") is True and "exit=0" in sent_dok

            # Negative 1: pcbx lib diff-symbol mutated pin name -> exit 3 DESIGN_VIOLATION
            local_bad = tmp / "local_bad.kicad_sym"
            local_bad.write_text(synth_lib.replace('(name "VDD")', '(name "VREF_MUT")'), encoding="utf-8")
            rc_dbad, out_dbad, err_dbad, _ = _run(
                [py, str(pcbx_bin), "lib", "diff-symbol", str(local_bad), "GEN_CTRL_40x", "--ref", "SynthLib:GEN_CTRL_40x", "--db", str(db_path)],
                env=pcbx_env,
            )
            j_dbad, sent_dbad = _parse_pcbx_output(out_dbad, err_dbad)
            diff_neg_ok = (
                rc_dbad == 3
                and j_dbad.get("identical") is False
                and any(c.get("pin") == "1" for c in (j_dbad.get("changed_pins") or []))
                and "status=DESIGN_VIOLATION exit=3" in sent_dbad
            )

            # Negative 2: show-symbol missing symbol -> exit 4 VALIDATION_INCOMPLETE
            rc_miss, out_miss, err_miss, _ = _run(
                [py, str(pcbx_bin), "lib", "show-symbol", "SynthLib:NO_SUCH_SYM", "--db", str(db_path)],
                env=pcbx_env,
            )
            j_miss, _ = _parse_pcbx_output(out_miss, err_miss)
            miss_ok = (
                rc_miss == 4
                and any(f.get("code") == "VALIDATION_INCOMPLETE" for f in (j_miss.get("findings") or []))
            )

        ok = st_ok and idx_ok and var_ok and show_ok and diff_pos_ok and diff_neg_ok and miss_ok
        return _case(
            "48_v7a_kicad_cache_sqlite_variants_and_symbol_diff",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "self_test_ok": st_ok,
                "index_ok": idx_ok,
                "variants_ok": var_ok,
                "show_symbol_extends_ok": show_ok,
                "diff_identical_rc": rc_dok,
                "diff_mutated_rc": rc_dbad,
                "missing_symbol_rc": rc_miss,
            },
        )
    run_isolated("48_v7a_kicad_cache_sqlite_variants_and_symbol_diff", c48)

    # 49. adapters/kicad_edit_safe.py: --self-test (pure-stdlib mock mode AND kicad10-python if available)
    #     and pcbx edit --ops atomic rollback safety (never mutates .kicad_pro)
    def c49():
        t0 = time.monotonic()
        s_edit = adapters_dir / "kicad_edit_safe.py"

        # Positive 1: pure-stdlib mock mode --self-test
        rc_mock, out_mock, _, _ = _run([py, str(s_edit), "--self-test"])
        j_mock = json.loads(out_mock) if out_mock.strip().startswith("{") else {}
        mock_ok = rc_mock == 0 and j_mock.get("self_test") == "PASS" and j_mock.get("mode") == "mock_stdlib"

        # Resolve kicad10-python / kicad-python
        kicad_py = next(
            (
                c for c in (
                    os.environ.get("PCB_KICAD_PYTHON"),
                    shutil.which("kicad10-python"),
                    shutil.which("kicad-python"),
                    str(Path.home() / ".local" / "bin" / "kicad10-python"),
                )
                if c and Path(c).is_file() and os.access(c, os.X_OK)
            ),
            None,
        )

        swig_st_ok = True
        swig_mode = "unavailable"
        edit_pos_ok = True
        edit_dry_ok = True
        edit_rollback_ok = True
        no_pcbnew_rc = -1

        with tempfile.TemporaryDirectory(prefix="eval_v7a_c49_") as td:
            tmp = Path(td)
            pcb = tmp / "board.kicad_pcb"
            pro = tmp / "board.kicad_pro"
            pcb.write_text(
                '(kicad_pcb (version 20241229) (generator "synthetic")\n'
                '  (general (thickness 1.6))\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (37 "F.SilkS" user "F.Silkscreen") (44 "Edge.Cuts" user))\n'
                '  (net 0 "") (net 1 "VCC") (net 2 "GND")\n'
                '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 15 15)\n'
                '    (property "Reference" "R1" (at 0 -2 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
                '    (property "Value" "10k" (at 0 2 0) (layer "F.Fab") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
                '    (pad "1" smd rect (at -0.8 0) (size 0.8 0.9) (layers "F.Cu") (net 1 "VCC"))\n'
                '    (pad "2" smd rect (at 0.8 0) (size 0.8 0.9) (layers "F.Cu") (net 2 "GND"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            pro.write_text('{"untouched": true}\n', encoding="utf-8")
            pro_before = pro.read_bytes()

            valid_ops = tmp / "valid_ops.json"
            valid_ops.write_text(
                json.dumps({
                    "ops": [
                        {"op": "move_fp", "ref": "R1", "x_mm": 20.0, "y_mm": 18.0},
                        {"op": "rotate_fp", "ref": "R1", "rot_deg": 90.0},
                        {"op": "lock", "refs": ["R1"], "locked": True},
                        {"op": "add_via", "x_mm": 10.0, "y_mm": 10.0, "drill_mm": 0.3, "size_mm": 0.6, "net": "VCC"},
                        {"op": "set_font", "height_mm": 1.1, "stroke_mm": 0.16, "face": "F"},
                    ]
                }),
                encoding="utf-8",
            )
            bad_ops = tmp / "bad_ops.json"
            bad_ops.write_text(
                json.dumps({
                    "ops": [
                        {"op": "move_fp", "ref": "R1", "x_mm": 28.0, "y_mm": 22.0},
                        {"op": "move_fp", "ref": "U_DOES_NOT_EXIST", "x_mm": 5.0, "y_mm": 5.0},
                    ]
                }),
                encoding="utf-8",
            )

            # Negative: running adapters/kicad_edit_safe.py --pcb --ops without pcbnew -> exit 1 TOOL_MISSING
            rc_npn, out_npn, _, _ = _run([py, str(s_edit), "--pcb", str(pcb), "--ops", str(valid_ops)])
            no_pcbnew_rc = rc_npn
            j_npn = json.loads(out_npn) if out_npn.strip().startswith("{") else {}
            no_pcbnew_ok = rc_npn == 1 and j_npn.get("status") == "TOOL_MISSING"

            if kicad_py:
                # Positive 2: kicad10-python --self-test (real pcbnew mode)
                rc_kw, out_kw, _, _ = _run([kicad_py, str(s_edit), "--self-test"])
                j_kw = json.loads(out_kw) if out_kw.strip().startswith("{") else {}
                swig_mode = str(j_kw.get("mode", "unknown"))
                swig_st_ok = rc_kw == 0 and j_kw.get("self_test") == "PASS" and swig_mode == "pcbnew"

                # Positive 3: pcbx edit --dry-run does not modify PCB on disk
                pcb_sha_0 = _sha256(pcb)
                rc_dry, out_dry, err_dry, _ = _run(
                    [py, str(pcbx_bin), "edit", "--pcb", str(pcb), "--ops", str(valid_ops), "--project-dir", str(tmp), "--dry-run"],
                    env=pcbx_env,
                )
                j_dry, sent_dry = _parse_pcbx_output(out_dry, err_dry)
                edit_dry_ok = (
                    rc_dry == 0
                    and j_dry.get("dry_run") is True
                    and j_dry.get("op_count") == 5
                    and _sha256(pcb) == pcb_sha_0
                    and "PCBX_RESULT verb=edit status=PASS exit=0" in sent_dry
                )

                # Positive 4: pcbx edit applies ops atomically without mutating .kicad_pro
                rc_ed, out_ed, err_ed, _ = _run(
                    [py, str(pcbx_bin), "edit", "--pcb", str(pcb), "--ops", str(valid_ops), "--project-dir", str(tmp)],
                    env=pcbx_env,
                )
                j_ed, sent_ed = _parse_pcbx_output(out_ed, err_ed)
                pcb_sha_1 = _sha256(pcb)
                edit_pos_ok = (
                    rc_ed == 0
                    and j_ed.get("status") == "PASS"
                    and j_ed.get("op_count") == 5
                    and pcb_sha_1 != pcb_sha_0
                    and pro.read_bytes() == pro_before
                    and "PCBX_RESULT verb=edit status=PASS exit=0" in sent_ed
                )

                # Negative: failing second op leaves PCB byte-identical (atomic rollback safety!)
                pcb_before_bad = pcb.read_bytes()
                rc_bad, _, _, _ = _run(
                    [py, str(pcbx_bin), "edit", "--pcb", str(pcb), "--ops", str(bad_ops), "--project-dir", str(tmp)],
                    env=pcbx_env,
                )
                stray_tmps = list(tmp.glob(".*.kicad_pcb"))
                edit_rollback_ok = (
                    rc_bad != 0
                    and pcb.read_bytes() == pcb_before_bad
                    and pro.read_bytes() == pro_before
                    and len(stray_tmps) == 0
                )

        ok = mock_ok and no_pcbnew_ok and swig_st_ok and edit_dry_ok and edit_pos_ok and edit_rollback_ok
        return _case(
            "49_v7a_pcb_edit_safe_swig_and_atomic_ops",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "mock_self_test_ok": mock_ok,
                "no_pcbnew_rc": no_pcbnew_rc,
                "kicad_python_found": bool(kicad_py),
                "swig_self_test_mode": swig_mode,
                "swig_self_test_ok": swig_st_ok,
                "edit_dry_run_ok": edit_dry_ok,
                "edit_atomic_apply_ok": edit_pos_ok,
                "edit_atomic_rollback_ok": edit_rollback_ok,
            },
        )
    run_isolated("49_v7a_pcb_edit_safe_swig_and_atomic_ops", c49)

    # 50. fetch_datasheet.py --self-test & direct CLI (local ThreadingHTTPServer: valid %PDF-1.7,
    #     stalled server killed within timeout + 2s, HTML 403 fake PDF -> NOT_A_VALID_PDF,
    #     3-strike FETCH_BUDGET_EXHAUSTED with blocking_scope="part" & continue=True)
    def c50():
        t0 = time.monotonic()
        rc_st, out_st, _, _ = _run([py, str(s_fetch), "--self-test"])
        j_st = json.loads(out_st) if out_st.strip().startswith("{") else {}
        st_ok = (
            rc_st == 0
            and j_st.get("self_test") == "PASS"
            and j_st.get("valid_pdf_case_ok") is True
            and j_st.get("stall_timeout_case_ok") is True
            and float(j_st.get("stall_elapsed_s", 99.0)) <= 3.5
            and j_st.get("html_403_rejected_case_ok") is True
            and j_st.get("fallback_mirror_case_ok") is True
            and j_st.get("retry_budget_exhausted_case_ok") is True
        )

        # Direct CLI verification against local ThreadingHTTPServer
        stop_stall = threading.Event()
        valid_pdf = (
            b"%PDF-1.7\n1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
            b"2 0 obj\n<< /Type /Pages /Kids [] /Count 0 >>\nendobj\n%%EOF\n"
        )
        fake_html = b"<!DOCTYPE html><html><body><h1>403 Forbidden</h1><p>Access Denied</p></body></html>"

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                if self.path == "/good.pdf":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/pdf")
                    self.send_header("Content-Length", str(len(valid_pdf)))
                    self.end_headers()
                    self.wfile.write(valid_pdf)
                elif self.path == "/stall.pdf":
                    stop_stall.wait(timeout=20.0)
                elif self.path == "/html403.pdf":
                    self.send_response(403)
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(fake_html)))
                    self.end_headers()
                    self.wfile.write(fake_html)
                else:
                    self.send_response(404)
                    self.end_headers()

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            with tempfile.TemporaryDirectory(prefix="eval_v7a_c50_") as td:
                tmp = Path(td)
                base = f"http://127.0.0.1:{port}"

                # Positive CLI: valid %PDF-1.7
                out_ok = tmp / "gen_part.pdf"
                rc_v, out_v, _, _ = _run([
                    py, str(s_fetch), "--url", f"{base}/good.pdf", "--mpn", "GEN-PART-1",
                    "--out", str(out_ok), "--timeout", "4", "--total-budget", "8",
                ])
                src_meta = Path(f"{out_ok}.source.json")
                cli_valid_ok = (
                    rc_v == 0
                    and out_ok.is_file()
                    and out_ok.read_bytes() == valid_pdf
                    and src_meta.is_file()
                    and json.loads(src_meta.read_text(encoding="utf-8")).get("pdf_sha256") == hashlib.sha256(valid_pdf).hexdigest()
                )

                # Negative CLI 1: stalled server killed within timeout + 2s
                out_stall = tmp / "stall.pdf"
                rc_s, out_s, _, dt_s = _run([
                    py, str(s_fetch), "--url", f"{base}/stall.pdf", "--mpn", "GEN-STALL-1",
                    "--out", str(out_stall), "--connect-timeout", "1.0", "--timeout", "1.2", "--total-budget", "3.0",
                ])
                j_s = json.loads(out_s) if out_s.strip().startswith("{") else {}
                cli_stall_ok = rc_s == 4 and j_s.get("code") == "FETCH_TIMEOUT" and dt_s <= 1.2 + 2.0 and not out_stall.exists()

                # Negative CLI 2: HTML 403 fake PDF -> NOT_A_VALID_PDF + 3-strike FETCH_BUDGET_EXHAUSTED
                retry_state = tmp / "retries.json"
                rc_h1, out_h1, _, _ = _run([
                    py, str(s_fetch), "--url", f"{base}/html403.pdf", "--mpn", "GEN-403-1",
                    "--out", str(tmp / "h403.pdf"), "--retry-state", str(retry_state),
                ])
                j_h1 = json.loads(out_h1) if out_h1.strip().startswith("{") else {}
                _run([
                    py, str(s_fetch), "--url", f"{base}/html403.pdf", "--mpn", "GEN-403-1",
                    "--out", str(tmp / "h403.pdf"), "--retry-state", str(retry_state),
                ])
                rc_h3, out_h3, _, _ = _run([
                    py, str(s_fetch), "--url", f"{base}/html403.pdf", "--mpn", "GEN-403-1",
                    "--out", str(tmp / "h403.pdf"), "--retry-state", str(retry_state),
                ])
                j_h3 = json.loads(out_h3) if out_h3.strip().startswith("{") else {}
                cli_403_budget_ok = (
                    rc_h1 == 4
                    and j_h1.get("code") == "NOT_A_VALID_PDF"
                    and rc_h3 == 4
                    and j_h3.get("code") == "FETCH_BUDGET_EXHAUSTED"
                    and j_h3.get("blocking_scope") == "part"
                    and j_h3.get("continue") is True
                )
        finally:
            stop_stall.set()
            srv.shutdown()
            srv.server_close()

        ok = st_ok and cli_valid_ok and cli_stall_ok and cli_403_budget_ok
        return _case(
            "50_v7a_fetch_datasheet_timeout_pdf_magic_and_budget",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "self_test_ok": st_ok,
                "cli_valid_pdf_ok": cli_valid_ok,
                "cli_stall_timeout_ok": cli_stall_ok,
                "cli_stall_elapsed_s": dt_s,
                "cli_403_and_3strike_budget_ok": cli_403_budget_ok,
            },
        )
    run_isolated("50_v7a_fetch_datasheet_timeout_pdf_magic_and_budget", c50)

    # Shared synthetic 4-net series commutation PCB builder for Cases 51 & 52
    def _synth_commutation_pcb(shunt_mode: str = "solid") -> str:
        # 4 strips of 10 mm x 4 mm on 1 oz (35 um) Cu at 20 C:
        # VBAT -> Q1 (5 mOhm) -> PHASE_A -> J2 (50 mOhm) -> SHUNT_N -> RS1 (2 mOhm) -> PGND -> J1.2
        if shunt_mode == "solid":
            shunt_cu = (
                '  (zone (net 3) (net_name "SHUNT_N") (layer "F.Cu")\n'
                '    (filled_polygon (layer "F.Cu") (pts (xy 24 0) (xy 34 0) (xy 34 4) (xy 24 4)))\n'
                '  )\n'
            )
            rs1_pad1_layer = "F.Cu"
        elif shunt_mode == "single_via":
            shunt_cu = (
                '  (zone (net 3) (net_name "SHUNT_N") (layer "F.Cu")\n'
                '    (filled_polygon (layer "F.Cu") (pts (xy 24 0) (xy 29.4 0) (xy 29.4 4) (xy 24 4)))\n'
                '  )\n'
                '  (zone (net 3) (net_name "SHUNT_N") (layer "B.Cu")\n'
                '    (filled_polygon (layer "B.Cu") (pts (xy 28.6 0) (xy 34 0) (xy 34 4) (xy 28.6 4)))\n'
                '  )\n'
                '  (via (at 29.0 2.0) (size 0.6) (drill 0.30) (layers "F.Cu" "B.Cu") (net 3))\n'
            )
            rs1_pad1_layer = "B.Cu"
        else:  # parallel via bank (8 x 0.30 mm drill vias sharing 6 A -> ~0.75 A/via)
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
            rs1_pad1_layer = "B.Cu"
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
            f'    (pad "1" smd rect (at -0.95 0) (size 0.1 4.0) (layers "{rs1_pad1_layer}") (net 3 "SHUNT_N"))\n'
            '    (pad "2" smd rect (at 0.95 0) (size 0.1 4.0) (layers "F.Cu") (net 4 "PGND"))\n'
            '  )\n'
            ')\n'
        )

    # 51. dc_ir_gate: multi-net series_bridges + commutation_paths matching analytical copper &
    #     device drop within 2% (exit 0 pass & exit 3 DC_IR_DROP_EXCEEDED fail)
    def c51():
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="eval_v7a_c51_") as td:
            tmp = Path(td)
            pcb = tmp / "comm_4net.kicad_pcb"
            pcb.write_text(_synth_commutation_pcb("solid"), encoding="utf-8")

            base_spec = {
                "ambient_temp_c": 20.0,
                "grid_mm": 0.25,
                "series_bridges": [
                    {"id": "Q1_HS", "ref": "Q1", "from_pad": ["Q1.5", "Q1.6"], "to_pad": ["Q1.1", "Q1.2"], "r_device_mohm": 5.0, "kind": "switch"},
                    {"id": "OUT_LOAD", "ref": "J2", "from_pad": "J2.1", "to_pad": "J2.2", "r_device_mohm": 50.0, "kind": "load"},
                    {"id": "RS1_SHUNT", "ref": "RS1", "from_pad": "RS1.1", "to_pad": "RS1.2", "r_device_mohm": 2.0, "kind": "shunt"},
                ],
                "commutation_paths": [
                    {
                        "name": "BRIDGE_FWD",
                        "current_a": 5.0,
                        "max_copper_drop_mv": 40.0,
                        "max_via_current_a": 1.0,
                        "source_pad": "J1.1",
                        "return_pad": "J1.2",
                        "conducting_bridges": ["Q1_HS", "OUT_LOAD", "RS1_SHUNT"],
                    }
                ],
            }
            sp_pass = tmp / "spec_pass.json"
            sp_pass.write_text(json.dumps(base_spec), encoding="utf-8")

            fail_spec = json.loads(json.dumps(base_spec))
            fail_spec["commutation_paths"][0]["max_copper_drop_mv"] = 15.0
            sp_fail = tmp / "spec_fail.json"
            sp_fail.write_text(json.dumps(fail_spec), encoding="utf-8")

            rc_p, out_p, _, _ = _run([py, str(s_dcir), "--pcb", str(pcb), "--spec", str(sp_pass)])
            j_p = json.loads(out_p) if out_p.strip().startswith("{") else {}
            cp = (j_p.get("commutation_paths") or [{}])[0]
            theo_cu_mv = 5.0 * 4.0 * (1.724e-8 * (10.0 / 4.0) / 35e-6) * 1e3  # 24.62857 mV
            theo_dev_mv = 5.0 * (5.0 + 50.0 + 2.0)  # 285.0 mV
            cu_err_pct = abs(float(cp.get("copper_only_drop_mv", -1.0)) - theo_cu_mv) / theo_cu_mv * 100.0
            dev_err_pct = abs(float(cp.get("device_drop_mv", -1.0)) - theo_dev_mv) / theo_dev_mv * 100.0
            pass_ok = (
                rc_p == 0
                and cu_err_pct < 2.0
                and dev_err_pct < 0.5
                and float((j_p.get("convergence") or {}).get("max_kcl_error_rel", 1.0)) < 1e-4
                and float((j_p.get("convergence") or {}).get("max_power_balance_error_rel", 1.0)) < 1e-3
            )

            rc_f, out_f, _, _ = _run([py, str(s_dcir), "--pcb", str(pcb), "--spec", str(sp_fail)])
            j_f = json.loads(out_f) if out_f.strip().startswith("{") else {}
            fail_codes = {f.get("code") for f in (j_f.get("findings") or []) if isinstance(f, dict)}
            fail_ok = rc_f == 3 and "DC_IR_DROP_EXCEEDED" in fail_codes

        ok = pass_ok and fail_ok
        return _case(
            "51_v7a_dc_ir_multinet_commutation_analytical",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "pass_rc": rc_p,
                "copper_only_drop_mv": cp.get("copper_only_drop_mv"),
                "theoretical_copper_mv": round(theo_cu_mv, 4),
                "copper_err_pct": round(cu_err_pct, 4),
                "device_drop_mv": cp.get("device_drop_mv"),
                "theoretical_device_mv": theo_dev_mv,
                "fail_rc": rc_f,
                "fail_codes": sorted(fail_codes),
            },
        )
    run_isolated("51_v7a_dc_ir_multinet_commutation_analytical", c51)

    # 52. dc_ir_gate: --plan (exit 0), zero-config SINGLE_VIA_SERIES_BOTTLENECK (exit 3) on
    #     intermediate shunt net with 6A through single 0.30 mm via (vs parallel via bank exit 0),
    #     and UNAUDITED_POWER_PATH_NET (exit 4 under --strict-power-coverage)
    def c52():
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="eval_v7a_c52_") as td:
            tmp = Path(td)
            pcb_single = tmp / "shunt_single_via.kicad_pcb"
            pcb_bank = tmp / "shunt_via_bank.kicad_pcb"
            pcb_single.write_text(_synth_commutation_pcb("single_via"), encoding="utf-8")
            pcb_bank.write_text(_synth_commutation_pcb("via_bank"), encoding="utf-8")

            # Positive 1: --plan (zero-config, exit 0) discovers power_path_nets, series_bridges, single_via_bottlenecks
            rc_plan, out_plan, _, _ = _run([py, str(s_dcir), "--pcb", str(pcb_single), "--plan"])
            j_plan = json.loads(out_plan) if out_plan.strip().startswith("{") else {}
            plan_nets = {p.get("net") for p in (j_plan.get("power_path_nets") or []) if isinstance(p, dict)}
            plan_bns = {b.get("net") for b in (j_plan.get("single_via_bottlenecks") or []) if isinstance(b, dict)}
            plan_ok = (
                rc_plan == 0
                and {"VBAT", "PHASE_A", "SHUNT_N", "PGND"}.issubset(plan_nets)
                and len(j_plan.get("series_bridges") or []) >= 3
                and "SHUNT_N" in plan_bns
            )

            spec_6a = tmp / "spec_6a.json"
            spec_6a.write_text(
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

            # Negative 1: 6A through single 0.30 mm via on SHUNT_N -> exit 3 SINGLE_VIA_SERIES_BOTTLENECK
            rc_sv, out_sv, _, _ = _run([py, str(s_dcir), "--pcb", str(pcb_single), "--spec", str(spec_6a)])
            j_sv = json.loads(out_sv) if out_sv.strip().startswith("{") else {}
            sv_bn = [f for f in (j_sv.get("findings") or []) if f.get("code") == "SINGLE_VIA_SERIES_BOTTLENECK" and f.get("net") == "SHUNT_N"]
            sv_via = [f for f in (j_sv.get("findings") or []) if f.get("code") == "DC_IR_VIA_OVERCURRENT" and f.get("net") == "SHUNT_N"]
            single_via_ok = (
                rc_sv == 3
                and len(sv_bn) >= 1
                and abs(float(sv_bn[0].get("x_mm", -1.0)) - 29.0) < 0.05
                and len(sv_via) >= 1
                and abs(float(sv_via[0].get("current_a", 0.0)) - 6.0) < 0.05
            )

            # Positive 2: 6A through 8-via parallel bank -> exit 0 PASS
            rc_bk, out_bk, _, _ = _run([py, str(s_dcir), "--pcb", str(pcb_bank), "--spec", str(spec_6a)])
            j_bk = json.loads(out_bk) if out_bk.strip().startswith("{") else {}
            bank_ok = rc_bk == 0 and len(j_bk.get("findings") or []) == 0

            # Negative 2: partial spec leaves PHASE_A & SHUNT_N unaudited ->
            #   default: exit 0 warning UNAUDITED_POWER_PATH_NET; --strict-power-coverage: exit 4 UNAUDITED_POWER_PATH_NET
            sp_partial = tmp / "spec_partial.json"
            sp_partial.write_text(
                json.dumps({
                    "vrm_pos": "J1.1",
                    "vrm_gnd": "J1.2",
                    "v_nom": 24.0,
                    "grid_mm": 0.5,
                    "loads": [{"ref": "Q1_REF", "vdd_pad": ["Q1.5", "Q1.6"], "gnd_pad": "RS1.2", "current_a": 1.0, "max_drop_mv": 50.0}],
                }),
                encoding="utf-8",
            )
            rc_uw, out_uw, _, _ = _run([py, str(s_dcir), "--pcb", str(pcb_bank), "--spec", str(sp_partial)])
            j_uw = json.loads(out_uw) if out_uw.strip().startswith("{") else {}
            uw_codes = {w.get("code") for w in (j_uw.get("warnings") or []) if isinstance(w, dict)}

            rc_us, out_us, _, _ = _run(
                [py, str(s_dcir), "--pcb", str(pcb_bank), "--spec", str(sp_partial), "--strict-power-coverage"]
            )
            j_us = json.loads(out_us) if out_us.strip().startswith("{") else {}
            us_codes = {f.get("code") for f in (j_us.get("findings") or []) if isinstance(f, dict)}
            unaudited_ok = (
                rc_uw == 0
                and "UNAUDITED_POWER_PATH_NET" in uw_codes
                and rc_us == 4
                and "UNAUDITED_POWER_PATH_NET" in us_codes
            )

        ok = plan_ok and single_via_ok and bank_ok and unaudited_ok
        return _case(
            "52_v7a_dc_ir_mincut_single_via_and_unaudited_nets",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "plan_rc": rc_plan,
                "plan_ok": plan_ok,
                "single_via_rc": rc_sv,
                "single_via_ok": single_via_ok,
                "via_bank_rc": rc_bk,
                "via_bank_ok": bank_ok,
                "unaudited_warn_rc": rc_uw,
                "unaudited_strict_rc": rc_us,
                "unaudited_ok": unaudited_ok,
            },
        )
    run_isolated("52_v7a_dc_ir_mincut_single_via_and_unaudited_nets", c52)

    # 53. parts_lock: MPN_SYMBOL_VARIANT_MISMATCH (exit 3), LOCAL_SYMBOL_DIVERGES_FROM_LIBRARY (exit 3),
    #     and PIN_FUNCTION_NOT_AVAILABLE (exit 3, listing carrying pins) vs valid pass (exit 0)
    def c53():
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="eval_v7a_c53_") as td:
            tmp = Path(td)
            off_dir = tmp / "official_syms"
            off_dir.mkdir()
            off_lib = off_dir / "SynthMCU.kicad_sym"
            off_lib.write_text(
                '(kicad_symbol_lib (version 20241209)\n'
                '  (symbol "GENMCU_F40C8Tx"\n'
                '    (symbol "GENMCU_F40C8Tx_1_1"\n'
                '      (pin bidirectional line (at 0 0 0) (length 2.54) (name "PB5") (number "1")\n'
                '        (alternate "TIM3_CH2" bidirectional line)\n'
                '      )\n'
                '      (pin bidirectional line (at 0 -2.54 0) (length 2.54) (name "PB6") (number "2")\n'
                '        (alternate "I2C1_SCL" bidirectional line)\n'
                '        (alternate "PD_CC2" bidirectional line)\n'
                '      )\n'
                '      (pin power_in line (at 0 -5.08 0) (length 2.54) (name "VDD") (number "3"))\n'
                '      (pin power_in line (at 0 -7.62 0) (length 2.54) (name "GND") (number "4"))\n'
                '    )\n'
                '  )\n'
                '  (symbol "GENMCU_F40C8TxN"\n'
                '    (symbol "GENMCU_F40C8TxN_1_1"\n'
                '      (pin bidirectional line (at 0 0 0) (length 2.54) (name "PB5") (number "1")\n'
                '        (alternate "PD_CC2" bidirectional line)\n'
                '      )\n'
                '      (pin bidirectional line (at 0 -2.54 0) (length 2.54) (name "PB6") (number "2"))\n'
                '      (pin power_in line (at 0 -5.08 0) (length 2.54) (name "VDD") (number "3"))\n'
                '      (pin power_in line (at 0 -7.62 0) (length 2.54) (name "GND") (number "4"))\n'
                '    )\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            fp4 = tmp / "QFN4.kicad_mod"
            fp4.write_text(
                '(footprint "QFN4" (layer "F.Cu")\n'
                '  (pad "1" smd rect (at -1 1) (size 0.5 0.5) (layers "F.Cu"))\n'
                '  (pad "2" smd rect (at -1 -1) (size 0.5 0.5) (layers "F.Cu"))\n'
                '  (pad "3" smd rect (at 1 -1) (size 0.5 0.5) (layers "F.Cu"))\n'
                '  (pad "4" smd rect (at 1 1) (size 0.5 0.5) (layers "F.Cu"))\n'
                ')\n',
                encoding="utf-8",
            )

            # Negative 1: MPN_SYMBOL_VARIANT_MISMATCH (exit 3)
            lk_var = tmp / "lock_var.json"
            lk_var.write_text(
                json.dumps({"parts": [{"ref": "U10", "mpn": "GENMCU_F40C8T6N-TR", "symbol": "GENMCU_F40C8Tx", "symbol_file": str(off_lib), "footprint_file": str(fp4)}]}),
                encoding="utf-8",
            )
            rc_var, out_var, _, _ = _run([py, str(s_lock), "--lock", str(lk_var), "--project-dir", str(tmp), "--sym-lib-dir", str(off_dir), "--no-catalog"])
            j_var = json.loads(out_var) if out_var.strip().startswith("{") else {}
            var_ok = rc_var == 3 and any(
                v.get("code") == "MPN_SYMBOL_VARIANT_MISMATCH" and "GENMCU_F40C8TxN" in (v.get("matching_candidates") or [])
                for v in (j_var.get("violations") or [])
            )

            # Negative 2: LOCAL_SYMBOL_DIVERGES_FROM_LIBRARY (exit 3) vs Positive 1 with pin_overrides (exit 0)
            mut_lib = tmp / "local_mut.kicad_sym"
            mut_lib.write_text(off_lib.read_text(encoding="utf-8").replace('(name "VDD")', '(name "VREF_CUSTOM")'), encoding="utf-8")
            lk_mut_bad = tmp / "lock_mut_bad.json"
            lk_mut_bad.write_text(
                json.dumps({"parts": [{"ref": "U11", "mpn": "GENMCU_F40C8T6-TR", "symbol": "GENMCU_F40C8Tx", "symbol_file": str(mut_lib), "footprint_file": str(fp4)}]}),
                encoding="utf-8",
            )
            rc_mb, out_mb, _, _ = _run([py, str(s_lock), "--lock", str(lk_mut_bad), "--project-dir", str(tmp), "--sym-lib-dir", str(off_dir), "--no-catalog"])
            j_mb = json.loads(out_mb) if out_mb.strip().startswith("{") else {}

            lk_mut_ok = tmp / "lock_mut_ok.json"
            lk_mut_ok.write_text(
                json.dumps({"parts": [{
                    "ref": "U11", "mpn": "GENMCU_F40C8T6-TR", "symbol": "GENMCU_F40C8Tx",
                    "symbol_file": str(mut_lib), "footprint_file": str(fp4),
                    "pin_overrides": [{"pin": "3", "name": "VREF_CUSTOM", "evidence": {"pdf_sha256": "a" * 64, "page": 12, "quote": "Pin 3 VREF_CUSTOM"}}],
                }]}),
                encoding="utf-8",
            )
            rc_mo, _, _, _ = _run([py, str(s_lock), "--lock", str(lk_mut_ok), "--project-dir", str(tmp), "--sym-lib-dir", str(off_dir), "--no-catalog"])
            mut_ok = (
                rc_mb == 3
                and any(v.get("code") == "LOCAL_SYMBOL_DIVERGES_FROM_LIBRARY" for v in (j_mb.get("violations") or []))
                and rc_mo == 0
            )

            # Negative 3: PIN_FUNCTION_NOT_AVAILABLE (exit 3, listing carrying pin ["2"]) vs Positive 2 (exit 0)
            lk_af = tmp / "lock_af.json"
            lk_af.write_text(
                json.dumps({"parts": [{"ref": "U12", "mpn": "GENMCU_F40C8T6", "symbol": "GENMCU_F40C8Tx", "symbol_file": str(off_lib), "footprint_file": str(fp4)}]}),
                encoding="utf-8",
            )
            fw_bad = tmp / "fw_bad.csv"
            fw_bad.write_text("ref,pin,gpio,function\nU12,1,PB5,PD_CC2\n", encoding="utf-8")
            fw_ok = tmp / "fw_ok.csv"
            fw_ok.write_text("ref,pin,gpio,function\nU12,2,PB6,PD_CC2\n", encoding="utf-8")

            rc_afb, out_afb, _, _ = _run([py, str(s_lock), "--lock", str(lk_af), "--project-dir", str(tmp), "--firmware-pinout", str(fw_bad), "--no-catalog"])
            j_afb = json.loads(out_afb) if out_afb.strip().startswith("{") else {}
            rc_afo, _, _, _ = _run([py, str(s_lock), "--lock", str(lk_af), "--project-dir", str(tmp), "--firmware-pinout", str(fw_ok), "--no-catalog"])
            af_ok = (
                rc_afb == 3
                and any(
                    v.get("code") == "PIN_FUNCTION_NOT_AVAILABLE" and v.get("pins_carrying_function") == ["2"]
                    for v in (j_afb.get("violations") or [])
                )
                and rc_afo == 0
            )

        ok = var_ok and mut_ok and af_ok
        return _case(
            "53_v7a_parts_lock_mpn_variant_local_mutation_and_af",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "mpn_variant_rc": rc_var,
                "mpn_variant_ok": var_ok,
                "local_mut_bad_rc": rc_mb,
                "local_mut_override_rc": rc_mo,
                "local_mut_ok": mut_ok,
                "af_bad_rc": rc_afb,
                "af_pass_rc": rc_afo,
                "af_ok": af_ok,
            },
        )
    run_isolated("53_v7a_parts_lock_mpn_variant_local_mutation_and_af", c53)

    # 54. parts_lock: CONNECTOR_PCB_THICKNESS_MISMATCH (exit 3 vs exit 6 custom_process_approval vs exit 0),
    #     netlist auto-computed OUTPUT_CAP_OUT_OF_RANGE & DECLARED_CAP_MISMATCH (exit 3 vs exit 0),
    #     and ISOLATION_RATING_INSUFFICIENT (exit 3) / ISOLATION_RATING_UNVERIFIED (exit 4, blocking_scope="part")
    def c54():
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="eval_v7a_c54_") as td:
            tmp = Path(td)

            # 54a. Connector thickness mismatch (exit 3), custom_process_approval (exit 6), valid 1.6 mm PCB (exit 0)
            pcb16 = tmp / "board16.kicad_pcb"
            pcb16.write_text('(kicad_pcb (version 20241229) (general (thickness 1.6)))\n', encoding="utf-8")

            lk_th_bad = tmp / "th_bad.json"
            lk_th_bad.write_text(
                json.dumps({"board_thickness_mm": 1.6, "parts": [{"ref": "J1", "mpn": "GEN-CONN-THIN", "recommended_pcb_thickness_mm": [0.8, 1.0], "tht_tail_length_mm": 1.1, "mount_style": "hybrid"}]}),
                encoding="utf-8",
            )
            lk_th_ext = tmp / "th_ext.json"
            lk_th_ext.write_text(
                json.dumps({"board_thickness_mm": 1.6, "parts": [{"ref": "J1", "mpn": "GEN-CONN-THIN", "recommended_pcb_thickness_mm": [0.8, 1.0], "tht_tail_length_mm": 1.1, "mount_style": "hybrid", "custom_process_approval": True}]}),
                encoding="utf-8",
            )
            lk_th_ok = tmp / "th_ok.json"
            lk_th_ok.write_text(
                json.dumps({"parts": [{"ref": "J1", "mpn": "GEN-CONN-STD", "recommended_pcb_thickness_mm": [1.2, 2.0], "tht_tail_length_mm": 2.3, "mount_style": "tht"}]}),
                encoding="utf-8",
            )
            rc_thb, out_thb, _, _ = _run([py, str(s_lock), "--lock", str(lk_th_bad), "--project-dir", str(tmp), "--no-catalog"])
            j_thb = json.loads(out_thb) if out_thb.strip().startswith("{") else {}
            rc_the, out_the, _, _ = _run([py, str(s_lock), "--lock", str(lk_th_ext), "--project-dir", str(tmp), "--no-catalog"])
            j_the = json.loads(out_the) if out_the.strip().startswith("{") else {}
            rc_tho, out_tho, _, _ = _run([py, str(s_lock), "--lock", str(lk_th_ok), "--project-dir", str(tmp), "--pcb", str(pcb16), "--no-catalog"])
            j_tho = json.loads(out_tho) if out_tho.strip().startswith("{") else {}
            thick_ok = (
                rc_thb == 3
                and any(v.get("code") == "CONNECTOR_PCB_THICKNESS_MISMATCH" for v in (j_thb.get("violations") or []))
                and rc_the == 6
                and any(v.get("code") == "CONNECTOR_PCB_THICKNESS_MISMATCH" for v in (j_the.get("external_confirmations") or []))
                and rc_tho == 0
                and j_tho.get("board_thickness_mm") == 1.6
            )

            # 54b. Netlist auto-computed output capacitance (excludes DNP C12, sums C10+C11=20uF -> OUT_OF_RANGE + DECLARED_CAP_MISMATCH)
            net_xml = tmp / "board.xml"
            net_xml.write_text(
                '<export version="E"><components>'
                '<comp ref="U_VREF"><value>GEN-VREF</value><libsource lib="Reg" part="VREF"/></comp>'
                '<comp ref="C10"><value>10uF 16V X7R</value><libsource lib="Device" part="C"/></comp>'
                '<comp ref="C11"><value>10uF</value><libsource lib="Device" part="C"/></comp>'
                '<comp ref="C12"><value>4.7uF</value><libsource lib="Device" part="C"/><property name="dnp" value="yes"/></comp>'
                '</components><nets>'
                '<net code="1" name="VREF_OUT"><node ref="U_VREF" pin="4"/><node ref="C10" pin="1"/><node ref="C11" pin="1"/><node ref="C12" pin="1"/></net>'
                '<net code="2" name="GND"><node ref="U_VREF" pin="2"/><node ref="C10" pin="2"/><node ref="C11" pin="2"/><node ref="C12" pin="2"/></net>'
                '</nets></export>\n',
                encoding="utf-8",
            )
            lk_cap_bad = tmp / "cap_bad.json"
            lk_cap_bad.write_text(
                json.dumps({"parts": [{"ref": "U_VREF", "mpn": "GEN-VREF", "output_pin": "4", "output_cap_uf_range": [0.1, 10.0], "net_total_cap_uf": 4.7}]}),
                encoding="utf-8",
            )
            lk_cap_ok = tmp / "cap_ok.json"
            lk_cap_ok.write_text(
                json.dumps({"parts": [{"ref": "U_VREF", "mpn": "GEN-VREF", "output_pin": "4", "output_cap_uf_range": [0.1, 25.0], "net_total_cap_uf": 20.0}]}),
                encoding="utf-8",
            )
            rc_cb, out_cb, _, _ = _run([py, str(s_lock), "--lock", str(lk_cap_bad), "--project-dir", str(tmp), "--netlist", str(net_xml), "--no-catalog"])
            j_cb = json.loads(out_cb) if out_cb.strip().startswith("{") else {}
            cb_codes = {v.get("code") for v in (j_cb.get("violations") or []) if isinstance(v, dict)}
            rc_co, _, _, _ = _run([py, str(s_lock), "--lock", str(lk_cap_ok), "--project-dir", str(tmp), "--netlist", str(net_xml), "--no-catalog"])
            autocap_ok = rc_cb == 3 and {"OUTPUT_CAP_OUT_OF_RANGE", "DECLARED_CAP_MISMATCH"}.issubset(cb_codes) and rc_co == 0

            # 54c. Isolation barrier withstand: insufficient (exit 3), unverified (exit 4, blocking_scope="part"), valid (exit 0)
            lk_iso_bad = tmp / "iso_bad.json"
            lk_iso_bad.write_text(
                json.dumps({
                    "isolation_barriers": [{"name": "HV_BARRIER", "required_withstand_vrms": 2500, "straddling_refs": ["U_ISO1"]}],
                    "parts": [{"ref": "U_ISO1", "mpn": "GEN-ISO-1KV", "isolation_withstand_vrms": 1000}],
                }),
                encoding="utf-8",
            )
            lk_iso_unv = tmp / "iso_unv.json"
            lk_iso_unv.write_text(
                json.dumps({
                    "isolation_barriers": [{"name": "HV_BARRIER", "required_withstand_vrms": 2500, "straddling_refs": ["U_ISO2"]}],
                    "parts": [{"ref": "U_ISO2", "mpn": "GEN-ISO-UNK", "lcsc": "C123456"}],
                }),
                encoding="utf-8",
            )
            lk_iso_ok = tmp / "iso_ok.json"
            lk_iso_ok.write_text(
                json.dumps({
                    "isolation_barriers": [{"name": "HV_BARRIER", "required_withstand_vrms": 2500, "straddling_refs": ["U_ISO3"]}],
                    "parts": [{"ref": "U_ISO3", "mpn": "GEN-ISO-4KVDC", "isolation_withstand_vdc": 4000}],
                }),
                encoding="utf-8",
            )
            rc_ib, out_ib, _, _ = _run([py, str(s_lock), "--lock", str(lk_iso_bad), "--project-dir", str(tmp), "--no-catalog"])
            j_ib = json.loads(out_ib) if out_ib.strip().startswith("{") else {}
            rc_iu, out_iu, _, _ = _run([py, str(s_lock), "--lock", str(lk_iso_unv), "--project-dir", str(tmp), "--no-catalog"])
            j_iu = json.loads(out_iu) if out_iu.strip().startswith("{") else {}
            rc_io, _, _, _ = _run([py, str(s_lock), "--lock", str(lk_iso_ok), "--project-dir", str(tmp), "--no-catalog"])
            iso_ok = (
                rc_ib == 3
                and any(v.get("code") == "ISOLATION_RATING_INSUFFICIENT" for v in (j_ib.get("violations") or []))
                and rc_iu == 4
                and j_iu.get("blocking_scope") == "part"
                and any(
                    v.get("code") == "ISOLATION_RATING_UNVERIFIED" and v.get("blocking_scope") == "part"
                    for v in (j_iu.get("incomplete") or [])
                )
                and rc_io == 0
            )

        ok = thick_ok and autocap_ok and iso_ok
        return _case(
            "54_v7a_parts_lock_thickness_autocap_and_isolation",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "thickness_bad_rc": rc_thb,
                "thickness_custom_rc": rc_the,
                "thickness_ok_rc": rc_tho,
                "thickness_ok": thick_ok,
                "autocap_bad_rc": rc_cb,
                "autocap_ok_rc": rc_co,
                "autocap_ok": autocap_ok,
                "iso_insuff_rc": rc_ib,
                "iso_unver_rc": rc_iu,
                "iso_ok_rc": rc_io,
                "iso_ok": iso_ok,
            },
        )
    run_isolated("54_v7a_parts_lock_thickness_autocap_and_isolation", c54)

    # 55. extract_datasheet_facts: L3 bbox table, L4 geometric pinout, L5 symbol_text_concordance,
    #     L6 visual packet (EVIDENCE_PACKET_READY, --tool-mode exit 0 vs --strict exit 4),
    #     and --attest (VERIFIED_BY_TRANSCRIPTION exit 0 vs SHA tamper exit 5 vs pin mismatch exit 3)
    def c55():
        t0 = time.monotonic()
        # Self-test verifies L3 bbox table + L4 geometric pinout + L5 + L6 + attest
        rc_st, out_st, _, _ = _run([py, str(s_ds), "--self-test"])
        j_st = json.loads(out_st) if out_st.strip().startswith("{") else {}
        l3_l4_st_ok = (
            rc_st == 0
            and j_st.get("self_test") == "PASS"
            and j_st.get("v7_l3_bbox_table_ok") is True
            and j_st.get("v7_l4_geometric_pinout_ok") is True
        )

        with tempfile.TemporaryDirectory(prefix="eval_v7a_c55_") as td:
            tmp = Path(td)

            # L5: symbol_text_concordance P0-2 hardening:
            #   - prose-only text mentioning pin names WITHOUT same-line pin-number bindings MUST be demoted
            #     to PARTIAL (rc == 4 under --strict, no pin_map copied!) to prevent circular self-verification
            #   - unrelated text without pin names -> CANNOT_VERIFY (rc == 4)
            sym_l5 = tmp / "quad.kicad_sym"
            sym_l5.write_text(
                '(kicad_symbol_lib (version 20241209)\n'
                '  (symbol "GenericQuad"\n'
                '    (symbol "GenericQuad_1_1"\n'
                '      (pin power_in line (at 0 0 0) (length 2.54) (name "VDD") (number "1"))\n'
                '      (pin power_in line (at 0 -2.54 0) (length 2.54) (name "GND") (number "2"))\n'
                '      (pin input line (at 0 -5.08 0) (length 2.54) (name "SDA") (number "3"))\n'
                '      (pin input line (at 0 -7.62 0) (length 2.54) (name "SCL") (number "4"))\n'
                '    )\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            l5_ok_txt = tmp / "l5_ok.txt"
            l5_ok_txt.write_text(
                "4-pin DFN-4 sensor overview.\nConnect VDD to 3.3 V and GND to ground.\nSerial bus uses SDA and SCL.\n",
                encoding="utf-8",
            )
            l5_bad_txt = tmp / "l5_bad.txt"
            l5_bad_txt.write_text("Generic component overview without pin names.\n", encoding="utf-8")

            rc_l5p, out_l5p, _, _ = _run([
                py, str(s_ds), "--input", str(l5_ok_txt), "--require", "pin_configuration", "--strict",
                "--symbol-file", str(sym_l5), "--symbol-name", "GenericQuad",
            ])
            j_l5p = json.loads(out_l5p) if out_l5p.strip().startswith("{") else {}
            l5_pin_cfg = (j_l5p.get("facts") or {}).get("pin_configuration") or {}
            rc_l5n, out_l5n, _, _ = _run([
                py, str(s_ds), "--input", str(l5_bad_txt), "--require", "pin_configuration", "--strict",
                "--symbol-file", str(sym_l5), "--symbol-name", "GenericQuad",
            ])
            j_l5n = json.loads(out_l5n) if out_l5n.strip().startswith("{") else {}
            l5_ok = (
                rc_l5p == 4
                and l5_pin_cfg.get("status") == "PARTIAL"
                and l5_pin_cfg.get("method") == "symbol_text_concordance"
                and "pin_map" not in l5_pin_cfg
                and rc_l5n == 4
                and (j_l5n.get("facts") or {}).get("pin_configuration", {}).get("status") == "CANNOT_VERIFY"
            )

            # L6: visual packet (EVIDENCE_PACKET_READY, --tool-mode exit 0 vs --strict exit 4)
            scanned_pdf = tmp / "scanned_diagram.pdf"
            scanned_pdf.write_bytes(_build_minimal_pdf_bytes(["BT", "/F1 12 Tf", "1 0 0 1 50 720 Tm (Image Diagram) Tj", "ET"]))
            png_dir = tmp / "l6_pngs"
            rc_l6t, out_l6t, _, _ = _run([
                py, str(s_ds), "--input", str(scanned_pdf), "--require", "pin_configuration",
                "--strict", "--render-unresolved-pages", str(png_dir), "--tool-mode",
            ])
            j_l6t = json.loads(out_l6t) if out_l6t.strip().startswith("{") else {}
            rc_l6s, _, _, _ = _run([
                py, str(s_ds), "--input", str(scanned_pdf), "--require", "pin_configuration",
                "--strict", "--render-unresolved-pages", str(png_dir),
            ])
            rpages = j_l6t.get("rendered_pages") or []
            l6_ok = (
                rc_l6t == 0
                and rc_l6s == 4
                and j_l6t.get("status") == "EVIDENCE_PACKET_READY"
                and j_l6t.get("blocking_scope") == "part"
                and j_l6t.get("continue") is True
                and len(rpages) >= 1
                and Path(rpages[0]["png_path"]).is_file()
            )

            # --attest: P0-1 hardened same-line pin binding checks:
            #   - real same-line bindings -> VERIFIED_BY_TRANSCRIPTION (exit 0)
            #   - swapped pins (1=SCL..4=VDD) -> FAIL exit 3 ATTEST_PDF_PIN_MISMATCH (even without --symbol-file!)
            #   - SHA tamper -> exit 5 UNSOUND_TAMPER
            #   - symbol pin mismatch -> exit 3 ATTEST_SYMBOL_PIN_MISMATCH
            att_src = tmp / "att_src.txt"
            att_src.write_text("Pinout Overview\n1 VDD\n2 GND\n3 SDA\n4 SCL\n", encoding="utf-8")
            att_sha = _sha256(att_src)

            att_ok_f = tmp / "att_ok.json"
            att_ok_f.write_text(
                json.dumps({"pdf_sha256": att_sha, "page": 1, "expected_pin_count": 4, "pins": {"1": "VDD", "2": "GND", "3": "SDA", "4": "SCL"}}),
                encoding="utf-8",
            )
            att_swapped_f = tmp / "att_swapped.json"
            att_swapped_f.write_text(
                json.dumps({"pdf_sha256": att_sha, "page": 1, "expected_pin_count": 4, "pins": {"1": "SCL", "2": "SDA", "3": "GND", "4": "VDD"}}),
                encoding="utf-8",
            )
            att_tamper_f = tmp / "att_tamper.json"
            att_tamper_f.write_text(
                json.dumps({"pdf_sha256": "0" * 64, "page": 1, "pins": {"1": "VDD", "2": "GND"}}),
                encoding="utf-8",
            )
            att_mismatch_f = tmp / "att_mismatch.json"
            att_mismatch_f.write_text(
                json.dumps({"pdf_sha256": att_sha, "page": 1, "expected_pin_count": 4, "pins": {"1": "VDD", "2": "GND", "3": "WRONG_PIN", "4": "SCL"}}),
                encoding="utf-8",
            )
            rc_ao, out_ao, _, _ = _run([
                py, str(s_ds), "--input", str(att_src), "--attest", str(att_ok_f), "--page", "1",
                "--symbol-file", str(sym_l5), "--symbol-name", "GenericQuad", "--strict",
            ])
            j_ao = json.loads(out_ao) if out_ao.strip().startswith("{") else {}
            rc_asw, out_asw, _, _ = _run([
                py, str(s_ds), "--input", str(att_src), "--attest", str(att_swapped_f), "--page", "1", "--strict",
            ])
            j_asw = json.loads(out_asw) if out_asw.strip().startswith("{") else {}
            rc_at, out_at, _, _ = _run([py, str(s_ds), "--input", str(att_src), "--attest", str(att_tamper_f), "--page", "1", "--strict"])
            j_at = json.loads(out_at) if out_at.strip().startswith("{") else {}
            rc_am, out_am, _, _ = _run([
                py, str(s_ds), "--input", str(att_src), "--attest", str(att_mismatch_f), "--page", "1",
                "--symbol-file", str(sym_l5), "--symbol-name", "GenericQuad", "--strict",
            ])
            j_am = json.loads(out_am) if out_am.strip().startswith("{") else {}
            attest_ok = (
                rc_ao == 0
                and j_ao.get("status") == "VERIFIED_BY_TRANSCRIPTION"
                and rc_asw == 3
                and j_asw.get("code") == "ATTEST_PDF_PIN_MISMATCH"
                and rc_at == 5
                and j_at.get("status") == "UNSOUND_TAMPER"
                and rc_am == 3
                and j_am.get("code") == "ATTEST_SYMBOL_PIN_MISMATCH"
            )

        ok = l3_l4_st_ok and l5_ok and l6_ok and attest_ok
        return _case(
            "55_v7a_extract_datasheet_l1_l6_ladder_and_attest",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "l3_l4_selftest_ok": l3_l4_st_ok,
                "l5_prose_demoted_rc": rc_l5p,
                "l5_prose_status": l5_pin_cfg.get("status"),
                "l5_fail_rc": rc_l5n,
                "l5_ok": l5_ok,
                "l6_tool_mode_rc": rc_l6t,
                "l6_strict_rc": rc_l6s,
                "l6_ok": l6_ok,
                "attest_pass_rc": rc_ao,
                "attest_swapped_rc": rc_asw,
                "attest_swapped_code": j_asw.get("code"),
                "attest_tamper_rc": rc_at,
                "attest_mismatch_rc": rc_am,
                "attest_ok": attest_ok,
            },
        )
    run_isolated("55_v7a_extract_datasheet_l1_l6_ladder_and_attest", c55)

    # 56. fab_geometry_gate: upright & 90-deg-rotated narrow '1'/'I' glyphs PASS,
    #     0.10 mm filled Region polygon FAILS (SILK_POLYGON_THIN_FEATURE exit 3),
    #     0.18 mm filled polygon PASSES, and 0.09 mm medial-axis neck between two 0.60 mm blobs FAILS (exit 3)
    def c56():
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="eval_v7a_c56_") as td:
            tmp = Path(td)

            def _write_gerber_pkg(zip_path: Path, silk_gbr: str) -> None:
                f_cu = (
                    "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Copper,L1,Top*%\n"
                    "%ADD10R,1.0X1.0*%\nD10*\nX2000000Y2000000D03*\nM02*\n"
                )
                in1_cu = (
                    "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Copper,L2,Inr*%\nG01*\n"
                    "G36*\nX1000000Y1000000D02*\nX14000000Y1000000D01*\n"
                    "X14000000Y14000000D01*\nX1000000Y14000000D01*\nX1000000Y1000000D01*\nG37*\nM02*\n"
                )
                in2_cu = (
                    "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Copper,L3,Inr*%\n"
                    "%ADD10R,1.0X1.0*%\nD10*\nX2000000Y2000000D03*\nM02*\n"
                )
                b_cu = (
                    "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Copper,L4,Bot*%\n"
                    "%ADD10R,1.0X1.0*%\nD10*\nX2000000Y2000000D03*\nM02*\n"
                )
                f_mask = (
                    "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Soldermask,Top*%\n"
                    "%ADD10R,1.1X1.1*%\nD10*\nX2000000Y2000000D03*\nM02*\n"
                )
                profile = (
                    "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Profile,NP*%\n"
                    "%ADD10C,0.10*%\nG01*\nD10*\n"
                    "X0Y0D02*\nX15000000Y0D01*\nX15000000Y15000000D01*\nX0Y15000000D01*\nX0Y0D01*\nM02*\n"
                )
                with zipfile.ZipFile(zip_path, "w") as zf:
                    zf.writestr("b-F_Cu.gbr", f_cu)
                    zf.writestr("b-In1_Cu.gbr", in1_cu)
                    zf.writestr("b-In2_Cu.gbr", in2_cu)
                    zf.writestr("b-B_Cu.gbr", b_cu)
                    zf.writestr("b-F_Mask.gbr", f_mask)
                    zf.writestr("b-F_Silkscreen.gbr", silk_gbr)
                    zf.writestr("b-Edge_Cuts.gbr", profile)
                    zf.writestr("b-job.gbrjob", json.dumps({"GeneralSpecs": {"LayerNumber": 4}}))

            # 56a. Upright & 90-deg-rotated narrow '1'/'I' glyphs (1.10 mm tall x 0.25/0.40 mm wide) -> PASS
            narrow_zip = tmp / "narrow_glyphs.zip"
            silk_narrow = (
                "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Legend,Top*%\n%ADD10C,0.15*%\nG01*\nD10*\n"
                "X4000000Y4000000D02*\nX4000000Y4950000D01*\n"
                "X3900000Y4850000D02*\nX4000000Y4950000D01*\n"
                "X6000000Y4000000D02*\nX6000000Y4950000D01*\n"
                "X5875000Y4000000D02*\nX6125000Y4000000D01*\n"
                "X5900000Y4850000D02*\nX6000000Y4950000D01*\n"
                "X4000000Y7000000D02*\nX4950000Y7000000D01*\n"
                "X4000000Y6875000D02*\nX4000000Y7125000D01*\n"
                "X4850000Y6900000D02*\nX4950000Y7000000D01*\nM02*\n"
            )
            _write_gerber_pkg(narrow_zip, silk_narrow)
            narrow_pcb = tmp / "narrow.kicad_pcb"
            narrow_pcb.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (zone (net 1) (net_name "GND") (layer "In1.Cu") (polygon (pts (xy 1 1) (xy 14 1) (xy 14 14) (xy 1 14))))\n'
                '  (gr_text "1" (at 4.0 4.5 0) (layer "F.SilkS") (effects (font (size 1.1 1.1) (thickness 0.15))))\n'
                '  (gr_text "I" (at 6.0 4.5 0) (layer "F.SilkS") (effects (font (size 1.1 1.1) (thickness 0.15))))\n'
                '  (gr_text "1" (at 4.5 7.0 90) (layer "F.SilkS") (effects (font (size 1.1 1.1) (thickness 0.15))))\n'
                ')\n',
                encoding="utf-8",
            )
            rc_ng, out_ng, _, _ = _run([py, str(s_fab), "--gerber", str(narrow_zip), "--pcb", str(narrow_pcb)])
            j_ng = json.loads(out_ng) if out_ng.strip().startswith("{") else {}
            narrow_ok = rc_ng == 0 and not any(v.get("code") == "SILK_HEIGHT_BELOW_MIN" for v in (j_ng.get("violations") or []))

            # 56b. 0.10 mm filled Region polygon -> FAIL (SILK_POLYGON_THIN_FEATURE exit 3)
            thin_zip = tmp / "region_010.zip"
            _write_gerber_pkg(
                thin_zip,
                "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Legend,Top*%\nG01*\n"
                "G36*\nX4000000Y4000000D02*\nX6000000Y4000000D01*\nX6000000Y4100000D01*\nX4000000Y4100000D01*\nX4000000Y4000000D01*\nG37*\nM02*\n",
            )
            rc_th, out_th, _, _ = _run([py, str(s_fab), "--gerber", str(thin_zip)])
            j_th = json.loads(out_th) if out_th.strip().startswith("{") else {}
            thin_ok = rc_th == 3 and any(v.get("code") == "SILK_POLYGON_THIN_FEATURE" for v in (j_th.get("violations") or []))

            # 56c. 0.18 mm filled Region polygon -> PASS (exit 0)
            ok_zip = tmp / "region_018.zip"
            _write_gerber_pkg(
                ok_zip,
                "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Legend,Top*%\nG01*\n"
                "G36*\nX4000000Y4000000D02*\nX6000000Y4000000D01*\nX6000000Y4180000D01*\nX4000000Y4180000D01*\nX4000000Y4000000D01*\nG37*\nM02*\n",
            )
            rc_ok, out_ok, _, _ = _run([py, str(s_fab), "--gerber", str(ok_zip)])
            j_ok = json.loads(out_ok) if out_ok.strip().startswith("{") else {}
            poly_pass_ok = rc_ok == 0 and not any(v.get("code") == "SILK_POLYGON_THIN_FEATURE" for v in (j_ok.get("violations") or []))

            # 56d. 0.09 mm medial-axis neck connecting two wide 0.60 mm x 0.60 mm blobs -> FAIL (exit 3)
            neck_zip = tmp / "region_neck_009.zip"
            _write_gerber_pkg(
                neck_zip,
                "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Legend,Top*%\nG01*\n"
                "G36*\n"
                "X4000000Y4000000D02*\nX4600000Y4000000D01*\nX4600000Y4255000D01*\n"
                "X5000000Y4255000D01*\nX5000000Y4000000D01*\nX5600000Y4000000D01*\n"
                "X5600000Y4600000D01*\nX5000000Y4600000D01*\nX5000000Y4345000D01*\n"
                "X4600000Y4345000D01*\nX4600000Y4600000D01*\nX4000000Y4600000D01*\n"
                "X4000000Y4000000D01*\nG37*\nM02*\n",
            )
            rc_nk, out_nk, _, _ = _run([py, str(s_fab), "--gerber", str(neck_zip)])
            j_nk = json.loads(out_nk) if out_nk.strip().startswith("{") else {}
            neck_ok = rc_nk == 3 and any(v.get("code") == "SILK_POLYGON_THIN_FEATURE" for v in (j_nk.get("violations") or []))

        ok = narrow_ok and thin_ok and poly_pass_ok and neck_ok
        return _case(
            "56_v7a_fab_geometry_real_height_and_region_medial_axis",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "narrow_glyph_rc": rc_ng,
                "narrow_glyph_ok": narrow_ok,
                "region_010_rc": rc_th,
                "region_010_fail_ok": thin_ok,
                "region_018_rc": rc_ok,
                "region_018_pass_ok": poly_pass_ok,
                "region_neck_009_rc": rc_nk,
                "region_neck_009_fail_ok": neck_ok,
            },
        )
    run_isolated("56_v7a_fab_geometry_real_height_and_region_medial_axis", c56)

    # 57. Phase 7B transaction engine: core/pcbkit/transaction.py --self-test + pure-stdlib MIT AST check
    #     + direct BoardTransaction clean promotion, .kicad_pro tamper (exit 5), concurrent edit (exit 4),
    #     and reload failure rollback (exit 4)
    def c57():
        t0 = time.monotonic()
        s_tx = pcbkit_dir / "transaction.py"
        rc_st, out_st, _, _ = _run([py, str(s_tx), "--self-test"])
        j_st = json.loads(out_st) if out_st.strip().startswith("{") else {}
        st_cases = j_st.get("cases") or {}
        st_ok = (
            rc_st == 0
            and j_st.get("self_test") == "PASS"
            and all(bool(st_cases.get(k)) for k in (
                "clean_promotion",
                "tamper_pro_rejected_exit_5",
                "tamper_dru_rejected_exit_5",
                "tamper_sch_rejected_exit_5",
                "concurrent_edit_rejected_exit_4",
                "reload_fail_rollback_exit_4",
                "mid_reload_tamper_rejected_exit_5",
                "frozen_candidate_bytes_verified_and_promoted",
            ))
        )

        # Pure-stdlib MIT AST check on transaction.py (plus negative AST guard)
        stdlib_allowed = set(getattr(sys, "stdlib_module_names", set())) | {"__future__"}

        def _non_stdlib_imports(src: str) -> list[str]:
            tree = ast.parse(src)
            bad: list[str] = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        if top not in stdlib_allowed:
                            bad.append(top)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    top = node.module.split(".")[0]
                    if top not in stdlib_allowed:
                        bad.append(top)
            return bad

        tx_src = s_tx.read_text(encoding="utf-8")
        non_stdlib_hits = _non_stdlib_imports(tx_src)
        neg_ast_hits = _non_stdlib_imports(
            "def _bad():\n    import pcbnew\n    from shapely.geometry import Polygon\n"
        )
        ast_ok = (
            len(non_stdlib_hits) == 0
            and not FORBIDDEN_HOST_PATH_PATTERN.search(tx_src)
            and not FORBIDDEN_OVERFIT_PATTERN.search(tx_src)
            and set(neg_ast_hits) == {"pcbnew", "shapely"}
        )

        # Direct BoardTransaction verification: clean promote, .kicad_pro tamper (exit 5),
        # concurrent edit (exit 4), and reload failure rollback (exit 4)
        harness = (
            "import hashlib, json, stat, sys, tempfile\n"
            "from pathlib import Path\n"
            f"sys.path.insert(0, {str(core_dir)!r})\n"
            "from pcbkit.transaction import BoardTransaction\n"
            "def sha(p): return hashlib.sha256(p.read_bytes()).hexdigest()\n"
            "def mkproj(d):\n"
            "    d.mkdir(parents=True, exist_ok=True)\n"
            "    pcb = d / 'gen.kicad_pcb'\n"
            "    pro = d / 'gen.kicad_pro'\n"
            "    dru = d / 'gen.kicad_dru'\n"
            "    sub_sch = d / 'sheets' / 'sub.kicad_sch'\n"
            "    sub_sch.parent.mkdir(parents=True, exist_ok=True)\n"
            "    pcb.write_text('(kicad_pcb (version 20241229) (general (thickness 1.6)))\\n', encoding='utf-8')\n"
            "    pro.write_text(json.dumps({'board': {'design_settings': {'rules': {'min_clearance': 0.15}}}}), encoding='utf-8')\n"
            "    dru.write_text('(version 1)\\n(rule \"base\" (constraint clearance (min 0.15mm)))\\n', encoding='utf-8')\n"
            "    (d / 'gen.kicad_sch').write_text('(kicad_sch (version 20231120))\\n', encoding='utf-8')\n"
            "    sub_sch.write_text('(kicad_sch (version 20231120) (title_block (title \"SUB\")))\\n', encoding='utf-8')\n"
            "    (d / 'fp-lib-table').write_text('(fp_lib_table (version 7))\\n', encoding='utf-8')\n"
            "    return pcb, pro, dru, sub_sch\n"
            "out = {}\n"
            "with tempfile.TemporaryDirectory(prefix='eval_v7b_c57_') as td:\n"
            "    r = Path(td)\n"
            "    # 1. Clean promotion\n"
            "    pcb1, pro1, _, _ = mkproj(r / 'p_clean')\n"
            "    pcb1.chmod(0o640)\n"
            "    m0 = stat.S_IMODE(pcb1.stat().st_mode)\n"
            "    with BoardTransaction(r / 'p_clean', pcb1) as tx:\n"
            "        mdir = tx.mirror_dir\n"
            "        tx.mirror_pcb_path.write_text('(kicad_pcb (version 20241229) (net 1 \"SIG_OK\"))\\n', encoding='utf-8')\n"
            "        res_ok = tx.promote(tx.mirror_pcb_path, reload_check_fn=lambda p: 'SIG_OK' in p.read_text(encoding='utf-8'))\n"
            "    out['clean'] = {\n"
            "        'ok': bool(res_ok.get('promoted') is True and res_ok.get('exit_code') == 0 and res_ok.get('pro_unchanged') is True\n"
            "                   and res_ok.get('dru_unchanged') is True and res_ok.get('sch_unchanged') is True\n"
            "                   and res_ok.get('before_sha256') != res_ok.get('after_sha256')\n"
            "                   and not mdir.exists() and stat.S_IMODE(pcb1.stat().st_mode) == m0),\n"
            "        'exit_code': res_ok.get('exit_code'),\n"
            "    }\n"
            "    # 2. .kicad_pro tamper -> exit 5\n"
            "    pcb2, pro2, _, _ = mkproj(r / 'p_tamper')\n"
            "    s2 = sha(pcb2)\n"
            "    with BoardTransaction(r / 'p_tamper', pcb2) as tx:\n"
            "        tx.mirror_pcb_path.write_text('(kicad_pcb (version 20241229) (net 1 \"NEW\"))\\n', encoding='utf-8')\n"
            "        pro2.write_text('{\"tampered\": true}', encoding='utf-8')\n"
            "        res_t = tx.promote(tx.mirror_pcb_path)\n"
            "    out['tamper_pro'] = {\n"
            "        'ok': bool(res_t.get('promoted') is False and res_t.get('exit_code') == 5 and res_t.get('code') == 'UNSOUND_TAMPER'\n"
            "                   and res_t.get('pro_unchanged') is False and sha(pcb2) == s2),\n"
            "        'exit_code': res_t.get('exit_code'),\n"
            "    }\n"
            "    # 3. Hierarchical .kicad_sch tamper -> exit 5\n"
            "    pcb2s, _, _, sub_sch2 = mkproj(r / 'p_tamper_sch')\n"
            "    s2s = sha(pcb2s)\n"
            "    with BoardTransaction(r / 'p_tamper_sch', pcb2s) as tx:\n"
            "        tx.mirror_pcb_path.write_text('(kicad_pcb (version 20241229) (net 1 \"NEW\"))\\n', encoding='utf-8')\n"
            "        sub_sch2.write_text('(kicad_sch (version 20231120) (title_block (title \"TAMPERED\")))\\n', encoding='utf-8')\n"
            "        res_ts = tx.promote(tx.mirror_pcb_path)\n"
            "    out['tamper_sch'] = {\n"
            "        'ok': bool(res_ts.get('promoted') is False and res_ts.get('exit_code') == 5 and res_ts.get('code') == 'UNSOUND_TAMPER'\n"
            "                   and res_ts.get('sch_unchanged') is False and sha(pcb2s) == s2s),\n"
            "        'exit_code': res_ts.get('exit_code'),\n"
            "    }\n"
            "    # 4. Concurrent edit -> exit 4\n"
            "    pcb3, _, _, _ = mkproj(r / 'p_conc')\n"
            "    with BoardTransaction(r / 'p_conc', pcb3) as tx:\n"
            "        tx.mirror_pcb_path.write_text('(kicad_pcb (version 20241229) (net 1 \"WORKER\"))\\n', encoding='utf-8')\n"
            "        pcb3.write_text('(kicad_pcb (version 20241229) (net 99 \"CONCURRENT\"))\\n', encoding='utf-8')\n"
            "        ext_s3 = sha(pcb3)\n"
            "        res_c = tx.promote(tx.mirror_pcb_path)\n"
            "    out['concurrent'] = {\n"
            "        'ok': bool(res_c.get('promoted') is False and res_c.get('exit_code') == 4 and res_c.get('code') == 'CONCURRENT_EDIT_CONFLICT'\n"
            "                   and sha(pcb3) == ext_s3),\n"
            "        'exit_code': res_c.get('exit_code'),\n"
            "    }\n"
            "    # 5. Reload failure rollback -> exit 4\n"
            "    pcb4, _, _, _ = mkproj(r / 'p_reload')\n"
            "    s4 = sha(pcb4)\n"
            "    with BoardTransaction(r / 'p_reload', pcb4) as tx:\n"
            "        tx.mirror_pcb_path.write_text('(kicad_pcb (broken))\\n', encoding='utf-8')\n"
            "        res_r1 = tx.promote(tx.mirror_pcb_path, reload_check_fn=lambda _p: False)\n"
            "        res_r2 = tx.promote(tx.mirror_pcb_path, reload_check_fn=lambda _p: (_ for _ in ()).throw(RuntimeError('reload fail')))\n"
            "    out['reload_rollback'] = {\n"
            "        'ok': bool(res_r1.get('promoted') is False and res_r1.get('exit_code') == 4 and res_r1.get('rolled_back') is True\n"
            "                   and res_r2.get('promoted') is False and res_r2.get('exit_code') == 4 and sha(pcb4) == s4),\n"
            "        'exit_codes': [res_r1.get('exit_code'), res_r2.get('exit_code')],\n"
            "    }\n"
            "    # 6. Frozen-bytes verification (candidate mutated during reload must NOT contaminate promoted PCB)\n"
            "    pcb5, _, _, _ = mkproj(r / 'p_frozen')\n"
            "    seen = []\n"
            "    with BoardTransaction(r / 'p_frozen', pcb5) as tx:\n"
            "        v1 = '(kicad_pcb (version 20241229) (net 1 \"FROZEN_V1\"))\\n'\n"
            "        v2 = '(kicad_pcb (version 20241229) (net 2 \"MUTATED_V2\"))\\n'\n"
            "        tx.mirror_pcb_path.write_text(v1, encoding='utf-8')\n"
            "        def _chk(fp):\n"
            "            tx.mirror_pcb_path.write_text(v2, encoding='utf-8')\n"
            "            seen.append((str(fp), fp.read_bytes()))\n"
            "            return True\n"
            "        res_f = tx.promote(tx.mirror_pcb_path, reload_check_fn=_chk)\n"
            "        mp = str(tx.mirror_pcb_path)\n"
            "    out['frozen_bytes'] = {\n"
            "        'ok': bool(res_f.get('promoted') is True and res_f.get('exit_code') == 0 and len(seen) == 1\n"
            "                   and seen[0][0] != mp and seen[0][1] == v1.encode('utf-8') and pcb5.read_bytes() == v1.encode('utf-8')),\n"
            "        'exit_code': res_f.get('exit_code'),\n"
            "    }\n"
            "print(json.dumps(out))\n"
        )
        rc_h, out_h, _, _ = _run([py, "-c", harness])
        j_h = json.loads(out_h) if out_h.strip().startswith("{") else {}
        direct_ok = (
            rc_h == 0
            and all(
                bool((j_h.get(k) or {}).get("ok"))
                for k in ("clean", "tamper_pro", "tamper_sch", "concurrent", "reload_rollback", "frozen_bytes")
            )
        )

        ok = st_ok and ast_ok and direct_ok
        return _case(
            "57_v7b_transaction_mirror_tamper_concurrent_and_rollback",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "self_test_rc": rc_st,
                "self_test_ok": st_ok,
                "ast_pure_stdlib_ok": ast_ok,
                "non_stdlib_imports": non_stdlib_hits,
                "direct_harness_rc": rc_h,
                "direct_results": j_h,
            },
        )
    run_isolated("57_v7b_transaction_mirror_tamper_concurrent_and_rollback", c57)

    # 58. Phase 7B placement: pcbx place solve --from-pcb --mode legalize on overlapping asymmetric
    #     footprints within displacement cap (exit 0 vs tight cap exit 3) AND CEGAR circular mounting
    #     hole SAT (corner outside circle, inside bounding square) + lazy cut legalization vs true overlap UNSAT (exit 3)
    def c58():
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="eval_v7b_c58_") as td:
            tmp = Path(td)
            # Synthetic PCB with asymmetric overlapping courtyards:
            # U1 fixed at (15,15) with courtyard [-1.0..5.0, -2.0..2.0] -> world x=[14..20], y=[13..17]
            # R1 free at (18.5,15) with courtyard [-1.5..1.5, -1.0..1.0] -> overlaps U1!
            asym_pcb = tmp / "asym_overlap.kicad_pcb"
            asym_pcb.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
                '  (net 0 "") (net 1 "SIG_NET")\n'
                '  (gr_rect (start 0 0) (end 45 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (footprint "Pkg:AsymIC" (layer "F.Cu") (at 15.0 15.0 0) (locked)\n'
                '    (property "Reference" "U1")\n'
                '    (fp_rect (start -1.0 -2.0) (end 5.0 2.0) (layer "F.CrtYd"))\n'
                '    (pad "1" smd rect (at 4.5 0.0) (size 0.6 0.6) (layers "F.Cu") (net 1 "SIG_NET"))\n'
                '  )\n'
                '  (footprint "Pkg:Res" (layer "F.Cu") (at 18.5 15.0 0)\n'
                '    (property "Reference" "R1")\n'
                '    (fp_rect (start -1.5 -1.0) (end 1.5 1.0) (layer "F.CrtYd"))\n'
                '    (pad "1" smd rect (at -1.0 0.0) (size 0.5 0.5) (layers "F.Cu") (net 1 "SIG_NET"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )

            # Positive 1: pcbx place solve --from-pcb --mode legalize within 6.0 mm cap -> exit 0
            rc_leg, out_leg, err_leg, _ = _run(
                [
                    py, str(pcbx_bin), "place", "solve",
                    "--from-pcb", str(asym_pcb), "--mode", "legalize",
                    "--max-displacement-mm", "6.0", "--time-budget-s", "8.0",
                ],
                env=pcbx_env,
            )
            j_leg, sent_leg = _parse_pcbx_output(out_leg, err_leg)
            poses_leg = j_leg.get("poses") or {}
            leg_disjoint = False
            if rc_leg == 0 and "U1" in poses_leg and "R1" in poses_leg:
                u1_p, r1_p = poses_leg["U1"], poses_leg["R1"]
                u1_box = (u1_p["x_mm"] - 1.0, u1_p["y_mm"] - 2.0, u1_p["x_mm"] + 5.0, u1_p["y_mm"] + 2.0)
                rot_r1 = int(round(float(r1_p.get("rotation_deg", 0.0)))) % 180
                rx_half, ry_half = (1.5, 1.0) if rot_r1 == 0 else (1.0, 1.5)
                r1_box = (r1_p["x_mm"] - rx_half, r1_p["y_mm"] - ry_half, r1_p["x_mm"] + rx_half, r1_p["y_mm"] + ry_half)
                leg_disjoint = (
                    u1_box[2] <= r1_box[0] + 1e-4 or r1_box[2] <= u1_box[0] + 1e-4
                    or u1_box[3] <= r1_box[1] + 1e-4 or r1_box[3] <= u1_box[1] + 1e-4
                )
            leg_pos_ok = (
                rc_leg == 0
                and "PCBX_RESULT " not in out_leg
                and isinstance(json.loads(out_leg), dict)
                and "PCBX_RESULT verb=place-solve status=PASS exit=0" in sent_leg
                and sent_leg in err_leg
                and j_leg.get("solver_mode") == "legalize"
                and float(j_leg.get("max_displacement_mm_actual", 999.0)) <= 6.01
                and bool(j_leg.get("pcb_sha256"))
                and leg_disjoint
            )

            # Negative 1: impossible displacement cap (0.1 mm) on overlapping footprints -> exit 3 UNSAT
            rc_leg_bad, out_leg_bad, err_leg_bad, _ = _run(
                [
                    py, str(pcbx_bin), "place", "solve",
                    "--from-pcb", str(asym_pcb), "--mode", "legalize",
                    "--max-displacement-mm", "0.1", "--time-budget-s", "6.0",
                ],
                env=pcbx_env,
            )
            _, sent_leg_bad = _parse_pcbx_output(out_leg_bad, err_leg_bad)
            leg_neg_ok = rc_leg_bad == 3 and "status=DESIGN_VIOLATION exit=3" in sent_leg_bad

            # CEGAR circular mounting hole (R=2.0 mm at (10,10), bbox [8..12, 8..12]):
            # Positive 2: fixed 2x2 passive at (12.6, 12.6) -> bbox [11.6..13.6] overlaps bounding square
            #             by 0.4x0.4 mm, but corner distance sqrt(1.6^2 + 1.6^2) = 2.263 mm > 2.0 mm -> SAT (exit 0)!
            sp_csat = tmp / "circ_corner_sat.json"
            sp_csat.write_text(
                json.dumps({
                    "board": {"width_mm": 30.0, "height_mm": 30.0},
                    "components": [
                        {"ref": "H1", "width_mm": 4.0, "depth_mm": 4.0, "shape": "circle", "diameter_mm": 4.0, "fixed": True, "x_mm": 10.0, "y_mm": 10.0},
                        {"ref": "R1", "width_mm": 2.0, "depth_mm": 2.0, "fixed": True, "x_mm": 12.6, "y_mm": 12.6},
                    ],
                }),
                encoding="utf-8",
            )
            rc_csat, _, err_csat, _ = _run(
                [py, str(pcbx_bin), "place", "solve", "--input", str(sp_csat)],
                env=pcbx_env,
            )

            # Positive 3: free 2x2 passive pulled to (12.6, 10.0) inside circle outer ring -> CEGAR injects >=1 cut & legalizes to SAT (exit 0)!
            sp_ccut = tmp / "circ_cegar_cut.json"
            sp_ccut.write_text(
                json.dumps({
                    "board": {"width_mm": 30.0, "height_mm": 30.0},
                    "components": [
                        {"ref": "H1", "width_mm": 4.0, "depth_mm": 4.0, "shape": "circle", "diameter_mm": 4.0, "fixed": True, "x_mm": 10.0, "y_mm": 10.0},
                        {"ref": "R1", "width_mm": 2.0, "depth_mm": 2.0, "x_mm": 12.6, "y_mm": 10.0, "target_x_mm": 12.6, "target_y_mm": 10.0},
                    ],
                }),
                encoding="utf-8",
            )
            rc_ccut, out_ccut, err_ccut, _ = _run(
                [py, str(pcbx_bin), "place", "solve", "--input", str(sp_ccut), "--mode", "legalize"],
                env=pcbx_env,
            )
            j_ccut, _ = _parse_pcbx_output(out_ccut, err_ccut)
            ccut_disjoint = False
            if rc_ccut == 0 and "R1" in (j_ccut.get("poses") or {}):
                pr1 = j_ccut["poses"]["R1"]
                dx_c = max(abs(pr1["x_mm"] - 10.0) - 1.0, 0.0)
                dy_c = max(abs(pr1["y_mm"] - 10.0) - 1.0, 0.0)
                ccut_disjoint = math.hypot(dx_c, dy_c) >= 2.0 - 1e-3 and int(j_ccut.get("cegar_polygon_cuts", 0)) >= 1

            # Negative 2: true circular overlap (fixed 2x2 passive at (12.2, 10.0), left edge 11.2 < 12.0) -> UNSAT (exit 3)
            sp_cunsat = tmp / "circ_overlap_unsat.json"
            sp_cunsat.write_text(
                json.dumps({
                    "board": {"width_mm": 30.0, "height_mm": 30.0},
                    "components": [
                        {"ref": "H1", "width_mm": 4.0, "depth_mm": 4.0, "shape": "circle", "diameter_mm": 4.0, "fixed": True, "x_mm": 10.0, "y_mm": 10.0},
                        {"ref": "R1", "width_mm": 2.0, "depth_mm": 2.0, "fixed": True, "x_mm": 12.2, "y_mm": 10.0},
                    ],
                }),
                encoding="utf-8",
            )
            rc_cunsat, out_cunsat, err_cunsat, _ = _run(
                [py, str(pcbx_bin), "place", "solve", "--input", str(sp_cunsat)],
                env=pcbx_env,
            )
            _, sent_cunsat = _parse_pcbx_output(out_cunsat, err_cunsat)
            cegar_ok = (
                rc_csat == 0
                and rc_ccut == 0
                and ccut_disjoint
                and rc_cunsat == 3
                and "exit=3" in sent_cunsat
            )

            # Regression 1 (Astra #2): `(footprints allowed)` copper keepout does NOT block THT courtyard!
            cu_ko_pcb = tmp / "copper_ko_tht.kicad_pcb"
            cu_ko_pcb.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
                '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (zone (net 0) (net_name "") (layers "*.Cu")\n'
                '    (keepout (tracks not_allowed) (vias not_allowed) (pads allowed) (copperpour not_allowed) (footprints allowed))\n'
                '    (polygon (pts (xy 10 8) (xy 22 8) (xy 22 22) (xy 10 22)))\n'
                '  )\n'
                '  (footprint "Conn:THT_2Pin" (layer "F.Cu") (at 16.0 15.0 0) (locked)\n'
                '    (property "Reference" "J_THT")\n'
                '    (fp_rect (start -2.5 -2.5) (end 2.5 2.5) (layer "F.CrtYd"))\n'
                '    (pad "1" thru_hole circle (at -1.27 0) (size 1.7 1.7) (drill 1.0) (layers "*.Cu" "*.Mask"))\n'
                '    (pad "2" thru_hole circle (at 1.27 0) (size 1.7 1.7) (drill 1.0) (layers "*.Cu" "*.Mask"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            rc_tht, out_tht, err_tht, _ = _run(
                [py, str(pcbx_bin), "place", "solve", "--from-pcb", str(cu_ko_pcb), "--mode", "verify"],
                env=pcbx_env,
            )
            _, sent_tht = _parse_pcbx_output(out_tht, err_tht)
            copper_ko_tht_ok = (
                rc_tht == 0
                and "PCBX_RESULT " not in out_tht
                and sent_tht.startswith("PCBX_RESULT verb=place-solve status=PASS exit=0")
                and sent_tht in err_tht
            )

            # Regression 2 (Astra #2): Rotated pad overhanging past Edge.Cuts MUST be rejected (exit 3)!
            rot_ovh_pcb = tmp / "rotated_pad_overhang.kicad_pcb"
            rot_ovh_pcb.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
                '  (gr_rect (start 0 0) (end 45 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (footprint "Conn:RotPad" (layer "F.Cu") (at 2.0 15.0 90) (locked)\n'
                '    (property "Reference" "J_ROT")\n'
                '    (fp_rect (start -1.5 -1.5) (end 1.5 1.5) (layer "F.CrtYd"))\n'
                '    (pad "1" smd rect (at 0.0 -3.0) (size 0.8 0.8) (layers "F.Cu"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            rc_rotp, out_rotp, err_rotp, _ = _run(
                [py, str(pcbx_bin), "place", "solve", "--from-pcb", str(rot_ovh_pcb), "--mode", "verify"],
                env=pcbx_env,
            )
            j_rotp, sent_rotp = _parse_pcbx_output(out_rotp, err_rotp)
            rotp_codes = {
                f.get("code") for f in (j_rotp.get("findings") or []) if isinstance(f, dict)
            } | {
                ev.get("code") for ev in (j_rotp.get("exact_fixed_violations") or []) if isinstance(ev, dict)
            }
            rot_pad_overhang_ok = (
                rc_rotp == 3
                and "PCBX_RESULT " not in out_rotp
                and "status=DESIGN_VIOLATION exit=3" in sent_rotp
                and sent_rotp in err_rotp
                and "EXACT_FIXED_PADS_OUT_OF_BOUNDS" in rotp_codes
            )

            # Regression 3 (RC2): NPTH MountingHole (H1) under -0.5 mm standoff boss keepout is SAT (exit 0),
            # while electrical R1 under the same -0.5 mm boss keepout is UNSAT (exit 3)
            boss_hk = tmp / "boss_keepout.json"
            boss_hk.write_text(
                json.dumps({
                    "schema": "mcad_height_keepouts.v1",
                    "xy_frame": "kicad_board_mm",
                    "board_bounds_mm": [0.0, 0.0, 30.0, 30.0],
                    "keepouts": [
                        {
                            "id": "standoff_boss_1",
                            "layers": ["F.Cu"],
                            "x_min_mm": 6.0,
                            "y_min_mm": 6.0,
                            "width_mm": 8.0,
                            "height_mm": 8.0,
                            "max_height_mm": -0.5,
                        }
                    ],
                }),
                encoding="utf-8",
            )
            sp_mh_boss = tmp / "mh_under_boss.json"
            sp_mh_boss.write_text(
                json.dumps({
                    "board": {"width_mm": 30.0, "height_mm": 30.0},
                    "components": [
                        {
                            "ref": "H1",
                            "footprint": "MountingHole:MountingHole_3.2mm_M3",
                            "width_mm": 4.0,
                            "depth_mm": 4.0,
                            "mount_height_mm": 0.0,
                            "shape": "circle",
                            "diameter_mm": 4.0,
                            "fixed": True,
                            "x_mm": 10.0,
                            "y_mm": 10.0,
                            "pads": [{"num": "", "type": "np_thru_hole", "x_mm": 0.0, "y_mm": 0.0, "drill_mm": 3.2}],
                        }
                    ],
                }),
                encoding="utf-8",
            )
            rc_mh_boss, out_mh_boss, err_mh_boss, _ = _run(
                [py, str(pcbx_bin), "place", "solve", "--input", str(sp_mh_boss), "--height-keepouts", str(boss_hk)],
                env=pcbx_env,
            )
            _, sent_mh_boss = _parse_pcbx_output(out_mh_boss, err_mh_boss)

            sp_r1_boss = tmp / "r1_under_boss.json"
            sp_r1_boss.write_text(
                json.dumps({
                    "board": {"width_mm": 30.0, "height_mm": 30.0},
                    "components": [
                        {
                            "ref": "R1",
                            "footprint": "Resistor_SMD:R_0603_1608Metric",
                            "width_mm": 2.0,
                            "depth_mm": 1.2,
                            "mount_height_mm": 0.5,
                            "fixed": True,
                            "x_mm": 10.0,
                            "y_mm": 10.0,
                        }
                    ],
                }),
                encoding="utf-8",
            )
            rc_r1_boss, out_r1_boss, err_r1_boss, _ = _run(
                [py, str(pcbx_bin), "place", "solve", "--input", str(sp_r1_boss), "--height-keepouts", str(boss_hk)],
                env=pcbx_env,
            )
            _, sent_r1_boss = _parse_pcbx_output(out_r1_boss, err_r1_boss)
            boss_keepout_ok = (
                rc_mh_boss == 0
                and "status=PASS exit=0" in sent_mh_boss
                and rc_r1_boss == 3
                and "status=DESIGN_VIOLATION exit=3" in sent_r1_boss
            )

        ok = leg_pos_ok and leg_neg_ok and cegar_ok and copper_ko_tht_ok and rot_pad_overhang_ok and boss_keepout_ok
        return _case(
            "58_v7b_place_from_pcb_legalize_and_cegar_circular_cuts",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "legalize_rc": rc_leg,
                "legalize_pos_ok": leg_pos_ok,
                "legalize_tight_cap_unsat_rc": rc_leg_bad,
                "legalize_neg_ok": leg_neg_ok,
                "cegar_corner_sat_rc": rc_csat,
                "cegar_cut_rc": rc_ccut,
                "cegar_cuts": j_ccut.get("cegar_polygon_cuts"),
                "cegar_true_overlap_unsat_rc": rc_cunsat,
                "cegar_ok": cegar_ok,
                "copper_ko_tht_rc": rc_tht,
                "copper_ko_tht_ok": copper_ko_tht_ok,
                "rot_pad_overhang_rc": rc_rotp,
                "rot_pad_overhang_codes": sorted(c for c in rotp_codes if c),
                "rot_pad_overhang_ok": rot_pad_overhang_ok,
                "mh_under_boss_rc": rc_mh_boss,
                "r1_under_boss_rc": rc_r1_boss,
                "boss_keepout_ok": boss_keepout_ok,
            },
        )
    run_isolated("58_v7b_place_from_pcb_legalize_and_cegar_circular_cuts", c58)

    # 59. Phase 7B placement: unsat_check.py --mode synthesize (pin-center HPWL reduction via rotation)
    #     + LNS --mode refine, edge-overhanging connector + regions[] + routing_budget rules-only
    #     (CUTLINE_SKIPPED_NO_NETS, exit 0), AND UNSAT relaxation_suggestions[] (exit 3)
    def c59():
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="eval_v7b_c59_") as td:
            tmp = Path(td)

            # 59a. --mode synthesize & --mode refine (LNS): U1 rotates 0->180 so pad 1 faces J1, C1 moves near U1
            synth_spec_f = tmp / "synth_hpwl.json"
            synth_spec_f.write_text(
                json.dumps({
                    "board": {"width_mm": 60.0, "height_mm": 30.0},
                    "default_clearance_mm": 0.4,
                    "components": [
                        {
                            "ref": "J1", "width_mm": 4.0, "depth_mm": 6.0, "fixed": True, "x_mm": 52.0, "y_mm": 15.0,
                            "pads": [{"num": "1", "lx_mm": -1.5, "ly_mm": 0.0, "net": "SW_PWR"}],
                        },
                        {
                            "ref": "U1", "width_mm": 6.0, "depth_mm": 6.0, "fixed": True, "x_mm": 30.0, "y_mm": 15.0,
                            "rotation_deg": 0.0, "allowed_rotations": [0, 90, 180, 270], "power_w": 1.5,
                            "pads": [
                                {"num": "1", "lx_mm": -2.5, "ly_mm": 0.0, "net": "SW_PWR"},
                                {"num": "2", "lx_mm": -2.5, "ly_mm": 1.5, "net": "VDD_DECAP"},
                            ],
                        },
                        {
                            "ref": "C1", "width_mm": 2.0, "depth_mm": 1.2, "x_mm": 6.0, "y_mm": 5.0, "rotation_deg": 0.0,
                            "pads": [{"num": "1", "lx_mm": -0.7, "ly_mm": 0.0, "net": "VDD_DECAP"}],
                        },
                    ],
                }),
                encoding="utf-8",
            )
            rc_syn, out_syn, _, _ = _run([
                py, str(s_unsat), "--input", str(synth_spec_f), "--mode", "synthesize", "--time-budget-s", "8.0",
            ])
            j_syn = json.loads(out_syn) if out_syn.strip().startswith("{") else {}
            rc_ref, out_ref, _, _ = _run([
                py, str(s_unsat), "--input", str(synth_spec_f), "--mode", "refine", "--time-budget-s", "8.0",
            ])
            j_ref = json.loads(out_ref) if out_ref.strip().startswith("{") else {}
            syn_ok = False
            if rc_syn == 0 and "poses" in j_syn:
                u1_p = j_syn["poses"]["U1"]
                c1_p = j_syn["poses"]["C1"]
                c1_close = math.hypot(c1_p["x_mm"] - u1_p["x_mm"], c1_p["y_mm"] - u1_p["y_mm"]) <= 8.0
                hpwl_drop = (
                    j_syn.get("hpwl_before_mm") is not None
                    and j_syn.get("hpwl_after_mm") is not None
                    and float(j_syn["hpwl_after_mm"]) < float(j_syn["hpwl_before_mm"]) - 5.0
                )
                syn_ok = (
                    abs(float(u1_p.get("rotation_deg", 0.0)) - 180.0) < 1e-3
                    and c1_close
                    and hpwl_drop
                    and rc_ref == 0
                    and int(j_ref.get("lns_rounds", 0)) >= 1
                    and float(j_ref.get("hpwl_after_mm", 999.0)) <= float(j_ref.get("hpwl_before_mm", 0.0)) + 1e-3
                )

            # 59b. Edge-overhanging connector + regions[] + routing_budget rules-only -> CUTLINE_SKIPPED_NO_NETS (exit 0)
            ovh_pcb = tmp / "overhang_rules_only.kicad_pcb"
            ovh_pcb.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
                '  (gr_rect (start 0 0) (end 50 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (footprint "Connector:EdgeConn" (layer "F.Cu") (at 2.0 15.0 0) (locked)\n'
                '    (property "Reference" "J_EDGE")\n'
                '    (fp_rect (start -3.5 -4.0) (end 3.0 4.0) (layer "F.CrtYd"))\n'
                '    (pad "1" smd rect (at 1.0 -1.0) (size 1.0 0.8) (layers "F.Cu"))\n'
                '    (pad "2" smd rect (at 1.0 1.0) (size 1.0 0.8) (layers "F.Cu"))\n'
                '  )\n'
                '  (footprint "Analog:OpAmp" (layer "F.Cu") (at 10.0 10.0 0)\n'
                '    (property "Reference" "U_A1")\n'
                '    (fp_rect (start -2.0 -2.0) (end 2.0 2.0) (layer "F.CrtYd"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            ovh_override = tmp / "ovh_override.json"
            ovh_override.write_text(
                json.dumps({
                    "regions": [
                        {"id": "ANALOG", "x_min_mm": 30.0, "y_min_mm": 5.0, "width_mm": 18.0, "height_mm": 20.0, "prefixes": ["U_A"]},
                    ],
                    "routing_budget": {
                        "signal_layers": 2,
                        "track_width_mm": 0.15,
                        "clearance_mm": 0.15,
                    },
                }),
                encoding="utf-8",
            )
            rc_ovh, out_ovh, _, _ = _run([
                py, str(s_unsat), "--from-pcb", str(ovh_pcb), "--input", str(ovh_override), "--mode", "legalize",
            ])
            j_ovh = json.loads(out_ovh) if out_ovh.strip().startswith("{") else {}
            ovh_ok = False
            if rc_ovh == 0 and "U_A1" in (j_ovh.get("poses") or {}):
                ua = j_ovh["poses"]["U_A1"]
                in_analog = (32.0 - 1e-3 <= ua["x_mm"] <= 46.0 + 1e-3) and (7.0 - 1e-3 <= ua["y_mm"] <= 23.0 + 1e-3)
                notices = j_ovh.get("notices") or []
                has_ovh = any(n.get("code") == "EDGE_OVERHANG_INFERRED" and n.get("ref") == "J_EDGE" for n in notices)
                has_cut_skip = (
                    (j_ovh.get("cutline_capacity") or {}).get("status") == "SKIPPED_NO_NETS"
                    and any(n.get("code") == "CUTLINE_SKIPPED_NO_NETS" for n in notices)
                )
                ovh_ok = in_analog and has_ovh and has_cut_skip

            # 59c. Negative: UNSAT tight window -> exit 3 with actionable relaxation_suggestions[]
            unsat_spec_f = tmp / "unsat_relax.json"
            unsat_spec_f.write_text(
                json.dumps({
                    "board": {"width_mm": 30.0, "height_mm": 30.0},
                    "components": [
                        {"ref": "U1", "width_mm": 6.0, "depth_mm": 6.0, "fixed": True, "x_mm": 15.0, "y_mm": 15.0},
                        {"ref": "U2", "width_mm": 4.0, "depth_mm": 4.0, "target_x_mm": 16.0, "target_y_mm": 15.0, "window_mm": 0.5},
                    ],
                }),
                encoding="utf-8",
            )
            rc_un, out_un, _, _ = _run([py, str(s_unsat), "--input", str(unsat_spec_f)])
            j_un = json.loads(out_un) if out_un.strip().startswith("{") else {}
            sugs = j_un.get("relaxation_suggestions") or []
            unsat_ok = (
                rc_un == 3
                and len(sugs) >= 1
                and any("Expand window on U2" in str(s) for s in sugs)
                and len(j_un.get("sufficient_conflict_core") or []) >= 1
            )

        ok = syn_ok and ovh_ok and unsat_ok
        return _case(
            "59_v7b_place_synthesize_hpwl_lns_overhang_and_rules_only",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "synthesize_rc": rc_syn,
                "refine_rc": rc_ref,
                "synthesize_hpwl_before": j_syn.get("hpwl_before_mm"),
                "synthesize_hpwl_after": j_syn.get("hpwl_after_mm"),
                "refine_lns_rounds": j_ref.get("lns_rounds"),
                "synthesize_and_lns_ok": syn_ok,
                "overhang_rc": rc_ovh,
                "overhang_ok": ovh_ok,
                "unsat_rc": rc_un,
                "relaxation_suggestions": sugs,
                "unsat_ok": unsat_ok,
            },
        )
    run_isolated("59_v7b_place_synthesize_hpwl_lns_overhang_and_rules_only", c59)

    # 60. Phase 7B routing contract: staged_route.py --layers auto|F.Cu,B.Cu, forbidden-layer candidate
    #     rejection (FORBIDDEN_LAYER_TRACKS), DSN layer patching, and flock single-instance lock (exit 4 ROUTE_ALREADY_RUNNING)
    def c60():
        import fcntl

        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="eval_v7b_c60_") as td:
            tmp = Path(td)
            bin_dir = tmp / "mock_bin"
            bin_dir.mkdir()

            def _mk_exec(p: Path, body: str) -> None:
                p.write_text(body, encoding="utf-8")
                p.chmod(p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

            # Minimal deterministic mock kicad-cli (supports --version, pcb drc with --refill-zones --save-board)
            mock_kcli = bin_dir / "mock_kicad_cli"
            _mk_exec(
                mock_kcli,
                f"""#!{py}
import json, sys
from pathlib import Path
args = sys.argv[1:]
if "--version" in args:
    print("10.0.8")
    sys.exit(0)
if "drc" in args and "--help" in args:
    print("usage: kicad-cli pcb drc [--refill-zones] [--save-board] [--output OUT] [--format json]")
    sys.exit(0)
if "drc" in args:
    out_p = Path(args[args.index("--output") + 1])
    pcb_p = Path(args[-1])
    txt = pcb_p.read_text(encoding="utf-8")
    if "--save-board" in args and "(filled_polygon" not in txt and "(zone " in txt:
        txt = txt.replace('(polygon (pts (xy 1 1) (xy 39 1) (xy 39 29) (xy 1 29)))',
                          '(polygon (pts (xy 1 1) (xy 39 1) (xy 39 29) (xy 1 29)))\\n    (filled_polygon (layer "In1.Cu") (pts (xy 1 1) (xy 39 1) (xy 39 29) (xy 1 29)))')
        pcb_p.write_text(txt, encoding="utf-8")
    unconn = [] if "(segment " in txt else [{{"type": "unconnected_items", "severity": "error", "description": "Unconnected pad", "items": [{{"description": "Pad 1 of R1 on F.Cu", "pos": {{"x": 10.0, "y": 10.0}}}}]}}]
    out_p.write_text(json.dumps({{"violations": [], "unconnected_items": unconn, "schematic_parity": []}}), encoding="utf-8")
    sys.exit(0)
sys.exit(0)
""",
            )
            mock_tm_ok = bin_dir / "mock_tm_ok"
            _mk_exec(
                mock_tm_ok,
                f"""#!{py}
import sys
from pathlib import Path
args = sys.argv[1:]
if args and args[0] == "return-paths":
    sys.exit(0)
assert "--no-tracks-on" in args and "In1.Cu" in args, f"Expected --no-tracks-on In1.Cu: {{args}}"
in_pcb = Path(args[1])
out_pcb = Path(args[args.index("--output") + 1])
txt = in_pcb.read_text(encoding="utf-8")
txt = txt.replace('  (zone ', '  (segment (start 10 10) (end 20 10) (width 0.25) (layer "F.Cu") (net 2))\\n  (zone ')
out_pcb.write_text(txt, encoding="utf-8")
print("250 expansions")
sys.exit(0)
""",
            )
            mock_tm_bad = bin_dir / "mock_tm_forbidden"
            _mk_exec(
                mock_tm_bad,
                f"""#!{py}
import sys
from pathlib import Path
args = sys.argv[1:]
if args and args[0] == "return-paths":
    sys.exit(0)
assert "--no-tracks-on" in args and "In1.Cu" in args, f"Expected --no-tracks-on In1.Cu: {{args}}"
in_pcb = Path(args[1])
out_pcb = Path(args[args.index("--output") + 1])
txt = in_pcb.read_text(encoding="utf-8")
txt = txt.replace('  (zone ', '  (segment (start 10 10) (end 20 10) (width 0.25) (layer "In1.Cu") (net 2))\\n  (zone ')
out_pcb.write_text(txt, encoding="utf-8")
print("400 expansions")
sys.exit(0)
""",
            )

            def _mk_4l_board(sub: Path) -> Path:
                sub.mkdir(parents=True, exist_ok=True)
                p = sub / "board.kicad_pcb"
                p.write_text(
                    '(kicad_pcb (version 20241229)\n'
                    '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
                    '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                    '  (net 0 "") (net 1 "GND") (net 2 "SIG_A")\n'
                    '  (footprint "R:1" (layer "F.Cu") (at 10 10)\n'
                    '    (property "Reference" "R1")\n'
                    '    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 2 "SIG_A"))\n'
                    '  )\n'
                    '  (footprint "R:2" (layer "F.Cu") (at 20 10)\n'
                    '    (property "Reference" "R2")\n'
                    '    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 2 "SIG_A"))\n'
                    '  )\n'
                    '  (zone (net 1) (net_name "GND") (layer "In1.Cu")\n'
                    '    (polygon (pts (xy 1 1) (xy 39 1) (xy 39 29) (xy 1 29)))\n'
                    '  )\n'
                    ')\n',
                    encoding="utf-8",
                )
                (sub / "board.kicad_pro").write_text('{"board":{}}', encoding="utf-8")
                return p

            # Positive 1: --layers auto detects In1.Cu plane, passes --no-tracks-on In1.Cu, routes cleanly on F.Cu -> exit 0
            pcb_auto = _mk_4l_board(tmp / "p_auto")
            rc_auto, out_auto, _, _ = _run(
                [py, str(s_route), "--pcb", str(pcb_auto), "--layers", "auto", "--router", "tracemaker", "--max-passes", "1", "--timeout", "30"],
                env={"PCB_KICAD_CLI": str(mock_kcli), "PCB_TRACEMAKER_CMD": str(mock_tm_ok)},
            )
            j_auto = json.loads(out_auto) if out_auto.strip().startswith("{") else {}
            lp_auto = j_auto.get("layer_policy") or {}
            p_auto = ((j_auto.get("stages") or {}).get("stage2_bulk_passes") or [{}])[0]
            auto_ok = (
                rc_auto == 0
                and lp_auto.get("allowed_layers") == ["F.Cu", "B.Cu"]
                and lp_auto.get("excluded_layers") == ["In1.Cu"]
                and "--no-tracks-on" in (p_auto.get("cmd") or [])
                and p_auto.get("accepted") is True
                and '(layer "F.Cu")' in pcb_auto.read_text(encoding="utf-8")
            )

            # Negative 1: Forbidden-layer candidate rejection (FORBIDDEN_LAYER_TRACKS) under --layers F.Cu,B.Cu
            pcb_forb = _mk_4l_board(tmp / "p_forb")
            sha_forb_0 = _sha256(pcb_forb)
            rc_forb, out_forb, _, _ = _run(
                [py, str(s_route), "--pcb", str(pcb_forb), "--layers", "F.Cu,B.Cu", "--router", "tracemaker", "--max-passes", "1", "--timeout", "30"],
                env={"PCB_KICAD_CLI": str(mock_kcli), "PCB_TRACEMAKER_CMD": str(mock_tm_bad)},
            )
            j_forb = json.loads(out_forb) if out_forb.strip().startswith("{") else {}
            p_forb = ((j_forb.get("stages") or {}).get("stage2_bulk_passes") or [{}])[0]
            forb_ok = (
                rc_forb != 0
                and (j_forb.get("layer_policy") or {}).get("allowed_layers") == ["F.Cu", "B.Cu"]
                and (j_forb.get("layer_policy") or {}).get("excluded_layers") == ["In1.Cu"]
                and p_forb.get("accepted") is False
                and any("FORBIDDEN_LAYER_TRACKS" in str(r) for r in (p_forb.get("reject_reasons") or []))
                and '(layer "In1.Cu") (net 2)' not in pcb_forb.read_text(encoding="utf-8")
                and (_sha256(pcb_forb) == sha_forb_0 or '(segment ' not in pcb_forb.read_text(encoding="utf-8"))
            )

            # Positive 2: DSN layer patching converts forbidden signal layer to power while preserving allowed layers
            dsn_f = tmp / "sample.dsn"
            dsn_f.write_text('(pcb board (structure (layer "F.Cu" (type signal)) (layer "In1.Cu" (type signal)) (layer "B.Cu" (type signal))))\n', encoding="utf-8")
            dsn_code = (
                "import json, sys\n"
                "from pathlib import Path\n"
                f"sys.path.insert(0, {str(s_route_algos.parent)!r})\n"
                "import route_algorithms as ra\n"
                f"p = Path({str(dsn_f)!r})\n"
                "r1 = ra.patch_dsn_forbidden_layers(p, ['In1.Cu'])\n"
                "txt = p.read_text(encoding='utf-8')\n"
                "r2 = ra.patch_dsn_forbidden_layers(p, ['In1.Cu'])\n"
                "print(json.dumps({'r1': r1, 'r2': r2, 'txt': txt}))\n"
            )
            rc_dsn, out_dsn, _, _ = _run([py, "-c", dsn_code])
            j_dsn = json.loads(out_dsn) if out_dsn.strip().startswith("{") else {}
            dsn_ok = (
                rc_dsn == 0
                and (j_dsn.get("r1") or {}).get("patched") is True
                and '(layer "In1.Cu" (type power))' in str(j_dsn.get("txt", ""))
                and '(layer "F.Cu" (type signal))' in str(j_dsn.get("txt", ""))
                and (j_dsn.get("r2") or {}).get("patched") is False
            )

            # Negative 2: flock single-instance lock -> exit 4 ROUTE_ALREADY_RUNNING, then succeeds after unlock
            pcb_lk = _mk_4l_board(tmp / "p_flock")
            lock_fh = (pcb_lk.parent / ".pcb-route.lock").open("a+", encoding="utf-8")
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                rc_lk, out_lk, _, _ = _run(
                    [py, str(s_route), "--pcb", str(pcb_lk), "--layers", "F.Cu,B.Cu", "--router", "tracemaker", "--max-passes", "1", "--timeout", "30"],
                    env={"PCB_KICAD_CLI": str(mock_kcli), "PCB_TRACEMAKER_CMD": str(mock_tm_ok)},
                )
            finally:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                lock_fh.close()
            j_lk = json.loads(out_lk) if out_lk.strip().startswith("{") else {}
            rc_lk_after, _, _, _ = _run(
                [py, str(s_route), "--pcb", str(pcb_lk), "--layers", "F.Cu,B.Cu", "--router", "tracemaker", "--max-passes", "1", "--timeout", "30"],
                env={"PCB_KICAD_CLI": str(mock_kcli), "PCB_TRACEMAKER_CMD": str(mock_tm_ok)},
            )
            flock_ok = (
                rc_lk == 4
                and j_lk.get("status") == "ROUTE_ALREADY_RUNNING"
                and any(f.get("code") == "ROUTE_ALREADY_RUNNING" for f in (j_lk.get("findings") or []))
                and rc_lk_after == 0
            )

        ok = auto_ok and forb_ok and dsn_ok and flock_ok
        return _case(
            "60_v7b_route_layers_contract_and_flock_exclusion",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "layers_auto_rc": rc_auto,
                "layers_auto_ok": auto_ok,
                "forbidden_reject_rc": rc_forb,
                "forbidden_reject_ok": forb_ok,
                "dsn_patch_ok": dsn_ok,
                "flock_conflict_rc": rc_lk,
                "flock_after_unlock_rc": rc_lk_after,
                "flock_ok": flock_ok,
            },
        )
    run_isolated("60_v7b_route_layers_contract_and_flock_exclusion", c60)

    # 61. Phase 7B diff-pair routing: route_algorithms.py & staged_route.py multi-pad Connector->TVS->IC
    #     octilinear coupled centerline A*, inline TVS feed-through, trombone skew compensation,
    #     auto-locking ((locked yes) + lock_ledger), AND DIFF_CHAIN_ORDER_PLACEMENT_CONFLICT detection
    def c61():
        t0 = time.monotonic()
        rc_ra, out_ra, _, _ = _run([py, str(s_route_algos), "--self-test"])
        j_ra = json.loads(out_ra) if out_ra.strip().startswith("{") else {}
        ra_st_ok = (
            rc_ra == 0
            and j_ra.get("status") == "PASS"
            and j_ra.get("tests_passed") == j_ra.get("tests_total")
            and int(j_ra.get("tests_total") or 0) >= 7
        )

        with tempfile.TemporaryDirectory(prefix="eval_v7b_c61_") as td:
            tmp = Path(td)
            bin_dir = tmp / "mock_bin"
            bin_dir.mkdir()

            def _mk_exec(p: Path, body: str) -> None:
                p.write_text(body, encoding="utf-8")
                p.chmod(p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

            # Mock kicad-cli + noop KRT (defers diff pair to Stage 1.5!) + noop tracemaker
            mock_kcli = bin_dir / "mock_kicad_cli"
            _mk_exec(
                mock_kcli,
                f"""#!{py}
import json, sys
from pathlib import Path
args = sys.argv[1:]
if "--version" in args:
    print("10.0.8")
    sys.exit(0)
if "drc" in args and "--help" in args:
    print("usage: kicad-cli pcb drc [--refill-zones] [--save-board] [--output OUT] [--format json]")
    sys.exit(0)
if "drc" in args:
    out_p = Path(args[args.index("--output") + 1])
    pcb_p = Path(args[-1])
    txt = pcb_p.read_text(encoding="utf-8")
    if "--save-board" in args and "(filled_polygon" not in txt and "(zone " in txt:
        txt = txt.replace('(polygon (pts (xy 1 1) (xy 47 1) (xy 47 29) (xy 1 29)))',
                          '(polygon (pts (xy 1 1) (xy 47 1) (xy 47 29) (xy 1 29)))\\n    (filled_polygon (layer "In1.Cu") (pts (xy 1 1) (xy 47 1) (xy 47 29) (xy 1 29)))')
        pcb_p.write_text(txt, encoding="utf-8")
    has_p = '(segment ' in txt and '(net 1)' in txt
    has_n = '(segment ' in txt and '(net 2)' in txt
    unconn = [] if (has_p and has_n) else [{{"type": "unconnected_items", "severity": "error", "description": "Unconnected diff pair", "items": [{{"description": "Pad 1 of J1", "pos": {{"x": 6.0, "y": 12.0}}}}]}}]
    out_p.write_text(json.dumps({{"violations": [], "unconnected_items": unconn, "schematic_parity": []}}), encoding="utf-8")
    sys.exit(0)
sys.exit(0)
""",
            )
            mock_krt = bin_dir / "mock_krt_noop"
            _mk_exec(
                mock_krt,
                f"""#!{py}
import shutil, sys
args = sys.argv[1:]
if "--help" in args:
    print("usage: route.py [--output OUT] [--escalation {{off,board,fab}}] [--layers ...]")
    sys.exit(0)
shutil.copy2(args[0], args[args.index("--output") + 1])
sys.exit(0)
""",
            )
            mock_tm = bin_dir / "mock_tm_noop"
            _mk_exec(
                mock_tm,
                f"""#!{py}
import shutil, sys
args = sys.argv[1:]
if args and args[0] == "return-paths":
    sys.exit(0)
shutil.copy2(args[1], args[args.index("--output") + 1])
sys.exit(0)
""",
            )

            # Positive: 4-pad reversible Connector J1 -> inline TVS D1 -> asymmetric-pad IC U1 with obstacle R9
            p_dir = tmp / "diff_ok"
            p_dir.mkdir()
            pcb_ok = p_dir / "diff_chain.kicad_pcb"
            pcb_ok.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
                '  (gr_rect (start 0 0) (end 48 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (net 0 "") (net 1 "DP_P") (net 2 "DP_N") (net 3 "GND") (net 4 "OBS_NET")\n'
                '  (footprint "Conn:Reversible" (layer "F.Cu") (at 6 12)\n'
                '    (property "Reference" "J1")\n'
                '    (pad "A6" smd rect (at 0 0.35) (size 0.35 0.30) (layers "F.Cu") (net 1 "DP_P"))\n'
                '    (pad "B6" smd rect (at 0.5 0.35) (size 0.35 0.30) (layers "F.Cu") (net 1 "DP_P"))\n'
                '    (pad "A7" smd rect (at 0 -0.35) (size 0.35 0.30) (layers "F.Cu") (net 2 "DP_N"))\n'
                '    (pad "B7" smd rect (at 0.5 -0.35) (size 0.35 0.30) (layers "F.Cu") (net 2 "DP_N"))\n'
                '  )\n'
                '  (footprint "Prot:TVS" (layer "F.Cu") (at 18 12)\n'
                '    (property "Reference" "D1")\n'
                '    (pad "1" smd rect (at 0 0.35) (size 0.35 0.30) (layers "F.Cu") (net 1 "DP_P"))\n'
                '    (pad "2" smd rect (at 0 -0.35) (size 0.35 0.30) (layers "F.Cu") (net 2 "DP_N"))\n'
                '  )\n'
                '  (footprint "Block:Obstacle" (layer "F.Cu") (at 27 14)\n'
                '    (property "Reference" "R9")\n'
                '    (pad "1" smd rect (at 0 0) (size 1.6 1.6) (layers "F.Cu") (net 4 "OBS_NET"))\n'
                '  )\n'
                '  (footprint "Pkg:IC" (layer "F.Cu") (at 38 12)\n'
                '    (property "Reference" "U1")\n'
                '    (pad "1" smd rect (at 1.4 0.35) (size 0.35 0.30) (layers "F.Cu") (net 1 "DP_P"))\n'
                '    (pad "2" smd rect (at 0.0 -0.35) (size 0.35 0.30) (layers "F.Cu") (net 2 "DP_N"))\n'
                '  )\n'
                '  (zone (net 3) (net_name "GND") (layer "In1.Cu")\n'
                '    (polygon (pts (xy 1 1) (xy 47 1) (xy 47 29) (xy 1 29)))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            (p_dir / "diff_chain.kicad_pro").write_text('{"board":{}}', encoding="utf-8")
            emc_spec_f = p_dir / "emc_spec.json"
            emc_spec_f.write_text(
                json.dumps({"diff_pairs": [{"p": "DP_P", "n": "DP_N", "target_gap_mm": 0.15, "min_coupling": 0.70, "max_skew_mm": 0.25}]}),
                encoding="utf-8",
            )
            rc_dp, out_dp, _, _ = _run(
                [
                    py, str(s_route), "--pcb", str(pcb_ok),
                    "--diff-pairs", "DP_P:DP_N", "--emc-spec", str(emc_spec_f),
                    "--router", "tracemaker", "--max-passes", "1", "--timeout", "30",
                ],
                env={"PCB_KICAD_CLI": str(mock_kcli), "PCB_KRT_CMD": str(mock_krt), "PCB_TRACEMAKER_CMD": str(mock_tm)},
            )
            j_dp = json.loads(out_dp) if out_dp.strip().startswith("{") else {}
            s15 = ((j_dp.get("stages") or {}).get("stage1_5_coupled_diff_pairs") or [{}])[0]
            dp_pos_ok = (
                rc_dp == 0
                and s15.get("accepted") is True
                and s15.get("waypoints") == ["J1", "D1", "U1"]
                and float(s15.get("coupled_ratio", 0.0)) >= 0.70
                and int(s15.get("trombone_bumps", 0)) >= 1
                and float(s15.get("skew_before_mm", 0.0)) > 0.5
                and float(s15.get("skew_mm", 9.9)) <= 0.25
                and s15.get("locked") is True
                and len(j_dp.get("lock_ledger") or []) == 1
                and "(locked yes)" in pcb_ok.read_text(encoding="utf-8")
            )

            # Negative: ESD TVS D1 placed behind IC U1 -> DIFF_CHAIN_ORDER_PLACEMENT_CONFLICT
            bad_dir = tmp / "diff_bad_esd"
            bad_dir.mkdir()
            pcb_bad = bad_dir / "bad_esd.kicad_pcb"
            pcb_bad.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
                '  (gr_rect (start 0 0) (end 48 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (net 0 "") (net 1 "DP_P") (net 2 "DP_N") (net 3 "GND")\n'
                '  (footprint "Conn:C" (layer "F.Cu") (at 5 12)\n'
                '    (property "Reference" "J1")\n'
                '    (pad "1" smd rect (at 0 0.35) (size 0.35 0.30) (layers "F.Cu") (net 1 "DP_P"))\n'
                '    (pad "2" smd rect (at 0 -0.35) (size 0.35 0.30) (layers "F.Cu") (net 2 "DP_N"))\n'
                '  )\n'
                '  (footprint "Pkg:IC" (layer "F.Cu") (at 20 12)\n'
                '    (property "Reference" "U1")\n'
                '    (pad "1" smd rect (at 0 0.35) (size 0.35 0.30) (layers "F.Cu") (net 1 "DP_P"))\n'
                '    (pad "2" smd rect (at 0 -0.35) (size 0.35 0.30) (layers "F.Cu") (net 2 "DP_N"))\n'
                '  )\n'
                '  (footprint "Prot:TVS" (layer "F.Cu") (at 34 12)\n'
                '    (property "Reference" "D1")\n'
                '    (pad "1" smd rect (at 0 0.35) (size 0.35 0.30) (layers "F.Cu") (net 1 "DP_P"))\n'
                '    (pad "2" smd rect (at 0 -0.35) (size 0.35 0.30) (layers "F.Cu") (net 2 "DP_N"))\n'
                '  )\n'
                '  (zone (net 3) (net_name "GND") (layer "In1.Cu")\n'
                '    (polygon (pts (xy 1 1) (xy 47 1) (xy 47 29) (xy 1 29)))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            (bad_dir / "bad_esd.kicad_pro").write_text('{"board":{}}', encoding="utf-8")
            rc_bad, out_bad, _, _ = _run(
                [
                    py, str(s_route), "--pcb", str(pcb_bad),
                    "--diff-pairs", "DP_P:DP_N", "--emc-spec", str(emc_spec_f),
                    "--router", "tracemaker", "--max-passes", "1", "--timeout", "30",
                ],
                env={"PCB_KICAD_CLI": str(mock_kcli), "PCB_KRT_CMD": str(mock_krt), "PCB_TRACEMAKER_CMD": str(mock_tm)},
            )
            j_bad = json.loads(out_bad) if out_bad.strip().startswith("{") else {}
            conf_findings = [
                f for f in (j_bad.get("findings") or [])
                if isinstance(f, dict) and f.get("code") == "DIFF_CHAIN_ORDER_PLACEMENT_CONFLICT" and f.get("component") == "D1"
            ]
            dp_neg_ok = len(conf_findings) >= 1

            # RC2 regressions:
            # (a) compare_drc_reports(..., errors_only=True) returns no_new_violations=True when only
            #     warning-severity silk_over_copper is capped (blocking_capped_types == [])
            # (b) nudge_vippos_off_pads moves an SMD-pad VIPPO off-pad cleanly (vippos_remaining == 0)
            rc2_probe = (
                "import json, sys\n"
                f"sys.path.insert(0, {str(skills_root / 'pcb-verify-sim' / 'scripts')!r})\n"
                f"sys.path.insert(0, {str(skills_root / 'pcb-route' / 'scripts')!r})\n"
                "from kicad_drc_adapter import analyze_drc_report, compare_drc_reports\n"
                "from route_algorithms import nudge_vippos_off_pads\n"
                "warns = [{'type': 'silk_over_copper', 'severity': 'warning', 'description': 'Silk over copper', "
                "'items': [{'description': f'Ref R{i}', 'pos': {'x': float(i), 'y': 1.0}}]} for i in range(199)]\n"
                "base_r = {'violations': warns, 'unconnected_items': [], 'schematic_parity': []}\n"
                "cand_r = {'violations': list(warns), 'unconnected_items': [], 'schematic_parity': []}\n"
                "an = analyze_drc_report(base_r)\n"
                "cmp_err = compare_drc_reports(base_r, cand_r, errors_only=True)\n"
                "vippo_pcb = (\n"
                "  '(kicad_pcb (version 20241229)\\n'\n"
                "  '  (layers (0 \"F.Cu\" signal) (31 \"B.Cu\" signal) (44 \"Edge.Cuts\" user))\\n'\n"
                "  '  (gr_rect (start 0 0) (end 40 30) (layer \"Edge.Cuts\") (stroke (width 0.1)))\\n'\n"
                "  '  (net 0 \"\") (net 1 \"SIG\")\\n'\n"
                "  '  (footprint \"Pkg:Res\" (layer \"F.Cu\") (at 15 15)\\n'\n"
                "  '    (property \"Reference\" \"R1\")\\n'\n"
                "  '    (pad \"1\" smd rect (at 0 0) (size 1.0 1.0) (layers \"F.Cu\" \"F.Paste\" \"F.Mask\") (net 1 \"SIG\"))\\n'\n"
                "  '  )\\n'\n"
                "  '  (via (at 15 15) (size 0.6) (drill 0.3) (layers \"F.Cu\" \"B.Cu\") (net 1))\\n'\n"
                "  '  (segment (start 15 15) (end 25 15) (width 0.25) (layer \"B.Cu\") (net 1))\\n'\n"
                "  ')\\n'\n"
                ")\n"
                "nudge = nudge_vippos_off_pads(vippo_pcb)\n"
                "print(json.dumps({\n"
                "  'blocking_capped_types': an.get('blocking_capped_types'),\n"
                "  'capped_types': an.get('capped_types'),\n"
                "  'no_new_violations': cmp_err.get('no_new_violations'),\n"
                "  'vippo_ok': nudge.get('ok'),\n"
                "  'vippos_detected': nudge.get('vippos_detected'),\n"
                "  'vippos_repaired': nudge.get('vippos_repaired'),\n"
                "  'vippos_remaining': nudge.get('vippos_remaining'),\n"
                "}))\n"
            )
            rc_rc2, out_rc2, _, _ = _run([py, "-c", rc2_probe])
            j_rc2 = json.loads(out_rc2) if out_rc2.strip().startswith("{") else {}
            rc2_drc_vippo_ok = (
                rc_rc2 == 0
                and j_rc2.get("blocking_capped_types") == []
                and "silk_over_copper" in (j_rc2.get("capped_types") or [])
                and j_rc2.get("no_new_violations") is True
                and j_rc2.get("vippo_ok") is True
                and j_rc2.get("vippos_detected") == 1
                and j_rc2.get("vippos_repaired") == 1
                and j_rc2.get("vippos_remaining") == 0
            )

        ok = ra_st_ok and dp_pos_ok and dp_neg_ok and rc2_drc_vippo_ok
        return _case(
            "61_v7b_route_diff_chain_coupled_astar_trombone_and_autolock",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "route_algorithms_selftest_ok": ra_st_ok,
                "staged_diff_rc": rc_dp,
                "waypoints": s15.get("waypoints"),
                "coupled_ratio": s15.get("coupled_ratio"),
                "skew_before_mm": s15.get("skew_before_mm"),
                "skew_mm": s15.get("skew_mm"),
                "trombone_bumps": s15.get("trombone_bumps"),
                "locked": s15.get("locked"),
                "lock_ledger_len": len(j_dp.get("lock_ledger") or []),
                "diff_pos_ok": dp_pos_ok,
                "esd_conflict_rc": rc_bad,
                "esd_conflict_detected": dp_neg_ok,
                "rc2_drc_vippo_probe": j_rc2,
                "rc2_drc_vippo_ok": rc2_drc_vippo_ok,
            },
        )
    run_isolated("61_v7b_route_diff_chain_coupled_astar_trombone_and_autolock", c61)

    # 62. Phase 7B fanout & via-bank: pcbx route fanout on 0.50 mm pitch QFN under 2oz heavy-copper rules
    #     (all pads fanned out, 0 VIPPO, 0 real KiCad DRC) AND pcbx route via-bank --net ... --target-a 6.0
    #     placing DRC-clean parallel off-pad stitching vias (plus blocked/missing-net negative paths)
    def c62():
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="eval_v7b_c62_") as td:
            tmp = Path(td)

            # 62a. 0.50 mm pitch 16-pad QFN under 2oz heavy-copper rules (0.19 mm clr/track, 0.50/0.25 mm via)
            q_dir = tmp / "qfn_2oz"
            q_dir.mkdir()
            qfn_pads = ['    (pad "17" smd rect (at 0 0) (size 2.0 2.0) (layers "F.Cu" "F.Mask") (net 1 "GND"))']
            net_decls = ['  (net 0 "")', '  (net 1 "GND")']
            nid, pnum = 2, 1
            for k in range(4):
                off = -0.75 + k * 0.50
                for px, py_p, sx, sy in (
                    (off, -2.0, 0.25, 0.65),
                    (off, 2.0, 0.25, 0.65),
                    (-2.0, off, 0.65, 0.25),
                    (2.0, off, 0.65, 0.25),
                ):
                    net_decls.append(f'  (net {nid} "IO_{pnum}")')
                    qfn_pads.append(
                        f'    (pad "{pnum}" smd rect (at {px:.2f} {py_p:.2f}) (size {sx:.2f} {sy:.2f}) (layers "F.Cu" "F.Mask") (net {nid} "IO_{pnum}"))'
                    )
                    nid += 1
                    pnum += 1
            qfn_pcb = q_dir / "qfn2oz.kicad_pcb"
            qfn_pcb_text = (
                '(kicad_pcb (version 20241229)\n'
                '  (general (thickness 1.6))\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user) (39 "F.Mask" user))\n'
                '  (gr_rect (start 0 0) (end 40 40) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                + "\n".join(net_decls) + "\n"
                '  (footprint "Pkg:QFN16_0.5mm" (layer "F.Cu") (at 20 20)\n'
                '    (property "Reference" "U1")\n'
                + "\n".join(qfn_pads) + "\n"
                '  )\n'
                '  (zone (net 1) (net_name "GND") (layer "In1.Cu") (min_thickness 0.25)\n'
                '    (connect_pads (clearance 0.2)) (fill yes (thermal_gap 0.2) (thermal_bridge_width 0.3))\n'
                '    (polygon (pts (xy 2 2) (xy 38 2) (xy 38 38) (xy 2 38)))\n'
                '  )\n'
                ')\n'
            )
            qfn_pcb.write_text(qfn_pcb_text, encoding="utf-8")
            (q_dir / "qfn2oz.kicad_pro").write_text(
                json.dumps({
                    "board": {
                        "design_settings": {
                            "rules": {
                                "min_clearance": 0.19,
                                "min_track_width": 0.19,
                                "min_via_diameter": 0.50,
                                "min_through_hole_diameter": 0.25,
                                "min_copper_edge_clearance": 0.30,
                            }
                        }
                    }
                }),
                encoding="utf-8",
            )

            rc_fo, out_fo, err_fo, _ = _run(
                [py, str(pcbx_bin), "route", "fanout", "--pcb", str(qfn_pcb), "--fanout-refs", "U1", "--timeout", "60"],
                env=pcbx_env,
            )
            j_fo, sent_fo = _parse_pcbx_output(out_fo, err_fo)
            fo_stage = (j_fo.get("stages") or {}).get("stage0_5_staggered_fanout") or {}
            fo_final_drc = ((j_fo.get("stages") or {}).get("stage4_audit") or {}).get("drc") or {}
            fo_u1 = (fo_stage.get("refs") or [{}])[0]
            qfn_via_cnt = len(re.findall(r"\(via(?:\s|$)", qfn_pcb.read_text(encoding="utf-8")))
            fanout_pos_ok = (
                rc_fo == 0
                and "PCBX_RESULT " not in out_fo
                and isinstance(json.loads(out_fo), dict)
                and "PCBX_RESULT verb=route-fanout status=PASS exit=0" in sent_fo
                and sent_fo in err_fo
                and fo_stage.get("accepted") is True
                and fo_stage.get("total_pads_fanned_out") == 16
                and fo_stage.get("total_vias_added") == 16
                and fo_u1.get("stagger_rows") == 2
                and fo_stage.get("vippo_count") == 0
                and fo_final_drc.get("drc_errors") == 0
                and qfn_via_cnt == 16
            )

            # Negative 1: QFN enclosed in full via/track keepout -> synthesize_staggered_fanout blocks all 16 pads (0 vias added)
            qfn_blk = tmp / "qfn_blocked.kicad_pcb"
            qfn_blk.write_text(
                qfn_pcb_text.replace(
                    '  (zone (net 1)',
                    '  (zone (net 0) (net_name "") (layers "*.Cu")\n'
                    '    (keepout (tracks not_allowed) (vias not_allowed) (pads allowed) (copperpour allowed) (footprints allowed))\n'
                    '    (polygon (pts (xy 5 5) (xy 35 5) (xy 35 35) (xy 5 35)))\n'
                    '  )\n  (zone (net 1)',
                ),
                encoding="utf-8",
            )
            blk_code = (
                "import json, sys\n"
                "from pathlib import Path\n"
                f"sys.path.insert(0, {str(s_route_algos.parent)!r})\n"
                "import route_algorithms as ra\n"
                f"res = ra.synthesize_staggered_fanout(Path({str(qfn_blk)!r}), refs=['U1'], via_dia_mm=0.50, via_drill_mm=0.25, clearance_mm=0.19, track_width_mm=0.19)\n"
                "print(json.dumps(res))\n"
            )
            rc_blk, out_blk, _, _ = _run([py, "-c", blk_code])
            j_blk = json.loads(out_blk) if out_blk.strip().startswith("{") else {}
            fanout_neg_ok = (
                rc_blk == 0
                and j_blk.get("total_pads_blocked") == 16
                and j_blk.get("total_vias_added") == 0
            )

            # 62b. Positive 2: pcbx route via-bank --net VBUS_20V --target-a 6.0 -> 8 off-pad DRC-clean vias (0 DRC)
            vb_dir = tmp / "via_bank_6a"
            vb_dir.mkdir()
            vb_pcb = vb_dir / "viabank6a.kicad_pcb"
            vb_pcb.write_text(
                '(kicad_pcb (version 20260206)\n'
                '  (general (thickness 1.6))\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user) (39 "F.Mask" user))\n'
                '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (zone (net "VBUS_20V") (net_name "VBUS_20V") (layer "F.Cu") (min_thickness 0.25)\n'
                '    (connect_pads (clearance 0.2)) (fill yes (thermal_gap 0.2) (thermal_bridge_width 0.3))\n'
                '    (polygon (pts (xy 4 4) (xy 28 4) (xy 28 26) (xy 4 26)))\n'
                '  )\n'
                '  (zone (net "VBUS_20V") (net_name "VBUS_20V") (layer "B.Cu") (min_thickness 0.25)\n'
                '    (connect_pads (clearance 0.2)) (fill yes (thermal_gap 0.2) (thermal_bridge_width 0.3))\n'
                '    (polygon (pts (xy 4 4) (xy 28 4) (xy 28 26) (xy 4 26)))\n'
                '  )\n'
                '  (footprint "FET:Q1" (layer "F.Cu") (at 15 15)\n'
                '    (property "Reference" "Q1")\n'
                '    (pad "1" smd rect (at 0 0) (size 2.0 2.0) (layers "F.Cu" "F.Mask") (net "VBUS_20V"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            (vb_dir / "viabank6a.kicad_pro").write_text(
                json.dumps({
                    "board": {
                        "design_settings": {
                            "rules": {
                                "min_clearance": 0.15,
                                "min_track_width": 0.15,
                                "min_via_diameter": 0.50,
                                "min_through_hole_diameter": 0.25,
                                "min_copper_edge_clearance": 0.30,
                            }
                        }
                    }
                }),
                encoding="utf-8",
            )
            rc_vb, out_vb, err_vb, _ = _run(
                [
                    py, str(pcbx_bin), "route", "via-bank",
                    "--pcb", str(vb_pcb), "--net", "VBUS_20V", "--target-a", "6.0",
                    "--near", "15,15", "--max-a", "1.0", "--timeout", "60",
                ],
                env=pcbx_env,
            )
            j_vb, sent_vb = _parse_pcbx_output(out_vb, err_vb)
            vb_stage = (j_vb.get("stages") or {}).get("stage3_5_via_bank") or {}
            vb_info = j_vb.get("via_bank") or {}
            vb_final_drc = ((j_vb.get("stages") or {}).get("stage4_audit") or {}).get("drc") or {}
            vb_final_sig = ((j_vb.get("stages") or {}).get("stage4_audit") or {}).get("structure") or {}
            vb_via_cnt = len(re.findall(r"\(via(?:\s|$)", vb_pcb.read_text(encoding="utf-8")))
            vb_pos_ok = (
                rc_vb == 0
                and "PCBX_RESULT " not in out_vb
                and isinstance(json.loads(out_vb), dict)
                and "PCBX_RESULT verb=route-via-bank status=PASS exit=0" in sent_vb
                and sent_vb in err_vb
                and vb_stage.get("accepted") is True
                and vb_info.get("net") == "VBUS_20V"
                and int(vb_info.get("vias_added") or 0) == 8
                and float(vb_info.get("estimated_max_via_a") or 9.9) <= 0.85
                and vb_final_drc.get("drc_errors") == 0
                and vb_final_sig.get("vippo_count") == 0
                and vb_via_cnt == 8
            )

            # Regression (Carbon #1): narrow bottleneck bridge -> reinforce_via_bank adds dual-layer copper straps!
            vb_narrow = tmp / "viabank_narrow_strap.kicad_pcb"
            vb_narrow_out = tmp / "viabank_narrow_strap_out.kicad_pcb"
            vb_narrow.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (general (thickness 1.6))\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
                '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (net 0 "") (net 1 "VBUS_BRIDGE")\n'
                '  (segment (start 8 15) (end 12.6 15) (width 0.8) (layer "F.Cu") (net 1))\n'
                '  (segment (start 12.6 15) (end 20 15) (width 0.8) (layer "B.Cu") (net 1))\n'
                '  (via (at 12.6 15.0) (size 0.5) (drill 0.25) (layers "F.Cu" "B.Cu") (net 1))\n'
                '  (footprint "FET:Q2" (layer "F.Cu") (at 8 15)\n'
                '    (property "Reference" "Q2")\n'
                '    (pad "1" smd rect (at 0 0) (size 1.6 1.6) (layers "F.Cu") (net 1 "VBUS_BRIDGE"))\n'
                '  )\n'
                '  (footprint "IND:L2" (layer "B.Cu") (at 20 15)\n'
                '    (property "Reference" "L2")\n'
                '    (pad "1" smd rect (at 0 0) (size 1.6 1.6) (layers "B.Cu") (net 1 "VBUS_BRIDGE"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            strap_code = (
                "import json, sys\n"
                "from pathlib import Path\n"
                f"sys.path.insert(0, {str(s_route_algos.parent)!r})\n"
                "import route_algorithms as ra\n"
                f"res = ra.reinforce_via_bank(Path({str(vb_narrow)!r}), net='VBUS_BRIDGE', target_a=3.0, near_xy=(12.6, 15.0), max_via_a=1.0, out_pcb=Path({str(vb_narrow_out)!r}))\n"
                "print(json.dumps(res))\n"
            )
            rc_strp, out_strp, _, _ = _run([py, "-c", strap_code])
            j_strp = json.loads(out_strp) if out_strp.strip().startswith("{") else {}
            strap_txt = vb_narrow_out.read_text(encoding="utf-8") if vb_narrow_out.is_file() else ""
            vb_strap_ok = (
                rc_strp == 0
                and j_strp.get("ok") is True
                and int(j_strp.get("vias_added") or 0) >= 2
                and int(j_strp.get("straps_added") or 0) >= 2
                and '(layer "F.Cu")' in strap_txt
                and '(layer "B.Cu")' in strap_txt
                and float(j_strp.get("estimated_max_via_a") or 9.9) <= 0.85
            )

            # Negative 2: pcbx route via-bank with nonexistent net -> exit 4, PCB untouched
            vb_sha_before_neg = _sha256(vb_pcb)
            rc_vb_neg, _, err_vb_neg, _ = _run(
                [
                    py, str(pcbx_bin), "route", "via-bank",
                    "--pcb", str(vb_pcb), "--net", "NONEXISTENT_RAIL", "--target-a", "6.0",
                ],
                env=pcbx_env,
            )
            vb_neg_ok = rc_vb_neg == 4 and _sha256(vb_pcb) == vb_sha_before_neg

        ok = fanout_pos_ok and fanout_neg_ok and vb_pos_ok and vb_strap_ok and vb_neg_ok
        return _case(
            "62_v7b_route_2oz_staggered_fanout_and_via_bank_repair",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "fanout_rc": rc_fo,
                "fanout_pads": fo_stage.get("total_pads_fanned_out"),
                "fanout_vias": fo_stage.get("total_vias_added"),
                "fanout_vippo": fo_stage.get("vippo_count"),
                "fanout_drc_errors": fo_final_drc.get("drc_errors"),
                "fanout_pos_ok": fanout_pos_ok,
                "fanout_blocked_neg_ok": fanout_neg_ok,
                "via_bank_rc": rc_vb,
                "via_bank_vias": vb_info.get("vias_added"),
                "via_bank_max_a": vb_info.get("estimated_max_via_a"),
                "via_bank_drc_errors": vb_final_drc.get("drc_errors"),
                "via_bank_pos_ok": vb_pos_ok,
                "via_bank_strap_vias": j_strp.get("vias_added"),
                "via_bank_straps_added": j_strp.get("straps_added"),
                "via_bank_strap_ok": vb_strap_ok,
                "via_bank_neg_rc": rc_vb_neg,
                "via_bank_neg_ok": vb_neg_ok,
            },
        )
    run_isolated("62_v7b_route_2oz_staggered_fanout_and_via_bank_repair", c62)

    # 63. Phase 7B copper cleaner & polylabel stitcher: pure-MIT zero private KRT imports check,
    #     pcbx route clean (collinear merge + dangling stub/via + redundant cycle removal while protecting
    #     power parallel paths & locked tracks) AND pcbx route stitch (polylabel peak stitching into main
    #     GND plane while strictly refusing to pierce galvanic isolation keepout moat)
    def c63():
        t0 = time.monotonic()

        # Pure-MIT zero private KRT/GPL imports AST check on route_algorithms.py (plus negative AST guard)
        forbidden_route_imports = {"krt", "kicad_routing_tools", "pcbnew", "OCP", "freerouting"}

        def _find_forbidden_route_imports(src: str) -> list[str]:
            tree = ast.parse(src)
            hits: list[str] = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        if top in forbidden_route_imports:
                            hits.append(top)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    top = node.module.split(".")[0]
                    if top in forbidden_route_imports:
                        hits.append(top)
            return hits

        ra_src = s_route_algos.read_text(encoding="utf-8")
        ra_bad_imports = _find_forbidden_route_imports(ra_src)
        neg_krt_hits = _find_forbidden_route_imports(
            "def _bad():\n    import kicad_routing_tools\n    from krt.clean import prune\n"
        )
        mit_ast_ok = (
            len(ra_bad_imports) == 0
            and not FORBIDDEN_HOST_PATH_PATTERN.search(ra_src)
            and not FORBIDDEN_OVERFIT_PATTERN.search(ra_src)
            and set(neg_krt_hits) == {"kicad_routing_tools", "krt"}
        )

        with tempfile.TemporaryDirectory(prefix="eval_v7b_c63_") as td:
            tmp = Path(td)

            # 63a. pcbx route clean: cleans SIG_LOOP (collinear + stub + dead via + 3-seg cycle),
            #      PROTECTS VDD_5V parallel power loop AND PROTECTS locked (locked yes) tracks on SIG_LOCK!
            cl_dir = tmp / "clean_proj"
            cl_dir.mkdir()
            cl_pcb = cl_dir / "clean.kicad_pcb"
            cl_pcb.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (general (thickness 1.6))\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user) (39 "F.Mask" user))\n'
                '  (gr_rect (start 0 0) (end 40 35) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (net 0 "") (net 1 "SIG_LOOP") (net 2 "VDD_5V") (net 3 "SIG_LOCK")\n'
                '  (footprint "R:1" (layer "F.Cu") (at 10 10)\n'
                '    (property "Reference" "R1")\n'
                '    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu" "F.Mask") (net 1 "SIG_LOOP"))\n'
                '    (pad "2" smd rect (at 0 6) (size 0.8 0.8) (layers "F.Cu" "F.Mask") (net 2 "VDD_5V"))\n'
                '    (pad "3" smd rect (at 0 14) (size 0.8 0.8) (layers "F.Cu" "F.Mask") (net 3 "SIG_LOCK"))\n'
                '  )\n'
                '  (footprint "R:2" (layer "F.Cu") (at 20 10)\n'
                '    (property "Reference" "R2")\n'
                '    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu" "F.Mask") (net 1 "SIG_LOOP"))\n'
                '    (pad "2" smd rect (at 0 6) (size 0.8 0.8) (layers "F.Cu" "F.Mask") (net 2 "VDD_5V"))\n'
                '    (pad "3" smd rect (at 0 14) (size 0.8 0.8) (layers "F.Cu" "F.Mask") (net 3 "SIG_LOCK"))\n'
                '  )\n'
                '  (segment (start 10 10) (end 15 10) (width 0.2) (layer "F.Cu") (net 1))\n'
                '  (segment (start 15 10) (end 20 10) (width 0.2) (layer "F.Cu") (net 1))\n'
                '  (segment (start 10 10) (end 10 5) (width 0.2) (layer "F.Cu") (net 1))\n'
                '  (segment (start 10 5) (end 20 5) (width 0.2) (layer "F.Cu") (net 1))\n'
                '  (segment (start 20 5) (end 20 10) (width 0.2) (layer "F.Cu") (net 1))\n'
                '  (segment (start 20 10) (end 24 10) (width 0.2) (layer "F.Cu") (net 1))\n'
                '  (via (at 24 10) (size 0.5) (drill 0.25) (layers "F.Cu" "B.Cu") (net 1))\n'
                '  (segment (start 10 16) (end 20 16) (width 0.5) (layer "F.Cu") (net 2))\n'
                '  (segment (start 10 16) (end 10 20) (width 0.5) (layer "F.Cu") (net 2))\n'
                '  (segment (start 10 20) (end 20 20) (width 0.5) (layer "F.Cu") (net 2))\n'
                '  (segment (start 20 20) (end 20 16) (width 0.5) (layer "F.Cu") (net 2))\n'
                '  (segment (start 10 24) (end 15 24) (width 0.2) (layer "F.Cu") (net 3) (locked yes))\n'
                '  (segment (start 15 24) (end 20 24) (width 0.2) (layer "F.Cu") (net 3) (locked yes))\n'
                '  (segment (start 20 24) (end 24 24) (width 0.2) (layer "F.Cu") (net 3) (locked yes))\n'
                ')\n',
                encoding="utf-8",
            )
            (cl_dir / "clean.kicad_pro").write_text('{"board":{}}', encoding="utf-8")

            rc_cl, out_cl, err_cl, _ = _run(
                [py, str(pcbx_bin), "route", "clean", "--pcb", str(cl_pcb), "--timeout", "60"],
                env=pcbx_env,
            )
            j_cl, sent_cl = _parse_pcbx_output(out_cl, err_cl)
            cl_st = (j_cl.get("stages") or {}).get("stage2_5_clean_redundant_copper") or {}
            cl_drc = ((j_cl.get("stages") or {}).get("stage4_audit") or {}).get("drc") or {}
            cl_after_txt = cl_pcb.read_text(encoding="utf-8")
            # Remaining segments: 1 merged SIG_LOOP + 4 protected VDD_5V + 3 protected locked SIG_LOCK = 8
            # KiCad 10 saves inline `(net "VDD_5V")` while KiCad 9 saves `(net 2)`; accept either format!
            vdd_refs = cl_after_txt.count('(net "VDD_5V")') + cl_after_txt.count("(net 2)")
            lock_refs = cl_after_txt.count('(net "SIG_LOCK")') + cl_after_txt.count("(net 3)")
            clean_pos_ok = (
                rc_cl == 0
                and "PCBX_RESULT " not in out_cl
                and isinstance(json.loads(out_cl), dict)
                and "PCBX_RESULT verb=route-clean status=PASS exit=0" in sent_cl
                and sent_cl in err_cl
                and cl_st.get("accepted") is True
                and int(cl_st.get("collinear_merges") or 0) == 1
                and int(cl_st.get("dangling_stubs_removed") or 0) == 1
                and int(cl_st.get("dead_vias_removed") or 0) == 1
                and int(cl_st.get("redundant_cycle_segments_removed") or 0) == 3
                and {"VDD_5V", "SIG_LOCK"}.issubset(set(cl_st.get("protected_nets") or []))
                and int(cl_st.get("segments_after") or 0) == 8
                and vdd_refs >= 4
                and lock_refs >= 3
                and cl_drc.get("drc_errors") == 0
            )

            # Regression (Astra #2 / Carbon #1): clean_redundant_copper preserves a live segment passing through
            # a midpoint pad (T-junction) while removing only the true dangling stub!
            tj_pcb = tmp / "clean_midpoint_tjunc.kicad_pcb"
            tj_out = tmp / "clean_midpoint_tjunc_out.kicad_pcb"
            tj_pcb.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (general (thickness 1.6))\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
                '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (net 0 "") (net 1 "SIG_T")\n'
                '  (footprint "R:1" (layer "F.Cu") (at 10 10) (property "Reference" "R1")\n'
                '    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 1 "SIG_T"))\n'
                '  )\n'
                '  (footprint "R:MID" (layer "F.Cu") (at 15 10) (property "Reference" "R_MID")\n'
                '    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 1 "SIG_T"))\n'
                '  )\n'
                '  (footprint "R:2" (layer "F.Cu") (at 20 10) (property "Reference" "R2")\n'
                '    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 1 "SIG_T"))\n'
                '  )\n'
                '  (footprint "R:3" (layer "F.Cu") (at 15 16) (property "Reference" "R3")\n'
                '    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 1 "SIG_T"))\n'
                '  )\n'
                '  (segment (start 10 10) (end 20 10) (width 0.2) (layer "F.Cu") (net 1))\n'
                '  (segment (start 15 10) (end 15 16) (width 0.2) (layer "F.Cu") (net 1))\n'
                '  (segment (start 15 16) (end 15 21) (width 0.2) (layer "F.Cu") (net 1))\n'
                ')\n',
                encoding="utf-8",
            )
            tj_code = (
                "import json, sys\n"
                "from pathlib import Path\n"
                f"sys.path.insert(0, {str(s_route_algos.parent)!r})\n"
                "import route_algorithms as ra\n"
                f"res = ra.clean_redundant_copper(Path({str(tj_pcb)!r}), out_pcb=Path({str(tj_out)!r}))\n"
                "emir = ra._load_em_geometry_ir()\n"
                f"ir_out = emir.extract_board_ir(Path({str(tj_out)!r}))\n"
                "segs = [(round(s.x1,2), round(s.y1,2), round(s.x2,2), round(s.y2,2)) for s in ir_out.segments if s.net == 'SIG_T']\n"
                "print(json.dumps({'res': res, 'segs': segs}))\n"
            )
            rc_tj, out_tj, _, _ = _run([py, "-c", tj_code])
            j_tj = json.loads(out_tj) if out_tj.strip().startswith("{") else {}
            r_tj = j_tj.get("res") or {}
            clean_midpoint_ok = (
                rc_tj == 0
                and r_tj.get("ok") is True
                and int(r_tj.get("dangling_stubs_removed") or 0) == 1
                and int(r_tj.get("segments_after") or 0) == 2
                and len(j_tj.get("segs") or []) == 2
            )

            # Negative 1: pcbx route clean on missing PCB -> exit 4
            rc_cl_neg, _, _, _ = _run(
                [py, str(pcbx_bin), "route", "clean", "--pcb", str(tmp / "no_such_board.kicad_pcb")],
                env=pcbx_env,
            )
            clean_neg_ok = rc_cl_neg == 4

            # 63b. pcbx route stitch: polylabel peak stitching into main In1.Cu GND plane while strictly
            #      refusing to pierce galvanic isolation keepout moat!
            st_dir = tmp / "stitch_proj"
            st_dir.mkdir()
            st_pcb = st_dir / "islands.kicad_pcb"
            st_pcb.write_text(
                '(kicad_pcb (version 20260206)\n'
                '  (general (thickness 1.6))\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user) (39 "F.Mask" user))\n'
                '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (zone (net "GND") (net_name "GND") (layer "In1.Cu") (min_thickness 0.25)\n'
                '    (connect_pads (clearance 0.2)) (fill yes (thermal_gap 0.2) (thermal_bridge_width 0.3))\n'
                '    (polygon (pts (xy 1 1) (xy 39 1) (xy 39 29) (xy 1 29)))\n'
                '  )\n'
                '  (zone (net "GND") (net_name "GND") (layer "F.Cu") (min_thickness 0.25)\n'
                '    (connect_pads (clearance 0.2)) (fill yes (thermal_gap 0.2) (thermal_bridge_width 0.3))\n'
                '    (polygon (pts (xy 5 5) (xy 13 5) (xy 13 13) (xy 5 13)))\n'
                '  )\n'
                '  (zone (net "GND") (net_name "GND") (layer "F.Cu") (min_thickness 0.25)\n'
                '    (connect_pads (clearance 0.2)) (fill yes (thermal_gap 0.2) (thermal_bridge_width 0.3))\n'
                '    (polygon (pts (xy 25 5) (xy 33 5) (xy 33 13) (xy 25 13)))\n'
                '  )\n'
                '  (zone (net "") (net_name "") (layers "*.Cu")\n'
                '    (keepout (tracks not_allowed) (vias not_allowed) (pads allowed) (copperpour allowed) (footprints allowed))\n'
                '    (polygon (pts (xy 24 4) (xy 34 4) (xy 34 14) (xy 24 14)))\n'
                '  )\n'
                '  (footprint "C:1" (layer "F.Cu") (at 9 9)\n'
                '    (property "Reference" "C1")\n'
                '    (pad "1" smd rect (at 0 0) (size 1.0 1.0) (layers "F.Cu" "F.Mask") (net "GND"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            (st_dir / "islands.kicad_pro").write_text(
                json.dumps({
                    "board": {
                        "design_settings": {
                            "rules": {
                                "min_clearance": 0.15,
                                "min_track_width": 0.15,
                                "min_via_diameter": 0.50,
                                "min_through_hole_diameter": 0.25,
                                "min_copper_edge_clearance": 0.30,
                            }
                        }
                    }
                }),
                encoding="utf-8",
            )

            rc_st, out_st, err_st, _ = _run(
                [py, str(pcbx_bin), "route", "stitch", "--pcb", str(st_pcb), "--stitch-nets", "GND", "--timeout", "60"],
                env=pcbx_env,
            )
            j_st, sent_st = _parse_pcbx_output(out_st, err_st)
            st_stage = (j_st.get("stages") or {}).get("stage3_5_stitch_islands") or {}
            st_drc = ((j_st.get("stages") or {}).get("stage4_audit") or {}).get("drc") or {}
            placed_vias = st_stage.get("placed_vias") or []
            no_moat_pierce = all(
                not (23.5 <= float(v.get("x_mm", 0.0)) <= 34.5 and 3.5 <= float(v.get("y_mm", 0.0)) <= 14.5)
                for v in placed_vias
            )
            no_vippo_stitch = all(
                math.hypot(float(v.get("x_mm", 0.0)) - 9.0, float(v.get("y_mm", 0.0)) - 9.0) > 0.75
                for v in placed_vias
            )
            stitch_ok = (
                rc_st == 0
                and "PCBX_RESULT " not in out_st
                and isinstance(json.loads(out_st), dict)
                and "PCBX_RESULT verb=route-stitch status=PASS exit=0" in sent_st
                and sent_st in err_st
                and st_stage.get("accepted") is True
                and int(st_stage.get("islands_stitched") or 0) == 1
                and int(st_stage.get("islands_unbridgeable") or 0) == 1
                and int(st_stage.get("islands_merged_confirmed") or 0) == 1
                and int(st_stage.get("vias_added") or 0) >= 1
                and no_moat_pierce
                and no_vippo_stitch
                and st_drc.get("drc_errors") == 0
            )

        ok = mit_ast_ok and clean_pos_ok and clean_midpoint_ok and clean_neg_ok and stitch_ok
        return _case(
            "63_v7b_route_pure_mit_copper_cleaner_and_polylabel_stitch",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "mit_ast_ok": mit_ast_ok,
                "forbidden_route_imports": ra_bad_imports,
                "clean_rc": rc_cl,
                "clean_pos_ok": clean_pos_ok,
                "clean_midpoint_tjunc_ok": clean_midpoint_ok,
                "clean_neg_rc": rc_cl_neg,
                "stitch_rc": rc_st,
                "islands_stitched": st_stage.get("islands_stitched"),
                "islands_unbridgeable": st_stage.get("islands_unbridgeable"),
                "islands_merged_confirmed": st_stage.get("islands_merged_confirmed"),
                "no_moat_pierce": no_moat_pierce,
                "stitch_drc_errors": st_drc.get("drc_errors"),
                "stitch_ok": stitch_ok,
            },
        )
    run_isolated("63_v7b_route_pure_mit_copper_cleaner_and_polylabel_stitch", c63)

    # 64. Phase 7B silkscreen: pcbx silk place CP-SAT solving 4/4 tight cluster (beating sequential greedy),
    #     Carbon neighbor-ambiguity penalty, --normalize-font + --fix-graphic-stroke preserving Pin-1 dot,
    #     AND --commit-feasible partial commit + --allow-proven-partial (SILK_PARTIAL_PROVEN_UNPLACEABLE vs IC blocked)
    def c64():
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="eval_v7b_c64_") as td:
            tmp = Path(td)

            # 64a. Tight 4-part cluster: CP-SAT solves 4/4 (exit 0) vs greedy fails (exit 3)
            cluster_pcb = tmp / "cluster4.kicad_pcb"
            cluster_fps = [
                f'  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at {rx:.1f} 15.0 90)\n'
                f'    (property "Reference" "{ref_c}" (at 0 0 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
                f'    (pad "1" smd rect (at -0.7 0) (size 0.7 0.7) (layers "F.Cu" "F.Mask"))\n'
                f'    (pad "2" smd rect (at 0.7 0) (size 0.7 0.7) (layers "F.Cu" "F.Mask"))\n'
                f'  )\n'
                for ref_c, rx in (("R1", 16.0), ("R2", 14.3), ("R3", 17.5), ("R4", 20.0))
            ]
            cluster_pcb.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (zone (net 0) (net_name "") (layer "F.Cu") (keepout (tracks not_allowed))\n'
                '    (polygon (pts (xy 0 0) (xy 40 0) (xy 40 12.1) (xy 0 12.1)))\n'
                '  )\n'
                '  (zone (net 0) (net_name "") (layer "F.Cu") (keepout (tracks not_allowed))\n'
                '    (polygon (pts (xy 0 12.1) (xy 13.1 12.1) (xy 13.1 30) (xy 0 30)))\n'
                '  )\n'
                '  (zone (net 0) (net_name "") (layer "F.Cu") (keepout (tracks not_allowed))\n'
                '    (polygon (pts (xy 21.2 12.1) (xy 40 12.1) (xy 40 30) (xy 21.2 30)))\n'
                '  )\n'
                '  (zone (net 0) (net_name "") (layer "F.Cu") (keepout (tracks not_allowed))\n'
                '    (polygon (pts (xy 13.1 16.5) (xy 15.3 16.5) (xy 15.3 30) (xy 13.1 30)))\n'
                '  )\n'
                '  (zone (net 0) (net_name "") (layer "F.Cu") (keepout (tracks not_allowed))\n'
                '    (polygon (pts (xy 16.7 16.5) (xy 21.2 16.5) (xy 21.2 30) (xy 16.7 30)))\n'
                '  )\n'
                '  (zone (net 0) (net_name "") (layer "F.Cu") (keepout (tracks not_allowed))\n'
                '    (polygon (pts (xy 15.3 16.5) (xy 16.7 16.5) (xy 16.7 16.8) (xy 15.3 16.8)))\n'
                '  )\n'
                + "".join(cluster_fps)
                + ')\n',
                encoding="utf-8",
            )
            rep_gr = tmp / "cluster_greedy.json"
            rc_gr, out_gr, err_gr, _ = _run(
                [
                    py, str(pcbx_bin), "silk", "place",
                    "--pcb", str(cluster_pcb), "--apply", "--solver", "greedy",
                    "--out", str(tmp / "cluster_gr.kicad_pcb"), "--report-out", str(rep_gr),
                ],
                env=pcbx_env,
            )
            _, sent_gr = _parse_pcbx_output(out_gr, err_gr)
            j_gr = json.loads(rep_gr.read_text(encoding="utf-8")) if rep_gr.is_file() else {}

            rep_cp = tmp / "cluster_cpsat.json"
            rc_cp, out_cp, err_cp, _ = _run(
                [
                    py, str(pcbx_bin), "silk", "place",
                    "--pcb", str(cluster_pcb), "--apply", "--solver", "cpsat",
                    "--out", str(tmp / "cluster_cp.kicad_pcb"), "--report-out", str(rep_cp),
                ],
                env=pcbx_env,
            )
            _, sent_cp = _parse_pcbx_output(out_cp, err_cp)
            j_cp = json.loads(rep_cp.read_text(encoding="utf-8")) if rep_cp.is_file() else {}
            cpsat_vs_greedy_ok = (
                rc_gr == 3
                and "PCBX_RESULT " not in out_gr
                and isinstance(json.loads(out_gr), dict)
                and "status=DESIGN_VIOLATION exit=3" in sent_gr
                and sent_gr in err_gr
                and len(j_gr.get("unresolved_refs") or []) >= 1
                and rc_cp == 0
                and "PCBX_RESULT " not in out_cp
                and isinstance(json.loads(out_cp), dict)
                and "PCBX_RESULT verb=silk-place status=PASS exit=0" in sent_cp
                and sent_cp in err_cp
                and len(j_cp.get("committed_refs") or []) == 4
                and len(j_cp.get("unresolved_refs") or []) == 0
            )

            # 64b. Carbon neighbor-ambiguity penalty: R1 @ (12,15) pushed West (<12), R2 @ (17.5,15) pushed East (>17.5)
            ambig_pcb = tmp / "ambig.kicad_pcb"
            ambig_out = tmp / "ambig_out.kicad_pcb"
            ambig_pcb.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (zone (net 0) (net_name "") (layer "F.Cu") (keepout (tracks not_allowed))\n'
                '    (polygon (pts (xy 0 0) (xy 40 0) (xy 40 14.0) (xy 0 14.0)))\n'
                '  )\n'
                '  (zone (net 0) (net_name "") (layer "F.Cu") (keepout (tracks not_allowed))\n'
                '    (polygon (pts (xy 0 16.0) (xy 40 16.0) (xy 40 30) (xy 0 30)))\n'
                '  )\n'
                '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 12 15)\n'
                '    (property "Reference" "R1" (at 0 0 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
                '    (pad "1" smd rect (at -0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
                '    (pad "2" smd rect (at 0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
                '  )\n'
                '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 17.5 15)\n'
                '    (property "Reference" "R2" (at 0 0 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
                '    (pad "1" smd rect (at -0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
                '    (pad "2" smd rect (at 0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            rc_amb, _, _, _ = _run(
                [py, str(pcbx_bin), "silk", "place", "--pcb", str(ambig_pcb), "--apply", "--solver", "cpsat", "--out", str(ambig_out)],
                env=pcbx_env,
            )
            amb_chk_code = (
                "import json, sys\n"
                "from pathlib import Path\n"
                f"sys.path.insert(0, {str(s_silk.parent)!r})\n"
                "import silk_placer as sp\n"
                f"roots = sp.parse_sexpr_spans(Path({str(ambig_out)!r}).read_text(encoding='utf-8'))\n"
                "pcb = next(r for r in roots if r.tag == 'kicad_pcb')\n"
                "sc = sp._extract_board_scene(pcb)\n"
                "by_ref = {it.fp_ref: it.wx for it in sc.silk_items}\n"
                "print(json.dumps(by_ref))\n"
            )
            rc_ac, out_ac, _, _ = _run([py, "-c", amb_chk_code])
            j_ac = json.loads(out_ac) if out_ac.strip().startswith("{") else {}
            ambig_ok = rc_amb == 0 and rc_ac == 0 and float(j_ac.get("R1", 99.0)) < 12.0 and float(j_ac.get("R2", 0.0)) > 17.5

            # 64c. --normalize-font + --fix-graphic-stroke preserving Pin-1 dot
            norm_pcb = tmp / "norm.kicad_pcb"
            norm_out = tmp / "norm_out.kicad_pcb"
            norm_rep = tmp / "norm_rep.json"
            norm_pcb.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (footprint "Pkg:SOIC8" (layer "F.Cu") (at 20 15)\n'
                '    (property "Reference" "U1" (at 0 0 0) (layer "F.SilkS") (effects (font (size 0.6 0.6) (thickness 0.08))))\n'
                '    (fp_line (start -2 -2) (end 2 -2) (layer "F.SilkS") (stroke (width 0.10) (type solid)))\n'
                '    (fp_circle (center -2.5 -2.0) (end -2.2 -2.0) (layer "F.SilkS") (stroke (width 0)) (fill solid))\n'
                '    (pad "1" smd rect (at -2 -1) (size 0.6 0.6) (layers "F.Cu" "F.Mask"))\n'
                '    (pad "2" smd rect (at 2 1) (size 0.6 0.6) (layers "F.Cu" "F.Mask"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            rc_nm, _, _, _ = _run(
                [
                    py, str(pcbx_bin), "silk", "place",
                    "--pcb", str(norm_pcb), "--apply",
                    "--normalize-font", "--min-height-mm", "1.05", "--min-stroke-mm", "0.16",
                    "--fix-graphic-stroke", "--out", str(norm_out), "--report-out", str(norm_rep),
                ],
                env=pcbx_env,
            )
            j_nm = json.loads(norm_rep.read_text(encoding="utf-8")) if norm_rep.is_file() else {}
            nm_txt = norm_out.read_text(encoding="utf-8") if norm_out.is_file() else ""
            norm_ok = (
                rc_nm == 0
                and j_nm.get("fonts_normalized_count") == 1
                and j_nm.get("graphic_strokes_widened") == 1
                and j_nm.get("pin1_markers_preserved") == 1
                and "(face " not in nm_txt
                and "(fill solid)" in nm_txt
                and "(width 0.16)" in nm_txt
            )

            # 64d. --commit-feasible partial commit + --allow-proven-partial (SILK_PARTIAL_PROVEN_UNPLACEABLE)
            #      AND negative guard: blocked IC U1 is NOT eligible even with --allow-proven-partial (exit 3)!
            def _write_partial_board(path: Path, blocked_ref: str, blocked_fp: str) -> None:
                fps = []
                for idx_p in range(1, 10):
                    px = 6.0 + ((idx_p - 1) % 3) * 12.0
                    py_p = 6.0 + ((idx_p - 1) // 3) * 8.0
                    fps.append(
                        f'  (footprint "Resistor_SMD:R_0402" (layer "F.Cu") (at {px:.1f} {py_p:.1f})\n'
                        f'    (property "Reference" "R{idx_p}" (at 0 0 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
                        f'    (pad "1" smd rect (at -0.5 0) (size 0.5 0.5) (layers "F.Cu" "F.Mask"))\n'
                        f'    (pad "2" smd rect (at 0.5 0) (size 0.5 0.5) (layers "F.Cu" "F.Mask"))\n'
                        f'  )\n'
                    )
                fps.append(
                    f'  (footprint "{blocked_fp}" (layer "F.Cu") (at 55.0 25.0)\n'
                    f'    (property "Reference" "{blocked_ref}" (at 0 0 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
                    f'    (pad "1" smd rect (at -0.5 0) (size 0.5 0.5) (layers "F.Cu" "F.Mask"))\n'
                    f'    (pad "2" smd rect (at 0.5 0) (size 0.5 0.5) (layers "F.Cu" "F.Mask"))\n'
                    f'  )\n'
                )
                path.write_text(
                    '(kicad_pcb (version 20241229)\n'
                    '  (gr_rect (start 0 0) (end 65 35) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                    '  (zone (net 0) (net_name "") (layer "F.Cu") (keepout (tracks not_allowed))\n'
                    '    (polygon (pts (xy 48 18) (xy 63 18) (xy 63 33) (xy 48 33)))\n'
                    '  )\n'
                    + "".join(fps)
                    + ')\n',
                    encoding="utf-8",
                )

            part_r_pcb = tmp / "partial_r10.kicad_pcb"
            _write_partial_board(part_r_pcb, "R10", "Resistor_SMD:R_0402")
            rep_pr = tmp / "partial_r10.json"
            rc_pr, _, _, _ = _run(
                [
                    py, str(pcbx_bin), "silk", "place",
                    "--pcb", str(part_r_pcb), "--apply", "--commit-feasible",
                    "--out", str(tmp / "partial_r10_out.kicad_pcb"), "--report-out", str(rep_pr),
                ],
                env=pcbx_env,
            )
            j_pr = json.loads(rep_pr.read_text(encoding="utf-8")) if rep_pr.is_file() else {}

            rep_pre = tmp / "partial_r10_exc.json"
            rc_pre, _, _, _ = _run(
                [
                    py, str(pcbx_bin), "silk", "place",
                    "--pcb", str(part_r_pcb), "--apply", "--commit-feasible", "--allow-proven-partial",
                    "--out", str(tmp / "partial_r10_exc_out.kicad_pcb"), "--report-out", str(rep_pre),
                ],
                env=pcbx_env,
            )
            j_pre = json.loads(rep_pre.read_text(encoding="utf-8")) if rep_pre.is_file() else {}
            exc_warns = {w.get("code") for w in ((j_pre.get("post_place_audit") or {}).get("warnings") or [])}

            part_ic_pcb = tmp / "partial_ic.kicad_pcb"
            _write_partial_board(part_ic_pcb, "U1", "Package_SO:SOIC-8")
            rep_pic = tmp / "partial_ic.json"
            rc_pic, _, _, _ = _run(
                [
                    py, str(pcbx_bin), "silk", "place",
                    "--pcb", str(part_ic_pcb), "--apply", "--commit-feasible", "--allow-proven-partial",
                    "--out", str(tmp / "partial_ic_out.kicad_pcb"), "--report-out", str(rep_pic),
                ],
                env=pcbx_env,
            )
            j_pic = json.loads(rep_pic.read_text(encoding="utf-8")) if rep_pic.is_file() else {}

            p_cert = j_pr.get("proven_unplaceable_certificate") or {}
            ic_cert = j_pic.get("proven_unplaceable_certificate") or {}
            partial_ok = (
                rc_pr == 3
                and j_pr.get("committed") is True
                and j_pr.get("rolled_back") is False
                and len(j_pr.get("committed_refs") or []) == 9
                and j_pr.get("unresolved_refs") == ["R10"]
                and p_cert.get("eligible_for_partial_exception") is True
                and rc_pre == 0
                and "SILK_PARTIAL_PROVEN_UNPLACEABLE" in exc_warns
                and rc_pic == 3
                and ic_cert.get("contains_polarized_or_ic") is True
                and ic_cert.get("eligible_for_partial_exception") is False
            )

            # 64e. Regressions (Astra #2 / Carbon #1): `(at x y unlocked)` safe parsing + top-level `(via ...)` avoidance
            unlk_pcb = tmp / "silk_unlocked.kicad_pcb"
            unlk_out = tmp / "silk_unlocked_out.kicad_pcb"
            unlk_pcb.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 12 15 unlocked)\n'
                '    (property "Reference" "R1" (at 0 -1.43 unlocked) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
                '    (pad "1" smd rect (at -0.7 0 unlocked) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
                '    (pad "2" smd rect (at 0.7 0 unlocked) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
                '  )\n'
                '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 24 15 90 unlocked)\n'
                '    (property "Reference" "R2" (at 0 0 90 unlocked) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
                '    (pad "1" smd rect (at -0.7 0 90 unlocked) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
                '    (pad "2" smd rect (at 0.7 0 90 unlocked) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            rc_unlk, out_unlk, err_unlk, _ = _run(
                [py, str(pcbx_bin), "silk", "place", "--pcb", str(unlk_pcb), "--out", str(unlk_out)],
                env=pcbx_env,
            )
            j_unlk, sent_unlk = _parse_pcbx_output(out_unlk, err_unlk)

            via_obs_pcb = tmp / "silk_via_obs.kicad_pcb"
            via_obs_out = tmp / "silk_via_obs_out.kicad_pcb"
            via_obs_pcb.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (via (at 15.0 13.4) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1))\n'
                '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 15 15)\n'
                '    (property "Reference" "R1" (at 0 -1.6 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
                '    (pad "1" smd rect (at -0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
                '    (pad "2" smd rect (at 0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            rc_vaud, out_vaud, err_vaud, _ = _run(
                [py, str(pcbx_bin), "check", "silk", "--pcb", str(via_obs_pcb)],
                env=pcbx_env,
            )
            j_vaud, sent_vaud = _parse_pcbx_output(out_vaud, err_vaud)
            rc_vplc, out_vplc, err_vplc, _ = _run(
                [py, str(pcbx_bin), "silk", "place", "--pcb", str(via_obs_pcb), "--out", str(via_obs_out)],
                env=pcbx_env,
            )
            j_vplc, sent_vplc = _parse_pcbx_output(out_vplc, err_vplc)
            unlocked_and_via_ok = (
                rc_unlk == 0
                and "PCBX_RESULT " not in out_unlk
                and isinstance(json.loads(out_unlk), dict)
                and sent_unlk in err_unlk
                and len(j_unlk.get("committed_refs") or []) == 2
                and rc_vaud == 3
                and "PCBX_RESULT " not in out_vaud
                and any(
                    v.get("code") == "SILK_ON_PAD_OR_MASK" and str(v.get("blocker", "")).startswith("via:")
                    for v in (j_vaud.get("violations") or [])
                )
                and rc_vplc == 0
                and "PCBX_RESULT " not in out_vplc
                and isinstance(json.loads(out_vplc), dict)
                and sent_vplc in err_vplc
                and int(j_vplc.get("moved_count") or 0) == 1
                and ((j_vplc.get("post_place_audit") or {}).get("violation_count") == 0)
            )

        ok = cpsat_vs_greedy_ok and ambig_ok and norm_ok and partial_ok and unlocked_and_via_ok
        return _case(
            "64_v7b_silk_cpsat_global_ambiguity_and_partial_commit",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "greedy_rc": rc_gr,
                "cpsat_rc": rc_cp,
                "cpsat_vs_greedy_ok": cpsat_vs_greedy_ok,
                "ambig_rc": rc_amb,
                "ambig_positions": j_ac,
                "ambig_ok": ambig_ok,
                "norm_rc": rc_nm,
                "norm_ok": norm_ok,
                "partial_strict_rc": rc_pr,
                "partial_exc_rc": rc_pre,
                "partial_ic_blocked_rc": rc_pic,
                "partial_ok": partial_ok,
                "unlocked_rc": rc_unlk,
                "via_audit_rc": rc_vaud,
                "via_place_rc": rc_vplc,
                "unlocked_and_via_ok": unlocked_and_via_ok,
            },
        )
    run_isolated("64_v7b_silk_cpsat_global_ambiguity_and_partial_commit", c64)

    # 65. spice_mc_gate v7: --netlist-xml isomorphism (mismatch -> exit 3 SPICE_SCHEMATIC_TOPOLOGY_MISMATCH,
    #     match -> exit 0), --derive-from-sch, built-in templates (diff_amp_cmrr, fullscale_saturation,
    #     logic_threshold_margin), k>5 sensitivity_top5_plus_mc, and top-level sch_sha256
    def c65():
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="eval_v7c_c65_") as td:
            tmp = Path(td)
            xml_path = tmp / "divider.xml"
            xml_path.write_text(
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
            xml_sha = _sha256(xml_path)

            # 65a. Mismatched topology (detached R2 wired in parallel with R1 to GND) -> exit 3 SPICE_SCHEMATIC_TOPOLOGY_MISMATCH + sch_sha256
            sp_mismatch = tmp / "mismatch.sim.json"
            sp_mismatch.write_text(
                json.dumps({
                    "name": "div_mismatch",
                    "netlist": "Vin vin 0 DC 5\nR1 vin 0 {R1}\nR2 vout 0 {R2}\n",
                    "analysis": {"type": "tran", "step": "1u", "stop": "5u"},
                    "monte_carlo": {
                        "runs": 5, "seed": 7, "include_corners": True,
                        "params": {
                            "R1": {"nominal": 10000.0, "tol_pct": 1.0},
                            "R2": {"nominal": 20000.0, "tol_pct": 1.0},
                        },
                    },
                    "measurements": [{"name": "vout", "spice_meas": "meas tran vout FIND v(vout) AT=3u"}],
                    "assertions": [{"metric": "vout", "min": 3.0, "max": 3.6, "yield_min_pct": 100.0}],
                }),
                encoding="utf-8",
            )
            rc_mm, out_mm, _, _ = _run([py, str(s_spice), "--input", str(sp_mismatch), "--netlist-xml", str(xml_path)])
            j_mm = json.loads(out_mm) if out_mm.strip().startswith("{") else {}
            mm_codes = {f.get("code") for f in (j_mm.get("findings") or []) if isinstance(f, dict)}
            mismatch_ok = (
                rc_mm == 3
                and (j_mm.get("code") == "SPICE_SCHEMATIC_TOPOLOGY_MISMATCH" or "SPICE_SCHEMATIC_TOPOLOGY_MISMATCH" in mm_codes)
                and j_mm.get("sch_sha256") == xml_sha
            )

            # 65b. Matching topology -> exit 0 + sch_sha256
            sp_match = tmp / "match.sim.json"
            sp_match.write_text(
                json.dumps({
                    "name": "div_match",
                    "netlist": "Vin vin 0 DC 5\nR1 vin vout {R1}\nR2 vout 0 {R2}\n",
                    "analysis": {"type": "tran", "step": "1u", "stop": "5u"},
                    "monte_carlo": {
                        "runs": 5, "seed": 7, "include_corners": True,
                        "params": {
                            "R1": {"nominal": 10000.0, "tol_pct": 1.0},
                            "R2": {"nominal": 20000.0, "tol_pct": 1.0},
                        },
                    },
                    "measurements": [{"name": "vout", "spice_meas": "meas tran vout FIND v(vout) AT=3u"}],
                    "assertions": [{"metric": "vout", "min": 3.1, "max": 3.55, "yield_min_pct": 100.0}],
                }),
                encoding="utf-8",
            )
            rc_ok, out_ok, _, _ = _run([py, str(s_spice), "--input", str(sp_match), "--netlist-xml", str(xml_path)])
            j_ok = json.loads(out_ok) if out_ok.strip().startswith("{") else {}
            match_ok = rc_ok == 0 and j_ok.get("sch_sha256") == xml_sha

            # 65c. --derive-from-sch with MIT behavioral op-amp macromodel -> exit 0 + sch_sha256
            sp_drv = tmp / "derive.sim.json"
            sp_drv.write_text(
                json.dumps({
                    "name": "div_derived",
                    "default_tol_pct": 1.0,
                    "stimulus": "Vin VIN 0 DC 5",
                    "ic_models": [
                        {"type": "opamp", "ref": "U1", "pins": {"inp": "VOUT", "inn": "VBUF", "out": "VBUF"}, "vcc_v": 5.0, "vee_v": 0.0}
                    ],
                    "analysis": {"type": "tran", "step": "1u", "stop": "5u"},
                    "monte_carlo": {"runs": 5, "seed": 11, "include_corners": True},
                    "measurements": [{"name": "vbuf", "spice_meas": "meas tran vbuf FIND v(vbuf) AT=3u"}],
                    "assertions": [{"metric": "vbuf", "min": 3.1, "max": 3.55, "yield_min_pct": 100.0}],
                }),
                encoding="utf-8",
            )
            rc_drv, out_drv, _, _ = _run(
                [py, str(s_spice), "--input", str(sp_drv), "--netlist-xml", str(xml_path), "--derive-from-sch"]
            )
            j_drv = json.loads(out_drv) if out_drv.strip().startswith("{") else {}
            derive_ok = rc_drv == 0 and j_drv.get("sch_sha256") == xml_sha

            # 65d. Built-in analog templates: diff_amp_cmrr, fullscale_saturation, logic_threshold_margin
            tmpl_specs = {
                "diff_amp_cmrr": {
                    "template": {"type": "diff_amp_cmrr", "tol_pct": 0.1, "min_cmrr_db": 45.0},
                    "monte_carlo": {"runs": 6, "seed": 42},
                },
                "fullscale_saturation": {
                    "template": {"type": "fullscale_saturation", "vin_max_v": 0.5, "gain": 5.0, "vcc_v": 3.3, "min_margin_v": 0.1},
                    "monte_carlo": {"runs": 6, "seed": 42},
                },
                "logic_threshold_margin": {
                    "template": {"type": "logic_threshold_margin", "vcc_v": 3.3, "r_top_ohm": 1000.0, "r_bot_ohm": 20000.0, "min_margin_v": 0.15},
                    "monte_carlo": {"runs": 6, "seed": 42},
                },
            }
            tmpl_rcs: dict[str, int] = {}
            for tname, tspec in tmpl_specs.items():
                tp = tmp / f"tmpl_{tname}.sim.json"
                tp.write_text(json.dumps(tspec), encoding="utf-8")
                rc_t, _, _, _ = _run([py, str(s_spice), "--input", str(tp)])
                tmpl_rcs[tname] = rc_t
            templates_ok = all(v == 0 for v in tmpl_rcs.values())

            # 65e. k > 5 sensitivity top-5 + Monte Carlo -> corner_strategy == "sensitivity_top5_plus_mc"
            sp_k6 = tmp / "k6.sim.json"
            sp_k6.write_text(
                json.dumps({
                    "name": "k6_chain",
                    "netlist": (
                        "Vin n0 0 DC 6\n"
                        "R1 n0 n1 {R1}\nR2 n1 n2 {R2}\nR3 n2 n3 {R3}\n"
                        "R4 n3 n4 {R4}\nR5 n4 n5 {R5}\nR6 n5 0 {R6}\n"
                    ),
                    "analysis": {"type": "tran", "step": "1u", "stop": "4u"},
                    "monte_carlo": {
                        "runs": 100, "seed": 19, "include_corners": True,
                        "params": {f"R{i}": {"nominal": 1000.0, "tol_pct": 1.0} for i in range(1, 7)},
                    },
                    "measurements": [{"name": "vmid", "spice_meas": "meas tran vmid FIND v(n3) AT=2u"}],
                    "assertions": [{"metric": "vmid", "min": 2.7, "max": 3.3, "yield_min_pct": 100.0}],
                }),
                encoding="utf-8",
            )
            rc_k6, out_k6, _, _ = _run([py, str(s_spice), "--input", str(sp_k6)], timeout=120)
            j_k6 = json.loads(out_k6) if out_k6.strip().startswith("{") else {}
            k6_ok = rc_k6 == 0 and j_k6.get("corner_strategy") == "sensitivity_top5_plus_mc"

            # 65f (RC2). Multi-unit IC (U10A/U10B sharing parent ref U10) + par('v(a)-v(b)') in --derive-from-sch
            xml_mu = tmp / "multi_unit.xml"
            xml_mu.write_text(
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                '<export version="E">\n'
                '  <components>\n'
                '    <comp ref="R1"><value>10k</value></comp>\n'
                '    <comp ref="R2"><value>10k</value></comp>\n'
                '    <comp ref="R3"><value>30k</value></comp>\n'
                '    <comp ref="R4"><value>10k</value></comp>\n'
                '    <comp ref="U10"><value>DualOpAmp</value></comp>\n'
                '  </components>\n'
                '  <nets>\n'
                '    <net code="1" name="VIN"><node ref="R1" pin="1"/><node ref="R3" pin="1"/></net>\n'
                '    <net code="2" name="INA"><node ref="R1" pin="2"/><node ref="R2" pin="1"/><node ref="U10" pin="3"/></net>\n'
                '    <net code="3" name="A"><node ref="U10" pin="1"/><node ref="U10" pin="2"/></net>\n'
                '    <net code="4" name="INB"><node ref="R3" pin="2"/><node ref="R4" pin="1"/><node ref="U10" pin="5"/></net>\n'
                '    <net code="5" name="B"><node ref="U10" pin="6"/><node ref="U10" pin="7"/></net>\n'
                '    <net code="6" name="GND"><node ref="R2" pin="2"/><node ref="R4" pin="2"/><node ref="U10" pin="4"/></net>\n'
                '  </nets>\n'
                '</export>\n',
                encoding="utf-8",
            )
            xml_mu_sha = _sha256(xml_mu)
            sp_mu = tmp / "multi_unit.sim.json"
            sp_mu.write_text(
                json.dumps({
                    "name": "multi_unit_par_diff",
                    "default_tol_pct": 1.0,
                    "stimulus": "Vin VIN 0 DC 5",
                    "ic_models": [
                        {"type": "opamp", "ref": "U10A", "pins": {"inp": "INA", "inn": "A", "out": "A"}, "vcc_v": 5.0, "vee_v": 0.0},
                        {"type": "opamp", "ref": "U10B", "pins": {"inp": "INB", "inn": "B", "out": "B"}, "vcc_v": 5.0, "vee_v": 0.0},
                    ],
                    "analysis": {"type": "tran", "step": "1u", "stop": "5u"},
                    "monte_carlo": {"runs": 5, "seed": 23, "include_corners": True},
                    "measurements": [{"name": "vdiff", "spice_meas": "meas tran vdiff FIND par('v(a)-v(b)') AT=3u"}],
                    "assertions": [{"metric": "vdiff", "min": 1.10, "max": 1.40, "yield_min_pct": 100.0}],
                }),
                encoding="utf-8",
            )
            rc_mu, out_mu, _, _ = _run(
                [py, str(s_spice), "--input", str(sp_mu), "--netlist-xml", str(xml_mu), "--derive-from-sch"]
            )
            j_mu = json.loads(out_mu) if out_mu.strip().startswith("{") else {}
            mu_par_ok = rc_mu == 0 and j_mu.get("sch_sha256") == xml_mu_sha

        ok = mismatch_ok and match_ok and derive_ok and templates_ok and k6_ok and mu_par_ok
        return _case(
            "65_spice_v7_sch_isomorphism_templates_and_mc",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "mismatch_rc": rc_mm,
                "mismatch_ok": mismatch_ok,
                "match_rc": rc_ok,
                "match_ok": match_ok,
                "derive_rc": rc_drv,
                "derive_ok": derive_ok,
                "template_rcs": tmpl_rcs,
                "templates_ok": templates_ok,
                "k6_rc": rc_k6,
                "k6_strategy": j_k6.get("corner_strategy"),
                "k6_ok": k6_ok,
                "multi_unit_par_rc": rc_mu,
                "multi_unit_par_ok": mu_par_ok,
            },
        )
    run_isolated("65_spice_v7_sch_isomorphism_templates_and_mc", c65)

    # 66. mcad_fit_gate v7: 3D model Z-offset tamper + OCCT counterfactual (MCAD_MODEL_OFFSET_MODIFIED +
    #     MCAD_PASS_DEPENDS_ON_MODEL_OFFSET exit 5), connector datum mismatch (MCAD_CONNECTOR_DATUM_MISMATCH exit 3),
    #     MARGIN_RAZOR_THIN (warning default / exit 3 under --strict-margin), and top-level pcb_sha256
    def c66():
        t0 = time.monotonic()
        mcad_py = next(
            (
                c for c in (
                    os.environ.get("MCAD_PYTHON"),
                    shutil.which("mcad-python"),
                    str(Path.home() / ".local" / "bin" / "mcad-python"),
                    str(Path.home() / ".local" / "share" / "pcb-tools" / "venvs" / "mcad-py" / "bin" / "python"),
                )
                if c and Path(c).is_file()
            ),
            None,
        )
        if not mcad_py:
            return _case("66_mcad_v7_offset_counterfactual_datum_and_margin", "NOT_RUN", time.monotonic() - t0, {"reason": "mcad-python not found"})
        with tempfile.TemporaryDirectory(prefix="eval_v7c_c66_") as td:
            tmp = Path(td)
            enc_step = tmp / "enc.step"
            board_tamper_step = tmp / "board_tamper.step"
            board_razor_step = tmp / "board_razor.step"
            board_datum_step = tmp / "board_datum.step"

            gen_steps_code = (
                "import sys\n"
                "from pathlib import Path\n"
                f"sys.path.insert(0, {str(s_mcad.parent)!r})\n"
                "import mcad_fit_gate as mg\n"
                "from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox\n"
                "from OCP.gp import gp_Pnt\n"
                "def mkbox(x0, y0, z0, x1, y1, z1):\n"
                "    return BRepPrimAPI_MakeBox(gp_Pnt(x0, y0, z0), gp_Pnt(x1, y1, z1)).Shape()\n"
                "# Enclosure lid at Z=[6.0, 8.0], base at Z=[-5.0, -3.0]\n"
                "mg._write_xcaf_step(Path(sys.argv[1]), 'ENC', [\n"
                "    ('LID', 'LID', mkbox(-2, -2, 6.0, 42, 32, 8.0), (0, 0, 0)),\n"
                "    ('BASE', 'BASE', mkbox(-2, -2, -5.0, 42, 32, -3.0), (0, 0, 0)),\n"
                "])\n"
                "# Tamper board: U1 shifted down by -2.0 mm in PCB so top is Z=3.8 (passes 0.5 mm clr),\n"
                "# but restoring library offset (0,0,0) raises top to Z=5.8 -> clearance 0.2 mm < 0.5 mm (FAIL!)\n"
                "mg._write_xcaf_step(Path(sys.argv[2]), 'BRD_TAMP', [\n"
                "    ('PCB', 'PCB', mkbox(0, 0, 0.0, 40, 30, 1.6), (0, 0, 0)),\n"
                "    ('U1', 'U1', mkbox(18, 13, 1.6, 22, 17, 3.8), (0, 0, 0)),\n"
                "])\n"
                "# Razor-thin board: U1 top at Z=5.48 -> dist to lid Z=6.0 is 0.52 mm (< 1.10 * 0.50 = 0.55 mm)\n"
                "mg._write_xcaf_step(Path(sys.argv[3]), 'BRD_RAZOR', [\n"
                "    ('PCB', 'PCB', mkbox(0, 0, 0.0, 40, 30, 1.6), (0, 0, 0)),\n"
                "    ('U1', 'U1', mkbox(18, 13, 1.6, 22, 17, 5.48), (0, 0, 0)),\n"
                "])\n"
                "# Connector datum board: J1 on -X edge X=[0..8], Y=[12..18], Z=[1.6..4.8] -> front face (0, 15, 3.2)\n"
                "mg._write_xcaf_step(Path(sys.argv[4]), 'BRD_DATUM', [\n"
                "    ('PCB', 'PCB', mkbox(0, 0, 0.0, 40, 30, 1.6), (0, 0, 0)),\n"
                "    ('J1', 'J1', mkbox(0, 12, 1.6, 8, 18, 4.8), (0, 0, 0)),\n"
                "])\n"
            )
            rc_gen, _, err_gen, _ = _run(
                [mcad_py, "-c", gen_steps_code, str(enc_step), str(board_tamper_step), str(board_razor_step), str(board_datum_step)]
            )
            if rc_gen != 0:
                return _case("66_mcad_v7_offset_counterfactual_datum_and_margin", "FAIL", time.monotonic() - t0, {"step_gen_rc": rc_gen, "err": err_gen[:300]})

            lib_dir = tmp / "Pkg.pretty"
            lib_dir.mkdir()
            (lib_dir / "IC_TALL.kicad_mod").write_text(
                '(footprint "IC_TALL" (layer "F.Cu")\n'
                '  (model "ic_tall.step" (offset (xyz 0 0 0)) (scale (xyz 1 1 1)) (rotate (xyz 0 0 0)))\n'
                ')\n',
                encoding="utf-8",
            )
            pcb_tamper = tmp / "tamper.kicad_pcb"
            pcb_tamper.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts"))\n'
                '  (footprint "Pkg:IC_TALL" (layer "F.Cu") (at 20 15 0)\n'
                '    (property "Reference" "U1")\n'
                '    (model "ic_tall.step" (offset (xyz 0 0 -2.0)) (scale (xyz 1 1 1)) (rotate (xyz 0 0 0)))\n'
                '  )\n'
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

            # 66a. Tampered offset + counterfactual -> exit 5, MCAD_MODEL_OFFSET_MODIFIED + MCAD_PASS_DEPENDS_ON_MODEL_OFFSET + pcb_sha256
            rc_tp, out_tp, _, _ = _run([
                py, str(s_mcad),
                "--board-step", str(board_tamper_step),
                "--enclosure-step", str(enc_step),
                "--pcb", str(pcb_tamper),
                "--lib-fp-dir", str(lib_dir),
                "--min-clearance-mm", "0.5",
            ])
            j_tp = json.loads(out_tp) if out_tp.strip().startswith("{") else {}
            tp_warns = {w.get("code") for w in (j_tp.get("warnings") or []) if isinstance(w, dict)}
            tp_tampers = {t.get("code") for t in (j_tp.get("tamper_findings") or []) if isinstance(t, dict)}
            tp_fnds = {f.get("code") for f in (j_tp.get("findings") or []) if isinstance(f, dict)}
            tamper_ok = (
                rc_tp == 5
                and "MCAD_MODEL_OFFSET_MODIFIED" in tp_warns
                and ("MCAD_PASS_DEPENDS_ON_MODEL_OFFSET" in tp_tampers or "MCAD_PASS_DEPENDS_ON_MODEL_OFFSET" in tp_fnds)
                and j_tp.get("pcb_sha256") == _sha256(pcb_tamper)
            )

            # 66b. Clean untampered board with same geometry -> exit 0 + pcb_sha256
            rc_cl, out_cl, _, _ = _run([
                py, str(s_mcad),
                "--board-step", str(board_tamper_step),
                "--enclosure-step", str(enc_step),
                "--pcb", str(pcb_clean),
                "--lib-fp-dir", str(lib_dir),
                "--min-clearance-mm", "0.5",
            ])
            j_cl = json.loads(out_cl) if out_cl.strip().startswith("{") else {}
            clean_ok = rc_cl == 0 and j_cl.get("pcb_sha256") == _sha256(pcb_clean)

            # 66c. Connector mating datum mismatch -> exit 3 MCAD_CONNECTOR_DATUM_MISMATCH
            datum_spec = tmp / "datum_spec.json"
            datum_spec.write_text(
                json.dumps({
                    "min_clearance_mm": 0.5,
                    "access_envelopes": [
                        {
                            "name": "j1_usb_plug",
                            "connector_ref": "J1",
                            "preset": "usb_c_overmold",
                            "origin_mm": [2.0, 15.0, 3.2],
                            "sweep_vec_mm": [-10.0, 0.0, 0.0],
                            "check_enclosure": False,
                        }
                    ],
                }),
                encoding="utf-8",
            )
            rc_dm, out_dm, _, _ = _run([
                py, str(s_mcad),
                "--board-step", str(board_datum_step),
                "--enclosure-step", str(enc_step),
                "--spec", str(datum_spec),
            ])
            j_dm = json.loads(out_dm) if out_dm.strip().startswith("{") else {}
            dm_viols = {v.get("code") for v in (j_dm.get("violations") or []) if isinstance(v, dict)}
            datum_ok = rc_dm == 3 and "MCAD_CONNECTOR_DATUM_MISMATCH" in dm_viols

            # 66d. MARGIN_RAZOR_THIN: warning by default (exit 0), hard error under --strict-margin (exit 3)
            rc_rw, out_rw, _, _ = _run([
                py, str(s_mcad),
                "--board-step", str(board_razor_step),
                "--enclosure-step", str(enc_step),
                "--min-clearance-mm", "0.5",
            ])
            j_rw = json.loads(out_rw) if out_rw.strip().startswith("{") else {}
            rw_warns = {w.get("code") for w in (j_rw.get("warnings") or []) if isinstance(w, dict)}

            rc_rs, out_rs, _, _ = _run([
                py, str(s_mcad),
                "--board-step", str(board_razor_step),
                "--enclosure-step", str(enc_step),
                "--min-clearance-mm", "0.5",
                "--strict-margin",
            ])
            j_rs = json.loads(out_rs) if out_rs.strip().startswith("{") else {}
            rs_viols = {v.get("code") for v in (j_rs.get("violations") or []) if isinstance(v, dict)}
            razor_ok = (
                rc_rw == 0
                and "MARGIN_RAZOR_THIN" in rw_warns
                and rc_rs == 3
                and "MARGIN_RAZOR_THIN" in rs_viols
            )

        ok = tamper_ok and clean_ok and datum_ok and razor_ok
        return _case(
            "66_mcad_v7_offset_counterfactual_datum_and_margin",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "tamper_rc": rc_tp,
                "tamper_ok": tamper_ok,
                "clean_rc": rc_cl,
                "clean_ok": clean_ok,
                "datum_rc": rc_dm,
                "datum_ok": datum_ok,
                "razor_warn_rc": rc_rw,
                "razor_strict_rc": rc_rs,
                "razor_ok": razor_ok,
            },
        )
    run_isolated("66_mcad_v7_offset_counterfactual_datum_and_margin", c66)

    # 67. thermal v7: thermal_green2d.py & thermal_3d_fem.py & pcbx check thermal --fidelity fast|fem,
    #     --pcb auto-extract & mismatch (THERMAL_SPEC_PCB_MISMATCH exit 3), multi-wall parallel enclosure
    #     resistance DeltaT_enclosure (SEALED_ENCLOSURE_AMBIENT_UNDERESTIMATED), electrical lower-bound
    #     power check (THERMAL_POWER_UNDERSTATED exit 3), and top-level pcb_sha256
    def c67():
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="eval_v7c_c67_") as td:
            tmp = Path(td)
            pcb = tmp / "therm.kicad_pcb"
            pcb.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (general (thickness 1.6))\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" power) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
                '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (footprint "Pkg:QFN_5x5" (layer "F.Cu") (at 20 15 0)\n'
                '    (property "Reference" "U1")\n'
                '    (pad "1" smd rect (at 0 0) (size 4.0 4.0) (layers "F.Cu" "F.Mask"))\n'
                '  )\n'
                '  (via (at 19.3 14.3) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1))\n'
                '  (via (at 20.7 14.3) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1))\n'
                '  (via (at 19.3 15.7) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1))\n'
                '  (via (at 20.7 15.7) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1))\n'
                ')\n',
                encoding="utf-8",
            )
            pcb_sha = _sha256(pcb)

            # 67a. Auto-extracted coordinates via pcbx check thermal --fidelity fast AND --fidelity fem
            sp_auto = tmp / "auto.thermal.json"
            sp_auto.write_text(
                json.dumps({
                    "board": {
                        "width_mm": 40.0, "height_mm": 30.0, "thickness_mm": 1.6,
                        "layers": 4, "t_ambient_c": 25.0, "max_board_temp_c": 85.0,
                        "h_top_W_m2K": 9.5, "h_bot_W_m2K": 7.0,
                    },
                    "mesh": {"mesh_size_mm": 5.0, "source_mesh_size_mm": 3.0},
                    "sources": [{"ref": "U1", "power_w": 0.4, "max_temp_c": 100.0}],
                }),
                encoding="utf-8",
            )
            rc_fast, out_fast, err_fast, _ = _run(
                [py, str(pcbx_bin), "check", "thermal", "--fidelity", "fast", "--input", str(sp_auto), "--pcb", str(pcb)],
                env=pcbx_env,
            )
            j_fast, _ = _parse_pcbx_output(out_fast, err_fast)
            rc_fem, out_fem, err_fem, _ = _run(
                [py, str(pcbx_bin), "check", "thermal", "--fidelity", "fem", "--spec", str(sp_auto), "--pcb", str(pcb), "--no-mesh-convergence-check"],
                env=pcbx_env,
                timeout=120,
            )
            j_fem, _ = _parse_pcbx_output(out_fem, err_fem)
            auto_ok = (
                rc_fast == 0
                and j_fast.get("pcb_sha256") == pcb_sha
                and j_fast.get("fidelity") == "fast"
                and rc_fem == 0
                and j_fem.get("pcb_sha256") == pcb_sha
            )

            # 67b. --pcb coordinate/via mismatch -> exit 3 THERMAL_SPEC_PCB_MISMATCH (fast + fem)
            sp_mm = tmp / "mismatch.thermal.json"
            sp_mm.write_text(
                json.dumps({
                    "board": {
                        "width_mm": 40.0, "height_mm": 30.0, "thickness_mm": 1.6,
                        "layers": 4, "t_ambient_c": 25.0, "max_board_temp_c": 85.0,
                    },
                    "sources": [{"ref": "U1", "x_mm": 5.0, "y_mm": 5.0, "power_w": 0.4, "via_count": 16}],
                }),
                encoding="utf-8",
            )
            rc_mm2, out_mm2, _, _ = _run([py, str(s_therm), "--input", str(sp_mm), "--pcb", str(pcb)])
            j_mm2 = json.loads(out_mm2) if out_mm2.strip().startswith("{") else {}
            mm2_codes = {f.get("code") for f in (j_mm2.get("findings") or []) if isinstance(f, dict)}
            rc_mm3, out_mm3, _, _ = _run(
                [py, str(s_t3d), "--spec", str(sp_mm), "--pcb", str(pcb), "--no-mesh-convergence-check"],
                timeout=120,
            )
            j_mm3 = json.loads(out_mm3) if out_mm3.strip().startswith("{") else {}
            mm3_codes = {f.get("code") for f in (j_mm3.get("findings") or []) if isinstance(f, dict)}
            mismatch_ok = (
                rc_mm2 == 3
                and "THERMAL_SPEC_PCB_MISMATCH" in mm2_codes
                and j_mm2.get("pcb_sha256") == pcb_sha
                and rc_mm3 == 3
                and "THERMAL_SPEC_PCB_MISMATCH" in mm3_codes
                and j_mm3.get("pcb_sha256") == pcb_sha
            )

            # 67c. Multi-wall parallel enclosure resistance DeltaT_enclosure -> SEALED_ENCLOSURE_AMBIENT_UNDERESTIMATED
            sp_enc = tmp / "enclosure.thermal.json"
            sp_enc.write_text(
                json.dumps({
                    "board": {
                        "width_mm": 40.0, "height_mm": 30.0, "thickness_mm": 1.6,
                        "layers": 4, "t_ambient_c": 25.0, "max_board_temp_c": 85.0,
                        "h_top_W_m2K": 9.5, "h_bot_W_m2K": 7.0,
                    },
                    "enclosure": {
                        "sealed": True,
                        "dimensions_mm": [60.0, 40.0, 20.0],
                        "wall_thickness_mm": 2.0,
                        "wall_k_W_mK": 0.20,
                        "h_ext_W_m2K": 8.0,
                        "t_ambient_ext_c": 25.0,
                    },
                    "sources": [{"ref": "U1", "power_w": 1.8, "max_temp_c": 100.0}],
                }),
                encoding="utf-8",
            )
            rc_enc, out_enc, _, _ = _run([py, str(s_therm), "--input", str(sp_enc), "--pcb", str(pcb)])
            j_enc = json.loads(out_enc) if out_enc.strip().startswith("{") else {}
            enc_codes = {f.get("code") for f in (j_enc.get("findings") or []) if isinstance(f, dict)}
            enc_ok = (
                rc_enc == 3
                and "SEALED_ENCLOSURE_AMBIENT_UNDERESTIMATED" in enc_codes
                and float(j_enc.get("delta_t_enclosure_c") or 0.0) > 10.0
                and float(j_enc.get("t_ambient_effective_c") or 0.0) > 35.0
                and j_enc.get("pcb_sha256") == pcb_sha
            )

            # 67d. Electrical lower-bound power check -> THERMAL_POWER_UNDERSTATED (exit 3)
            sp_pwr = tmp / "underpower.thermal.json"
            sp_pwr.write_text(
                json.dumps({
                    "board": {
                        "width_mm": 40.0, "height_mm": 30.0, "thickness_mm": 1.6,
                        "layers": 4, "t_ambient_c": 25.0, "max_board_temp_c": 85.0,
                    },
                    "sources": [{"ref": "U1", "power_w": 0.2, "i_rms_a": 5.0, "r_on_ohm": 0.05}],
                }),
                encoding="utf-8",
            )
            rc_pw, out_pw, _, _ = _run([py, str(s_therm), "--input", str(sp_pwr), "--pcb", str(pcb)])
            j_pw = json.loads(out_pw) if out_pw.strip().startswith("{") else {}
            pw_codes = {f.get("code") for f in (j_pw.get("findings") or []) if isinstance(f, dict)}
            power_ok = (
                rc_pw == 3
                and "THERMAL_POWER_UNDERSTATED" in pw_codes
                and j_pw.get("pcb_sha256") == pcb_sha
            )

        ok = auto_ok and mismatch_ok and enc_ok and power_ok
        return _case(
            "67_thermal_v7_pcb_autoxtract_enclosure_and_power",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "fast_rc": rc_fast,
                "fem_rc": rc_fem,
                "auto_ok": auto_ok,
                "mismatch_2d_rc": rc_mm2,
                "mismatch_3d_rc": rc_mm3,
                "mismatch_ok": mismatch_ok,
                "enclosure_rc": rc_enc,
                "delta_t_enclosure_c": j_enc.get("delta_t_enclosure_c"),
                "enclosure_ok": enc_ok,
                "underpower_rc": rc_pw,
                "power_ok": power_ok,
            },
        )
    run_isolated("67_thermal_v7_pcb_autoxtract_enclosure_and_power", c67)

    # 68. pdn_sim_gate v7 (cap-rail --pcb PDN_CAP_NOT_ON_RAIL exit 3, --example-spec f_max_hz==1e8,
    #     Z_MAX_VRM_DOMINATED, shared-via non-double-counting increases Z vs independent vias, pcb_sha256)
    #     AND emc_si_gate v7 (defaults.v7.json interface max_skew_mm unwaived relaxation -> SPEC_THRESHOLD_RELAXED exit 5 + pcb_sha256)
    def c68():
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="eval_v7c_c68_") as td:
            tmp = Path(td)

            # 68a. --example-spec f_max_hz == 1e8
            rc_ex, out_ex, _, _ = _run([py, str(s_pdn), "--example-spec"])
            j_ex = json.loads(out_ex) if out_ex.strip().startswith("{") else {}
            example_ok = rc_ex == 0 and abs(float(j_ex.get("f_max_hz") or 0.0) - 1e8) < 1.0

            # 68b. --pcb cap-rail verification (clean PASS vs wrong-rail/missing -> PDN_CAP_NOT_ON_RAIL exit 3)
            pdn_pcb = tmp / "pdn.kicad_pcb"
            pdn_pcb.write_text(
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
                '    (property "Reference" "C_WRONG")\n'
                '    (pad "1" smd rect (at -0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 3 "5V0"))\n'
                '    (pad "2" smd rect (at 0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 2 "GND"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            pdn_pcb_sha = _sha256(pdn_pcb)

            def _pdn_spec(caps: list[dict[str, Any]], *, f_min: float = 1e3, f_max: float = 1e8, vrm_r_mohm: float = 20.0, vrm_l_nh: float = 500.0, z_lim: float = 2.0) -> dict[str, Any]:
                return {
                    "rail_name": "3V3",
                    "v_nom_v": 3.3,
                    "f_min_hz": f_min,
                    "f_max_hz": f_max,
                    "points_per_decade": 50,
                    "source": {"r_mohm": vrm_r_mohm, "l_nh": vrm_l_nh},
                    "z_target_bands": [{"f_min_hz": f_min, "f_max_hz": f_max, "z_max_ohm": z_lim}],
                    "capacitors": caps,
                    "load_step": {
                        "i_low_a": 0.1, "i_high_a": 0.3,
                        "step_delay_us": 5.0, "rise_us": 1.0, "fall_us": 1.0,
                        "pulse_width_us": 15.0, "sim_duration_us": 35.0, "max_droop_v": 0.3,
                    },
                }

            sp_pdn_ok = tmp / "pdn_ok.json"
            sp_pdn_ok.write_text(
                json.dumps(_pdn_spec([{"label": "C1", "ref": "C1", "c_uf": 10.0, "esr_ohm": 0.02, "esl_nh": 0.8, "qty": 1}])),
                encoding="utf-8",
            )
            rc_pok, out_pok, _, _ = _run([py, str(s_pdn), "--spec", str(sp_pdn_ok), "--pcb", str(pdn_pcb)])
            j_pok = json.loads(out_pok) if out_pok.strip().startswith("{") else {}

            sp_pdn_bad = tmp / "pdn_bad.json"
            sp_pdn_bad.write_text(
                json.dumps(_pdn_spec([{"label": "C_WRONG", "ref": "C_WRONG", "c_uf": 10.0, "esr_ohm": 0.02, "esl_nh": 0.8, "qty": 1}])),
                encoding="utf-8",
            )
            rc_pbad, out_pbad, _, _ = _run([py, str(s_pdn), "--spec", str(sp_pdn_bad), "--pcb", str(pdn_pcb)])
            j_pbad = json.loads(out_pbad) if out_pbad.strip().startswith("{") else {}
            pbad_codes = {f.get("code") or f.get("rule_id") for f in (j_pbad.get("findings") or []) if isinstance(f, dict)}
            cap_rail_ok = (
                rc_pok == 0
                and j_pok.get("pcb_sha256") == pdn_pcb_sha
                and rc_pbad == 3
                and "PDN_CAP_NOT_ON_RAIL" in pbad_codes
                and j_pbad.get("pcb_sha256") == pdn_pcb_sha
            )

            # 68c. Z_MAX_VRM_DOMINATED (low-freq VRM loop peak dominates)
            sp_vrm = tmp / "pdn_vrm.json"
            sp_vrm.write_text(
                json.dumps(_pdn_spec(
                    [
                        {"label": "C_BULK", "c_uf": 47.0, "esr_ohm": 0.015, "esl_nh": 1.2, "qty": 2},
                        {"label": "C_DEC", "c_uf": 0.1, "esr_ohm": 0.03, "esl_nh": 0.5, "qty": 4},
                    ],
                    f_min=100.0, f_max=1e7, vrm_r_mohm=25.0, vrm_l_nh=2000.0, z_lim=2.0,
                )),
                encoding="utf-8",
            )
            rc_vrm, out_vrm, _, _ = _run([py, str(s_pdn), "--spec", str(sp_vrm)])
            j_vrm = json.loads(out_vrm) if out_vrm.strip().startswith("{") else {}
            vrm_warn_codes = {w.get("code") for w in (j_vrm.get("warnings") or []) if isinstance(w, dict)}
            vrm_dom_ok = (
                rc_vrm == 0
                and "Z_MAX_VRM_DOMINATED" in vrm_warn_codes
                and (j_vrm.get("ac_impedance") or {}).get("z_max_dominant_contributor") == "vrm_output_loop"
            )

            # 68d. Shared-via non-double-counting increases high-freq Z vs independent vias
            sp_indep = tmp / "pdn_indep.json"
            sp_shared = tmp / "pdn_shared.json"
            sp_indep.write_text(
                json.dumps(_pdn_spec(
                    [
                        {"label": "C1", "c_uf": 0.1, "esr_ohm": 0.02, "esl_nh": 0.5, "qty": 1},
                        {"label": "C2", "c_uf": 0.1, "esr_ohm": 0.02, "esl_nh": 0.5, "qty": 1},
                    ],
                    f_min=1e7, f_max=1e8, vrm_r_mohm=20.0, vrm_l_nh=500.0, z_lim=5.0,
                )),
                encoding="utf-8",
            )
            sp_shared.write_text(
                json.dumps(_pdn_spec(
                    [
                        {"label": "C1", "c_uf": 0.1, "esr_ohm": 0.02, "esl_nh": 0.5, "qty": 1, "shared_via_group": "VG1", "shared_via_l_nh": 1.5},
                        {"label": "C2", "c_uf": 0.1, "esr_ohm": 0.02, "esl_nh": 0.5, "qty": 1, "shared_via_group": "VG1", "shared_via_l_nh": 1.5},
                    ],
                    f_min=1e7, f_max=1e8, vrm_r_mohm=20.0, vrm_l_nh=500.0, z_lim=5.0,
                )),
                encoding="utf-8",
            )
            rc_ind, out_ind, _, _ = _run([py, str(s_pdn), "--spec", str(sp_indep)])
            rc_shr, out_shr, _, _ = _run([py, str(s_pdn), "--spec", str(sp_shared)])
            j_ind = json.loads(out_ind) if out_ind.strip().startswith("{") else {}
            j_shr = json.loads(out_shr) if out_shr.strip().startswith("{") else {}
            z_ind = float((j_ind.get("ac_impedance") or {}).get("z_max_ohm") or 0.0)
            z_shr = float((j_shr.get("ac_impedance") or {}).get("z_max_ohm") or 0.0)
            shared_via_ok = (
                rc_ind == 0
                and rc_shr == 0
                and j_shr.get("shared_via_parasitic_mode") == "series_shared_inductance"
                and z_shr > z_ind * 1.5
            )

            # 68e. emc_si_gate v7: defaults.v7.json interface max_skew_mm unwaived relaxation -> exit 5 SPEC_THRESHOLD_RELAXED + pcb_sha256
            emc_pcb = tmp / "emc_dp.kicad_pcb"
            emc_pcb.write_text(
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
            emc_sha = _sha256(emc_pcb)
            sp_emc_ok = tmp / "emc_ok.json"
            sp_emc_ok.write_text(
                json.dumps({
                    "reference_nets": ["GND"],
                    "diff_pairs": [{"p": "USB_DP", "n": "USB_DN", "interface": "usb2_hs", "max_skew_mm": 0.25, "target_gap_mm": 0.2}],
                }),
                encoding="utf-8",
            )
            sp_emc_rel = tmp / "emc_relax.json"
            sp_emc_rel.write_text(
                json.dumps({
                    "reference_nets": ["GND"],
                    "diff_pairs": [{"p": "USB_DP", "n": "USB_DN", "interface": "usb2_hs", "max_skew_mm": 1.0, "target_gap_mm": 0.2}],
                }),
                encoding="utf-8",
            )
            rc_eok, out_eok, _, _ = _run([py, str(s_emc), "--pcb", str(emc_pcb), "--spec", str(sp_emc_ok)])
            j_eok = json.loads(out_eok) if out_eok.strip().startswith("{") else {}
            rc_erel, out_erel, _, _ = _run([py, str(s_emc), "--pcb", str(emc_pcb), "--spec", str(sp_emc_rel)])
            j_erel = json.loads(out_erel) if out_erel.strip().startswith("{") else {}
            erel_codes = {
                f.get("code")
                for f in ((j_erel.get("tamper_findings") or []) + (j_erel.get("findings") or []))
                if isinstance(f, dict)
            }
            emc_skew_ok = (
                rc_eok == 0
                and j_eok.get("pcb_sha256") == emc_sha
                and rc_erel == 5
                and "SPEC_THRESHOLD_RELAXED" in erel_codes
                and j_erel.get("pcb_sha256") == emc_sha
            )

        ok = example_ok and cap_rail_ok and vrm_dom_ok and shared_via_ok and emc_skew_ok
        return _case(
            "68_pdn_v7_cap_rail_shared_via_and_emc_skew",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "example_f_max_hz": j_ex.get("f_max_hz"),
                "example_ok": example_ok,
                "cap_rail_ok": cap_rail_ok,
                "vrm_dom_rc": rc_vrm,
                "vrm_dom_ok": vrm_dom_ok,
                "z_indep_ohm": z_ind,
                "z_shared_ohm": z_shr,
                "shared_via_ok": shared_via_ok,
                "emc_ok_rc": rc_eok,
                "emc_relax_rc": rc_erel,
                "emc_skew_ok": emc_skew_ok,
            },
        )
    run_isolated("68_pdn_v7_cap_rail_shared_via_and_emc_skew", c68)

    # 69. intent v7 & 12-stage parallel cached verify runner:
    #     pcbx intent init (7 sections + _todo), pcbx intent check (INTENT_TODO_REMAINING,
    #     INTENT_IR_MISMATCH, SPEC_THRESHOLD_RELAXED), pcbx verify (12-stage parallel DAG,
    #     second run cache hit, **/archive/** ignored, stale pcb_sha256 -> STALE_STAGE_REPORT,
    #     recoverable exit emits CONTINUE: on stderr), pcbx next, and pcbx status --write (STATUS.md)
    def c69():
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="eval_v7c_c69_") as td:
            proj = Path(td)
            pcb = proj / "board.kicad_pcb"
            pcb.write_text(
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
                ')\n',
                encoding="utf-8",
            )

            # 69a. pcbx intent init (auto-builds IR, emits 7 sections + _todo)
            rc_init, out_init, err_init, _ = _run(
                [py, str(pcbx_bin), "intent", "init", "--project-dir", str(proj)], env=pcbx_env
            )
            j_init, _ = _parse_pcbx_output(out_init, err_init)
            intent_path = proj / "design.intent.json"
            intent_doc = json.loads(intent_path.read_text(encoding="utf-8")) if intent_path.is_file() else {}
            req_sections = {"power", "interfaces", "analog", "thermal", "mechanical", "fab", "safety"}
            init_ok = (
                rc_init == 0
                and intent_path.is_file()
                and req_sections.issubset(intent_doc.keys())
                and '"_todo"' in intent_path.read_text(encoding="utf-8")
                and int(j_init.get("todo_count") or 0) > 0
            )

            # 69b. pcbx intent check: INTENT_TODO_REMAINING, INTENT_IR_MISMATCH, SPEC_THRESHOLD_RELAXED
            rc_chk_ns, out_chk_ns, err_chk_ns, _ = _run(
                [py, str(pcbx_bin), "intent", "check", "--project-dir", str(proj)], env=pcbx_env
            )
            j_chk_ns, _ = _parse_pcbx_output(out_chk_ns, err_chk_ns)
            ns_codes = {f.get("code") for f in (j_chk_ns.get("findings") or []) if isinstance(f, dict)}

            rc_chk_st, out_chk_st, err_chk_st, _ = _run(
                [py, str(pcbx_bin), "intent", "check", "--project-dir", str(proj), "--strict"], env=pcbx_env
            )
            j_chk_st, _ = _parse_pcbx_output(out_chk_st, err_chk_st)
            st_codes = {f.get("code") for f in (j_chk_st.get("findings") or []) if isinstance(f, dict)}

            def _strip_todos(o: Any) -> Any:
                if isinstance(o, dict):
                    return {k: _strip_todos(v) for k, v in o.items() if k != "_todo"}
                if isinstance(o, list):
                    return [_strip_todos(x) for x in o]
                return o

            clean_intent = _strip_todos(intent_doc)

            # Inject IR mismatch (nonexistent net) -> exit 3 INTENT_IR_MISMATCH
            mm_intent = json.loads(json.dumps(clean_intent))
            mm_intent["power"]["rails"].append({"net": "NONEXISTENT_RAIL_99V", "v_nom_v": 5.0, "i_max_a": 1.0})
            mm_path = proj / "intent_mismatch.json"
            mm_path.write_text(json.dumps(mm_intent), encoding="utf-8")
            rc_imm, out_imm, err_imm, _ = _run(
                [py, str(pcbx_bin), "intent", "check", "--project-dir", str(proj), "--intent", str(mm_path)], env=pcbx_env
            )
            j_imm, _ = _parse_pcbx_output(out_imm, err_imm)
            imm_codes = {f.get("code") for f in (j_imm.get("findings") or []) if isinstance(f, dict)}

            # Inject threshold relaxation past hard bound -> exit 5 SPEC_THRESHOLD_RELAXED
            rel_intent = json.loads(json.dumps(clean_intent))
            rel_intent["power"]["dc_ir"]["max_drop_mv"] = 500.0
            rel_path = proj / "intent_relax.json"
            rel_path.write_text(json.dumps(rel_intent), encoding="utf-8")
            rc_irel, out_irel, err_irel, _ = _run(
                [py, str(pcbx_bin), "intent", "check", "--project-dir", str(proj), "--intent", str(rel_path)], env=pcbx_env
            )
            j_irel, _ = _parse_pcbx_output(out_irel, err_irel)
            irel_codes = {f.get("code") for f in (j_irel.get("findings") or []) if isinstance(f, dict)}

            # Hardened v7.0 invariant: merely stripping `_todo` while leaving required boundary
            # fields `null` MUST still fail `--strict` with exit 4 (VALIDATION_INCOMPLETE)
            intent_path.write_text(json.dumps(clean_intent, indent=2), encoding="utf-8")
            rc_inull, out_inull, err_inull, _ = _run(
                [py, str(pcbx_bin), "intent", "check", "--project-dir", str(proj), "--strict"], env=pcbx_env
            )
            j_inull, _ = _parse_pcbx_output(out_inull, err_inull)
            inull_codes = {f.get("code") for f in (j_inull.get("findings") or []) if isinstance(f, dict)}

            # Populate finite engineering boundary conditions -> strict PASS (exit 0)
            populated_intent = json.loads(json.dumps(clean_intent))
            for r in populated_intent.get("power", {}).get("rails", []):
                if isinstance(r, dict) and r.get("peak_current_a") is None:
                    r["peak_current_a"] = 1.0
            populated_intent["thermal"]["ambient_max_c"] = 45.0
            populated_intent["mechanical"]["enclosure_step"] = "none"
            populated_intent["safety"]["max_working_voltage_v"] = 5.0
            intent_path.write_text(json.dumps(populated_intent, indent=2), encoding="utf-8")
            rc_icln, _, _, _ = _run(
                [py, str(pcbx_bin), "intent", "check", "--project-dir", str(proj), "--strict"], env=pcbx_env
            )

            intent_check_ok = (
                rc_chk_ns == 0
                and "INTENT_TODO_REMAINING" in ns_codes
                and rc_chk_st == 4
                and "INTENT_TODO_REMAINING" in st_codes
                and "CONTINUE:" in err_chk_st
                and rc_imm == 3
                and "INTENT_IR_MISMATCH" in imm_codes
                and "CONTINUE:" in err_imm
                and rc_irel == 5
                and "SPEC_THRESHOLD_RELAXED" in irel_codes
                and rc_inull == 4
                and "VALIDATION_INCOMPLETE" in inull_codes
                and rc_icln == 0
            )

            # 69c. pcbx verify: 12-stage parallel DAG, **/archive/** ignored, 2nd run cache hit,
            #      live stale report -> STALE_STAGE_REPORT (exit 3) + CONTINUE: on stderr
            (proj / "verify" / "archive").mkdir(parents=True, exist_ok=True)
            (proj / "verify" / "archive" / "old_drc.json").write_text(
                json.dumps({"status": "PASS", "pcb_sha256": "0" * 64}), encoding="utf-8"
            )
            (proj / "archive").mkdir(exist_ok=True)
            (proj / "archive" / "superseded.kicad_pcb").write_text("(kicad_pcb)\n", encoding="utf-8")

            rc_v1, out_v1, err_v1, _ = _run(
                [py, str(pcbx_bin), "verify", "--project-dir", str(proj), "--board-only", "--skip-erc"],
                env=pcbx_env,
            )
            j_v1, _ = _parse_pcbx_output(out_v1, err_v1)

            rc_v2, out_v2, err_v2, _ = _run(
                [py, str(pcbx_bin), "verify", "--project-dir", str(proj), "--board-only", "--skip-erc"],
                env=pcbx_env,
            )
            j_v2, _ = _parse_pcbx_output(out_v2, err_v2)

            # Drop a live stale stage report in verify/ -> STALE_STAGE_REPORT + exit 3 + CONTINUE: on stderr
            (proj / "verify" / "stale_drc.json").write_text(
                json.dumps({"status": "PASS", "pcb_sha256": "f" * 64}), encoding="utf-8"
            )
            rc_v3, out_v3, err_v3, _ = _run(
                [py, str(pcbx_bin), "verify", "--project-dir", str(proj), "--board-only", "--skip-erc"],
                env=pcbx_env,
            )
            j_v3, _ = _parse_pcbx_output(out_v3, err_v3)
            v3_codes = {f.get("code") for f in (j_v3.get("findings") or []) if isinstance(f, dict)}
            verify_ok = (
                len(j_v1.get("stages") or {}) == 12
                and ((j_v1.get("stages") or {}).get("aggregate_signoff") or {}).get("exit_code") == 0
                and len(j_v2.get("stages") or {}) == 12
                and int((j_v2.get("summary") or {}).get("cached_stage_count") or 0) >= 10
                and rc_v3 == 3
                and "STALE_STAGE_REPORT" in v3_codes
                and "CONTINUE:" in err_v3
            )

            # 69d. pcbx next & pcbx status --write (STATUS.md)
            rc_nxt, out_nxt, err_nxt, _ = _run(
                [py, str(pcbx_bin), "next", "--project-dir", str(proj), "--json"], env=pcbx_env
            )
            j_nxt, _ = _parse_pcbx_output(out_nxt, err_nxt)

            status_md = proj / "STATUS.md"
            if status_md.exists():
                status_md.unlink()
            rc_stat, out_stat, err_stat, _ = _run(
                [py, str(pcbx_bin), "status", "--project-dir", str(proj), "--write", "--json"], env=pcbx_env
            )
            j_stat, _ = _parse_pcbx_output(out_stat, err_stat)
            next_status_ok = (
                rc_nxt == 0
                and 1 <= len(j_nxt.get("top_actions") or []) <= 3
                and rc_stat == 0
                and j_stat.get("written") is True
                and status_md.is_file()
                and "12-Stage Verification Table" in status_md.read_text(encoding="utf-8")
            )

        ok = init_ok and intent_check_ok and verify_ok and next_status_ok
        return _case(
            "69_intent_v7_and_12stage_parallel_verify_runner",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "init_rc": rc_init,
                "init_ok": init_ok,
                "intent_check_ok": intent_check_ok,
                "verify_r1_rc": rc_v1,
                "verify_r2_cached": (j_v2.get("summary") or {}).get("cached_stage_count"),
                "verify_stale_rc": rc_v3,
                "verify_ok": verify_ok,
                "next_rc": rc_nxt,
                "status_rc": rc_stat,
                "next_status_ok": next_status_ok,
            },
        )
    run_isolated("69_intent_v7_and_12stage_parallel_verify_runner", c69)

    # 70. host/pcbx-release-audit (and pcbx audit): --isolation none -> ATTESTATION_UNSEALED;
    #     --isolation uid on writable OR same-UID chmod -R a-w without --allow-same-uid-readonly -> ISOLATION_NOT_ENFORCED (exit 5);
    #     genuine release-tier fixture with --allow-same-uid-readonly --hmac-key-file -> sealed=true, release_ready=true, exit 0,
    #     and --verify-attestation passes with key (valid=true, exit 0) while unsigned attestation fails (valid=false, exit 5);
    #     forged PASS report -> CLAIM_NOT_REPRODUCED (exit 5); tampered design.ir.json -> IR_TAMPER_OR_STALE (exit 5)
    def c70():
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="eval_v7c_c70_") as td:
            base = Path(td)
            clean_sch = (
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
            clean_pcb = (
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
            ws = base / "ws_clean"
            ws.mkdir()
            (ws / "board.kicad_sch").write_text(clean_sch, encoding="utf-8")
            (ws / "board.kicad_pcb").write_text(clean_pcb, encoding="utf-8")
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
            rc_ir, _, _, _ = _run([py, str(pcbx_bin), "ir", "build", "--project-dir", str(ws)], env=pcbx_env)

            # 70a. --isolation none via `pcbx audit` -> ATTESTATION_UNSEALED, sealed=False, release_ready=False
            unsigned_att = base / "unsigned_attestation.json"
            rc_none, out_none, err_none, _ = _run(
                [py, str(pcbx_bin), "audit", "--workspace", str(ws), "--isolation", "none", "--out", str(unsigned_att)],
                env=pcbx_env,
            )
            j_none, _ = _parse_pcbx_output(out_none, err_none)
            none_codes = {f.get("code") for f in (j_none.get("findings") or []) if isinstance(f, dict)}
            none_ok = (
                rc_ir == 0
                and j_none.get("sealed") is False
                and j_none.get("release_ready") is False
                and "ATTESTATION_UNSEALED" in none_codes
                and unsigned_att.is_file()
            )

            # 70b. --isolation uid on writable workspace -> ISOLATION_NOT_ENFORCED (exit 5)
            rc_uidw, out_uidw, _, _ = _run(
                [py, str(host_audit_bin), "--workspace", str(ws), "--isolation", "uid"], env=pcbx_env
            )
            j_uidw = json.loads(out_uidw) if out_uidw.strip().startswith("{") else {}
            uidw_codes = {f.get("code") for f in (j_uidw.get("findings") or []) if isinstance(f, dict)}
            uid_writable_ok = (
                rc_uidw == 5
                and j_uidw.get("sealed") is False
                and j_uidw.get("release_ready") is False
                and "ISOLATION_NOT_ENFORCED" in uidw_codes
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

            # 70b2. Bare workspace (no verify_report.json / no ledger / no intent / no fab) MUST NOT seal even with --allow-same-uid-readonly
            _chmod_tree_ro(ws)
            try:
                rc_bare, out_bare, _, _ = _run(
                    [py, str(host_audit_bin), "--workspace", str(ws), "--isolation", "uid", "--allow-same-uid-readonly"],
                    env=pcbx_env,
                )
            finally:
                _chmod_tree_rw(ws)
            j_bare = json.loads(out_bare) if out_bare.strip().startswith("{") else {}
            bare_codes = {f.get("code") for f in (j_bare.get("findings") or []) if isinstance(f, dict)}
            bare_refused_ok = (
                rc_bare in (4, 5)
                and j_bare.get("sealed") is False
                and j_bare.get("release_ready") is False
                and ("VALIDATION_INCOMPLETE" in bare_codes or "PROVENANCE_GAP" in bare_codes)
            )

            # Build genuine release-tier fixture: design.intent.json + fab/gerbers + fab/bom.csv + release verify + ledger
            rc_init, _, _, _ = _run([py, str(pcbx_bin), "intent", "init", "--project-dir", str(ws), "--force"], env=pcbx_env)
            intent_p = ws / "design.intent.json"
            if intent_p.is_file():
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
            kcli = shutil.which("kicad-cli") or shutil.which("kicad10-cli") or "/usr/bin/kicad-cli"
            _run([kcli, "pcb", "export", "gerbers", "--output", str(fab_g) + os.sep, "--layers", "F.Cu,B.Cu,F.Mask,B.Mask,F.SilkS,B.SilkS,Edge.Cuts", str(ws / "board.kicad_pcb")])
            _run([kcli, "pcb", "export", "drill", "--output", str(fab_g) + os.sep, str(ws / "board.kicad_pcb")])
            (ws / "fab" / "bom.csv").write_text("Designator,Value,MPN\nR1,10k,RC0603FR-0710KL\n", encoding="utf-8")

            rc_ver, _, _, _ = _run(
                [py, str(pcbx_bin), "verify", "--project-dir", str(ws), "--tier", "release", "--no-cache"],
                env=pcbx_env,
            )

            key_file = base / "host_signing.key"
            key_file.write_text("eval-c70-host-hmac-signing-key-v7\n", encoding="utf-8")
            out_att = base / "release_attestation.json"
            ws_ir = ws / "verify" / "design.ir.json"

            _chmod_tree_ro(ws)
            try:
                # 70c1. Default --isolation uid on same-UID chmod -R a-w MUST be REJECTED (ISOLATION_NOT_ENFORCED, exit 5)
                rc_same_uid, out_same_uid, _, _ = _run(
                    [py, str(host_audit_bin), "--workspace", str(ws), "--isolation", "uid"],
                    env=pcbx_env,
                )
                # 70c2. Genuine release-tier read-only fixture with --allow-same-uid-readonly --hmac-key-file SEALS (exit 0)
                rc_ro, out_ro, _, _ = _run(
                    [
                        py, str(host_audit_bin),
                        "--workspace", str(ws),
                        "--isolation", "uid",
                        "--allow-same-uid-readonly",
                        "--hmac-key-file", str(key_file),
                        "--out", str(out_att),
                    ],
                    env=pcbx_env,
                )
            finally:
                _chmod_tree_rw(ws)

            j_same_uid = json.loads(out_same_uid) if out_same_uid.strip().startswith("{") else {}
            same_uid_codes = {f.get("code") for f in (j_same_uid.get("findings") or []) if isinstance(f, dict)}
            same_uid_rejected_ok = (
                rc_same_uid == 5
                and j_same_uid.get("sealed") is False
                and j_same_uid.get("release_ready") is False
                and "ISOLATION_NOT_ENFORCED" in same_uid_codes
            )

            # 70c3. --verify-attestation verifies HMAC-signed attestation (valid=True, exit 0) AND rejects unsigned (valid=False, exit 5)
            rc_ver_signed, out_ver_signed, _, _ = _run(
                [py, str(host_audit_bin), "--verify-attestation", str(out_att), "--hmac-key-file", str(key_file)],
                env=pcbx_env,
            )
            rc_ver_unsigned, out_ver_unsigned, _, _ = _run(
                [py, str(host_audit_bin), "--verify-attestation", str(unsigned_att)],
                env=pcbx_env,
            )
            j_vsig = json.loads(out_ver_signed) if out_ver_signed.strip().startswith("{") else {}
            j_vuns = json.loads(out_ver_unsigned) if out_ver_unsigned.strip().startswith("{") else {}
            attest_verify_ok = (
                rc_ver_signed == 0
                and j_vsig.get("valid") is True
                and j_vsig.get("hmac_verified") is True
                and rc_ver_unsigned == 5
                and j_vuns.get("valid") is False
            )

            j_ro = json.loads(out_ro) if out_ro.strip().startswith("{") else {}
            uid_ro_ok = (
                rc_init == 0
                and rc_ver == 0
                and bare_refused_ok
                and same_uid_rejected_ok
                and rc_ro == 0
                and j_ro.get("sealed") is True
                and j_ro.get("release_ready") is True
                and j_ro.get("isolation_verified") is True
                and out_att.is_file()
                and attest_verify_ok
            )

            # 70d. Tampered verify/design.ir.json on read-only workspace -> IR_TAMPER_OR_STALE (exit 5)
            orig_ir = ws_ir.read_text(encoding="utf-8")
            tampered_ir = json.loads(orig_ir)
            tampered_ir["hashes"]["ir"] = "0" * 64
            ws_ir.write_text(json.dumps(tampered_ir), encoding="utf-8")
            _chmod_tree_ro(ws)
            try:
                rc_tir, out_tir, _, _ = _run(
                    [py, str(host_audit_bin), "--workspace", str(ws), "--isolation", "uid", "--allow-same-uid-readonly"],
                    env=pcbx_env,
                )
            finally:
                _chmod_tree_rw(ws)
            j_tir = json.loads(out_tir) if out_tir.strip().startswith("{") else {}
            tir_codes = {f.get("code") for f in (j_tir.get("findings") or []) if isinstance(f, dict)}
            ir_tamper_ok = rc_tir == 5 and "IR_TAMPER_OR_STALE" in tir_codes
            ws_ir.write_text(orig_ir, encoding="utf-8")

            # 70e. Forged PASS report on read-only workspace -> CLAIM_NOT_REPRODUCED (exit 5)
            ws_claim = base / "ws_forged"
            ws_claim.mkdir()
            (ws_claim / "board.kicad_pcb").write_text(clean_pcb, encoding="utf-8")
            (ws_claim / "parts.lock.json").write_text(json.dumps({"parts": [{"ref": "U1"}]}), encoding="utf-8")
            _run([py, str(pcbx_bin), "ir", "build", "--project-dir", str(ws_claim)], env=pcbx_env)
            (ws_claim / "verify" / "verify_report.json").write_text(
                json.dumps({"stages": {"parts_lock": {"status": "PASS", "exit_code": 0}}}),
                encoding="utf-8",
            )
            _chmod_tree_ro(ws_claim)
            try:
                rc_clm, out_clm, _, _ = _run(
                    [py, str(host_audit_bin), "--workspace", str(ws_claim), "--isolation", "uid", "--allow-same-uid-readonly"],
                    env=pcbx_env,
                )
            finally:
                _chmod_tree_rw(ws_claim)
            j_clm = json.loads(out_clm) if out_clm.strip().startswith("{") else {}
            clm_codes = {f.get("code") for f in (j_clm.get("findings") or []) if isinstance(f, dict)}
            claim_ok = (
                rc_clm == 5
                and int(j_clm.get("unverified_claims") or 0) >= 1
                and "CLAIM_NOT_REPRODUCED" in clm_codes
            )

        ok = none_ok and uid_writable_ok and uid_ro_ok and ir_tamper_ok and claim_ok
        return _case(
            "70_host_release_audit_isolation_and_claim_replay",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "isolation_none_rc": rc_none,
                "none_ok": none_ok,
                "uid_writable_rc": rc_uidw,
                "uid_writable_ok": uid_writable_ok,
                "same_uid_rejected_rc": rc_same_uid,
                "same_uid_rejected_ok": same_uid_rejected_ok,
                "uid_ro_rc": rc_ro,
                "uid_ro_ok": uid_ro_ok,
                "attest_verify_ok": attest_verify_ok,
                "ir_tamper_rc": rc_tir,
                "ir_tamper_ok": ir_tamper_ok,
                "forged_claim_rc": rc_clm,
                "claim_ok": claim_ok,
            },
        )
    run_isolated("70_host_release_audit_isolation_and_claim_replay", c70)

    # 71. v7 SKILL.md byte/description budgets, anti-abort rule, and defaults.v7.json explain_codes coverage
    def c71():
        t0 = time.monotonic()
        expected_skills = ["pcb-schematic-datasheet", "pcb-floorplan", "pcb-route", "pcb-verify-sim"]
        skill_bytes: dict[str, int] = {}
        desc_lens: dict[str, int] = {}
        anti_abort_missing: list[str] = []
        budget_errors: list[str] = []

        for sname in expected_skills:
            sfile = skills_root / sname / "SKILL.md"
            if not sfile.is_file():
                budget_errors.append(f"Missing {sfile}")
                continue
            raw = sfile.read_bytes()
            txt = raw.decode("utf-8", errors="replace")
            skill_bytes[sname] = len(raw)
            if len(raw) > 3000:
                budget_errors.append(f"{sname}: {len(raw)} bytes > 3000")
            m = re.match(r"^---\n(.*?)\n---\n", txt, re.DOTALL)
            if not m:
                budget_errors.append(f"{sname}: missing YAML frontmatter")
            else:
                meta = _safe_load_yaml(m.group(1))
                desc = str(meta.get("description", ""))
                desc_lens[sname] = len(desc)
                if not desc or len(desc) > 250:
                    budget_errors.append(f"{sname}: description len={len(desc)} > 250")
            if ("Anti-abort" not in txt and "anti-abort" not in txt.lower()) or "CONTINUE:" not in txt or "exit 5" not in txt:
                anti_abort_missing.append(sname)

        total_bytes = sum(skill_bytes.values())
        if total_bytes > 12000:
            budget_errors.append(f"combined SKILL.md bytes={total_bytes} > 12000")

        defaults_path = pcbkit_dir / "defaults.v7.json"
        def_data = json.loads(defaults_path.read_text(encoding="utf-8"))
        ec = def_data.get("explain_codes") or {}
        req_codes = [
            # Phase 7A
            "SINGLE_VIA_SERIES_BOTTLENECK", "MPN_SYMBOL_VARIANT_MISMATCH", "SILK_POLYGON_THIN_FEATURE",
            "STREAK", "THRESHOLD_FIT_ACROSS_ATTEMPTS", "PROVENANCE_GAP",
            # Phase 7B
            "CONCURRENT_EDIT_CONFLICT", "FORBIDDEN_LAYER_TRACKS", "ROUTE_ALREADY_RUNNING",
            "SILK_PARTIAL_PROVEN_UNPLACEABLE", "PLACEMENT_UNSAT",
            # Phase 7C (c65-c70)
            "SPICE_SCHEMATIC_TOPOLOGY_MISMATCH", "SPICE_TESTBENCH_ELEMENTS_USED",
            "MCAD_MODEL_OFFSET_MODIFIED", "MCAD_PASS_DEPENDS_ON_MODEL_OFFSET",
            "MCAD_CONNECTOR_DATUM_MISMATCH", "MARGIN_RAZOR_THIN",
            "THERMAL_SPEC_PCB_MISMATCH", "SEALED_ENCLOSURE_AMBIENT_UNDERESTIMATED", "THERMAL_POWER_UNDERSTATED",
            "PDN_CAP_NOT_ON_RAIL", "Z_MAX_VRM_DOMINATED",
            "INTENT_TODO_REMAINING", "INTENT_IR_MISMATCH", "SPEC_THRESHOLD_RELAXED",
            "STALE_STAGE_REPORT", "IR_TAMPER_OR_STALE", "CLAIM_NOT_REPRODUCED",
            "FAB_EXPORT_MISMATCH", "ATTESTATION_UNSEALED", "ISOLATION_NOT_ENFORCED",
            "CONFLICTING_SCH_AND_NETLIST_XML", "DERIVE_FROM_SCH_INCOMPLETE",
            "THERMAL_CONVERGENCE_CHECK_DISABLED", "MCAD_OWN_CONNECTOR_EDGE_OVERHANG",
            "RELAXATION_FLAG_FORBIDDEN_IN_RELEASE", "DEFAULTS_TAMPERED",
        ]
        req_fields = {"severity", "scope", "meaning", "formula", "repair_hint"}
        missing_codes = [c for c in req_codes if c not in ec]
        malformed_codes = [
            c for c in req_codes
            if c in ec and (not isinstance(ec[c], dict) or not req_fields.issubset(ec[c].keys()) or not all(str(ec[c][k]).strip() for k in req_fields))
        ]

        # Also verify live `pcbx explain <CODE> --json` on Phase 7C codes
        explain_cli_failed: list[str] = []
        for probe_code in (
            "SPICE_SCHEMATIC_TOPOLOGY_MISMATCH",
            "SPICE_TESTBENCH_ELEMENTS_USED",
            "MCAD_PASS_DEPENDS_ON_MODEL_OFFSET",
            "SEALED_ENCLOSURE_AMBIENT_UNDERESTIMATED",
            "STALE_STAGE_REPORT",
            "CLAIM_NOT_REPRODUCED",
            "ISOLATION_NOT_ENFORCED",
        ):
            rc_ex, out_ex, err_ex, _ = _run([py, str(pcbx_bin), "explain", probe_code, "--json"], env=pcbx_env)
            j_ex, _ = _parse_pcbx_output(out_ex, err_ex)
            if rc_ex != 0 or j_ex.get("found") is not True or j_ex.get("code") != probe_code:
                explain_cli_failed.append(probe_code)

        ok = (
            len(skill_bytes) == 4
            and not budget_errors
            and not anti_abort_missing
            and not missing_codes
            and not malformed_codes
            and not explain_cli_failed
        )
        return _case(
            "71_v7_skill_doc_budget_and_explain_code_coverage",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "skill_bytes": skill_bytes,
                "total_bytes": total_bytes,
                "desc_lens": desc_lens,
                "budget_errors": budget_errors,
                "anti_abort_missing": anti_abort_missing,
                "explain_codes_total": len(ec),
                "missing_codes": missing_codes,
                "malformed_codes": malformed_codes,
                "explain_cli_failed": explain_cli_failed,
            },
        )
    run_isolated("71_v7_skill_doc_budget_and_explain_code_coverage", c71)

    # 72. v7 ledger anti-cheat (STREAK, THRESHOLD_FIT_ACROSS_ATTEMPTS, PROVENANCE_GAP, hash-chain tamper)
    #     AND full ast.walk over EVERY .py file in core/pcbkit/ proving ZERO non-stdlib / GPL / LGPL imports
    def c72():
        t0 = time.monotonic()

        # 72a. Ledger anti-cheat verification (live calls + self-test)
        rc_st, out_st, _, _ = _run([py, str(pcbkit_dir / "ledger.py"), "--self-test"])
        j_st = json.loads(out_st) if out_st.strip().startswith("{") else {}

        ledger_probe = (
            "import json, sys, tempfile\n"
            "from pathlib import Path\n"
            f"sys.path.insert(0, {str(core_dir)!r})\n"
            "from pcbkit import ledger\n"
            "with tempfile.TemporaryDirectory() as td:\n"
            "    proj = Path(td)\n"
            "    pcb_a, pcb_b = '1' * 64, '2' * 64\n"
            "    ledger.append_entry(proj, 'check dc-ir', pre={'pcb': pcb_a}, post={'pcb': pcb_a}, exit_code=3, failure_fingerprint='fp1', intent_hash='h1', thresholds={'max_drop_mv': 50.0})\n"
            "    tf = ledger.check_streak_and_threshold_fit(proj, 'check dc-ir', 'fp1', intent_hash='h2', current_pcb_sha256=pcb_a, current_thresholds={'max_drop_mv': 90.0})\n"
            "    ledger.append_entry(proj, 'check dc-ir', pre={'pcb': pcb_a}, post={'pcb': pcb_a}, exit_code=3, failure_fingerprint='fp1', intent_hash='h1', thresholds={'max_drop_mv': 50.0})\n"
            "    sk = ledger.check_streak_and_threshold_fit(proj, 'check dc-ir', 'fp1', intent_hash='h1', current_pcb_sha256=pcb_a)\n"
            "    pg = ledger.verify_provenance_chain(proj, current_pcb_sha256=pcb_b)\n"
            "    lp = ledger.ledger_path(proj)\n"
            "    lines = lp.read_text(encoding='utf-8').splitlines()\n"
            "    rec = json.loads(lines[0]); rec['exit'] = 0; lines[0] = json.dumps(rec)\n"
            "    lp.write_text('\\n'.join(lines) + '\\n', encoding='utf-8')\n"
            "    tm = ledger.verify_provenance_chain(proj, current_pcb_sha256=pcb_a)\n"
            "    print(json.dumps({\n"
            "        'tf_hit': tf.get('threshold_fit_detected') and any(f.get('code') == 'THRESHOLD_FIT_ACROSS_ATTEMPTS' for f in tf.get('findings', [])),\n"
            "        'streak_hit': sk.get('streak_triggered') and sk.get('streak_count') == 3 and any(f.get('code') == 'STREAK' for f in sk.get('findings', [])),\n"
            "        'prov_gap_hit': pg.get('status') == 'PROVENANCE_GAP' and any(f.get('code') == 'PROVENANCE_GAP' for f in pg.get('findings', [])),\n"
            "        'chain_tamper_hit': tm.get('chain_valid') is False and any(f.get('code') == 'PROVENANCE_GAP' for f in tm.get('findings', [])),\n"
            "    }))\n"
        )
        rc_lp, out_lp, _, _ = _run([py, "-c", ledger_probe])
        j_lp = json.loads(out_lp) if out_lp.strip().startswith("{") else {}
        ledger_ok = (
            rc_st == 0
            and j_st.get("self_test") == "PASS"
            and rc_lp == 0
            and j_lp.get("tf_hit") is True
            and j_lp.get("streak_hit") is True
            and j_lp.get("prov_gap_hit") is True
            and j_lp.get("chain_tamper_hit") is True
        )

        # 72b. Exhaustive ast.walk over EVERY .py file in core/pcbkit/ -> ZERO non-stdlib / GPL / LGPL imports!
        expected_core_mods = {
            "__init__.py", "design_ir.py", "intent.py", "kicad_cache.py",
            "ledger.py", "report.py", "sexpr.py", "transaction.py", "verify_runner.py",
        }
        py_files = sorted(p for p in pcbkit_dir.rglob("*.py") if "__pycache__" not in p.parts)
        found_names = {p.name for p in py_files}
        missing_core_mods = sorted(expected_core_mods - found_names)
        allowed_roots = set(sys.stdlib_module_names) | {"__future__", "pcbkit"}
        non_stdlib_imports: dict[str, list[str]] = {}
        for fpath in py_files:
            tree = ast.parse(fpath.read_text(encoding="utf-8"), filename=str(fpath))
            bad: list[str] = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        root = alias.name.split(".")[0]
                        if root not in allowed_roots:
                            bad.append(alias.name)
                elif isinstance(node, ast.ImportFrom):
                    if node.level and node.level > 0:
                        continue
                    if node.module:
                        root = node.module.split(".")[0]
                        if root not in allowed_roots:
                            bad.append(node.module)
            if bad:
                non_stdlib_imports[fpath.name] = sorted(set(bad))

        core_mit_ok = not missing_core_mods and not non_stdlib_imports and len(py_files) >= len(expected_core_mods)
        ok = ledger_ok and core_mit_ok
        return _case(
            "72_v7_ledger_anti_cheat_and_pure_mit_core",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "ledger_self_test_rc": rc_st,
                "ledger_probe": j_lp,
                "ledger_ok": ledger_ok,
                "audited_core_files": [p.name for p in py_files],
                "missing_core_mods": missing_core_mods,
                "non_stdlib_imports": non_stdlib_imports,
                "core_mit_ok": core_mit_ok,
            },
        )
    run_isolated("72_v7_ledger_anti_cheat_and_pure_mit_core", c72)

    # -----------------------------------------------------------------------
    # v7.1.0 Visual Craftsmanship, Silk Association v2, Connector/3D,
    # Power-Pour/Copper Audit, Schematic Readability & Inspect Pack (73..78)
    # -----------------------------------------------------------------------

    # 73. v7.1.0 Silkscreen Association v2: silk_placer.py --self-test + live --audit-only
    #     catching all 6 association codes + refdes_distance_summary, and clean board passing 0 FP
    def c73():
        t0 = time.monotonic()
        rc_st, out_st, _, _ = _run([py, str(s_silk), "--self-test"])
        j_st = json.loads(out_st) if out_st.strip().startswith("{") else {}
        st_ok = (
            rc_st == 0
            and j_st.get("self_test") == "PASS"
            and ((j_st.get("v7_tests") or {}).get("v71_silk_association_v2") or {}).get("pass") is True
        )

        req_assoc_codes = {
            "SILK_TETHER_EXCEEDED",
            "SILK_CROSS_MOAT_VIOLATION",
            "SILK_OCCLUDED_BY_3D_BODY",
            "SILK_NEIGHBOR_ORDER_SWAPPED",
            "SILK_FUNCTIONAL_LEGEND_COLLISION",
            "SILK_FUNCTIONAL_LEGEND_MISPLACED",
        }
        with tempfile.TemporaryDirectory(prefix="eval_v71_c73_") as td:
            tmp = Path(td)
            bad_pcb = tmp / "assoc_bad.kicad_pcb"
            bad_pcb.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (37 "F.SilkS" user) (39 "F.Mask" user) (44 "Edge.Cuts" user) (49 "F.Fab" user))\n'
                '  (gr_rect (start 0 0) (end 80 50) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (zone (net 1) (net_name "PRI_GND") (layer "B.Cu")\n'
                '    (polygon (pts (xy 0.5 0.5) (xy 22.0 0.5) (xy 22.0 49.5) (xy 0.5 49.5)))\n'
                '  )\n'
                '  (zone (net 2) (net_name "GND") (layer "B.Cu")\n'
                '    (polygon (pts (xy 26.0 0.5) (xy 79.5 0.5) (xy 79.5 49.5) (xy 26.0 49.5)))\n'
                '  )\n'
                '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 12 10)\n'
                '    (property "Reference" "R1" (at 38 0 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
                '    (pad "1" smd rect (at -0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
                '    (pad "2" smd rect (at 0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
                '  )\n'
                '  (footprint "Connector_Generic:Conn_01x02_Horizontal" (layer "F.Cu") (at 6 20)\n'
                '    (property "Reference" "J1" (at 6 9 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
                '    (property "Value" "SPI_HDR")\n'
                '    (fp_rect (start -4 -4) (end 4 4) (layer "F.Fab"))\n'
                '    (pad "1" thru_hole circle (at 0 -1) (size 1.6 1.6) (drill 0.9) (layers "*.Cu" "*.Mask"))\n'
                '  )\n'
                '  (footprint "Connector_Generic:Conn_01x02_Horizontal" (layer "F.Cu") (at 6 35)\n'
                '    (property "Reference" "J2" (at 6 -9 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
                '    (property "Value" "SWD_HDR")\n'
                '    (fp_rect (start -4 -4) (end 4 4) (layer "F.Fab"))\n'
                '    (pad "1" thru_hole circle (at 0 -1) (size 1.6 1.6) (drill 0.9) (layers "*.Cu" "*.Mask"))\n'
                '  )\n'
                '  (footprint "Connector_Generic:Conn_01x02_Horizontal" (layer "F.Cu") (at 70 20)\n'
                '    (property "Reference" "J3" (at 0 4.6 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
                '    (property "Value" "USB_PORT")\n'
                '    (fp_rect (start -4 -4) (end 4 4) (layer "F.Fab"))\n'
                '    (pad "1" thru_hole circle (at 0 0) (size 1.6 1.6) (drill 0.9) (layers "*.Cu" "*.Mask"))\n'
                '  )\n'
                '  (footprint "Package_TO_SOT_SMD:SOT-23" (layer "F.Cu") (at 55 15)\n'
                '    (property "Reference" "Q1" (at 0 2 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
                '    (pad "1" smd rect (at -1 0) (size 0.6 0.6) (layers "F.Cu" "F.Mask"))\n'
                '    (pad "2" smd rect (at 1 0) (size 0.6 0.6) (layers "F.Cu" "F.Mask"))\n'
                '  )\n'
                '  (gr_text "USB" (at 55 17 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
                '  (gr_text "SPI" (at 13 35 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
                '  (gr_text "SWD" (at 45 45 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
                ')\n',
                encoding="utf-8",
            )
            rc_bad, out_bad, _, _ = _run([py, str(s_silk), "--pcb", str(bad_pcb), "--audit-only"])
            j_bad = json.loads(out_bad) if out_bad.strip().startswith("{") else {}
            bad_codes = {v.get("code") for v in (j_bad.get("violations") or []) if isinstance(v, dict)}
            dist_bad = j_bad.get("refdes_distance_summary") or {}

            clean_pcb = tmp / "assoc_clean.kicad_pcb"
            clean_pcb.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (37 "F.SilkS" user) (39 "F.Mask" user) (44 "Edge.Cuts" user) (49 "F.Fab" user))\n'
                '  (gr_rect (start 0 0) (end 80 50) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (zone (net 1) (net_name "PRI_GND") (layer "B.Cu")\n'
                '    (polygon (pts (xy 0.5 0.5) (xy 22.0 0.5) (xy 22.0 49.5) (xy 0.5 49.5)))\n'
                '  )\n'
                '  (zone (net 2) (net_name "GND") (layer "B.Cu")\n'
                '    (polygon (pts (xy 26.0 0.5) (xy 79.5 0.5) (xy 79.5 49.5) (xy 26.0 49.5)))\n'
                '  )\n'
                '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 12 10)\n'
                '    (property "Reference" "R1" (at 0 -1.8 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
                '    (pad "1" smd rect (at -0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
                '    (pad "2" smd rect (at 0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
                '  )\n'
                '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 42 20)\n'
                '    (property "Reference" "R2" (at 0 -1.8 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
                '    (pad "1" smd rect (at -0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
                '    (pad "2" smd rect (at 0.7 0) (size 0.6 0.8) (layers "F.Cu" "F.Mask"))\n'
                '  )\n'
                '  (footprint "Connector_Generic:Conn_01x02_Horizontal" (layer "F.Cu") (at 65 20)\n'
                '    (property "Reference" "J1" (at 0 -6.2 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
                '    (property "Value" "USB_PORT")\n'
                '    (fp_rect (start -3 -3) (end 3 3) (layer "F.Fab"))\n'
                '    (fp_circle (center -3.6 -1.0) (end -3.3 -1.0) (stroke (width 0.2) (type solid)) (layer "F.SilkS"))\n'
                '    (pad "1" thru_hole circle (at 0 -1) (size 1.6 1.6) (drill 0.9) (layers "*.Cu" "*.Mask"))\n'
                '    (pad "2" thru_hole circle (at 0 1) (size 1.6 1.6) (drill 0.9) (layers "*.Cu" "*.Mask"))\n'
                '  )\n'
                '  (gr_text "USB" (at 65 26.2 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
                ')\n',
                encoding="utf-8",
            )
            rc_cln, out_cln, _, _ = _run([py, str(s_silk), "--pcb", str(clean_pcb), "--audit-only"])
            j_cln = json.loads(out_cln) if out_cln.strip().startswith("{") else {}
            cln_codes = {v.get("code") for v in (j_cln.get("violations") or []) if isinstance(v, dict)}
            dist_cln = j_cln.get("refdes_distance_summary") or {}

        dist_keys = {"median_mm", "p95_mm", "max_mm"}
        bad_ok = (
            rc_bad == 3
            and req_assoc_codes.issubset(bad_codes)
            and dist_keys.issubset(dist_bad.keys())
            and float(dist_bad.get("max_mm") or 0.0) > 30.0
        )
        cln_ok = (
            rc_cln == 0
            and not (cln_codes & req_assoc_codes)
            and int(j_cln.get("violation_count") or 0) == 0
            and dist_keys.issubset(dist_cln.keys())
        )
        ok = st_ok and bad_ok and cln_ok
        return _case(
            "73_v71_silk_association_v2",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "self_test_ok": st_ok,
                "bad_rc": rc_bad,
                "bad_codes": sorted(c for c in bad_codes if c),
                "bad_dist_summary": dist_bad,
                "clean_rc": rc_cln,
                "clean_codes": sorted(c for c in cln_codes if c),
                "clean_dist_summary": dist_cln,
            },
        )
    run_isolated("73_v71_silk_association_v2", c73)

    # 74. v7.1.0 Connector mating-vector, entry corridor, 3D model completeness & single-side check
    def c74():
        t0 = time.monotonic()
        rc_st, out_st, _, _ = _run([py, str(s_pdfm), "--self-test"])
        j_st = json.loads(out_st) if out_st.strip().startswith("{") else {}
        st_ok = (
            rc_st == 0
            and j_st.get("self_test") == "PASS"
            and j_st.get("v71_connector_3d_single_side_ok") is True
        )

        with tempfile.TemporaryDirectory(prefix="eval_v71_c74_") as td:
            tmp = Path(td)
            bad_pcb = tmp / "conn_3d_bad.kicad_pcb"
            bad_pcb.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user) (49 "F.Fab" user))\n'
                '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (footprint "TerminalBlock_Phoenix:Phoenix_MC_1x02_Horizontal" (layer "F.Cu") (at 5 15 90)\n'
                '    (property "Reference" "J1")\n'
                '    (fp_rect (start -2 -1) (end 5 6) (layer "F.Fab"))\n'
                '    (pad "1" thru_hole circle (at 0 0) (size 2.0 2.0) (drill 1.0) (layers "*.Cu" "*.Mask"))\n'
                '    (pad "2" thru_hole circle (at 3.5 0) (size 2.0 2.0) (drill 1.0) (layers "*.Cu" "*.Mask"))\n'
                '  )\n'
                '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 12.5 13.5)\n'
                '    (property "Reference" "R1")\n'
                '    (model "${KICAD10_3DMODEL_DIR}/Resistor_SMD.3dshapes/R_0603.step")\n'
                '    (pad "1" smd rect (at -0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
                '    (pad "2" smd rect (at 0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
                '  )\n'
                '  (footprint "Package_TO_SOT_SMD:TO-252-2" (layer "B.Cu") (at 24 20)\n'
                '    (property "Reference" "Q1")\n'
                '    (model "${KICAD10_3DMODEL_DIR}/Package_TO_SOT_SMD.3dshapes/TO-252-2.step")\n'
                '    (pad "1" smd rect (at -2 0) (size 1.5 1.5) (layers "B.Cu" "B.Paste" "B.Mask"))\n'
                '    (pad "2" smd rect (at 2 0) (size 1.5 1.5) (layers "B.Cu" "B.Paste" "B.Mask"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            rc_bad, out_bad, _, _ = _run([
                py, str(s_pdfm),
                "--pcb", str(bad_pcb),
                "--max-assembly-sides", "2",
                "--require-3d-models",
            ])
            j_bad = json.loads(out_bad) if out_bad.strip().startswith("{") else {}
            bad_v_codes = {v.get("code") for v in (j_bad.get("violations") or []) if isinstance(v, dict)}
            bad_w_codes = {w.get("code") for w in (j_bad.get("warnings") or []) if isinstance(w, dict)}

            clean_pcb = tmp / "conn_3d_clean.kicad_pcb"
            clean_pcb.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user) (49 "F.Fab" user))\n'
                '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (footprint "TerminalBlock_Phoenix:Phoenix_MC_1x02_Horizontal" (layer "F.Cu") (at 6 15 270)\n'
                '    (property "Reference" "J1")\n'
                '    (model "${KICAD10_3DMODEL_DIR}/TerminalBlock_Phoenix.3dshapes/Phoenix_MC_1x02.step")\n'
                '    (fp_rect (start -2 -1) (end 5 6) (layer "F.Fab"))\n'
                '    (pad "1" thru_hole circle (at 0 0) (size 2.0 2.0) (drill 1.0) (layers "*.Cu" "*.Mask"))\n'
                '    (pad "2" thru_hole circle (at 3.5 0) (size 2.0 2.0) (drill 1.0) (layers "*.Cu" "*.Mask"))\n'
                '  )\n'
                '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 22 15)\n'
                '    (property "Reference" "R1")\n'
                '    (model "${KICAD10_3DMODEL_DIR}/Resistor_SMD.3dshapes/R_0603.step")\n'
                '    (pad "1" smd rect (at -0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
                '    (pad "2" smd rect (at 0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            rc_cln, out_cln, _, _ = _run([
                py, str(s_pdfm),
                "--pcb", str(clean_pcb),
                "--max-assembly-sides", "1",
                "--require-3d-models",
            ])
            j_cln = json.loads(out_cln) if out_cln.strip().startswith("{") else {}
            cln_v_codes = {v.get("code") for v in (j_cln.get("violations") or []) if isinstance(v, dict)}
            cln_w_codes = {w.get("code") for w in (j_cln.get("warnings") or []) if isinstance(w, dict)}

        bad_ok = (
            rc_bad == 3
            and {"CONNECTOR_FACING_INWARD", "CONNECTOR_ENTRY_BLOCKED", "MISSING_3D_MODEL"}.issubset(bad_v_codes)
            and "UNNECESSARY_DOUBLE_SIDED_ASSEMBLY" in bad_w_codes
        )
        cln_ok = (
            rc_cln == 0
            and not cln_v_codes
            and "UNNECESSARY_DOUBLE_SIDED_ASSEMBLY" not in cln_w_codes
            and not ((j_cln.get("model_3d_coverage") or {}).get("missing_3d_models"))
        )
        ok = st_ok and bad_ok and cln_ok
        return _case(
            "74_v71_connector_mating_vector_and_3d_models",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "self_test_ok": st_ok,
                "bad_rc": rc_bad,
                "bad_v_codes": sorted(c for c in bad_v_codes if c),
                "bad_w_codes": sorted(c for c in bad_w_codes if c),
                "clean_rc": rc_cln,
                "clean_v_codes": sorted(c for c in cln_v_codes if c),
                "clean_w_codes": sorted(c for c in cln_w_codes if c),
            },
        )
    run_isolated("74_v71_connector_mating_vector_and_3d_models", c74)

    # 75. v7.1.0 Power-pour IPC-2152 synthesis, inductor keepouts, copper craftsmanship audit & OPENS_BLOCK_EXPORT
    def c75():
        t0 = time.monotonic()
        rc_ra, out_ra, _, _ = _run([py, str(s_route_algos), "--self-test"])
        j_ra = json.loads(out_ra) if out_ra.strip().startswith("{") else {}
        ra_tests = {t.get("name"): t for t in (j_ra.get("tests") or []) if isinstance(t, dict)}
        ra_ok = (
            rc_ra == 0
            and j_ra.get("status") == "PASS"
            and ra_tests.get("v71_power_pour_ipc2152_zone_inductor_keepout_and_idempotency", {}).get("passed") is True
            and ra_tests.get("v71_copper_craftsmanship_and_isolation_audit_all_7_gates", {}).get("passed") is True
        )

        rc_sr, out_sr, _, _ = _run([py, str(s_route), "--self-test"])
        j_sr = json.loads(out_sr) if out_sr.strip().startswith("{") else {}
        sr_tests = {t.get("name"): t for t in (j_sr.get("tests") or []) if isinstance(t, dict)}
        sr_ok = (
            rc_sr == 0
            and j_sr.get("status") == "PASS"
            and sr_tests.get("v71_audit_copper_and_opens_block_export_gate", {}).get("passed") is True
        )

        with tempfile.TemporaryDirectory(prefix="eval_v71_c75_") as td:
            tmp = Path(td)

            # 75a. pcbx route power-pour: IPC-2152 zone synthesis + inductor keepout injection
            pp_dir = tmp / "power_pour"
            pp_dir.mkdir()
            pp_pcb = pp_dir / "stage.kicad_pcb"
            pp_pcb.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
                '  (gr_rect (start 0 0) (end 60 40) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (net 0 "") (net 1 "VBUS") (net 2 "SW") (net 3 "VOUT") (net 4 "GND")\n'
                '  (footprint "FET:Q1" (layer "F.Cu") (at 10 20)\n'
                '    (property "Reference" "Q1")\n'
                '    (pad "1" smd rect (at 0 -2) (size 2.0 2.0) (layers "F.Cu") (net 1 "VBUS"))\n'
                '    (pad "2" smd rect (at 0 2) (size 2.0 2.0) (layers "F.Cu") (net 2 "SW"))\n'
                '  )\n'
                '  (footprint "Cap:C1" (layer "F.Cu") (at 18 18)\n'
                '    (property "Reference" "C1")\n'
                '    (pad "1" smd rect (at 0 0) (size 1.6 1.6) (layers "F.Cu") (net 1 "VBUS"))\n'
                '    (pad "2" smd rect (at 0 4) (size 1.6 1.6) (layers "F.Cu") (net 4 "GND"))\n'
                '  )\n'
                '  (footprint "Ind:L_PWR" (layer "F.Cu") (at 32 20)\n'
                '    (property "Reference" "L1")\n'
                '    (pad "1" smd rect (at -5 0) (size 3.0 6.0) (layers "F.Cu") (net 2 "SW"))\n'
                '    (pad "2" smd rect (at 5 0) (size 3.0 6.0) (layers "F.Cu") (net 3 "VOUT"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            (pp_dir / "stage.kicad_pro").write_text('{"board":{}}', encoding="utf-8")
            rc_pp, out_pp, err_pp, _ = _run(
                [
                    py, str(pcbx_bin), "route", "power-pour",
                    "--pcb", str(pp_pcb),
                    "--power-net", "VBUS:10.0",
                    "--power-net", "SW:10.0",
                    "--copper-oz", "2.0",
                    "--temp-rise-c", "20.0",
                ],
                env=pcbx_env,
            )
            j_pp, _ = _parse_pcbx_output(out_pp, err_pp)
            pp_after_txt = pp_pcb.read_text(encoding="utf-8")
            pp_ok = (
                rc_pp == 0
                and j_pp.get("ok") is True
                and len(j_pp.get("synthesized_zones") or []) == 2
                and len(j_pp.get("inductor_keepouts_added") or []) == 1
                and "(keepout (tracks not_allowed)" in pp_after_txt
            )

            # 75b. pcbx check copper on defective board -> catches all copper & isolation defects (exit 3)
            bad_cu = tmp / "copper_bad.kicad_pcb"
            bad_cu.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
                '  (gr_rect (start 0 0) (end 80 60) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (net 0 "") (net 1 "VBUS") (net 2 "SW") (net 3 "VOUT") (net 4 "GND")\n'
                '  (net 5 "SIG_NOISY") (net 6 "ISO_GND") (net 7 "ISO_SIG") (net 8 "PRI_SIG")\n'
                '  (net 9 "CH1_SP") (net 10 "CH1_SN") (net 11 "AVDD")\n'
                '  (segment (start 5 10) (end 20 10) (width 0.5) (layer "F.Cu") (net 1))\n'
                '  (zone (net 2) (net_name "SW") (layer "F.Cu")\n'
                '    (polygon (pts (xy 5 15) (xy 25 15) (xy 25 25) (xy 5 25)))\n'
                '    (filled_polygon (layer "F.Cu") (pts (xy 5 15) (xy 12 15) (xy 12 22) (xy 5 22)))\n'
                '    (filled_polygon (layer "F.Cu") (pts (xy 18 15) (xy 25 15) (xy 25 22) (xy 18 22)))\n'
                '  )\n'
                '  (footprint "Ind:L1" (layer "F.Cu") (at 35 15)\n'
                '    (property "Reference" "L1")\n'
                '    (pad "1" smd rect (at -5 0) (size 3 6) (layers "F.Cu") (net 2 "SW"))\n'
                '    (pad "2" smd rect (at 5 0) (size 3 6) (layers "F.Cu") (net 3 "VOUT"))\n'
                '  )\n'
                '  (segment (start 30 15) (end 40 15) (width 0.2) (layer "F.Cu") (net 5))\n'
                '  (footprint "ISO:U_ISO" (layer "F.Cu") (at 55 30)\n'
                '    (property "Reference" "U2")\n'
                '    (pad "1" smd rect (at -4 0) (size 1 1) (layers "F.Cu") (net 4 "GND"))\n'
                '    (pad "2" smd rect (at 4 0) (size 1 1) (layers "F.Cu") (net 6 "ISO_GND"))\n'
                '  )\n'
                '  (footprint "Diode:D1" (layer "F.Cu") (at 52 15)\n'
                '    (property "Reference" "D1")\n'
                '    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 4 "GND"))\n'
                '    (pad "2" smd rect (at 0 2) (size 1 1) (layers "F.Cu") (net 8 "PRI_SIG"))\n'
                '  )\n'
                '  (footprint "Diode:D4" (layer "F.Cu") (at 54.2 15)\n'
                '    (property "Reference" "D4")\n'
                '    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 6 "ISO_GND"))\n'
                '    (pad "2" smd rect (at 0 2) (size 1 1) (layers "F.Cu") (net 7 "ISO_SIG"))\n'
                '  )\n'
                '  (footprint "MountingHole:MountingHole_3.2mm_M3" (layer "F.Cu") (at 55 45)\n'
                '    (property "Reference" "H3")\n'
                '    (pad "" np_thru_hole circle (at 0 0) (size 3.2 3.2) (drill 3.2) (layers "*.Cu" "*.Mask"))\n'
                '  )\n'
                '  (zone (net 4) (net_name "GND") (layer "B.Cu")\n'
                '    (polygon (pts (xy 2 2) (xy 53 2) (xy 53 58) (xy 2 58)))\n'
                '    (filled_polygon (layer "B.Cu") (pts (xy 2 2) (xy 53 2) (xy 53 20) (xy 2 20)))\n'
                '    (filled_polygon (layer "B.Cu") (pts (xy 48 40) (xy 53 40) (xy 53 50) (xy 48 50)))\n'
                '  )\n'
                '  (zone (net 6) (net_name "ISO_GND") (layer "B.Cu")\n'
                '    (polygon (pts (xy 57 38) (xy 78 38) (xy 78 58) (xy 57 58)))\n'
                '    (filled_polygon (layer "B.Cu") (pts (xy 57 38) (xy 78 38) (xy 78 58) (xy 57 58)))\n'
                '  )\n'
                '  (segment (start 10 35) (end 20 35) (width 0.2) (layer "F.Cu") (net 9))\n'
                '  (segment (start 10 38) (end 35 38) (width 0.2) (layer "F.Cu") (net 10))\n'
                ')\n',
                encoding="utf-8",
            )
            rc_cu_bad, out_cu_bad, err_cu_bad, _ = _run(
                [
                    py, str(pcbx_bin), "check", "copper",
                    "--pcb", str(bad_cu),
                    "--power-net", "VBUS:10.0",
                    "--power-net", "SW:10.0",
                    "--copper-oz", "1.0",
                    "--m3-washer-radius-mm", "3.5",
                    "--creepage-min-mm", "2.5",
                ],
                env=pcbx_env,
            )
            j_cu_bad, _ = _parse_pcbx_output(out_cu_bad, err_cu_bad)
            cu_bad_codes = {f.get("code") for f in (j_cu_bad.get("findings") or []) if isinstance(f, dict)}
            req_cu_codes = {
                "POWER_NET_MISSING_POUR",
                "POWER_ZONE_FRAGMENTED",
                "TRACE_UNDER_POWER_INDUCTOR",
                "MOUNTING_HOLE_IN_ISOLATION_BARRIER",
                "ISOLATION_CREEPAGE_PINCH",
                "KELVIN_PAIR_LENGTH_MISMATCH",
            }

            # 75c. Clean copper board -> pcbx check copper passes (exit 0, 0 findings)
            cln_cu = tmp / "copper_clean.kicad_pcb"
            cln_cu.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
                '  (gr_rect (start 0 0) (end 80 60) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (net 0 "") (net 1 "VBUS") (net 2 "SW") (net 3 "VOUT") (net 4 "GND") (net 5 "SIG_A")\n'
                '  (zone (net 1) (net_name "VBUS") (layer "F.Cu")\n'
                '    (polygon (pts (xy 4 4) (xy 26 4) (xy 26 16) (xy 4 16)))\n'
                '    (filled_polygon (layer "F.Cu") (pts (xy 4 4) (xy 26 4) (xy 26 16) (xy 4 16)))\n'
                '  )\n'
                '  (zone (net 2) (net_name "SW") (layer "F.Cu")\n'
                '    (polygon (pts (xy 4 20) (xy 26 20) (xy 26 32) (xy 4 32)))\n'
                '    (filled_polygon (layer "F.Cu") (pts (xy 4 20) (xy 26 20) (xy 26 32) (xy 4 32)))\n'
                '  )\n'
                '  (footprint "Ind:L1" (layer "F.Cu") (at 40 20)\n'
                '    (property "Reference" "L1")\n'
                '    (pad "1" smd rect (at -5 0) (size 3 6) (layers "F.Cu") (net 2 "SW"))\n'
                '    (pad "2" smd rect (at 5 0) (size 3 6) (layers "F.Cu") (net 3 "VOUT"))\n'
                '  )\n'
                '  (segment (start 30 45) (end 50 45) (width 0.2) (layer "F.Cu") (net 5))\n'
                ')\n',
                encoding="utf-8",
            )
            rc_cu_cln, out_cu_cln, err_cu_cln, _ = _run(
                [
                    py, str(pcbx_bin), "check", "copper",
                    "--pcb", str(cln_cu),
                    "--power-net", "VBUS:10.0",
                    "--power-net", "SW:10.0",
                    "--copper-oz", "1.0",
                ],
                env=pcbx_env,
            )
            j_cu_cln, _ = _parse_pcbx_output(out_cu_cln, err_cu_cln)
            cu_cln_codes = {f.get("code") for f in (j_cu_cln.get("findings") or []) if isinstance(f, dict)}

            # 75d. Live OPENS_BLOCK_EXPORT gate via staged_route.py --check-zero-opens
            open_pcb = tmp / "open_pair.kicad_pcb"
            open_pcb.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
                '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (net 0 "") (net 1 "SIG1")\n'
                '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 10 15)\n'
                '    (property "Reference" "R1")\n'
                '    (pad "1" smd rect (at 0 0) (size 0.8 0.9) (layers "F.Cu" "F.Mask") (net 1 "SIG1"))\n'
                '  )\n'
                '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 30 15)\n'
                '    (property "Reference" "R2")\n'
                '    (pad "1" smd rect (at 0 0) (size 0.8 0.9) (layers "F.Cu" "F.Mask") (net 1 "SIG1"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            closed_pcb = tmp / "closed_pair.kicad_pcb"
            closed_pcb.write_text(
                open_pcb.read_text(encoding="utf-8").replace(
                    "\n)\n",
                    '\n  (segment (start 10 15) (end 30 15) (width 0.25) (layer "F.Cu") (net 1))\n)\n',
                ),
                encoding="utf-8",
            )
            rc_op_bad, out_op_bad, _, _ = _run([py, str(s_route), "--pcb", str(open_pcb), "--check-zero-opens"])
            j_op_bad = json.loads(out_op_bad) if out_op_bad.strip().startswith("{") else {}
            op_bad_codes = {f.get("code") for f in (j_op_bad.get("findings") or []) if isinstance(f, dict)}
            rc_op_cln, out_op_cln, _, _ = _run([py, str(s_route), "--pcb", str(closed_pcb), "--check-zero-opens"])
            j_op_cln = json.loads(out_op_cln) if out_op_cln.strip().startswith("{") else {}

        cu_bad_ok = rc_cu_bad == 3 and req_cu_codes.issubset(cu_bad_codes)
        cu_cln_ok = rc_cu_cln == 0 and not cu_cln_codes
        opens_ok = (
            rc_op_bad == 3
            and "OPENS_BLOCK_EXPORT" in op_bad_codes
            and j_op_bad.get("export_allowed") is False
            and rc_op_cln == 0
            and j_op_cln.get("export_allowed") is True
        )
        ok = ra_ok and sr_ok and pp_ok and cu_bad_ok and cu_cln_ok and opens_ok
        return _case(
            "75_v71_power_pour_and_copper_craftsmanship",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "route_algos_self_test_ok": ra_ok,
                "staged_route_self_test_ok": sr_ok,
                "power_pour_rc": rc_pp,
                "power_pour_ok": pp_ok,
                "copper_bad_rc": rc_cu_bad,
                "copper_bad_codes": sorted(c for c in cu_bad_codes if c),
                "copper_clean_rc": rc_cu_cln,
                "opens_bad_rc": rc_op_bad,
                "opens_clean_rc": rc_op_cln,
                "opens_ok": opens_ok,
            },
        )
    run_isolated("75_v71_power_pour_and_copper_craftsmanship", c75)

    # 76. v7.1.0 Schematic visual & direct-wire ratio gate: sch_visual_gate.py --self-test +
    #     pcbx check sch-visual on defective schematic (exit 3) and clean wired schematic with power:* + wired sheet pins (exit 0)
    def c76():
        t0 = time.monotonic()
        rc_st, out_st, _, _ = _run([py, str(s_sch_vis), "--self-test"])
        j_st = json.loads(out_st) if out_st.strip().startswith("{") else {}
        st_ok = rc_st == 0 and j_st.get("self_test") == "PASS"

        with tempfile.TemporaryDirectory(prefix="eval_v71_c76_") as td:
            tmp = Path(td)
            # (a) Defective schematic: label-soup + text-only power rails + pinless sheet + text collision + A0 underutilized
            bad_dir = tmp / "bad_sch"
            bad_dir.mkdir()
            (bad_dir / "empty_sub.kicad_sch").write_text('(kicad_sch (version 20241229) (paper "A4"))\n', encoding="utf-8")
            bad_lines = [
                '(kicad_sch (version 20241229) (paper "A0")',
                '  (title_block (title "Defective Schematic"))',
                '  (lib_symbols',
                '    (symbol "Device:R"',
                '      (symbol "R_1_1"',
                '        (pin passive line (at 0 3.81 270) (length 1.27) (name "~") (number "1"))',
                '        (pin passive line (at 0 -3.81 90) (length 1.27) (name "~") (number "2"))',
                '      )',
                '    )',
                '  )',
                '  (sheet (at 20 20) (size 30 20)',
                '    (property "Sheetname" "PowerStage" (at 20 19 0) (effects (font (size 1.27 1.27))))',
                '    (property "Sheetfile" "empty_sub.kicad_sch" (at 20 41 0) (effects (font (size 1.27 1.27))))',
                '  )',
            ]
            rails = ["GND", "+3V3", "+5V", "+12V", "VIN", "VBUS", "AGND", "SIG1"]
            for i in range(8):
                x, y = 60.0 + i * 20.0, 60.0
                bad_lines.append(
                    f'  (symbol (lib_id "Device:R") (at {x} {y} 0) (unit 1)'
                    f'    (property "Reference" "R{i+1}" (at {x+2} {y} 0) (effects (font (size 1.27 1.27))))'
                    f'    (property "Value" "10k" (at {x+2} {y} 0) (effects (font (size 1.27 1.27))))'
                    f'  )'
                )
                bad_lines.append(f'  (wire (pts (xy {x} {y-3.81}) (xy {x} {y-8.89})))')
                bad_lines.append(f'  (label "{rails[i]}" (at {x} {y-8.89} 0) (effects (font (size 1.27 1.27))))')
                bad_lines.append(f'  (wire (pts (xy {x} {y+3.81}) (xy {x} {y+8.89})))')
                bad_lines.append(f'  (label "NODE_{i}" (at {x} {y+8.89} 0) (effects (font (size 1.27 1.27))))')
            bad_lines.append(")")
            bad_sch = bad_dir / "root.kicad_sch"
            bad_sch.write_text("\n".join(bad_lines) + "\n", encoding="utf-8")

            rc_bad, out_bad, err_bad, _ = _run(
                [py, str(pcbx_bin), "check", "sch-visual", "--sch", str(bad_sch)],
                env=pcbx_env,
            )
            j_bad, _ = _parse_pcbx_output(out_bad, err_bad)
            bad_codes = {f.get("code") for f in (j_bad.get("findings") or []) if isinstance(f, dict)}
            req_sch_codes = {
                "SCH_LABEL_SOUP_RATIO",
                "SCH_POWER_RAIL_TEXT_ONLY",
                "SCH_EMPTY_HIERARCHICAL_SHEET",
                "SCH_TEXT_COLLISION",
                "SCH_CANVAS_UNDERUTILIZED",
            }

            # (b) Clean wired schematic with power:* symbols AND wired hierarchical sheet pins
            good_dir = tmp / "good_sch"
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

            rc_cln, out_cln, err_cln, _ = _run(
                [py, str(pcbx_bin), "check", "sch-visual", "--sch", str(good_sch), "--strict"],
                env=pcbx_env,
            )
            j_cln, _ = _parse_pcbx_output(out_cln, err_cln)
            cln_codes = {f.get("code") for f in (j_cln.get("findings") or []) if isinstance(f, dict)}

        bad_ok = rc_bad == 3 and req_sch_codes.issubset(bad_codes)
        cln_ok = rc_cln == 0 and not cln_codes
        ok = st_ok and bad_ok and cln_ok
        return _case(
            "76_v71_schematic_visual_and_wire_ratio_gate",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "self_test_ok": st_ok,
                "bad_rc": rc_bad,
                "bad_codes": sorted(c for c in bad_codes if c),
                "clean_rc": rc_cln,
                "clean_codes": sorted(c for c in cln_codes if c),
                "clean_direct_wire_ratio": (j_cln.get("summary") or {}).get("direct_wire_ratio"),
            },
        )
    run_isolated("76_v71_schematic_visual_and_wire_ratio_gate", c76)

    # 77. v7.1.0 Visual inspection pack & VISUAL_SIGNOFF.md doc wiring
    def c77():
        t0 = time.monotonic()
        rc_st, out_st, _, _ = _run([py, str(s_inspect), "--self-test"])
        j_st = json.loads(out_st) if out_st.strip().startswith("{") else {}
        st_ok = (
            rc_st == 0
            and j_st.get("self_test") == "PASS"
            and "fail_on_opens_emits_OPENS_BLOCK_EXPORT" in (j_st.get("checks") or [])
        )

        rc_help, out_help, _, _ = _run([py, str(pcbx_bin), "inspect", "--help"], env=pcbx_env)
        help_ok = rc_help == 0 and "--fail-on-opens" in out_help and "--out-dir" in out_help

        root_signoff = REPO_ROOT / "references" / "VISUAL_SIGNOFF.md"
        skill_signoff = skills_root / "pcb-verify-sim" / "references" / "VISUAL_SIGNOFF.md"
        verify_skill_md = skills_root / "pcb-verify-sim" / "SKILL.md"
        root_exists = root_signoff.is_file() and root_signoff.stat().st_size > 200
        skill_exists = skill_signoff.is_file() and skill_signoff.stat().st_size > 200
        skill_md_refs = verify_skill_md.is_file() and "VISUAL_SIGNOFF.md" in verify_skill_md.read_text(encoding="utf-8")

        ok = st_ok and help_ok and root_exists and skill_exists and skill_md_refs
        return _case(
            "77_v71_visual_inspect_pack_and_signoff_docs",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "self_test_ok": st_ok,
                "inspect_help_rc": rc_help,
                "help_ok": help_ok,
                "root_signoff_exists": root_exists,
                "skill_signoff_exists": skill_exists,
                "skill_md_references_signoff": skill_md_refs,
            },
        )
    run_isolated("77_v71_visual_inspect_pack_and_signoff_docs", c77)

    # 78. v7.1.0 Explain codes completeness (all 26 codes) + pcbx explain CLI + pure-MIT AST audit on bin/pcbx
    def c78():
        t0 = time.monotonic()
        defaults_path = pcbkit_dir / "defaults.v7.json"
        def_data = json.loads(defaults_path.read_text(encoding="utf-8"))
        ec = def_data.get("explain_codes") or {}

        v71_codes = [
            # Track A1: Silkscreen Association v2 (6)
            "SILK_TETHER_EXCEEDED",
            "SILK_CROSS_MOAT_VIOLATION",
            "SILK_OCCLUDED_BY_3D_BODY",
            "SILK_NEIGHBOR_ORDER_SWAPPED",
            "SILK_FUNCTIONAL_LEGEND_COLLISION",
            "SILK_FUNCTIONAL_LEGEND_MISPLACED",
            # Track A2: Connector Mating Vector, 3D Models & Single-Side (6)
            "CONNECTOR_FACING_INWARD",
            "CONNECTOR_ENTRY_BLOCKED",
            "CONNECTOR_EDGE_PROTRUSION",
            "MISSING_3D_MODEL",
            "3D_MODEL_PLACEHOLDER",
            "UNNECESSARY_DOUBLE_SIDED_ASSEMBLY",
            # Track B: Power Pour, Copper Craftsmanship, Isolation & Zero-Opens (8)
            "POWER_NET_MISSING_POUR",
            "POWER_ZONE_FRAGMENTED",
            "TRACE_UNDER_POWER_INDUCTOR",
            "MOUNTING_HOLE_IN_ISOLATION_BARRIER",
            "ISOLATION_CREEPAGE_PINCH",
            "ANALOG_GROUND_VOID_EXCESSIVE",
            "KELVIN_PAIR_LENGTH_MISMATCH",
            "OPENS_BLOCK_EXPORT",
            # Track C: Schematic Visual & Wire-Ratio Gate (6)
            "SCH_LABEL_SOUP_RATIO",
            "SCH_POWER_RAIL_TEXT_ONLY",
            "SCH_EMPTY_HIERARCHICAL_SHEET",
            "SCH_TEXT_COLLISION",
            "SCH_TITLE_BLOCK_INCOMPLETE",
            "SCH_CANVAS_UNDERUTILIZED",
        ]
        req_fields = {"severity", "scope", "meaning", "formula", "repair_hint"}
        missing_codes = [c for c in v71_codes if c not in ec]
        malformed_codes = [
            c for c in v71_codes
            if c in ec and (
                not isinstance(ec[c], dict)
                or not req_fields.issubset(ec[c].keys())
                or not all(str(ec[c][k]).strip() for k in req_fields)
            )
        ]

        explain_probes = (
            "SILK_TETHER_EXCEEDED",
            "CONNECTOR_FACING_INWARD",
            "MISSING_3D_MODEL",
            "POWER_NET_MISSING_POUR",
            "MOUNTING_HOLE_IN_ISOLATION_BARRIER",
            "OPENS_BLOCK_EXPORT",
            "SCH_LABEL_SOUP_RATIO",
            "SCH_EMPTY_HIERARCHICAL_SHEET",
        )
        explain_failed: list[str] = []
        for code in explain_probes:
            rc_ex, out_ex, err_ex, _ = _run([py, str(pcbx_bin), "explain", code, "--json"], env=pcbx_env)
            j_ex, _ = _parse_pcbx_output(out_ex, err_ex)
            if rc_ex != 0 or j_ex.get("found") is not True or j_ex.get("code") != code:
                explain_failed.append(code)

        # AST pure-stdlib audit on bin/pcbx itself (0 non-stdlib imports outside __future__ & pure-MIT pcbkit)
        allowed_roots = set(sys.stdlib_module_names) | {"__future__", "pcbkit"}
        pcbx_tree = ast.parse(pcbx_bin.read_text(encoding="utf-8"), filename=str(pcbx_bin))
        pcbx_non_stdlib: list[str] = []
        for node in ast.walk(pcbx_tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    if root not in allowed_roots:
                        pcbx_non_stdlib.append(alias.name)
            elif isinstance(node, ast.ImportFrom):
                if node.level and node.level > 0:
                    continue
                if node.module:
                    root = node.module.split(".")[0]
                    if root not in allowed_roots:
                        pcbx_non_stdlib.append(node.module)
        pcbx_non_stdlib = sorted(set(pcbx_non_stdlib))

        ok = (
            len(v71_codes) == 26
            and not missing_codes
            and not malformed_codes
            and not explain_failed
            and not pcbx_non_stdlib
        )
        return _case(
            "78_v71_explain_codes_and_pure_mit_pcbx",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "v71_code_count": len(v71_codes),
                "missing_codes": missing_codes,
                "malformed_codes": malformed_codes,
                "explain_probed": list(explain_probes),
                "explain_failed": explain_failed,
                "pcbx_non_stdlib_imports": pcbx_non_stdlib,
            },
        )
    run_isolated("78_v71_explain_codes_and_pure_mit_pcbx", c78)

    # 79. v7.2.0 Silkscreen v3 opposite-mount-side check, 5% waiver cap, gr_text font normalization & legend placer
    def c79():
        t0 = time.monotonic()
        rc_st, out_st, _, _ = _run([py, str(s_silk), "--self-test"])
        j_st = json.loads(out_st) if out_st.strip().startswith("{") else {}
        v7t = j_st.get("v7_tests") or {}
        st_ok = (
            rc_st == 0
            and j_st.get("self_test") == "PASS"
            and (v7t.get("v72_opposite_mount_side_and_waiver") or {}).get("pass") is True
            and (v7t.get("v72_gr_text_normalize_and_nudge") or {}).get("pass") is True
            and (v7t.get("v72_place_board_legend") or {}).get("pass") is True
        )

        def _mk_v72_silk_pcb(flipped_refs: set[str], include_tiny_gr: bool = False) -> str:
            lines = [
                '(kicad_pcb (version 20241229) (generator "synthetic")',
                '  (general (thickness 1.6))',
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (36 "B.SilkS" user) (37 "F.SilkS" user) (44 "Edge.Cuts" user) (49 "F.Fab" user))',
                '  (net 0 "") (net 1 "GND") (net 2 "VIN_24V")',
                '  (gr_rect (start 0 0) (end 80 50) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))',
                '  (footprint "Conn:HDR_2P" (layer "F.Cu") (at 10 12 0)',
                '    (property "Reference" "J1" (at 0 -3.2 0) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))',
                '    (property "Value" "HDR_2P" (at 0 3.2 0) (layer "F.Fab") (effects (font (size 1.0 1.0) (thickness 0.15))))',
                '    (fp_rect (start -2.0 -1.5) (end 2.0 1.5) (stroke (width 0.12)) (layer "F.Fab"))',
                '    (pad "1" thru_hole rect (at -1.0 0) (size 1.6 1.6) (drill 1.0) (layers "*.Cu" "*.Mask") (net 2 "VIN_24V"))',
                '    (pad "2" thru_hole circle (at 1.0 0) (size 1.6 1.6) (drill 1.0) (layers "*.Cu" "*.Mask") (net 1 "GND"))',
                '  )',
            ]
            for idx in range(1, 20):
                ref = f"R{idx}"
                col = (idx - 1) % 5
                row = (idx - 1) // 5
                x = 22.0 + col * 12.0
                y = 10.0 + row * 9.0
                slayer = "B.SilkS" if ref in flipped_refs else "F.SilkS"
                lines.append(
                    f'  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at {x} {y} 0)\n'
                    f'    (property "Reference" "{ref}" (at 0 -2.2 0) (layer "{slayer}") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
                    f'    (property "Value" "10k" (at 0 2.2 0) (layer "F.Fab") (effects (font (size 1.0 1.0) (thickness 0.15))))\n'
                    f'    (pad "1" smd rect (at -0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask") (net 2 "VIN_24V"))\n'
                    f'    (pad "2" smd rect (at 0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "GND"))\n'
                    f'  )'
                )
            if include_tiny_gr:
                lines.append(
                    '  (gr_text "PWR_OK" (at 40 44 0) (layer "F.SilkS") (effects (font (size 0.55 0.55) (thickness 0.08))))'
                )
            lines.append(")")
            return "\n".join(lines) + "\n"

        with tempfile.TemporaryDirectory(prefix="eval_v72_silk_") as td:
            tmp = Path(td)
            # (a) Flipped F.Cu -> B.SilkS triggers SILK_OPPOSITE_MOUNT_SIDE (exit 3)
            pcb_two = tmp / "two_flipped.kicad_pcb"
            pcb_two.write_text(_mk_v72_silk_pcb({"R1", "R2"}), encoding="utf-8")
            rc_opp, out_opp, _, _ = _run([py, str(s_silk), "--pcb", str(pcb_two), "--audit-only"])
            j_opp = json.loads(out_opp) if out_opp.strip().startswith("{") else {}
            opp_viols = [v for v in (j_opp.get("violations") or []) if v.get("code") == "SILK_OPPOSITE_MOUNT_SIDE"]

            # (b) --allow-reverse-silk-refs respects 5% cap: 20 footprints -> cap=max(1, int(0.05*20))=1 -> 2 refs still exit 3!
            rc_cap, out_cap, _, _ = _run(
                [py, str(s_silk), "--pcb", str(pcb_two), "--audit-only", "--allow-reverse-silk-refs", "R1,R2"]
            )
            j_cap = json.loads(out_cap) if out_cap.strip().startswith("{") else {}
            cap_viols = [v for v in (j_cap.get("violations") or []) if v.get("code") == "SILK_OPPOSITE_MOUNT_SIDE"]

            # (c) Single flipped RefDes waived within 5% cap -> exit 0
            pcb_one = tmp / "one_flipped.kicad_pcb"
            pcb_one.write_text(_mk_v72_silk_pcb({"R1"}), encoding="utf-8")
            rc_waiv, out_waiv, _, _ = _run(
                [py, str(s_silk), "--pcb", str(pcb_one), "--audit-only", "--allow-reverse-silk-refs", "R1"]
            )
            j_waiv = json.loads(out_waiv) if out_waiv.strip().startswith("{") else {}

            # (d) gr_text font normalization via --apply --normalize-font
            pcb_gr = tmp / "tiny_gr.kicad_pcb"
            pcb_gr.write_text(_mk_v72_silk_pcb(set(), include_tiny_gr=True), encoding="utf-8")
            (tmp / "tiny_gr.kicad_pro").write_text('{"board":{}}', encoding="utf-8")
            gr_rep = tmp / "gr_norm_rep.json"
            rc_gr, _, _, _ = _run(
                [py, str(s_silk), "--pcb", str(pcb_gr), "--apply", "--normalize-font", "--report-out", str(gr_rep)]
            )
            j_gr = json.loads(gr_rep.read_text(encoding="utf-8")) if gr_rep.is_file() else {}
            gr_after_txt = pcb_gr.read_text(encoding="utf-8")

            # (e) pcbx silk legend --anchor J1 --text "24V IN" places collision-free legend cleanly
            pcb_leg = tmp / "legend_board.kicad_pcb"
            pcb_leg.write_text(_mk_v72_silk_pcb(set()), encoding="utf-8")
            (tmp / "legend_board.kicad_pro").write_text('{"board":{}}', encoding="utf-8")
            rc_leg, out_leg, err_leg, _ = _run(
                [py, str(pcbx_bin), "silk", "legend", "--pcb", str(pcb_leg), "--anchor", "J1", "--text", "24V IN"],
                env=pcbx_env,
            )
            j_leg, _ = _parse_pcbx_output(out_leg, err_leg)
            leg_txt = pcb_leg.read_text(encoding="utf-8")
            rc_leg_aud, out_leg_aud, _, _ = _run([py, str(s_silk), "--pcb", str(pcb_leg), "--audit-only"])
            j_leg_aud = json.loads(out_leg_aud) if out_leg_aud.strip().startswith("{") else {}

        opp_ok = rc_opp == 3 and len(opp_viols) == 2
        cap_ok = rc_cap == 3 and len(cap_viols) == 1
        waiv_ok = rc_waiv == 0 and any(r.get("code") == "SILK_OPPOSITE_MOUNT_SIDE_WAIVED" for r in (j_waiv.get("relaxations") or []))
        gr_ok = rc_gr == 0 and int(j_gr.get("gr_text_fonts_normalized_count", 0)) >= 1 and "(size 0.55 0.55)" not in gr_after_txt
        leg_ok = (
            rc_leg == 0
            and '(gr_text "24V IN"' in leg_txt
            and rc_leg_aud == 0
            and int(j_leg_aud.get("violation_count", -1)) == 0
        )
        ok = st_ok and opp_ok and cap_ok and waiv_ok and gr_ok and leg_ok
        return _case(
            "79_v72_silk_v3_opposite_side_and_legend_placer",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "self_test_ok": st_ok,
                "opp_rc": rc_opp,
                "opp_violations": len(opp_viols),
                "cap_rc": rc_cap,
                "cap_remaining": len(cap_viols),
                "waived_rc": rc_waiv,
                "gr_norm_rc": rc_gr,
                "gr_normalized_count": j_gr.get("gr_text_fonts_normalized_count"),
                "legend_rc": rc_leg,
                "legend_action": j_leg.get("action"),
                "legend_audit_rc": rc_leg_aud,
            },
        )
    run_isolated("79_v72_silk_v3_opposite_side_and_legend_placer", c79)

    # 80. v7.2.0 DFM 3D fail-closed, --example-spec, and MCAD missing stock library baseline (rc=4, tamper_count=0)
    def c80():
        t0 = time.monotonic()
        rc_st, out_st, _, _ = _run([py, str(s_pdfm), "--self-test"])
        j_st = json.loads(out_st) if out_st.strip().startswith("{") else {}
        st_ok = rc_st == 0 and j_st.get("self_test") == "PASS" and j_st.get("v72_3d_fail_closed_ok") is True

        rc_ex, out_ex, err_ex, _ = _run([py, str(pcbx_bin), "check", "dfm", "--example-spec"], env=pcbx_env)
        j_ex, _ = _parse_pcbx_output(out_ex, err_ex)
        ex_ok = rc_ex == 0 and j_ex.get("_example_template") is True

        mcad_py = next(
            (
                c for c in (
                    os.environ.get("MCAD_PYTHON"),
                    shutil.which("mcad-python"),
                    str(Path.home() / ".local" / "bin" / "mcad-python"),
                    str(Path.home() / ".local" / "share" / "pcb-tools" / "venvs" / "mcad-py" / "bin" / "python"),
                )
                if c and Path(c).is_file()
            ),
            None,
        )
        if not mcad_py:
            return _case("80_v72_dfm_3d_fail_closed_and_mcad_missing_baseline", "NOT_RUN", time.monotonic() - t0, {"reason": "mcad-python not found"})

        with tempfile.TemporaryDirectory(prefix="eval_v72_dfm_mcad_") as td:
            tmp = Path(td)
            # (a) Unresolved fake ${KICAD10_3DMODEL_DIR}/Missing_Fake.step under --require-3d-models -> exit 3 MISSING_3D_MODEL
            fake3d_pcb = tmp / "fake3d.kicad_pcb"
            fake3d_pcb.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts"))\n'
                '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 15 15)\n'
                '    (property "Reference" "R1")\n'
                '    (model "${KICAD10_3DMODEL_DIR}/Missing_Fake.step")\n'
                '    (pad "1" smd rect (at -0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
                '    (pad "2" smd rect (at 0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            rc_f3d, out_f3d, _, _ = _run([py, str(s_pdfm), "--pcb", str(fake3d_pcb), "--require-3d-models"])
            j_f3d = json.loads(out_f3d) if out_f3d.strip().startswith("{") else {}
            f3d_codes = {v.get("code") for v in (j_f3d.get("violations") or []) if isinstance(v, dict)}
            f3d_ok = rc_f3d == 3 and "MISSING_3D_MODEL" in f3d_codes

            # (b) MCAD missing stock library baseline with local STEP replacement -> rc=4 MODEL_BASELINE_UNAVAILABLE, tamper_count=0 (NOT exit 5!)
            enc_step = tmp / "enc.step"
            brd_step = tmp / "board.step"
            gen_code = (
                "import sys\n"
                "from pathlib import Path\n"
                f"sys.path.insert(0, {str(s_mcad.parent)!r})\n"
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

            local_ic_step = tmp / "local_ic.step"
            shutil.copy2(brd_step, local_ic_step)
            lib_dir = tmp / "Pkg.pretty"
            lib_dir.mkdir()
            (lib_dir / "IC_TALL.kicad_mod").write_text(
                '(footprint "IC_TALL" (layer "F.Cu")\n'
                '  (model "${KICAD10_3DMODEL_DIR}/Missing_Stock_Baseline_Fake.step" (offset (xyz 0 0 0)) (scale (xyz 1 1 1)) (rotate (xyz 0 0 0)))\n'
                ')\n',
                encoding="utf-8",
            )
            mcad_pcb = tmp / "mcad_board.kicad_pcb"
            mcad_pcb.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts"))\n'
                '  (footprint "Pkg:IC_TALL" (layer "F.Cu") (at 20 15 0)\n'
                '    (property "Reference" "U1")\n'
                '    (model "local_ic.step" (offset (xyz 0 0 0)) (scale (xyz 1 1 1)) (rotate (xyz 0 0 0)))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            mcad_spec = tmp / "mcad.spec.json"
            mcad_spec.write_text(
                json.dumps({
                    "min_clearance_mm": 0.5,
                    "board_origin_mm": [0.0, 0.0, 0.0],
                    "expected_critical_refs": ["U1"],
                }),
                encoding="utf-8",
            )
            rc_mc, out_mc, _, _ = _run(
                [
                    py, str(s_mcad),
                    "--board-step", str(brd_step),
                    "--enclosure-step", str(enc_step),
                    "--pcb", str(mcad_pcb),
                    "--lib-fp-dir", str(lib_dir),
                    "--spec", str(mcad_spec),
                ],
                timeout=120,
            )
            j_mc = json.loads(out_mc) if out_mc.strip().startswith("{") else {}
            mc_codes = {
                f.get("code")
                for f in (list(j_mc.get("findings") or []) + list(j_mc.get("incomplete_reasons") or []))
                if isinstance(f, dict)
            }
            mc_tamper_cnt = int(j_mc.get("tamper_count", len(j_mc.get("tamper_findings") or [])))
            mc_ok = rc_mc == 4 and "MODEL_BASELINE_UNAVAILABLE" in mc_codes and mc_tamper_cnt == 0

        ok = st_ok and ex_ok and f3d_ok and mc_ok
        return _case(
            "80_v72_dfm_3d_fail_closed_and_mcad_missing_baseline",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "dfm_self_test_ok": st_ok,
                "example_spec_ok": ex_ok,
                "fake_3d_rc": rc_f3d,
                "fake_3d_codes": sorted(c for c in f3d_codes if c),
                "mcad_baseline_rc": rc_mc,
                "mcad_baseline_codes": sorted(c for c in mc_codes if c),
                "mcad_tamper_count": mc_tamper_cnt,
            },
        )
    run_isolated("80_v72_dfm_3d_fail_closed_and_mcad_missing_baseline", c80)

    # 81. v7.2.0 Diff-pair closure (--rip-existing), power-pour v2 (--replace, solid pads, prio 4/3), --example-spec & SIGTERM
    def c81():
        t0 = time.monotonic()
        rc_ra, out_ra, _, _ = _run([py, str(s_route_algos), "--self-test"])
        j_ra = json.loads(out_ra) if out_ra.strip().startswith("{") else {}
        ra_ok = (
            rc_ra == 0
            and j_ra.get("status") == "PASS"
            and int(j_ra.get("tests_passed", 0)) == int(j_ra.get("tests_total", -1))
            and int(j_ra.get("tests_total", 0)) >= 13
        )

        rc_sr, out_sr, _, _ = _run([py, str(s_route), "--self-test"])
        sr_json_str = out_sr[out_sr.find("\n{\n") + 1:] if "\n{\n" in out_sr else out_sr
        j_sr = json.loads(sr_json_str) if sr_json_str.strip().startswith("{") else {}
        sr_ok = (
            rc_sr == 0
            and j_sr.get("status") == "PASS"
            and int(j_sr.get("tests_passed", 0)) == int(j_sr.get("tests_total", -1))
            and int(j_sr.get("tests_total", 0)) >= 40
        )

        rc_ex, out_ex, err_ex, _ = _run([py, str(pcbx_bin), "check", "copper", "--example-spec"], env=pcbx_env)
        j_ex, _ = _parse_pcbx_output(out_ex, err_ex)
        ex_ok = rc_ex == 0 and j_ex.get("_example_template") is True

        with tempfile.TemporaryDirectory(prefix="eval_v72_route_") as td:
            tmp = Path(td)
            # (a) pcbx route power-pour --replace -> solid pad connections (connect_pads yes ...) + priority 4 (VBUS) / 3 (PGND)
            pp_pcb = tmp / "pp.kicad_pcb"
            pp_pcb.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
                '  (gr_rect (start 0 0) (end 50 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (net 0 "") (net 1 "VBUS") (net 2 "PGND")\n'
                '  (footprint "PWR:CON" (layer "F.Cu") (at 10 15)\n'
                '    (property "Reference" "J1")\n'
                '    (pad "1" smd rect (at 0 -3) (size 2.0 2.0) (layers "F.Cu") (net 1 "VBUS"))\n'
                '    (pad "2" smd rect (at 0 3) (size 2.0 2.0) (layers "F.Cu") (net 2 "PGND"))\n'
                '  )\n'
                '  (footprint "PWR:LOAD" (layer "F.Cu") (at 38 15)\n'
                '    (property "Reference" "U1")\n'
                '    (pad "1" smd rect (at 0 -3) (size 2.0 2.0) (layers "F.Cu") (net 1 "VBUS"))\n'
                '    (pad "2" smd rect (at 0 3) (size 2.0 2.0) (layers "F.Cu") (net 2 "PGND"))\n'
                '  )\n'
                '  (zone (net 1) (net_name "VBUS") (layer "F.Cu") (uuid "old-vbus-zone")\n'
                '    (connect_pads (clearance 0.25)) (min_thickness 0.2)\n'
                '    (polygon (pts (xy 5 5) (xy 20 5) (xy 20 12) (xy 5 12)))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            (tmp / "pp.kicad_pro").write_text('{"board":{}}', encoding="utf-8")
            rc_pp, out_pp, err_pp, _ = _run(
                [
                    py, str(pcbx_bin), "route", "power-pour",
                    "--pcb", str(pp_pcb),
                    "--power-net", "VBUS:5.0",
                    "--power-net", "PGND:5.0",
                    "--copper-oz", "2.0",
                    "--replace",
                ],
                env=pcbx_env,
            )
            j_pp, _ = _parse_pcbx_output(out_pp, err_pp)
            pp_txt = pp_pcb.read_text(encoding="utf-8")
            pp_zones = j_pp.get("synthesized_zones") or []
            prio_by_net = {z.get("net"): z.get("priority") for z in pp_zones if isinstance(z, dict)}
            pp_ok = (
                rc_pp == 0
                and "old-vbus-zone" not in pp_txt
                and "(connect_pads yes " in pp_txt
                and prio_by_net.get("VBUS") == 4
                and prio_by_net.get("PGND") == 3
            )

            # (b) pcbx route diffpair --rip-existing rips old segments/vias and routes clean coupled pair
            dp_pcb = tmp / "dp.kicad_pcb"
            dp_pcb.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
                '  (gr_rect (start 0 0) (end 55 35) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (net 0 "") (net 1 "USB_DP") (net 2 "USB_DN") (net 3 "SIG_OTHER")\n'
                '  (footprint "Conn:USB_C" (layer "F.Cu") (at 8 18)\n'
                '    (property "Reference" "J1")\n'
                '    (pad "B7" smd rect (at 0 -1.5) (size 0.35 0.35) (layers "F.Cu") (net 2 "USB_DN"))\n'
                '    (pad "A6" smd rect (at 0 -0.5) (size 0.35 0.35) (layers "F.Cu") (net 1 "USB_DP"))\n'
                '    (pad "B6" smd rect (at 0 0.5) (size 0.35 0.35) (layers "F.Cu") (net 1 "USB_DP"))\n'
                '    (pad "A7" smd rect (at 0 1.5) (size 0.35 0.35) (layers "F.Cu") (net 2 "USB_DN"))\n'
                '  )\n'
                '  (footprint "Pkg:IC" (layer "F.Cu") (at 42 18)\n'
                '    (property "Reference" "U1")\n'
                '    (pad "1" smd rect (at 0 -0.5) (size 0.45 0.45) (layers "F.Cu") (net 1 "USB_DP"))\n'
                '    (pad "2" smd rect (at 0 0.5) (size 0.45 0.45) (layers "F.Cu") (net 2 "USB_DN"))\n'
                '  )\n'
                '  (segment (start 8 17.5) (end 24 10) (width 0.2) (layer "F.Cu") (net 1) (uuid "old-dp-seg"))\n'
                '  (segment (start 24 10) (end 42 17.5) (width 0.2) (layer "F.Cu") (net 1) (uuid "old-dp-seg2"))\n'
                '  (segment (start 8 19.5) (end 24 26) (width 0.2) (layer "F.Cu") (net 2) (uuid "old-dn-seg"))\n'
                '  (via (at 24 26) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 2) (uuid "old-dn-via"))\n'
                '  (segment (start 5 30) (end 45 30) (width 0.2) (layer "F.Cu") (net 3) (uuid "keep-other-sig"))\n'
                ')\n',
                encoding="utf-8",
            )
            (tmp / "dp.kicad_pro").write_text('{"board":{}}', encoding="utf-8")
            rc_dp, out_dp, err_dp, _ = _run(
                [
                    py, str(pcbx_bin), "route", "diffpair",
                    "--pcb", str(dp_pcb),
                    "--pairs", "USB_DP,USB_DN",
                    "--rip-existing",
                ],
                env=pcbx_env,
            )
            j_dp, _ = _parse_pcbx_output(out_dp, err_dp)
            dp_after = dp_pcb.read_text(encoding="utf-8")
            dp_row = (j_dp.get("pairs") or [{}])[0]
            dp_ok = (
                rc_dp == 0
                and j_dp.get("passed") is True
                and dp_row.get("passed") is True
                and int(dp_row.get("ripped_segments", 0)) == 3
                and int(dp_row.get("ripped_vias", 0)) == 1
                and int(dp_row.get("added_segments", 0)) > 0
                and "old-dp-seg" not in dp_after
                and "old-dn-via" not in dp_after
                and "keep-other-sig" in dp_after
            )

        ok = ra_ok and sr_ok and ex_ok and pp_ok and dp_ok
        return _case(
            "81_v72_diffpair_closure_power_pour_v2_and_sigterm",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "route_algorithms_self_test_ok": ra_ok,
                "staged_route_self_test_ok": sr_ok,
                "copper_example_spec_ok": ex_ok,
                "power_pour_rc": rc_pp,
                "power_pour_priorities": prio_by_net,
                "diffpair_rc": rc_dp,
                "diffpair_row": dp_row,
            },
        )
    run_isolated("81_v72_diffpair_closure_power_pour_v2_and_sigterm", c81)

    # 82. v7.2.0 DC-IR soldered PTH pin classification (drill >= 0.9 mm passes high current while VIA_* fails > 0.8 A)
    def c82():
        t0 = time.monotonic()
        rc_st, out_st, _, _ = _run([py, str(s_dcir), "--self-test"])
        j_st = json.loads(out_st) if out_st.strip().startswith("{") else {}
        pth_chk = next(
            (c for c in (j_st.get("checks") or []) if isinstance(c, dict) and c.get("name") == "v72_soldered_pth_pin_classification_and_override"),
            None,
        )
        pth_entry = (pth_chk or {}).get("pth_pin_entry") or {}
        st_ok = (
            rc_st == 0
            and j_st.get("status") == "PASS"
            and pth_chk is not None
            and pth_chk.get("pass") is True
            and pth_chk.get("flagged_default") == ["VIA_1"]
            and "PTH:J1.1" in (pth_chk.get("flagged_strict_pth") or [])
            and pth_entry.get("is_component_pth") is True
            and float(pth_entry.get("drill_mm", 0.0)) >= 0.9
            and float(pth_entry.get("max_pth_pin_current_a", 0.0)) >= 10.0
        )

        # Live 10 A synthetic verification: soldered PTH connector pin (drill=1.3 mm) passes at 10 A,
        # while an inter-layer VIA_* on the same 10 A path still fails closed (> 0.8 A)!
        with tempfile.TemporaryDirectory(prefix="eval_v72_dcir_pth_") as td:
            tmp = Path(td)
            pcb_pth_ok = tmp / "pth_10a_clean.kicad_pcb"
            pcb_pth_ok.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (general (thickness 1.6))\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
                '  (setup (stackup\n'
                '    (layer "F.Cu" (type "copper") (thickness 0.070))\n'
                '    (layer "dielectric 1" (type "core") (thickness 1.46))\n'
                '    (layer "B.Cu" (type "copper") (thickness 0.070))\n'
                '  ))\n'
                '  (net 0 "") (net 1 "VBUS") (net 2 "PGND")\n'
                '  (gr_rect (start -2 -2) (end 24 16) (layer "Edge.Cuts"))\n'
                '  (zone (net 1) (net_name "VBUS") (layer "B.Cu")\n'
                '    (filled_polygon (layer "B.Cu") (pts (xy 0 0) (xy 22 0) (xy 22 6) (xy 0 6)))\n'
                '  )\n'
                '  (zone (net 2) (net_name "PGND") (layer "B.Cu")\n'
                '    (filled_polygon (layer "B.Cu") (pts (xy 0 8) (xy 22 8) (xy 22 14) (xy 0 14)))\n'
                '  )\n'
                '  (footprint "CONN_SCREW" (layer "F.Cu") (at 2 3)\n'
                '    (property "Reference" "J1")\n'
                '    (pad "1" thru_hole circle (at 0 0) (size 2.4 2.4) (drill 1.30) (layers "*.Cu") (net 1 "VBUS"))\n'
                '    (pad "2" thru_hole circle (at 0 8) (size 2.4 2.4) (drill 1.30) (layers "*.Cu") (net 2 "PGND"))\n'
                '  )\n'
                '  (footprint "LOAD_PWR" (layer "B.Cu") (at 20 3)\n'
                '    (property "Reference" "U1")\n'
                '    (pad "1" smd rect (at 0 0) (size 2.0 2.0) (layers "B.Cu") (net 1 "VBUS"))\n'
                '    (pad "2" smd rect (at 0 8) (size 2.0 2.0) (layers "B.Cu") (net 2 "PGND"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            pcb_via_bad = tmp / "via_10a_overload.kicad_pcb"
            pcb_via_bad.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (general (thickness 1.6))\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
                '  (setup (stackup\n'
                '    (layer "F.Cu" (type "copper") (thickness 0.070))\n'
                '    (layer "dielectric 1" (type "core") (thickness 1.46))\n'
                '    (layer "B.Cu" (type "copper") (thickness 0.070))\n'
                '  ))\n'
                '  (net 0 "") (net 1 "VBUS") (net 2 "PGND")\n'
                '  (gr_rect (start -2 -2) (end 24 16) (layer "Edge.Cuts"))\n'
                '  (zone (net 1) (net_name "VBUS") (layer "B.Cu")\n'
                '    (filled_polygon (layer "B.Cu") (pts (xy 0 0) (xy 22 0) (xy 22 6) (xy 0 6)))\n'
                '  )\n'
                '  (zone (net 2) (net_name "PGND") (layer "F.Cu")\n'
                '    (filled_polygon (layer "F.Cu") (pts (xy 0 8) (xy 10 8) (xy 10 14) (xy 0 14)))\n'
                '  )\n'
                '  (zone (net 2) (net_name "PGND") (layer "B.Cu")\n'
                '    (filled_polygon (layer "B.Cu") (pts (xy 8 8) (xy 22 8) (xy 22 14) (xy 8 14)))\n'
                '  )\n'
                '  (via (at 9 11) (size 0.6) (drill 0.30) (layers "F.Cu" "B.Cu") (net 2))\n'
                '  (footprint "CONN_SCREW" (layer "F.Cu") (at 2 3)\n'
                '    (property "Reference" "J1")\n'
                '    (pad "1" thru_hole circle (at 0 0) (size 2.4 2.4) (drill 1.30) (layers "*.Cu") (net 1 "VBUS"))\n'
                '    (pad "2" thru_hole circle (at 0 8) (size 2.4 2.4) (drill 1.30) (layers "*.Cu") (net 2 "PGND"))\n'
                '  )\n'
                '  (footprint "LOAD_PWR" (layer "B.Cu") (at 20 3)\n'
                '    (property "Reference" "U1")\n'
                '    (pad "1" smd rect (at 0 0) (size 2.0 2.0) (layers "B.Cu") (net 1 "VBUS"))\n'
                '    (pad "2" smd rect (at 0 8) (size 2.0 2.0) (layers "B.Cu") (net 2 "PGND"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            dc_spec = tmp / "dcir_10a.json"
            dc_spec.write_text(
                json.dumps({
                    "vrm_pos": {"pad": "J1.1", "layer": "F.Cu"},
                    "vrm_gnd": {"pad": "J1.2", "layer": "F.Cu"},
                    "v_nom": 24.0,
                    "grid_mm": 0.5,
                    "max_via_current_a": 0.8,
                    "loads": [{"ref": "U1", "vdd_pad": "U1.1", "gnd_pad": "U1.2", "current_a": 10.0, "max_drop_mv": 500.0}],
                }),
                encoding="utf-8",
            )
            rc_pth, out_pth, _, _ = _run([py, str(s_dcir), "--pcb", str(pcb_pth_ok), "--spec", str(dc_spec)])
            j_pth = json.loads(out_pth) if out_pth.strip().startswith("{") else {}
            rc_via, out_via, _, _ = _run([py, str(s_dcir), "--pcb", str(pcb_via_bad), "--spec", str(dc_spec)])
            j_via = json.loads(out_via) if out_via.strip().startswith("{") else {}
            via_codes = {f.get("code") for f in (j_via.get("findings") or []) if isinstance(f, dict)}
            via_flagged_ids = [
                f.get("via_id") for f in (j_via.get("findings") or [])
                if isinstance(f, dict) and f.get("code") == "DC_IR_VIA_OVERCURRENT"
            ]

        live_ok = (
            rc_pth == 0
            and rc_via == 3
            and "DC_IR_VIA_OVERCURRENT" in via_codes
            and any(str(vid).startswith("VIA_") for vid in via_flagged_ids)
            and "PTH:J1.1" not in via_flagged_ids
        )
        ok = st_ok and live_ok
        return _case(
            "82_v72_dc_ir_soldered_pth_pin_classification",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "self_test_ok": st_ok,
                "pth_10a_rc": rc_pth,
                "via_10a_rc": rc_via,
                "via_10a_codes": sorted(c for c in via_codes if c),
                "via_10a_flagged_ids": via_flagged_ids,
                "pth_pin_entry": pth_entry,
            },
        )
    run_isolated("82_v72_dc_ir_soldered_pth_pin_classification", c82)

    # 83. v7.2.0 SPICE PSpice compat (--compat psa), local .include model_file_hashes, --keep-deck, escape & binary pin
    def c83():
        t0 = time.monotonic()
        rc_st, out_st, _, _ = _run([py, str(s_spice), "--self-test"])
        j_st = json.loads(out_st) if out_st.strip().startswith("{") else {}
        v72_sec = j_st.get("v72_pspice_and_security_cases") or {}
        st_ok = (
            rc_st == 0
            and j_st.get("self_test") == "PASS"
            and v72_sec.get("pspice_rc") == 0
            and v72_sec.get("ngbehavior") == "psa"
            and int(v72_sec.get("model_hashes_count", 0)) >= 1
            and v72_sec.get("keep_deck_ok") is True
            and v72_sec.get("escape_rc") == 4
            and v72_sec.get("escape_reason") == "UNSAFE_SPICE_DIRECTIVE"
            and v72_sec.get("untrusted_binary_rc") == 5
            and v72_sec.get("untrusted_binary_reason") == "SPICE_UNTRUSTED_BINARY"
        )

        with tempfile.TemporaryDirectory(prefix="eval_v72_spice_") as td:
            tmp = Path(td)
            models = tmp / "models"
            models.mkdir()
            (models / "vsw.lib").write_text(
                "* Synthetic PSpice switch model\n"
                ".SUBCKT GEN_SW a b c\n"
                "S1 a b c 0 SWM\n"
                ".MODEL SWM VSWITCH (RON=10 ROFF=1MEG VON=2 VOFF=1)\n"
                ".ENDS GEN_SW\n",
                encoding="utf-8",
            )
            good_spec = tmp / "pspice_ok.sim.json"
            good_spec.write_text(
                json.dumps({
                    "name": "v72_pspice_cli_probe",
                    "model_files": ["models/vsw.lib"],
                    "analysis": {"type": "tran", "step": "1u", "stop": "5u"},
                    "netlist": "Vin in 0 DC 5\nVctrl ctrl 0 DC 3\nX1 in out ctrl GEN_SW\nRload out 0 100\n",
                    "monte_carlo": {"runs": 1, "seed": 7, "include_corners": False, "params": {}},
                    "measurements": [{"name": "vout", "spice_meas": "meas tran vout FIND v(out) AT=3u"}],
                    "assertions": [{"metric": "vout", "min": 4.4, "max": 4.7, "yield_min_pct": 100.0}],
                }),
                encoding="utf-8",
            )
            kept_deck = tmp / "out_deck.cir"
            rc_psa, out_psa, _, _ = _run(
                [
                    py, str(s_spice),
                    "--input", str(good_spec),
                    "--project-dir", str(tmp),
                    "--compat", "psa",
                    "--keep-deck", str(kept_deck),
                ]
            )
            j_psa = json.loads(out_psa) if out_psa.strip().startswith("{") else {}

            esc_spec = tmp / "escape.sim.json"
            esc_spec.write_text(
                json.dumps({
                    "name": "v72_escape_probe",
                    "model_files": ["../outside.lib"],
                    "analysis": {"type": "tran", "step": "1u", "stop": "5u"},
                    "netlist": "Vin in 0 DC 5\nR1 in 0 1k\n",
                    "monte_carlo": {"runs": 1, "seed": 7, "include_corners": False, "params": {}},
                    "measurements": [{"name": "vin", "spice_meas": "meas tran vin FIND v(in) AT=3u"}],
                    "assertions": [{"metric": "vin", "min": 4.9, "max": 5.1, "yield_min_pct": 100.0}],
                }),
                encoding="utf-8",
            )
            rc_esc, out_esc, _, _ = _run([py, str(s_spice), "--input", str(esc_spec), "--project-dir", str(tmp)])
            j_esc = json.loads(out_esc) if out_esc.strip().startswith("{") else {}

            fake_ng = tmp / "fake_ngspice.sh"
            fake_ng.write_text("#!/bin/sh\necho 'ngspice-42'\nexit 0\n", encoding="utf-8")
            fake_ng.chmod(0o755)
            rc_fake, out_fake, _, _ = _run(
                [py, str(s_spice), "--input", str(good_spec), "--project-dir", str(tmp), "--ngspice", str(fake_ng)]
            )
            j_fake = json.loads(out_fake) if out_fake.strip().startswith("{") else {}
            keep_deck_ok = kept_deck.is_file() and "GEN_SW" in kept_deck.read_text(encoding="utf-8")

        cli_ok = (
            rc_psa == 0
            and j_psa.get("ngbehavior") == "psa"
            and "models/vsw.lib" in (j_psa.get("model_file_hashes") or {})
            and keep_deck_ok
            and rc_esc == 4
            and j_esc.get("reason") == "UNSAFE_SPICE_DIRECTIVE"
            and rc_fake == 5
            and j_fake.get("reason") == "SPICE_UNTRUSTED_BINARY"
        )
        ok = st_ok and cli_ok
        return _case(
            "83_v72_spice_pspice_compat_local_include_and_binary_pin",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "self_test_ok": st_ok,
                "psa_rc": rc_psa,
                "psa_ngbehavior": j_psa.get("ngbehavior"),
                "psa_model_hashes": list((j_psa.get("model_file_hashes") or {}).keys()),
                "keep_deck_ok": keep_deck_ok,
                "escape_rc": rc_esc,
                "escape_reason": j_esc.get("reason"),
                "untrusted_binary_rc": rc_fake,
                "untrusted_binary_reason": j_fake.get("reason"),
            },
        )
    run_isolated("83_v72_spice_pspice_compat_local_include_and_binary_pin", c83)

    # 84. v7.2.0 Datasheet bare --render-unresolved-pages (optional dir) & sch_visual_gate --check-svg noise fix
    def c84():
        t0 = time.monotonic()
        rc_ds, out_ds, _, _ = _run([py, str(s_ds), "--self-test"])
        j_ds = json.loads(out_ds) if out_ds.strip().startswith("{") else {}
        ds_st_ok = rc_ds == 0 and j_ds.get("self_test") == "PASS"

        # Bare --render-unresolved-pages (with no directory arg) must parse cleanly (not argparse exit 2 or exit 4!)
        rc_bare, out_bare, err_bare, _ = _run([py, str(s_ds), "--render-unresolved-pages", "--self-test"])
        j_bare = json.loads(out_bare) if out_bare.strip().startswith("{") else {}
        bare_ok = rc_bare == 0 and j_bare.get("self_test") == "PASS" and "expected one argument" not in err_bare

        rc_sv, out_sv, _, _ = _run([py, str(s_sch_vis), "--self-test"])
        j_sv = json.loads(out_sv) if out_sv.strip().startswith("{") else {}
        sv_st_ok = rc_sv == 0 and j_sv.get("self_test") == "PASS"

        # Live --check-svg test: clean multi-pin IC schematic -> 0 false SVG overlaps; overlapping labels -> real SVG overlap!
        with tempfile.TemporaryDirectory(prefix="eval_v72_sch_svg_") as td:
            tmp = Path(td)
            clean_sch = tmp / "clean_ic.kicad_sch"
            clean_sch.write_text(
                '(kicad_sch (version 20241229) (paper "A4")\n'
                '  (title_block (title "Clean SVG Test") (date "2026-01-01") (rev "1.0"))\n'
                '  (lib_symbols\n'
                '    (symbol "Custom:IC4"\n'
                '      (symbol "IC4_0_1"\n'
                '        (rectangle (start -5.08 5.08) (end 5.08 -5.08) (stroke (width 0.254)) (fill (type background)))\n'
                '      )\n'
                '      (symbol "IC4_1_1"\n'
                '        (pin input line (at -7.62 2.54 0) (length 2.54) (name "IN_A" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))\n'
                '        (pin input line (at -7.62 0.0 0) (length 2.54) (name "IN_B" (effects (font (size 1.27 1.27)))) (number "2" (effects (font (size 1.27 1.27)))))\n'
                '        (pin output line (at 7.62 2.54 180) (length 2.54) (name "OUT_A" (effects (font (size 1.27 1.27)))) (number "3" (effects (font (size 1.27 1.27)))))\n'
                '        (pin power_in line (at 7.62 0.0 180) (length 2.54) (name "GND" (effects (font (size 1.27 1.27)))) (number "4" (effects (font (size 1.27 1.27)))))\n'
                '      )\n'
                '    )\n'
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
                '  (symbol (lib_id "Custom:IC4") (at 80 80 0) (unit 1)\n'
                '    (property "Reference" "U1" (at 80 71 0) (effects (font (size 1.27 1.27))))\n'
                '    (property "Value" "AMP4" (at 80 89 0) (effects (font (size 1.27 1.27))))\n'
                '  )\n'
                '  (symbol (lib_id "Device:R") (at 110 77.46 0) (unit 1)\n'
                '    (property "Reference" "R1" (at 114 75 0) (effects (font (size 1.27 1.27)) (justify left)))\n'
                '    (property "Value" "10k" (at 114 80 0) (effects (font (size 1.27 1.27)) (justify left)))\n'
                '  )\n'
                '  (symbol (lib_id "power:GND") (at 110 88.9 0) (unit 1)\n'
                '    (property "Reference" "#PWR01" (at 110 88.9 0) (hide yes))\n'
                '    (property "Value" "GND" (at 110 92.5 0) (effects (font (size 1.27 1.27))))\n'
                '  )\n'
                '  (wire (pts (xy 87.62 77.46) (xy 110 77.46)))\n'
                '  (wire (pts (xy 110 77.46) (xy 110 73.65)))\n'
                '  (wire (pts (xy 110 81.27) (xy 110 88.9)))\n'
                '  (wire (pts (xy 87.62 80.0) (xy 110 80.0)))\n'
                ')\n',
                encoding="utf-8",
            )
            bad_sch = tmp / "overlap_svg.kicad_sch"
            bad_sch.write_text(
                clean_sch.read_text(encoding="utf-8").replace(
                    '(property "Value" "10k" (at 114 80 0)',
                    '(property "Value" "10k_COLLIDING" (at 114 75 0)',
                ),
                encoding="utf-8",
            )
            rc_csvg, out_csvg, _, _ = _run([py, str(s_sch_vis), "--sch", str(clean_sch), "--check-svg"])
            j_csvg = json.loads(out_csvg) if out_csvg.strip().startswith("{") else {}
            csvg_info = (j_csvg.get("summary") or {}).get("svg_check") or {}

            rc_bsvg, out_bsvg, _, _ = _run([py, str(s_sch_vis), "--sch", str(bad_sch), "--check-svg"])
            j_bsvg = json.loads(out_bsvg) if out_bsvg.strip().startswith("{") else {}
            bsvg_info = (j_bsvg.get("summary") or {}).get("svg_check") or {}
            bsvg_codes = {f.get("code") for f in (j_bsvg.get("findings") or []) if isinstance(f, dict)}

        svg_ok = (
            rc_csvg == 0
            and csvg_info.get("ran") is True
            and int(csvg_info.get("collisions", -1)) == 0
            and rc_bsvg == 3
            and "SCH_TEXT_COLLISION" in bsvg_codes
            and bsvg_info.get("ran") is True
            and int(bsvg_info.get("collisions", 0)) >= 1
        )
        ok = ds_st_ok and bare_ok and sv_st_ok and svg_ok
        return _case(
            "84_v72_datasheet_optional_render_and_sch_svg_noise_fix",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "datasheet_self_test_ok": ds_st_ok,
                "bare_render_flag_ok": bare_ok,
                "sch_visual_self_test_ok": sv_st_ok,
                "clean_svg_rc": rc_csvg,
                "clean_svg_info": csvg_info,
                "bad_svg_rc": rc_bsvg,
                "bad_svg_info": bsvg_info,
                "bad_svg_codes": sorted(c for c in bsvg_codes if c),
            },
        )
    run_isolated("84_v72_datasheet_optional_render_and_sch_svg_noise_fix", c84)

    # 85. v7.2.0 All 18 pcbx help <verb> --card (<=25 lines), edit SDK/report/ledger self-tests, archive guard, py exit=4 & PCB_NEW_SESSION=1
    def c85():
        t0 = time.monotonic()
        verbs_18 = [
            "doctor", "ir", "intent", "fetch-datasheet", "datasheet", "lock",
            "place", "route", "silk", "edit", "board", "check",
            "verify", "inspect", "next", "status", "archive", "explain",
        ]
        card_failures: dict[str, Any] = {}
        card_lines: dict[str, int] = {}
        for v in verbs_18:
            rc_c, out_c, err_c, _ = _run([py, str(pcbx_bin), "help", v, "--card"], env=pcbx_env)
            lines = [ln for ln in out_c.splitlines() if not ln.strip().startswith("PCBX_RESULT ")]
            card_lines[v] = len(lines)
            if rc_c != 0 or len(lines) == 0 or len(lines) > 25:
                card_failures[v] = {"rc": rc_c, "lines": len(lines), "stderr": err_c[:120]}
        cards_ok = len(verbs_18) == 18 and not card_failures

        # Self-tests: adapters/kicad_edit_safe.py, core/pcbkit/report.py, core/pcbkit/ledger.py
        edit_sdk = adapters_dir / "kicad_edit_safe.py"
        rep_mod = pcbkit_dir / "report.py"
        led_mod = pcbkit_dir / "ledger.py"
        sub_st_ok = True
        sub_st_detail: dict[str, Any] = {}
        for label, spath in (("kicad_edit_safe", edit_sdk), ("report", rep_mod), ("ledger", led_mod)):
            rc_s, out_s, _, _ = _run([py, str(spath), "--self-test"])
            j_s = json.loads(out_s) if out_s.strip().startswith("{") else {}
            ok_s = rc_s == 0 and j_s.get("self_test") == "PASS"
            sub_st_detail[label] = {"rc": rc_s, "self_test": j_s.get("self_test"), "checks": j_s.get("checks")}
            if not ok_s:
                sub_st_ok = False

        with tempfile.TemporaryDirectory(prefix="eval_v72_pcbx_") as td:
            tmp = Path(td)
            (tmp / "board.kicad_pcb").write_text('(kicad_pcb (version 20241229))\n', encoding="utf-8")
            (tmp / ".pcb-route.lock").write_text("", encoding="utf-8")
            (tmp / "final_report.md").write_text("# Final Report\n", encoding="utf-8")

            # Archive blocks .pcb-route.lock and final_report.md -> exit 4 ARCHIVE_PROTECTED_PATH
            rc_alock, out_alock, err_alock, _ = _run(
                [py, str(pcbx_bin), "archive", "--project-dir", str(tmp), "--reason", "test", ".pcb-route.lock"],
                env=pcbx_env,
            )
            j_alock, _ = _parse_pcbx_output(out_alock, err_alock)

            rc_afinal, out_afinal, err_afinal, _ = _run(
                [py, str(pcbx_bin), "archive", "--project-dir", str(tmp), "--reason", "test", "final_report.md"],
                env=pcbx_env,
            )
            j_afinal, _ = _parse_pcbx_output(out_afinal, err_afinal)

            archive_ok = (
                rc_alock == 4
                and j_alock.get("code") == "ARCHIVE_PROTECTED_PATH"
                and (tmp / ".pcb-route.lock").is_file()
                and rc_afinal == 4
                and j_afinal.get("code") == "ARCHIVE_PROTECTED_PATH"
                and (tmp / "final_report.md").is_file()
            )

            # pcbx py maps script rc=1 -> exit=4 (SCRIPT_ERROR, NOT TOOL_MISSING)
            fail_script = tmp / "boom.py"
            fail_script.write_text("import sys\nprint('script error test')\nsys.exit(1)\n", encoding="utf-8")
            rc_py, out_py, err_py, _ = _run(
                [py, str(pcbx_bin), "py", "--project-dir", str(tmp), str(fail_script)],
                env=pcbx_env,
            )
            combined_py = out_py + "\n" + err_py
            py_exit_ok = (
                rc_py == 4
                and "status=SCRIPT_ERROR" in combined_py
                and "TOOL_MISSING" not in combined_py
            )

            # PCB_NEW_SESSION=1 resets .pcbx/run_start_epoch and session budget
            epoch_file = tmp / ".pcbx" / "run_start_epoch"
            epoch_file.parent.mkdir(parents=True, exist_ok=True)
            old_epoch = time.time() - 5000.0
            epoch_file.write_text(f"{old_epoch:.3f}\n", encoding="utf-8")
            sess_env = dict(pcbx_env)
            sess_env["PCB_NEW_SESSION"] = "1"
            sess_env["PCB_RUN_BUDGET_S"] = "600"
            rc_ns, out_ns, err_ns, _ = _run(
                [py, str(pcbx_bin), "next", "--project-dir", str(tmp), "--json"],
                env=sess_env,
            )
            new_epoch = float(epoch_file.read_text(encoding="utf-8").strip())
            sess_ok = rc_ns == 0 and (new_epoch - old_epoch) > 4000.0

        ok = cards_ok and sub_st_ok and archive_ok and py_exit_ok and sess_ok
        return _case(
            "85_v72_pcbx_cards_edit_sdk_archive_guard_and_py_exit",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "cards_count": len(verbs_18),
                "max_card_lines": max(card_lines.values()) if card_lines else 0,
                "card_failures": card_failures,
                "sub_self_tests_ok": sub_st_ok,
                "sub_self_tests": sub_st_detail,
                "archive_guard_ok": archive_ok,
                "py_rc": rc_py,
                "py_exit_ok": py_exit_ok,
                "new_session_reset_ok": sess_ok,
            },
        )
    run_isolated("85_v72_pcbx_cards_edit_sdk_archive_guard_and_py_exit", c85)

    # 86. v7.2.0 Verify ERC sym-lib-table/library copy, verify/scratch exemption, toolchain manifest, visual signoff & 11 explain codes
    def c86():
        t0 = time.monotonic()
        vr_script = pcbkit_dir / "verify_runner.py"
        rc_vr, out_vr, _, _ = _run([py, str(vr_script), "--self-test"])
        j_vr = json.loads(out_vr) if out_vr.strip().startswith("{") else {}
        vr_st_ok = rc_vr == 0 and j_vr.get("self_test") == "PASS"

        with tempfile.TemporaryDirectory(prefix="eval_v72_verify_") as td:
            tmp = Path(td)
            # (a) ERC isolated copy handles sym-lib-table + library/ AND verify/scratch/ is exempt from STALE_STAGE_REPORT
            proj = tmp / "proj"
            proj.mkdir()
            (proj / "board.kicad_pcb").write_text(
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
                ')\n',
                encoding="utf-8",
            )
            (proj / "board.kicad_sch").write_text(
                '(kicad_sch (version 20241229) (uuid "00000000-0000-4000-8000-000000000001"))\n',
                encoding="utf-8",
            )
            (proj / "board.kicad_pro").write_text('{"board":{}}', encoding="utf-8")
            (proj / "library").mkdir()
            (proj / "library" / "custom_parts.kicad_sym").write_text(
                '(kicad_symbol_lib (version 20231120) (generator "synthetic"))\n',
                encoding="utf-8",
            )
            (proj / "sym-lib-table").write_text(
                '(sym_lib_table\n'
                '  (lib (name "custom_parts")(type "KiCad")(uri "${KIPRJMOD}/library/custom_parts.kicad_sym")(options "")(descr ""))\n'
                ')\n',
                encoding="utf-8",
            )
            # Stale report inside verify/scratch/ MUST be exempt from STALE_STAGE_REPORT!
            (proj / "verify" / "scratch").mkdir(parents=True, exist_ok=True)
            (proj / "verify" / "scratch" / "draft_drc.json").write_text(
                json.dumps({"status": "PASS", "pcb_sha256": "0" * 64}),
                encoding="utf-8",
            )

            # Mock kicad-cli verifying isolated ERC dir received sym-lib-table AND library/custom_parts.kicad_sym
            erc_marker = tmp / "erc_seen.json"
            mock_bin_dir = tmp / "mock_bin"
            mock_bin_dir.mkdir()
            mock_kcli = mock_bin_dir / "kicad-cli"
            mock_kcli.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "from pathlib import Path\n"
                "args = sys.argv[1:]\n"
                "out_p = None\n"
                "for i, a in enumerate(args):\n"
                "    if a in ('--output', '-o') and i + 1 < len(args):\n"
                "        out_p = Path(args[i + 1])\n"
                "if 'erc' in args:\n"
                "    sch_p = Path(args[-1])\n"
                "    work = sch_p.parent\n"
                f"    Path({str(erc_marker)!r}).write_text(json.dumps({{\n"
                "        'has_sym_table': (work / 'sym-lib-table').is_file(),\n"
                "        'has_library_sym': (work / 'library' / 'custom_parts.kicad_sym').is_file(),\n"
                "    }), encoding='utf-8')\n"
                "    if out_p:\n"
                "        out_p.write_text(json.dumps({'sheets': [{'violations': []}]}), encoding='utf-8')\n"
                "    sys.exit(0)\n"
                "if 'drc' in args:\n"
                "    dru_p = Path(args[-1]).with_suffix('.kicad_dru')\n"
                "    viols = [{'type': 'track_width', 'severity': 'error', 'description': '__sentinel_dru_track_width_check__'}] if dru_p.is_file() and '__sentinel_dru_track_width_check__' in dru_p.read_text(encoding='utf-8') else []\n"
                "    if out_p:\n"
                "        out_p.write_text(json.dumps({'violations': viols, 'unconnected_items': [], 'schematic_parity': []}), encoding='utf-8')\n"
                "    sys.exit(0)\n"
                "if 'netlist' in args:\n"
                "    if out_p:\n"
                "        out_p.write_text('<export><nets><net name=\"VIN_5V\"><node ref=\"R1\" pin=\"1\"/></net><net name=\"GND\"><node ref=\"R1\" pin=\"2\"/></net></nets></export>', encoding='utf-8')\n"
                "    sys.exit(0)\n"
                "sys.exit(0)\n",
                encoding="utf-8",
            )
            mock_kcli.chmod(0o755)
            erc_env = dict(pcbx_env)
            erc_env["PCB_KICAD_CLI"] = str(mock_kcli)
            rc_erc, out_erc, _, _ = _run(
                [py, str(vr_script), "--project-dir", str(proj), "--tier", "fast", "--no-cache"],
                env=erc_env,
            )
            j_erc = json.loads(out_erc) if out_erc.strip().startswith("{") else {}
            seen_erc = json.loads(erc_marker.read_text(encoding="utf-8")) if erc_marker.is_file() else {}
            erc_codes = {f.get("code") for f in (j_erc.get("findings") or []) if isinstance(f, dict)}
            erc_scratch_ok = (
                rc_erc == 0
                and seen_erc.get("has_sym_table") is True
                and seen_erc.get("has_library_sym") is True
                and "STALE_STAGE_REPORT" not in erc_codes
            )

            # (b) audit_toolchain_integrity() catches tampered .install_manifest.sha256 -> TOOLCHAIN_MODIFIED (exit 5 in verify_runner)
            tmp_core = tmp / "core_copy"
            shutil.copytree(core_dir, tmp_core)
            manifest_p = tmp_core / "pcbkit" / ".install_manifest.sha256"
            real_vr_sha = _sha256(tmp_core / "pcbkit" / "verify_runner.py")
            manifest_p.write_text(f"{real_vr_sha}  verify_runner.py\n", encoding="utf-8")
            rc_tc_clean, _, _, _ = _run(
                [py, str(tmp_core / "pcbkit" / "verify_runner.py"), "--project-dir", str(proj), "--board-only", "--skip-erc", "--no-cache"],
                env={**pcbx_env, "PCBX_CORE_DIR": str(tmp_core)},
            )
            manifest_p.write_text(f"{'0' * 64}  verify_runner.py\n", encoding="utf-8")
            rc_tc_bad, out_tc_bad, _, _ = _run(
                [py, str(tmp_core / "pcbkit" / "verify_runner.py"), "--project-dir", str(proj), "--board-only", "--skip-erc", "--no-cache"],
                env={**pcbx_env, "PCBX_CORE_DIR": str(tmp_core)},
            )
            j_tc_bad = json.loads(out_tc_bad) if out_tc_bad.strip().startswith("{") else {}
            tc_codes = {f.get("code") for f in (j_tc_bad.get("findings") or []) if isinstance(f, dict)}
            tc_ok = rc_tc_clean == 0 and rc_tc_bad == 5 and "TOOLCHAIN_MODIFIED" in tc_codes

            # (c) _audit_visual_signoff() catches missing & stale verify/VISUAL_SIGNOFF.md -> VISUAL_SIGNOFF_MISSING, passes when hash matches
            pcb_sha = _sha256(proj / "board.kicad_pcb")
            rc_vm, out_vm, _, _ = _run(
                [py, str(vr_script), "--project-dir", str(proj), "--board-only", "--skip-erc", "--require-visual-signoff", "--no-cache"],
                env=pcbx_env,
            )
            j_vm = json.loads(out_vm) if out_vm.strip().startswith("{") else {}
            vm_codes = {f.get("code") for f in (j_vm.get("findings") or []) if isinstance(f, dict)}

            signoff_md = proj / "verify" / "VISUAL_SIGNOFF.md"
            signoff_md.write_text("# Visual Signoff\nStale hash deadbeef0000\n", encoding="utf-8")
            rc_vs, out_vs, _, _ = _run(
                [py, str(vr_script), "--project-dir", str(proj), "--board-only", "--skip-erc", "--require-visual-signoff", "--no-cache"],
                env=pcbx_env,
            )
            j_vs = json.loads(out_vs) if out_vs.strip().startswith("{") else {}
            vs_codes = {f.get("code") for f in (j_vs.get("findings") or []) if isinstance(f, dict)}

            signoff_md.write_text(f"# Visual Signoff\nVerified board pcb_sha256 {pcb_sha[:12]}\n", encoding="utf-8")
            rc_vok, _, _, _ = _run(
                [py, str(vr_script), "--project-dir", str(proj), "--board-only", "--skip-erc", "--require-visual-signoff", "--no-cache"],
                env=pcbx_env,
            )
            vis_ok = (
                rc_vm == 4 and "VISUAL_SIGNOFF_MISSING" in vm_codes
                and rc_vs == 4 and "VISUAL_SIGNOFF_MISSING" in vs_codes
                and rc_vok == 0
            )

        # (d) ALL 11 new/missing v7.2.0 explain codes in defaults.v7.json (>= 402 total) + pcbx explain exits 0 for all 11
        defaults_path = pcbkit_dir / "defaults.v7.json"
        def_data = json.loads(defaults_path.read_text(encoding="utf-8"))
        ec = def_data.get("explain_codes") or {}
        v72_codes = [
            "DRU_SENTINEL_DID_NOT_FIRE_KICAD_23339",
            "UNSAFE_SPICE_DIRECTIVE",
            "SILK_OPPOSITE_MOUNT_SIDE",
            "MODEL_BASELINE_UNAVAILABLE",
            "TOOLCHAIN_MODIFIED",
            "PCB_HASH_DISCONTINUITY",
            "SCRIPT_ERROR",
            "NATIVE_CRASH_SIGNAL",
            "VISUAL_SIGNOFF_MISSING",
            "ARCHIVE_PROTECTED_PATH",
            "SPICE_UNTRUSTED_BINARY",
        ]
        req_fields = {"severity", "scope", "meaning", "formula", "repair_hint"}
        missing_v72 = [c for c in v72_codes if c not in ec]
        malformed_v72 = [
            c for c in v72_codes
            if c in ec and (
                not isinstance(ec[c], dict)
                or not req_fields.issubset(ec[c].keys())
                or not all(str(ec[c][k]).strip() for k in req_fields)
            )
        ]
        explain_failed: list[str] = []
        for code in v72_codes:
            rc_ex, out_ex, err_ex, _ = _run([py, str(pcbx_bin), "explain", code, "--json"], env=pcbx_env)
            j_ex, _ = _parse_pcbx_output(out_ex, err_ex)
            if rc_ex != 0 or j_ex.get("found") is not True or j_ex.get("code") != code:
                explain_failed.append(code)
        explain_ok = (
            len(v72_codes) == 11
            and len(ec) >= 402
            and not missing_v72
            and not malformed_v72
            and not explain_failed
        )

        ok = vr_st_ok and erc_scratch_ok and tc_ok and vis_ok and explain_ok
        return _case(
            "86_v72_verify_erc_sym_table_toolchain_manifest_and_visual_signoff",
            "PASS" if ok else "FAIL",
            time.monotonic() - t0,
            {
                "verify_runner_self_test_ok": vr_st_ok,
                "erc_scratch_ok": erc_scratch_ok,
                "erc_seen": seen_erc,
                "toolchain_integrity_ok": tc_ok,
                "toolchain_bad_rc": rc_tc_bad,
                "visual_signoff_ok": vis_ok,
                "visual_missing_rc": rc_vm,
                "visual_stale_rc": rc_vs,
                "visual_valid_rc": rc_vok,
                "total_explain_codes": len(ec),
                "missing_v72_codes": missing_v72,
                "malformed_v72_codes": malformed_v72,
                "explain_failed": explain_failed,
            },
        )
    run_isolated("86_v72_verify_erc_sym_table_toolchain_manifest_and_visual_signoff", c86)

    counts = {v: sum(1 for c in cases if c["verdict"] == v) for v in ("PASS", "FAIL", "NOT_RUN", "ERROR")}
    total = len(cases)
    all_pass = counts["PASS"] == total
    summary = {
        "suite": "pcb-agent-skills-v7.2.0-eval",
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
    parser = argparse.ArgumentParser(description="Run PCB Agent Skills v7.2.0 self-contained evaluation suite.")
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

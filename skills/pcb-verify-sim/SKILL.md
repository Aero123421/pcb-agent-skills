---
name: pcb-verify-sim
description: "Full-stack anti-reward-hacking KiCad 9/10 verification, multi-physics simulation, and fab orderability harness (v5): fail-closed verify.sh (13 stages, modes modify/new-sealed/new-audit, release mandatory-gate enforcement), sentinel_drc.py (KiCad 9/10 parity, netclass-pattern & read-only oracle guard), spice_mc_gate.py (sanitized 2^k corners), pdn_sim_gate.py (ngspice PDN AC/transient), thermal_3d_fem.py (Gmsh+ElmerSolver 3D FEM), em_eye_gate.py (lineforge+PyBERT eye diagram), quarantine_review.py, jlc_order_gate.py, and fab_geometry_gate.py."
---

# PCB Full-Stack Verification, Multi-Physics Simulation & Fab Harness (v5 — Stages 5–6)

## RUN CONTRACT v5
- **3 Verification Modes (`--mode modify|new-sealed|new-audit`)**:
  - `new-audit` (default on 0→1 without oracle): runs full sentinel DRC, `--schematic-parity`, XML-vs-PCB pad cross-check, ERC, DFM, EMC/SI, and Gerber checks without deadlocking under `PCB_AGENT_MODE=1`; sets `local_checks_passed` independently of `oracle_verified: false` and `release_ready: false`.
  - `modify` / `new-sealed`: requires out-of-workspace read-only (`chmod 444`) `PCB_ORACLE_DIR` (`exit 5` if missing, writable, wrong board, or tampered).
- **Mandatory Release-Tier Completeness & `PCB_AGENT_MODE=1` Guards**: Under `--tier release`, ALL mandatory stages (`sentinel_drc`, `schematic_erc`, `check_weird`, `placement_dfm`, `emc_si`, `--jlc-order`, `--fab-gerber`) MUST execute — skipping any mandatory gate escalates to `exit 4`, and relaxation flags (`--board-only`, `--skip-erc`, `--allow-in-workspace-oracle`, `--allow-writable-oracle`) are rejected with `exit 5`. Under `--tier release`, `exit 0` strictly guarantees `release_ready=true` (`oracle_verified=true`, 0 missing stages, 0 pending confirmations). Under `PCB_AGENT_MODE=1`, `--mode new-audit` downgrade when `PCB_ORACLE_DIR` is set and oracle-relaxation flags exit `5`. All Python gates trap uncaught exceptions into JSON `exit 4` (never colliding with `exit 1 TOOL_MISSING`).
- **Never Mutate Design Files to Appease a Checker**: On `PARSER_SUSPECT` (`exit 4`) or `>=95%` identical format mismatches while native KiCad passes, time-box diagnosis to 3 min and log `TOOL_DEFECT_SUSPECTED`.

## Unified Semantic Exit Codes (Precedence: `5 > 1 > 4 > 3 > 6 > 0`)

Unknown non-zero child exit codes AND unknown/missing stage JSON `status` values ALWAYS escalate to `4 (VALIDATION_INCOMPLETE)` — never `0`:

| Exit Code | Status | Action |
|---|---|---|
| `0` | `PASS` | Executed gates passed *(inspect `local_checks_passed` vs `release_ready`)* |
| `1` | `TOOL_MISSING_FAIL_CLOSED` | Required binary/solver missing (`kicad-cli`, `ngspice`, `gmsh`, `ElmerSolver`, `PyBERT`, etc.) — **STOP** |
| `3` | `DESIGN_VIOLATION` | Real ERC/DRC/parity/DFM/EMC-SI/PDN/3D-thermal/eye-mask/unfilled-zone-Gerber/SPICE-corner/orderability defect |
| `4` | `VALIDATION_INCOMPLETE` | Missing release stage, parse/timeout/unknown rc, missing SCH, empty XML+PCB, `PARSER_SUSPECT`, sentinel miss (#23339), `k>5 --strict` incomplete corners, or unresolved quarantine |
| `5` | `UNSOUND_TAMPER` | DRU/PRO/netclass/netclass-pattern relaxation, writable/in-workspace oracle, exclusion inflation, illegal waiver, or `--generate-oracle` under `PCB_AGENT_MODE=1` |
| `6` | `EXTERNAL_CONFIRMATION` | 4L VIPPO manual quote (`fee_usd=null`), unapproved/unevidenced CPL 3D rotation, or live JLCDFM/stock re-check |

*(Under `--claude-hook`, any non-zero failure exits `2` for Claude Code `Stop`/`PostToolUse` hooks.)*

## Tier 1: Fast Inner Loop (`--tier fast|milestone|release`)

1. **Unified 13-Stage Gate (`scripts/verify.sh`)**:
   - **`sentinel_drc.py`**: Isolated snapshot + `${KIPRJMOD}` libs, `LC_ALL=C kicad-cli pcb drc --refill-zones --schematic-parity --severity-all`, $O(N)$ unary sentinels, KiCad 9/10 1-arg & 2-arg pad cross-check (rejects both-empty XML+PCB), `PARSER_SUSPECT`, and read-only external oracle checking `.kicad_pro` rules + `netclass_patterns` + `.kicad_dru`.
   - **Propagated Gates**: ERC (`excluded_errors`/`excluded_warnings`), `check_complete.py`, `check_weird.py` (preserves native blocking `rc=1`), `placement_dfm_gate.py`, `emc_si_gate.py` (`--run-emc` / `--emc-spec`, auto-enabled on `--tier release`), `fab_geometry_gate.py`, `jlc_order_gate.py` (forwards `--tier release`), `kicadiff`, `spice_mc_gate.py`, `pdn_sim_gate.py` (`--pdn-spec`), `em_eye_gate.py` (`--eye-spec`), and `thermal_3d_fem.py` (`--thermal-3d-spec`).
2. **Circuit & PDN SPICE Gates**:
   - `scripts/spice_mc_gate.py`: Directive sanitization (`UNSAFE_SPICE_DIRECTIVE`), mandatory $2^k$ extreme corners separated from stochastic MC yield denominator, `missing_vertices` + `--strict` (`k > 5` → `exit 4`).
   - `scripts/pdn_sim_gate.py`: Real `ngspice` multi-capacitor ESL/ESR AC impedance sweep ($Z_{\text{PDN}}(f) \le Z_{\text{target}}$) + load-step transient droop/overshoot gate (`PDN_Z_TARGET_EXCEEDED`, `PDN_LOAD_STEP_DROOP_EXCEEDED`, `PDN_LOAD_STEP_OVERSHOOT_EXCEEDED`).
3. **Strict Allowlist Quarantine Triage (`scripts/quarantine_review.py`)**:
   - Uses a strict heuristic-only allowlist (only approved heuristic/advisory IDs may ever be waived); prioritizes semantic `kind`/`code` over free-form DRU `rule` names, rejects catchall regexes (`^`, `.`, `.*`), and propagates upstream `4/5/6` statuses and `confirmations_required` without laundering.

## Tier 2–3: 3D FEM Thermal, High-Speed EM/Eye, Real-Gerber Audit & Human Signoff

1. **3D Orthotropic Thermal FEM (`scripts/thermal_3d_fem.py`)**: Real **Gmsh** 3D hex/tet meshing + **ElmerSolver** orthotropic $k_{xy}/k_z$ steady-state heat equation with thermal-via effective conductivity, compatible with `thermal_green2d.py` specs (`THERMAL_3D_SOURCE_OVER_TEMP`, `THERMAL_3D_BOARD_OVER_TEMP`) + optional PNG slice plots.
2. **High-Speed EM + Eye Diagram (`scripts/em_eye_gate.py`)**: `lineforge` RLGC/S-parameter solver (or Touchstone `.s4p`/`.s2p`) $\to$ **PyBERT** channel & eye-mask compliance (`EYE_HEIGHT_MASK_VIOLATION`, `EYE_WIDTH_MASK_VIOLATION`, `BER_ERROR_VIOLATION`, `NYQUIST_IL_VIOLATION`, `ZDIFF_TOLERANCE_VIOLATION`) + optional eye PNG plots.
3. **Manufacturing Package & Orderability (`scripts/jlc_order_gate.py`)**: Under `--tier release`, forbids inline ref lists (requires real `bom_csv` + `cpl_csv`), rejects unknown CPL sides (`exit 4`), and requires bound `cpl_rotation_evidence` matching `cpl_csv` SHA-256 (`exit 6` otherwise).
4. **Real-Gerber Geometry & Copper-Island Gate (`scripts/fab_geometry_gate.py`)**: `gerbonara` + `shapely` + `rtree` exact-polygon `Region` / `Arc` audit rejecting copper-less archives (`FAB_PACKAGE_NO_COPPER_LAYERS`, `exit 4`), `.gbrjob` vs X2 `L1..LN`, **real poured copper zones (`UNFILLED_ZONE_GERBER`)**, **floating outer-layer copper pour islands (`FLOATING_COPPER_POUR_ISLAND`, `exit 3`)**, `LPC`/`LPD` compositing, mask dams, silkscreen-on-mask, and round + `G85` slotted PTH annular rings.
5. **Mandatory JLCDFM + Human Signoff**: Upload verified Gerber ZIP + BOM + CPL to JLCDFM/fab CAM viewer, confirm live stock & 3D CPL rotations, and record human signoff before ordering.

## References
- [COMMANDS.md](references/COMMANDS.md): Verified CLI recipes for all v5 gates, PDN/3D-FEM/Eye schemas, 11-row JLCPCB matrix, and human fab checklist.
- [HOOKS_AND_CI.md](references/HOOKS_AND_CI.md): Project `.claude/settings.json` (`Stop` & `PostToolUse`), external read-only oracle setup, and Git index `pre-commit` / worktree CI patterns.

---
name: pcb-verify-sim
description: "Full-stack anti-reward-hacking KiCad 9/10 verification, real-copper physics simulation, and fab/MCAD harness (v6.0): fail-closed 17-stage verify.sh, kicad_drc_adapter.py (199/499 saturation & swap guard), sentinel_drc.py, em_geometry_ir.py (exact copper/Gerber IR), dc_ir_gate.py (multi-layer sheet/via FEM IR-drop), spice_mc_gate.py, pdn_sim_gate.py, thermal_3d_fem.py, em_eye_gate.py, strict-allowlist quarantine_review.py, jlc_order_gate.py, fab_geometry_gate.py, and stencil_gate.py (paste Area/Aspect/Web/Step-Stencil CAM)."
---

# PCB Full-Stack Verification, Multi-Physics Simulation & Fab Harness (v6.0 — Stages 5–6)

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

1. **Unified 17-Stage Gate (`scripts/verify.sh`)**:
   - **`kicad_drc_adapter.py` + `sentinel_drc.py`**: Shared KiCad 9/10 capability probe, 199/499 per-category DRC truncation detector (`DRC_ENUMERATION_POSSIBLY_TRUNCATED`), violation-type swap rejection, isolated snapshot + `${KIPRJMOD}` libs, $O(N)$ unary sentinels, `USER_DRU_PARSE_ERROR` vs KiCad #23339 separation, KiCad 9/10 pad cross-check, `PARSER_SUSPECT`, and read-only external oracle checking `.kicad_pro` DRC/ERC rules + `netclass_patterns` + `.kicad_dru`.
   - **Propagated Gates**: ERC (`excluded_errors`/`excluded_warnings`), `check_complete.py`, `check_weird.py`, `placement_dfm_gate.py`, `emc_si_gate.py` (`--run-emc` / `--emc-spec`), `fab_geometry_gate.py`, `jlc_order_gate.py`, `kicadiff`, `spice_mc_gate.py`, `pdn_sim_gate.py` (`--pdn-spec`), `em_eye_gate.py` (`--eye-spec`), `thermal_3d_fem.py` (`--thermal-3d-spec`), plus v6.0 optional gates: `return_path_gate.py` (`--return-path-spec`), `dc_ir_gate.py` (`--dc-ir-spec`), `stencil_gate.py` (`--stencil-thickness-mm` / `--stencil-spec`), and `mcad_fit_gate.py` (`--mcad-enclosure` / `--mcad-board-step` / `--mcad-spec`).
2. **Real-Copper IR, DC IR-Drop & Circuit/PDN SPICE Gates**:
   - `scripts/em_geometry_ir.py`: Canonical real-copper multi-layer polygon, connected-component, via-span, stackup, and Gerber primitive IR shared across return-path and DC IR solvers.
   - `scripts/dc_ir_gate.py`: Real-copper multi-layer 2D FEM sheet resistance + hollow via-barrel DC IR-drop & current-density gate (`DC_IR_DROP_EXCEEDED`, `DC_IR_VIA_OVERCURRENT`, `DC_IR_OPEN_PATH`), verified against analytical sheet and barrel formulas (`< 2%` / `< 3%` error, KCL + power balance checked).
   - `scripts/spice_mc_gate.py`: Directive sanitization (`UNSAFE_SPICE_DIRECTIVE`), mandatory $2^k$ extreme corners separated from stochastic MC yield denominator, `missing_vertices` + `--strict` (`k > 5` → `exit 4`).
   - `scripts/pdn_sim_gate.py`: Real `ngspice` multi-capacitor ESL/ESR AC impedance sweep ($Z_{\text{PDN}}(f) \le Z_{\text{target}}$) with anti-resonance peak re-sweep + load-step transient droop/overshoot gate (`PDN_Z_TARGET_EXCEEDED`, `PDN_LOAD_STEP_DROOP_EXCEEDED`, `PDN_LOAD_STEP_OVERSHOOT_EXCEEDED`).
3. **Strict Allowlist Quarantine Triage (`scripts/quarantine_review.py`)**:
   - Uses a strict heuristic-only allowlist (only approved heuristic/advisory IDs may ever be waived; blocks all v4/v5/v6 hard rules including return-path, DC IR, stencil, MCAD, and DRC truncation); prioritizes semantic `kind`/`code` over free-form DRU `rule` names, rejects catchall regexes (`^`, `.`, `.*`), and propagates upstream `4/5/6` statuses and `confirmations_required` without laundering.

## Tier 2–3: 3D FEM Thermal, High-Speed EM/Eye, Real-Gerber & Stencil CAM Audit & Human Signoff

1. **3D Orthotropic Thermal FEM (`scripts/thermal_3d_fem.py`)**: Real **Gmsh** 3D hex/tet meshing + **ElmerSolver** orthotropic $k_{xy}/k_z$ steady-state heat equation with thermal-via effective conductivity, checking package & board temperatures + energy balance (`THERMAL_3D_SOURCE_OVER_TEMP`, `THERMAL_3D_BOARD_OVER_TEMP`) + optional PNG slice plots.
2. **High-Speed EM + Eye Diagram (`scripts/em_eye_gate.py`)**: `lineforge` RLGC/S-parameter solver (or Touchstone `.s4p`/`.s2p`) $\to$ **PyBERT** (or automatic sub-100 Mbps causal LTI) channel & eye-mask compliance (`EYE_HEIGHT_MASK_VIOLATION`, `EYE_WIDTH_MASK_VIOLATION`, `BER_ERROR_VIOLATION`, `NYQUIST_IL_VIOLATION`, `ZDIFF_TOLERANCE_VIOLATION`) + optional eye PNG plots.
3. **Manufacturing Package & Orderability (`scripts/jlc_order_gate.py`)**: Under `--tier release`, forbids inline ref lists (requires real `bom_csv` + `cpl_csv`), rejects unknown CPL sides (`exit 4`), and requires bound `cpl_rotation_evidence` matching `cpl_csv` SHA-256 (`exit 6` otherwise).
4. **Real-Gerber Geometry & Paste Stencil CAM Gates (`scripts/fab_geometry_gate.py` + `scripts/stencil_gate.py`)**: `gerbonara` + `shapely` + `rtree` exact Gerber primitive expansion (flashes with interior holes, obrounds, polygons, arcs; fails closed on `UNCONVERTED_GERBER_PRIMITIVES`), rejecting copper-less archives (`FAB_PACKAGE_NO_COPPER_LAYERS`, `exit 4`), `.gbrjob` vs X2 `L1..LN`, **real poured copper zones (`UNFILLED_ZONE_GERBER`)**, **floating outer-layer copper pour islands (`FLOATING_COPPER_POUR_ISLAND`, `exit 3`)**, `LPC`/`LPD` compositing, mask dams, silkscreen-on-mask, round + `G85` slotted PTH annular rings, and exact paste stencil Area Ratio (`>= 0.66`), Aspect Ratio (`>= 1.5`), aperture-to-aperture web (`>= 0.12 mm`), and step-stencil region keepouts (`STENCIL_AREA_RATIO_LOW`, `STENCIL_ASPECT_RATIO_LOW`, `STENCIL_WEB_TOO_NARROW`, `STENCIL_STEP_KEEPOUT_VIOLATION`).
5. **Mandatory JLCDFM + Human Signoff**: Upload verified Gerber ZIP + BOM + CPL to JLCDFM/fab CAM viewer, confirm live stock & 3D CPL rotations, and record human signoff before ordering.

## References
- [COMMANDS.md](references/COMMANDS.md): Verified CLI recipes for all v5 gates, PDN/3D-FEM/Eye schemas, 11-row JLCPCB matrix, and human fab checklist.
- [HOOKS_AND_CI.md](references/HOOKS_AND_CI.md): Project `.claude/settings.json` (`Stop` & `PostToolUse`), external read-only oracle setup, and Git index `pre-commit` / worktree CI patterns.

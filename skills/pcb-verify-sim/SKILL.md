---
name: pcb-verify-sim
description: "Anti-reward-hacking KiCad 9/10 PCB verification, simulation, and fab orderability harness (v4): fail-closed verify.sh (modes modify/new-sealed/new-audit, tiers fast/milestone/release, exit codes 0/1/3/4/5/6), sentinel_drc.py (KiCad 9/10 1-arg & 2-arg pad cross-check, O(N) DRU sentinel, PARSER_SUSPECT guard, oracle tamper check), mandatory-corner spice_mc_gate.py, synchronized quarantine_review.py, strict jlc_order_gate.py, gerbonara zone-fill/LPC fab_geometry_gate.py, and JLCDFM human signoff."
---

# PCB Verification, Simulation & Fab Orderability Harness (v4 — Stages 5–6)

## RUN CONTRACT v4
- **3 Verification Modes (`--mode modify|new-sealed|new-audit`)**:
  - `new-audit` (default on 0→1 without oracle): runs full sentinel DRC, `--schematic-parity`, XML-vs-PCB pad cross-check, ERC, DFM, and Gerber checks without deadlocking under `PCB_AGENT_MODE=1`; reports `local_checks_passed` separately from `oracle_verified: false` and `release_ready: false`.
  - `modify` / `new-sealed`: requires out-of-workspace read-only `PCB_ORACLE_DIR` (`exit 5` if missing or tampered).
- **Never Mutate Design Files to Appease a Checker**: If a gate reports `PARSER_SUSPECT` (`exit 4`) or `>=95%` identical format mismatches while native KiCad passes, do NOT rewrite PCB syntax or hide labels/models — time-box diagnosis to 3 min and log `TOOL_DEFECT_SUSPECTED`.
- **Refill & Save Before Fab Export**: `fab_geometry_gate.py` inspects real Gerber `Region` polygons and blocks unfilled zones (`UNFILLED_ZONE_GERBER`, `exit 3`).

## Unified Semantic Exit Codes (Precedence: `5 > 1 > 4 > 3 > 6 > 0`)

Unknown non-zero child exit codes AND unknown/missing stage JSON `status` values ALWAYS escalate to `4 (VALIDATION_INCOMPLETE)` — never `0`:

| Exit Code | Status | Action |
|---|---|---|
| `0` | `PASS` | Executed gates passed *(inspect `local_checks_passed` vs `release_ready`)* |
| `1` | `TOOL_MISSING_FAIL_CLOSED` | Required binary/package missing — **STOP**, never report green |
| `3` | `DESIGN_VIOLATION` | Real ERC/DRC/parity/pin-function/DFM/VIPPO/unfilled-zone-Gerber/SPICE-corner/orderability defect |
| `4` | `VALIDATION_INCOMPLETE` | Parse/timeout/unknown rc, missing SCH, failed/empty XML, `PARSER_SUSPECT`, sentinel miss (#23339), or unresolved quarantine |
| `5` | `UNSOUND_TAMPER` | DRU/PRO/netclass rule relaxation, exclusion inflation, illegal waiver, or `--generate-oracle` under `PCB_AGENT_MODE=1` |
| `6` | `EXTERNAL_CONFIRMATION` | 4L VIPPO manual quote (`fee_usd=null`), unapproved CPL 3D rotation, or live JLCDFM/stock re-check |

*(Under `--claude-hook`, any non-zero failure exits `2` for Claude Code `Stop`/`PostToolUse` hooks.)*

## Tier 1: Fast Inner Loop (`--tier fast|milestone|release`)

1. **Unified Gate (`scripts/verify.sh`)**:
   - **`sentinel_drc.py`**: Copies project + nested `.kicad_sch` + `${KIPRJMOD}` local library dirs into isolated temp, runs `LC_ALL=C kicad10-cli pcb drc --refill-zones --schematic-parity --severity-all` (180 s timeout), injects $O(N)$ unary sentinels, parses **both** KiCad 8/9 2-arg `(net id "NAME")` and KiCad 10 1-arg `(net "NAME")` pads, fails closed on XML export failure (`exit 4`), checks `PARSER_SUSPECT`, and verifies `.kicad_pro` rules + `net_settings.classes` + `.kicad_dru` (`min`/`max`/`condition`/`layer`/order/SHA-256) against external read-only `PCB_ORACLE_DIR`.
   - **Propagated Gates**: ERC (auto-cleans `.kicad_prl`), `check_complete.py`, `check_weird.py` (exact rc + counters), `placement_dfm_gate.py` (`--sides`/`--allow-vippo`/`--allowed-overhang-refs`), `fab_geometry_gate.py` (`--copper-oz`/`--mask-color`/`--pcb`), `jlc_order_gate.py`, `kicadiff`, and `spice_mc_gate.py`.
2. **Impedance & Mandatory-Corner SPICE Monte Carlo**:
   - `lineforge solve --method analytical --output json` for fast $Z_0$/$Z_{\text{diff}}$ sweeps.
   - `scripts/spice_mc_gate.py`: `include_corners` defaults to **`true`**; ANY failing $2^k$ extreme opposite-direction corner exits **`3`** regardless of MC average yield, alongside run-level simultaneous **`joint_yield`**.
3. **Synchronized Quarantine Triage (`scripts/quarantine_review.py`)**:
   - Fail-closed on malformed schemas and unresolved `quarantined[]` (`exit 4`); blocks waiving EVERY real tamper/safety/fab rule ID (`dru_*`, `pro_*`, `oracle_*`, `unfilled_zone_gerber`, `footprint_pin_mismatch`, `undeclared_vippo_on_smd_pad`, etc. → `exit 5`).

## Tier 2–3: Heavy Sim, Real-Gerber Audit & Mandatory Human Signoff

1. **Heavy Batch**: `gerber2ems` (`openEMS`) $\to$ `PyBERT` COM/eye gate; `pcb-thermal` (`Gmsh` + `ElmerFEM`).
2. **Manufacturing Package**: Refill & save zones $\to$ `kce fab package --preset jlcpcb --require-lcsc --output-dir fab/`.
3. **Orderability Gate (`scripts/jlc_order_gate.py`)**: Rejects empty `{}` / missing fields (`exit 4`), enforces the 11-row Economic matrix & 2026-10-22 `Decimal` fees (X-ray `501+` = `$0.25`), checks duplicate Refs & CPL coords/sides, defaults `cpl_rotation_approved` to `false` (`exit 6`), and flags 4L VIPPO as `fee_usd=null` (`exit 6`).
4. **Real-Gerber Gate (`scripts/fab_geometry_gate.py`)**: `gerbonara` + `shapely` + `rtree` audit for `.gbrjob` vs X2 `L1..LN`, **real poured copper zones (`UNFILLED_ZONE_GERBER`)**, `LPC`/`LPD` clear polarity compositing, solder-mask dam (`0.10/0.13/0.20 mm`), silkscreen-on-mask, and Excellon PTH annular rings (`0.18/0.13 mm`).
5. **Mandatory JLCDFM + Human Signoff**: Upload verified Gerber ZIP + BOM + CPL to JLCDFM/fab CAM viewer, confirm live stock & 3D CPL rotations, and record human signoff before ordering.

## References
- [COMMANDS.md](references/COMMANDS.md): Verified CLI recipes for all v4 gates, 11-row JLCPCB matrix, and human fab checklist.
- [HOOKS_AND_CI.md](references/HOOKS_AND_CI.md): Project `.claude/settings.json` (`Stop` & `PostToolUse`), external read-only oracle setup, and Git index `pre-commit` / worktree CI patterns.

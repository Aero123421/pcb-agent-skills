---
name: pcb-verify-sim
description: "Anti-reward-hacking PCB verification, simulation, and JLCPCB orderability harness: unified fail-closed verify.sh gate (exit codes 0/1/3/4/5/6), sentinel_drc.py (O(N) unary KiCad #23339 DRU sentinel, schematic-parity + XML pad cross-check, out-of-workspace read-only oracle), spice_mc_gate.py (2^k opposite corners + joint yield), quarantine_review.py, jlc_order_gate.py (11-row Economic matrix, Decimal fees, BOM==CPL), fab_geometry_gate.py (gerbonara real-Gerber X2/dam/silk), heavy EM/thermal batch, and JLCDFM + human fab signoff."
---

# PCB Verification, Simulation & Fab Orderability Harness (0->1 Stages 5-6)

Never trust an unverified "0 DRC errors" claim. Enforce fail-closed verification across schematic parity, custom DRU execution, out-of-workspace rule oracles, opposite-corner SPICE Monte Carlo yield, real Gerber geometry, and JLCPCB orderability before release.

## Unified Semantic Exit Codes (Strict Precedence)

Every gate script emits pure JSON to stdout. `verify.sh` enforces strict precedence `5 > 1 > 4 > 3 > 6 > 0` and maps **any** unknown non-zero child exit code (`2`, `124`, `127`, `137`, etc.) to `4` — never `0`:

| Exit Code | Status | Required Agent Action |
|---|---|---|
| `0` | `PASS` | All executed stages passed; DRU sentinel fired; parity & oracle intact |
| `1` | `TOOL_MISSING_FAIL_CLOSED` | Required tool missing — **STOP**, never silently skip and claim green |
| `3` | `DESIGN_VIOLATION` | Real ERC/DRC/parity/placement/SPICE/Gerber/orderability defect — fix the design |
| `4` | `VALIDATION_INCOMPLETE` | Parse error, timeout, missing SCH, DRU sentinel failed (KiCad #23339), or unresolved quarantine |
| `5` | `UNSOUND_TAMPER` | DRU/PRO rule relaxed (`min`/`max`/condition/layer/order), exclusions inflated, or hard-rule waiver attempted — **HALT & RESTORE** |
| `6` | `EXTERNAL_CONFIRMATION` | Manual fab quote (e.g., 4L VIPPO), live JLCDFM/stock re-check, or CPL 3D rotation signoff required |

*(Under `--claude-hook`, `verify.sh` maps any non-zero failure to exit `2` with stderr feedback for Claude Code `Stop`/`PostToolUse` hooks.)*

## Tier 1: Fast Inner Loop (< 60s — Run After Every Meaningful Edit)

1. **Unified Verification Gate (`scripts/verify.sh`)**:
   - **`sentinel_drc.py`**: Copies the full project snapshot (`.kicad_pcb`, `.kicad_pro`, `.kicad_dru`, all `.kicad_sch`, lib tables, local libs), runs `LC_ALL=C kicad10-cli pcb drc --format json --refill-zones --schematic-parity --severity-all` (180 s timeout), injects strictly **$O(N)$ unary** sentinels (`track_width`, `via_diameter`, `hole_size`, `text_height` `(min 999mm)` — NEVER `(constraint clearance (min 999mm))`!), fails closed (`exit 4`) on missing SCH or silent parity skip, cross-checks XML netlist vs physical PCB pads, and audits DRU SHA-256 + `min`/`max` + `(condition ...)` + `(layer ...)` + rule order + `.kicad_pro` floors against out-of-workspace read-only `PCB_ORACLE_DIR`.
   - **ERC + Completeness + Hygiene + Diff**: `kicad10-cli sch erc` (auto-cleans `.kicad_prl`), `check_complete.py`, `check_weird.py`, `placement_dfm_gate.py`, and `kicadiff check`.
2. **Impedance & Opposite-Corner SPICE Monte Carlo**:
   - `lineforge solve --method analytical --output json` for rapid $Z_0$/$Z_{\text{diff}}$ sweeps (reserve `--method cgp` for signoff).
   - `scripts/spice_mc_gate.py --input <spec.sim.json>`: Runs seeded `ngspice` Monte Carlo PLUS full $2^k$ Cartesian opposite-direction corners ($k \le 5$) and enforces run-level simultaneous **`joint_yield`** across all assertions.
   - `kicad-happy pcb/emc/thermal/spice` for fast parasitic/PDN/EMC screening.
3. **Fail-Closed False-Positive Quarantine (`scripts/quarantine_review.py`)**:
   - Splits raw `pcb-inspector` / `kicad-happy` / LLM findings into `confirmed[]`, `false_positive[]`, and `quarantined[]`.
   - Rejects malformed/null/typo schemas (`exit 4`), fails closed (`exit 4`) on unresolved `quarantined[]`, requires explicit non-wildcard `target_pattern` + `reason` + `evidence`, and blocks waiving hard safety/oracle/parity/pin-mismatch/VIPPO rules (`exit 5`).
4. **Visual Inspection**: `pcb-inspector analyze` / `vision` / `check` for 2D/3D visual sanity checks.

## Tier 2: Heavy Outer Batch (Pre-Release)

- **Full-Wave EM & Eye/COM**: `gerber2ems` (`openEMS`) $\to$ S-parameters $\to$ `PyBERT` COM/eye gate.
- **3D Thermal FEM**: `pcb-thermal` (`Gmsh` + `ElmerFEM`) validating 2D Green's function hotspots under real pours and via arrays.

## Tier 3: Fab Package, JLCPCB Orderability & Mandatory Human Signoff

1. **Export Manufacturing Package**: `kce fab package --preset jlcpcb --require-lcsc --rotation-fix` (or `kicad10-cli` Gerbers + Excellon drill + `.gbrjob` + BOM + CPL).
2. **JLCPCB Orderability & Fee Gate (`scripts/jlc_order_gate.py`)**:
   - Strictly enforces the **11-row Economic PCBA matrix** (row-wise exact match — NEVER Cartesian product!), exact 2026-10-22 `Decimal` fees (Economic `\$9.71` + `\$3.07`/Extended vs Standard `\$33.77`/`\$67.54` + `\$1.53`/all + handling floor $H = \max(0, E_{\text{comp}} + 14.93 - S_{\text{before}})$, X-ray tiers, `>650 cm^2`), `BOM == CPL == populated` Ref-set equality, CPL rotation signoff, and flags 4L VIPPO as `fee_usd=null, quote_required=true` (`exit 6`).
3. **Real-Gerber Geometry Gate (`scripts/fab_geometry_gate.py`)**:
   - Uses `gerbonara` + `shapely` + `rtree` directly on the exported Gerber ZIP to verify `.gbrjob` `LayerNumber`/`L1..LN` vs Gerber X2 `%TF.FileFunction`, real remaining solder-mask dam width (`>= 0.10 mm` 1 oz green/red/blue/purple/yellow, `>= 0.13 mm` 1 oz black/white/matte, `>= 0.20 mm` 2 oz), zero silkscreen-on-mask-opening, and silkscreen `>= 1.00 mm` height / `>= 0.15 mm` stroke.
4. **Mandatory JLCDFM + Human Signoff Gate**: Upload the verified Gerber ZIP + BOM + CPL to **JLCDFM** / fab CAM viewer, confirm live part stock/tier, inspect 3D assembly rotations, and record human signoff before ordering.

## References

- [COMMANDS.md](references/COMMANDS.md): Exact CLI recipes for `sentinel_drc.py`, `verify.sh`, `jlc_order_gate.py`, `fab_geometry_gate.py`, `spice_mc_gate.py`, `quarantine_review.py`, `lineforge`, `kicad-happy`, `pcb-inspector`, `gerber2ems`/`PyBERT`, `pcb-thermal`, and the JLCDFM human signoff checklist.
- [HOOKS_AND_CI.md](references/HOOKS_AND_CI.md): Project-level `.claude/settings.json` (`Stop` & `PostToolUse` hooks — exit `2`), read-only `PCB_ORACLE_DIR` setup, Codex/`agy` CLI usage, and Git `pre-commit` / worktree CI patterns.

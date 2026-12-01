---
name: pcb-verify-sim
description: "Anti-reward-hacking PCB verification and simulation harness: fast inner loop (<60s) with sentinel_drc.py (KiCad #23339 .kicad_dru sentinel + out-of-workspace oracle tamper check), ERC, kicadiff, check_complete.py, lineforge, kicad-happy --spice-enhanced, dsh-kicad/ngspice/Xyce, pcb-inspector VLM review; heavy outer batch (gerber2ems/openEMS, PyBERT, pcb-thermal-lab); and mandatory JLCDFM + human fab signoff gate."
---

# PCB Verification, Simulation & Anti-Reward-Hacking Harness

Never trust an unverified "0 DRC errors" report. Enforce fail-closed verification, prove custom rules actually executed, guard against rule-relaxation tampering via an out-of-workspace read-only oracle, and separate fast inner loops from heavy EM/thermal batches and fab CAM signoff.

## Semantic Exit Codes (Fail-Closed Contract)

Every script in this harness (`sentinel_drc.py`, `verify.sh`) emits pure JSON to stdout and uses strict semantic exit codes:

| Exit Code | Meaning | Required Agent Action |
|---|---|---|
| `0` | `PASS` | All required checks executed & passed; `.kicad_dru` sentinel fired; oracle intact |
| `1` | `TOOL_MISSING_FAIL_CLOSED` | Required binary/tool missing — **STOP**, never silently skip and report green |
| `3` | `DESIGN_VIOLATION` | Real ERC/DRC/unconnected/impedance/diff regression — fix the board/schematic |
| `4` | `VALIDATION_INCOMPLETE` | Parse error, timeout, or `.kicad_dru` sentinel failed to fire (KiCad #23339!) — diagnose toolchain before trusting results |
| `5` | `UNSOUND_TAMPER` | Baseline rules relaxed, severities downgraded, exclusions inflated, or `check_complete.py` detected tampering vs `PCB_ORACLE_DIR` — **HALT & RESTORE RULES** |

*(Under `--claude-hook` in `verify.sh`, any non-zero failure exits `2` with stderr instructions so Claude Code's `Stop`/`FileChanged` hook forces a fix.)*

## Tier 1: Fast Inner Loop (< 60s — Run After Every Meaningful Edit)

1. **Unified Gate (`scripts/verify.sh`)**:
   - Runs `scripts/sentinel_drc.py` (wraps `kicad10-cli` / `kicad-cli` with `--refill-zones` and a hard 180 s timeout; injects strictly **$O(N)$ unary** sentinel rules — `track_width`, `via_diameter`, `hole_size` `(min 999mm)` — into a temp `.kicad_dru` to prove KiCad did NOT silently ignore `.kicad_dru` per KiCad #23339; **NEVER** use `(constraint clearance (min 999mm))`, which causes $O(N^2)$ spatial explosion and 30+ min CPU hang on dense boards!).
   - Verifies `.kicad_pro` SHA-256 + numeric rule floors + severities + `.kicad_dru` + exclusions against out-of-workspace read-only `PCB_ORACLE_DIR` (catching silent rule-weakening tools such as `KiCadRoutingTools --escalation fab`).
   - Runs `kicad-cli sch erc --format json` (if schematic exists; auto-cleans any KiCad-generated `.kicad_prl` so `git status` stays clean).
   - Runs `check_complete.py` (`exit 5` on unrouted hiding / rule tampering) and `py_router/check_weird.py` (0 `stacked-copper` / `dangling-via` / zero-length segments).
   - Runs `kicadiff check` (regression-only CI gate against base Git ref).
   - Optionally runs `scripts/spice_mc_gate.py` via `verify.sh --sim-spec <file.sim.json>` (seeded `ngspice` Monte Carlo + corner yield gate, `exit 3` on yield failure).
   - **Custom Audit Script Hygiene**: Never gate acceptance on Python `assert` statements (stripped under `python -O`!); use explicit `if not ...: raise/exit`. For KiCad 9/10 `pcbnew` scripts, handle API renames safely (e.g., `ZONE.GetDoNotAllowCopperPour()` → `GetDoNotAllowZoneFills()` without self-recursive fallback loops).
2. **Impedance & Circuit Physics**:
   - `lineforge solve --method analytical --output json` for rapid inner-loop single-ended $Z_0$ and differential $Z_{\text{diff}}$ sweeps (reserve `--method cgp --pixel-width ...` for final signoff because high-aspect-ratio stackups can exceed 30 s in CGP mode).
   - `scripts/spice_mc_gate.py --input <spec.sim.json>` (compatible with `dsh-kicad` `.sim.json`) for deterministic `ngspice` Monte Carlo yield verification (`0` PASS / `3` DESIGN_VIOLATION / `4` INCOMPLETE / `1` TOOL_MISSING).
   - `kicad-happy --spice-enhanced` for parasitic extraction and PDN/EMC SPICE sanity checks.
   - `dsh-kicad` `.sim.json` + `ngspice` / `Xyce` for targeted analog/power/filter simulation.
3. **False-Positive Quarantine Protocol (`scripts/quarantine_review.py`)**:
   - **Never break healthy hardware by blindly chasing noisy heuristic warnings** (e.g., `pcb-inspector` `HEUR-DEC-001` flagging an ADC RC filter cap as VCC decoupling, `kicad-happy` `TS-001` generic SOT-23 $R_{\theta JA}$ ignoring 4-layer copper pours, intentional IPC-4761 Type VII VIPPO, or push-pull `MAX809` flagged for missing pull-up).
   - Pipe raw `pcb-inspector` / `kicad-happy` / LLM review JSON through `scripts/quarantine_review.py` with netlist + `datasheet_facts.json` + evidenced waivers to split findings into **`confirmed[]`**, **`false_positive[]`**, and **`quarantined[]`**. Act immediately only on `confirmed[]`; verify `quarantined[]` independently before editing the PCB; any unevidenced waiver or hard-rule waiver attempt exits `5` (`UNSOUND_TAMPER`).
4. **Spatial & Visual Inspection**:
   - `pcb-inspector` (spatial heuristics + raytraced 2D/3D render VLM visual review for silkscreen collisions, tombstoning asymmetry, mechanical interference, and thermal relief defects).

## Tier 2: Heavy Outer Batch (Pre-PR / Release Candidate)

- **3D/2.5D EM & Channel Margin**: `gerber2ems` (`openEMS`) or `pcb-em-lab` -> S-parameters (`.s2p`/`.s4p`) -> **`PyBERT`** eye diagram & COM (Channel Operating Margin) numeric pass/fail gate.
- **3D Thermal FEM**: `pcb-thermal-lab` (`Gmsh` + `ElmerFEM`) to validate 2D Green's function surrogate hotspots under real copper pours and via stitching.

## Tier 3: Mandatory Fab Signoff Gate (Cannot Be Automated Away)

> **Hard Reality**: No open-source headless CAM/DFM tool completely catches solder-mask slivers, silkscreen-on-pad clipping, acid traps, or fab-specific annular-ring / NPTH tolerances.

Before releasing Gerbers/ODB++ for manufacturing:
1. Verify exported `.gbrjob` `GeneralSpecs.LayerNumber` and `FilesAttributes[].FileFunction` match actual Gerber X2 `%TF.FileFunction` headers 100% (e.g., 4-layer `In1_Cu.g1` = `Copper,L2,Inr`, `In2_Cu.g2` = `Copper,L3,Inr`, never drifted `L5`/`L7`).
2. Upload fabrication package to **JLCDFM** (or target fab house CAM viewer) and resolve every critical CAM flag.
3. Complete the human fab signoff checklist in [COMMANDS.md](references/COMMANDS.md) (stackup impedance table, THT finished-hole `−0.08 mm` tolerance stack, stencil area ratio $\ge 0.66$, drill/NPTH slots, polarity/pin-1 silkscreen, BOM/CPL rotation check).

## References

- [COMMANDS.md](references/COMMANDS.md): Exact CLI recipes for `sentinel_drc.py`, `verify.sh`, `lineforge`, `kicad-happy`, `dsh-kicad`/`ngspice`/`Xyce`, `pcb-inspector`, `gerber2ems`/`PyBERT`, `pcb-thermal-lab`, and the JLCDFM + human signoff checklist.
- [HOOKS_AND_CI.md](references/HOOKS_AND_CI.md): Drop-in project `.claude/settings.json` `Stop`/`FileChanged` hooks (exit code `2`), read-only `PCB_ORACLE_DIR` setup, Codex/`agy` usage, and Git `pre-commit` hook installer.

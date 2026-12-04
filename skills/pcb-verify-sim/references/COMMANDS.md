# Verification, Multi-Physics Simulation, Orderability & Fab Signoff Reference (v6.1)

## 1. Anti-Reward-Hacking Unified 17-Stage Gate (`scripts/verify.sh`)

### 0→1 New Design (`new-audit` + `--tier milestone` — 0→1 Completion Contract)
A 0→1 design without a pre-existing external oracle completes at `--mode new-audit --tier milestone` (`exit 0`, `local_checks_passed=true`, `release_ready=false` until a human or CI seals an external read-only oracle). Autonomous agents must **never** call `--generate-oracle` (`PCB_AGENT_MODE=1` blocks it with `exit 5`).

```bash
~/.agents/skills/pcb-verify-sim/scripts/verify.sh \
  --project-dir . \
  --mode new-audit \
  --tier milestone \
  --sides single \
  --copper-oz 1.0 \
  --mask-color green \
  --parts-lock parts.lock.json \
  --placement-dfm \
  --emc-spec verify/emc_spec.json \
  --dc-ir-spec verify/dc_ir_spec.json \
  --return-path-spec verify/return_path_spec.json \
  --jlc-order fab/jlc_order_spec.json \
  --fab-gerber fab/board-jlcpcb-gerbers.zip \
  --stencil-thickness-mm 0.12 \
  --mcad-enclosure mcad/enclosure.step \
  --sim-spec sim/startup_timing.sim.json \
  --pdn-spec sim/pdn_spec.json \
  --eye-spec sim/eye_spec.json \
  --thermal-3d-spec sim/thermal_spec.json \
  --out verify/verify_report.json
```

### Existing Board / Human-CI Release Signoff (`modify` / `new-sealed` + `--tier release`)
Under `--tier release`, ALL mandatory release gates (`sentinel_drc`, `schematic_erc`, `check_weird`, `placement_dfm`, `emc_si` with `--emc-spec` unless `--allow-no-emc-spec`, `--jlc-order`, `--fab-gerber`) AND a verified external read-only oracle MUST pass — omitting `--emc-spec` (without `--allow-no-emc-spec`) or any mandatory release gate escalates to `exit 4 (VALIDATION_INCOMPLETE)` and `release_ready=false`.

```bash
# HUMAN / CI ONLY (never run --generate-oracle from an autonomous agent!):
ORACLE_DIR="$HOME/.local/state/my-board-oracle"
mkdir -p "$ORACLE_DIR"
PY="${PCB_TOOLS_PYTHON:-$(command -v pcb-python || command -v python3)}"
"$PY" ~/.agents/skills/pcb-verify-sim/scripts/sentinel_drc.py \
  --pcb board.kicad_pcb \
  --generate-oracle "$ORACLE_DIR/drc_oracle.json"
chmod 444 "$ORACLE_DIR/drc_oracle.json" && chmod 555 "$ORACLE_DIR"

PCB_ORACLE_DIR="$ORACLE_DIR" \
  ~/.agents/skills/pcb-verify-sim/scripts/verify.sh \
  --project-dir . \
  --mode modify \
  --tier release \
  --emc-spec verify/emc_spec.json \
  --dc-ir-spec verify/dc_ir_spec.json \
  --return-path-spec verify/return_path_spec.json \
  --jlc-order fab/jlc_order_spec.json \
  --fab-gerber fab/board-jlcpcb-gerbers.zip \
  --stencil-thickness-mm 0.12 \
  --mcad-enclosure mcad/enclosure.step \
  --base-ref main \
  --out verify/release_report.json
```

### Run Standalone v6.1 Gate Self-Tests
```bash
PY="${PCB_TOOLS_PYTHON:-$(command -v pcb-python || command -v python3)}"
"$PY" ~/.agents/skills/pcb-verify-sim/scripts/sentinel_drc.py --self-test
"$PY" ~/.agents/skills/pcb-verify-sim/scripts/dc_ir_gate.py --self-test
"$PY" ~/.agents/skills/pcb-verify-sim/scripts/spice_mc_gate.py --self-test
"$PY" ~/.agents/skills/pcb-verify-sim/scripts/pdn_sim_gate.py --self-test
"$PY" ~/.agents/skills/pcb-verify-sim/scripts/thermal_3d_fem.py --self-test
"$PY" ~/.agents/skills/pcb-verify-sim/scripts/em_eye_gate.py --self-test
"$PY" ~/.agents/skills/pcb-verify-sim/scripts/stencil_gate.py --self-test
"$PY" ~/.agents/skills/pcb-verify-sim/scripts/quarantine_review.py --self-test
"$PY" ~/.agents/skills/pcb-verify-sim/scripts/jlc_order_gate.py --self-test
"$PY" ~/.agents/skills/pcb-verify-sim/scripts/fab_geometry_gate.py --self-test
bash ~/.agents/skills/pcb-verify-sim/scripts/verify.sh --self-test
```

## 2. Multi-Physics Simulation Gates (PDN, 3D Thermal FEM, High-Speed EM + Eye)

```bash
PY="${PCB_TOOLS_PYTHON:-$(command -v pcb-python || command -v python3)}"

# 1. ngspice PDN AC Impedance (Z(f) <= Z_target) & Load-Step Transient Droop Gate
"$PY" ~/.agents/skills/pcb-verify-sim/scripts/pdn_sim_gate.py \
  --spec sim/pdn_spec.json \
  --plot verify/pdn_response.png

# 2. 3D Orthotropic PCB Thermal FEM Gate (Gmsh + ElmerSolver, compatible with thermal_green2d.py spec!)
"$PY" ~/.agents/skills/pcb-verify-sim/scripts/thermal_3d_fem.py \
  --spec sim/thermal_spec.json \
  --strict-cooling \
  --plot verify/thermal_3d_slices.png

# 3. High-Speed EM (lineforge / Touchstone) + PyBERT Eye Diagram Mask Gate
"$PY" ~/.agents/skills/pcb-verify-sim/scripts/em_eye_gate.py \
  --spec sim/eye_spec.json \
  --plot verify/eye_diagram.png
```

## 3. Fast Inner Loop Physics & Quarantine Tools

```bash
WORK_TMP="$(mktemp -d)"
trap 'rm -rf "$WORK_TMP"' EXIT
PY="${PCB_TOOLS_PYTHON:-$(command -v pcb-python || command -v python3)}"
KICAD_CLI="${PCB_KICAD_CLI:-$(command -v kicad10-cli || command -v kicad-cli)}"

# Impedance solve (analytical fast; reserve --method cgp for final signoff)
lineforge solve --type microstrip --W 0.25mm --H 0.20mm --T 0.035mm --er 4.4 --method analytical --output json

# Mandatory-corner 2^k + ngspice Monte Carlo joint yield gate (--strict fails exit 4 if k > 5 prevents full 2^k enumeration)
"$PY" ~/.agents/skills/pcb-verify-sim/scripts/spice_mc_gate.py --input sim/startup_timing.sim.json --strict

# Export XML netlist + run kicad-happy analyzers -> quarantine triage
LC_ALL=C "$KICAD_CLI" sch export netlist --format kicadxml --output "$WORK_TMP/netlist.xml" board.kicad_sch
kicad-happy sch board.kicad_sch --output "$WORK_TMP/kh_sch.json"
kicad-happy pcb board.kicad_pcb --output "$WORK_TMP/kh_pcb.json"
kicad-happy emc --pcb "$WORK_TMP/kh_pcb.json" --output "$WORK_TMP/kh_emc.json"
kicad-happy thermal --schematic "$WORK_TMP/kh_sch.json" --pcb "$WORK_TMP/kh_pcb.json" --output "$WORK_TMP/kh_therm.json"

# Fail-closed multi-array false-positive quarantine triage
"$PY" ~/.agents/skills/pcb-verify-sim/scripts/quarantine_review.py \
  --input "$WORK_TMP/kh_emc.json" \
  --netlist "$WORK_TMP/netlist.xml" \
  --datasheet-facts docs/datasheet_cache/ic_datasheet.facts.json \
  --waivers docs/evidenced_waivers.json

# Visual & diff regression
pcb-inspector analyze board.kicad_pcb
kicadiff check main board.kicad_pcb
```

## 4. Fabrication Package, JLCPCB 11-Row Matrix & Real-Gerber Geometry Gate

### Export JLCPCB Package (After Refilling & Saving Zones!)
```bash
# Produces fab/<project>-jlcpcb-gerbers.zip, BOM CSV, and CPL CSV
kce fab package --preset jlcpcb --require-lcsc --output-dir fab/
```

### JLCPCB Official 11-Row Economic PCBA Matrix (Row-Wise Exact Match ONLY!)

| Row | Layers | Thickness | Allowed Mask Colors | Allowed Finishes | Qty Range |
|---:|---:|---:|---|---|---|
| 1 | 2L | `0.8 mm` | `green` | `HASL_leaded`, `HASL_lead_free` | `2..30` |
| 2 | 2L | `1.0 mm` | `green`, `black` | `HASL_leaded`, `HASL_lead_free` | `2..30` |
| 3 | 2L | `1.2 mm` | `green`, `black` | `HASL_leaded`, `HASL_lead_free` | `2..30` |
| 4 | 2L | `1.6 mm` | `green` | `HASL_leaded`, `HASL_lead_free`, `ENIG` | `2..50` |
| 5 | 2L | `1.6 mm` | `black` | `HASL_leaded`, `HASL_lead_free` | `2..50` |
| 6 | 2L | `1.6 mm` | `blue`, `purple` | `HASL_leaded`, `HASL_lead_free` | `5..30` |
| 7 | 2L | `1.6 mm` | `red`, `white` | `HASL_leaded` ONLY | `5..30` |
| 8 | 4L | `1.0 mm` | `green` | `HASL_leaded`, `HASL_lead_free` | `2..30` |
| 9 | 4L | `1.2 mm` | `green` | `HASL_leaded`, `HASL_lead_free` | `2..50` |
| 10 | 4L | `1.6 mm` | `green` | `HASL_leaded`, `HASL_lead_free`, `ENIG` | `2..50` |
| 11 | 6L | `1.6 mm` | `green` | `ENIG` ONLY | `2..30` |

### Run Orderability & Real-Gerber Zone-Fill / Geometry Gates
```bash
PY="${PCB_TOOLS_PYTHON:-$(command -v pcb-python || command -v python3)}"
"$PY" ~/.agents/skills/pcb-verify-sim/scripts/jlc_order_gate.py --input fab/jlc_order_spec.json --tier release
"$PY" ~/.agents/skills/pcb-verify-sim/scripts/fab_geometry_gate.py \
  --gerber fab/board-jlcpcb-gerbers.zip \
  --pcb board.kicad_pcb \
  --copper-oz 1.0 \
  --mask-color green
```

### Mandatory JLCDFM + Human Fab Signoff Checklist
- [ ] `fab_geometry_gate.py` passed (`.gbrjob` == X2 `L1..LN`, **0 `UNFILLED_ZONE_GERBER`**, exact polygon copper regions, mask dams `>= 0.10/0.13/0.20 mm`, 0 silk-on-mask, round + G85 slotted PTH annular rings `>= 0.18/0.13 mm`).
- [ ] `emc_si_gate.py` passed (0 ESD bypasses, 0 Kelvin/broadside overlaps, 0 diff-pair splits/skew, 0 missing stitch vias, 0 AVDD leakage).
- [ ] `jlc_order_gate.py --tier release` passed (11-row Economic/Standard eligibility, real `bom_csv` == `cpl_csv` == populated, 0 unknown CPL sides, 0 duplicates, live stock/tier re-checked, 4L VIPPO quote resolved if any).
- [ ] Uploaded Gerber ZIP + BOM + CPL to **JLCDFM** / fab CAM viewer with zero critical CAM flags.
- [ ] THT finished-hole `±0.08 mm` tolerance stack and stencil area ratio ($\ge 0.66$) verified.
- [ ] CPL component rotations and pin-1 / polarity markers visually confirmed in 3D assembly preview (`cpl_rotation_approved: true` with `cpl_rotation_evidence: {"reviewer": "...", "cpl_sha256": "<sha256>"}`).
- [ ] Human signoff recorded before submitting order.


## v7.1.0 Senior-EE Visual Signoff Pack (`pcbx inspect`)
```bash
# Generate schematic PNG, separate per-layer copper plots + magenta ratsnest overlay,
# standardized orthographic 3D top/bottom renders, and connector / worst-silk zoom crops:
pcbx inspect --project-dir . --out-dir verify/visual_pack --fail-on-opens
```
- [ ] Opened and inspected every PNG listed in `verify/visual_pack/visual_pack_manifest.json` against [VISUAL_SIGNOFF.md](VISUAL_SIGNOFF.md).
- [ ] Confirmed outward connector mouths, 3D model coverage, accurate board/port silkscreen, tight RefDes association, wide single-piece power pours, unbroken isolation moats, and 0 magenta ratsnest opens.

# Verification, Simulation, Orderability & Fab Signoff Reference

## 1. Anti-Reward-Hacking DRC Sentinel & Unified Gate

### Create a Trusted Read-Only Oracle Outside the Editable Workspace
```bash
ORACLE_DIR="$HOME/.pcb-oracles/my-board"
mkdir -p "$ORACLE_DIR"
pcb-python ~/.agents/skills/pcb-verify-sim/scripts/sentinel_drc.py \
  --pcb board.kicad_pcb \
  --generate-oracle "$ORACLE_DIR/drc_oracle.json"
chmod 444 "$ORACLE_DIR/drc_oracle.json"
chmod 555 "$ORACLE_DIR"
```

### Run Unified Cross-Harness Verification Gate (`scripts/verify.sh`)
```bash
export PCB_ORACLE_DIR="$HOME/.pcb-oracles/my-board"
~/.agents/skills/pcb-verify-sim/scripts/verify.sh \
  --project-dir . \
  --require-oracle \
  --check-weird \
  --placement-dfm \
  --jlc-order fab/jlc_order_spec.json \
  --fab-gerber fab/gerbers.zip \
  --base-ref main \
  --sim-spec sim/startup_timing.sim.json
```

### Run Standalone Gate Self-Tests
```bash
pcb-python ~/.agents/skills/pcb-verify-sim/scripts/sentinel_drc.py --self-test
pcb-python ~/.agents/skills/pcb-verify-sim/scripts/spice_mc_gate.py --self-test
pcb-python ~/.agents/skills/pcb-verify-sim/scripts/quarantine_review.py --self-test
pcb-python ~/.agents/skills/pcb-verify-sim/scripts/jlc_order_gate.py --self-test
pcb-python ~/.agents/skills/pcb-verify-sim/scripts/fab_geometry_gate.py --self-test
```

## 2. Fast Inner Loop Physics & Quarantine Tools (< 60s)

### Transmission-Line Impedance (`lineforge`)
```bash
lineforge solve stackup.yaml --method analytical --output json
# Final signoff only (CGP can exceed 30s on high-aspect-ratio stackups):
lineforge solve stackup.yaml --method cgp --pixel-width 0.01 --output json
```

### Opposite-Corner SPICE Monte Carlo (`scripts/spice_mc_gate.py`)
```bash
pcb-python ~/.agents/skills/pcb-verify-sim/scripts/spice_mc_gate.py --input sim/startup_timing.sim.json
```

### Fail-Closed False-Positive Quarantine (`scripts/quarantine_review.py`)
```bash
pcb-python ~/.agents/skills/pcb-verify-sim/scripts/quarantine_review.py \
  --input /tmp/pcb_inspector_analyze.json \
  --netlist /tmp/netlist.xml \
  --datasheet-facts docs/datasheet_cache/ic_datasheet.facts.json \
  --waivers docs/evidenced_waivers.json
```

### Parasitics, EMC, Thermal & Visual Inspection (`kicad-happy`, `pcb-inspector`, `kicadiff`)
```bash
kicad-happy pcb board.kicad_pcb --output /tmp/kicad_happy_pcb.json
kicad-happy emc board.kicad_pcb --output /tmp/kicad_happy_emc.json
kicad-happy thermal board.kicad_pcb --output /tmp/kicad_happy_thermal.json
kicad-happy spice board.kicad_sch --output /tmp/kicad_happy_spice.json

pcb-inspector analyze board.kicad_pcb
pcb-inspector vision board.kicad_pcb
kicadiff check main board.kicad_pcb
```

## 3. Heavy Outer Batch (Pre-Release)

```bash
# Full-wave EM -> PyBERT COM/eye gate
LC_ALL=C kicad10-cli pcb export gerbers --output /tmp/fab/ board.kicad_pcb
LC_ALL=C kicad10-cli pcb export drill --output /tmp/fab/ board.kicad_pcb
gerber2ems -a
pcb-python -m pybert --channel ems/results/S_parameters/diff_pair.s4p --com-min-db 3.0

# 3D Thermal FEM (Gmsh + ElmerFEM)
pcb-thermal run board.kicad_pcb --power-map thermal_spec.json --output /tmp/thermal_fem/
```

## 4. Fabrication Package, JLCPCB 11-Row Matrix & Real-Gerber Geometry Gate

### Export JLCPCB Package via `kce`
```bash
kce fab package board.kicad_pcb --preset jlcpcb --require-lcsc --rotation-fix --output fab/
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

Economic hard exclusions: double-sided assembly, `2 oz` copper, `V-cut`, `matte_black`/`matte_green`/`yellow` mask, `OSP`, `0201`/`01005`, IC pitch `< 0.4 mm`, BGA pitch `< 0.5 mm`, reflow `< 260 °C`, Standard-only parts, 4L VIPPO.

### Run Orderability & Real-Gerber Geometry Gates
```bash
pcb-python ~/.agents/skills/pcb-verify-sim/scripts/jlc_order_gate.py --input fab/jlc_order_spec.json
pcb-python ~/.agents/skills/pcb-verify-sim/scripts/fab_geometry_gate.py \
  --gerber fab/gerbers.zip \
  --copper-oz 1.0 \
  --mask-color green
```

### Mandatory JLCDFM + Human Fab Signoff Checklist
- [ ] `fab_geometry_gate.py` passed (`.gbrjob` == Gerber X2 `L1..LN`, mask dams `>= 0.10/0.13/0.20 mm`, 0 silk-on-mask-opening, silk `>= 1.00 mm / 0.15 mm`).
- [ ] `jlc_order_gate.py` passed (`BOM == CPL == populated` Ref-set, live stock/tier re-verified, any 4L VIPPO quote resolved).
- [ ] Uploaded Gerber ZIP + BOM + CPL to **JLCDFM** / fab CAM viewer with zero critical CAM flags.
- [ ] THT finished-hole `±0.08 mm` tolerance stack and stencil area ratio ($\ge 0.66$) verified.
- [ ] Controlled-impedance stackup matches target fab dielectric table & coupon notes.
- [ ] CPL component rotations and pin-1 / polarity markers visually confirmed in 3D assembly preview.
- [ ] Human signoff recorded before submitting order.

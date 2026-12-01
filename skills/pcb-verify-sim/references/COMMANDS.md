# Verification, Simulation, Orderability & Fab Signoff Reference (v4)

## 1. Anti-Reward-Hacking DRC Sentinel & Unified Gate

### 0→1 New Design (`new-audit` Mode — No Pre-Existing Oracle Needed)
```bash
~/.agents/skills/pcb-verify-sim/scripts/verify.sh \
  --project-dir . \
  --mode new-audit \
  --tier release \
  --sides single \
  --copper-oz 1.0 \
  --mask-color green \
  --jlc-order fab/jlc_order_spec.json \
  --fab-gerber fab/gerbers.zip \
  --sim-spec sim/startup_timing.sim.json
```

### Existing Board / ECO (`modify` Mode with Read-Only External Oracle)
```bash
ORACLE_DIR="$HOME/.local/state/my-board-oracle"
mkdir -p "$ORACLE_DIR"
PY="${PCB_TOOLS_PYTHON:-pcb-python}"
"$PY" ~/.agents/skills/pcb-verify-sim/scripts/sentinel_drc.py \
  --pcb board.kicad_pcb \
  --generate-oracle "$ORACLE_DIR/drc_oracle.json"
chmod 444 "$ORACLE_DIR/drc_oracle.json" && chmod 555 "$ORACLE_DIR"

PCB_ORACLE_DIR="$ORACLE_DIR" \
  ~/.agents/skills/pcb-verify-sim/scripts/verify.sh \
  --project-dir . \
  --mode modify \
  --tier release \
  --base-ref main
```

### Run Standalone v4 Gate Self-Tests
```bash
PY="${PCB_TOOLS_PYTHON:-pcb-python}"
"$PY" ~/.agents/skills/pcb-verify-sim/scripts/sentinel_drc.py --self-test
"$PY" ~/.agents/skills/pcb-verify-sim/scripts/spice_mc_gate.py --self-test
"$PY" ~/.agents/skills/pcb-verify-sim/scripts/quarantine_review.py --self-test
"$PY" ~/.agents/skills/pcb-verify-sim/scripts/jlc_order_gate.py --self-test
"$PY" ~/.agents/skills/pcb-verify-sim/scripts/fab_geometry_gate.py --self-test
```

## 2. Fast Inner Loop Physics & Quarantine Tools

```bash
TMP_P="${TMPDIR:-/tmp}/verify_inner_$$"

# Impedance sweep (analytical fast; reserve --method cgp for final signoff)
lineforge solve stackup.yaml --method analytical --output json

# Mandatory-corner 2^k + ngspice Monte Carlo joint yield gate
pcb-python ~/.agents/skills/pcb-verify-sim/scripts/spice_mc_gate.py --input sim/startup_timing.sim.json

# Fail-closed false-positive quarantine triage
pcb-python ~/.agents/skills/pcb-verify-sim/scripts/quarantine_review.py \
  --input "${TMP_P}_inspector.json" \
  --netlist "${TMP_P}_netlist.xml" \
  --datasheet-facts docs/datasheet_cache/ic_datasheet.facts.json \
  --waivers docs/evidenced_waivers.json

# kicad-happy PCB -> EMC (pass PCB JSON output to `kicad-happy emc --pcb`)
kicad-happy pcb board.kicad_pcb --output "${TMP_P}_kh_pcb.json"
kicad-happy emc --pcb "${TMP_P}_kh_pcb.json" --output "${TMP_P}_kh_emc.json"
kicad-happy thermal board.kicad_pcb --output "${TMP_P}_kh_therm.json"

# Visual & diff regression
pcb-inspector analyze board.kicad_pcb
kicadiff check main board.kicad_pcb
```

## 3. Fabrication Package, JLCPCB 11-Row Matrix & Real-Gerber Geometry Gate

### Export JLCPCB Package (After Refilling & Saving Zones!)
```bash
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
PY="${PCB_TOOLS_PYTHON:-pcb-python}"
"$PY" ~/.agents/skills/pcb-verify-sim/scripts/jlc_order_gate.py --input fab/jlc_order_spec.json
"$PY" ~/.agents/skills/pcb-verify-sim/scripts/fab_geometry_gate.py \
  --gerber fab/gerbers.zip \
  --pcb board.kicad_pcb \
  --copper-oz 1.0 \
  --mask-color green
```

### Mandatory JLCDFM + Human Fab Signoff Checklist
- [ ] `fab_geometry_gate.py` passed (`.gbrjob` == X2 `L1..LN`, **0 `UNFILLED_ZONE_GERBER`**, mask dams `>= 0.10/0.13/0.20 mm`, 0 silk-on-mask, PTH annular rings `>= 0.18/0.13 mm`).
- [ ] `jlc_order_gate.py` passed (11-row Economic/Standard eligibility, `BOM == CPL == populated`, 0 duplicates, live stock/tier re-checked, 4L VIPPO quote resolved if any).
- [ ] Uploaded Gerber ZIP + BOM + CPL to **JLCDFM** / fab CAM viewer with zero critical CAM flags.
- [ ] THT finished-hole `±0.08 mm` tolerance stack and stencil area ratio ($\ge 0.66$) verified.
- [ ] CPL component rotations and pin-1 / polarity markers visually confirmed in 3D assembly preview (`cpl_rotation_approved: true`).
- [ ] Human signoff recorded before submitting order.

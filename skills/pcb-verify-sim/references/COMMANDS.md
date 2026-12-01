# Verification, Simulation & Signoff Commands Reference

## 1. Anti-Reward-Hacking DRC Sentinel & Unified Gate

### Snapshot a Trusted Read-Only Oracle (Outside the Editable Workspace!)
```bash
mkdir -p "$HOME/.pcb-oracles/my-board"
python3 ~/.agents/skills/pcb-verify-sim/scripts/sentinel_drc.py \
  --pcb board.kicad_pcb \
  --generate-oracle "$HOME/.pcb-oracles/my-board/drc_oracle.json"
chmod 444 "$HOME/.pcb-oracles/my-board/drc_oracle.json"
```

### Run Sentinel DRC Directly
```bash
export PCB_ORACLE_DIR="$HOME/.pcb-oracles/my-board"
python3 ~/.agents/skills/pcb-verify-sim/scripts/sentinel_drc.py \
  --pcb board.kicad_pcb \
  --strict-oracle-path

# Self-test all exit codes (0, 1, 3, 4, 5) with mocked kicad-cli
python3 ~/.agents/skills/pcb-verify-sim/scripts/sentinel_drc.py --self-test
```

### Run Unified Cross-Harness Verification Gate (DRC + ERC + Oracle + `kicadiff` + Optional SPICE MC)
```bash
export PCB_ORACLE_DIR="$HOME/.pcb-oracles/my-board"
~/.agents/skills/pcb-verify-sim/scripts/verify.sh \
  --project-dir . \
  --require-oracle \
  --base-ref main \
  --sim-spec sim/p0_1_thermal_latch.sim.json
```

### Seeded `ngspice` Monte Carlo Gate (`scripts/spice_mc_gate.py`)
```bash
pcb-python ~/.agents/skills/pcb-verify-sim/scripts/spice_mc_gate.py --input sim/p0_1.sim.json
pcb-python ~/.agents/skills/pcb-verify-sim/scripts/spice_mc_gate.py --self-test
```

### False-Positive Quarantine Triage (`scripts/quarantine_review.py`)
```bash
pcb-python ~/.agents/skills/pcb-verify-sim/scripts/quarantine_review.py \
  --input /tmp/pcb_inspector_analyze.json \
  --netlist 04_Verification/Schematic.net.xml \
  --datasheet-facts docs/datasheet_cache/ESP32-S3.facts.json \
  --waivers docs/evidenced_waivers.json

pcb-python ~/.agents/skills/pcb-verify-sim/scripts/quarantine_review.py --self-test
```

## 2. Fast Inner Loop Tools (< 60s)

### Regression-Only CI Diff (`kicadiff`)
```bash
kicadiff check main board.kicad_pcb
# Or explicit commit range:
kicadiff check main..HEAD board.kicad_pcb
```

### Completeness & Anti-Tamper Check (`check_complete.py`)
```bash
# Exits 5 (UNSOUND) if unrouted nets are masked or rules weakened
krt-python "$HOME/.local/share/pcb-tools/repos/KiCadRoutingTools/check_complete.py" \
  board.kicad_pcb --kicad-rules --json /tmp/check_complete.json
```

### Transmission-Line Impedance (`lineforge`)
```bash
# Fast inner-loop sweep (<1s): use analytical method
lineforge solve stackup.yaml --method analytical --output json

# Final signoff only (CGP on high-aspect-ratio stackups can exceed 30s without explicit pixel-width)
lineforge solve stackup.yaml --method cgp --pixel-width 0.01 --output json
```

### Parasitics + PDN/EMC/Thermal/SPICE (`kicad-happy`)
```bash
kicad-happy pcb board.kicad_pcb --output /tmp/kicad_happy_pcb.json
kicad-happy emc board.kicad_pcb --output /tmp/kicad_happy_emc.json
kicad-happy spice board.kicad_sch --output /tmp/kicad_happy_spice.json
kicad-happy thermal board.kicad_pcb --output /tmp/kicad_happy_thermal.json
```

### Circuit Simulation (`dsh-kicad` + `ngspice` / `Xyce`)
```bash
dsh-kicad export-sim board.kicad_sch --output sim/board.sim.json
ngspice -b sim/power_stage.cir -o /tmp/ngspice.log
# Or high-scale/parallel SPICE:
Xyce sim/power_stage.cir -l /tmp/xyce.log
```

### Spatial Heuristics & Raytrace VLM Inspection (`pcb-inspector`)
```bash
# Layer 2 spatial/geometric heuristics (fast)
pcb-inspector analyze board.kicad_pcb
# Layer 3 multimodal visual review / full 3-layer check
pcb-inspector vision board.kicad_pcb
pcb-inspector check board.kicad_pcb
```

## 3. Heavy Outer Batch (Pre-PR / Release)

### Full-Wave EM (`gerber2ems` / `openEMS` or `pcb-em-lab`) -> `PyBERT` Eye/COM Gate
```bash
# 1. Export Gerbers & drill files
kicad10-cli pcb export gerbers --output /tmp/fab/ board.kicad_pcb
kicad10-cli pcb export drill --output /tmp/fab/ board.kicad_pcb

# 2. Run openEMS via gerber2ems (build container on demand from ~/.local/share/pcb-tools/repos/gerber2ems)
gerber2ems -a  # geometry + simulation + S-parameter post-processing

# 3. Evaluate eye height/width & COM numeric gate in PyBERT
pcb-python -m pybert --channel ems/results/S_parameters/diff_pair.s4p --com-min-db 3.0
```

### 3D Thermal FEM (`pcb-thermal`: Gmsh + ElmerFEM)
```bash
# Build CPU ElmerFEM container on demand (~15-30 min):
# PCB_THERMAL_ENGINE=docker pcb-thermal build --profile cpu --jobs 8
pcb-thermal run board.kicad_pcb --power-map thermal_spec.json --output /tmp/thermal_fem/
```

## 4. Mandatory Fab Signoff Gate (Gerber X2 + JLCDFM + Human Checklist)

1. Verify `.gbrjob` layer numbers match actual Gerber X2 `%TF.FileFunction` film headers (`L1/L2/L3/L4` on 4-layer boards — zero `L5`/`L7` drift):
```bash
pcb-python -c '
import json, zipfile, sys
with zipfile.ZipFile(sys.argv[1]) as zf:
    jname = [n for n in zf.namelist() if n.endswith(".gbrjob")][0]
    job = json.loads(zf.read(jname))
    print("LayerNumber:", job["GeneralSpecs"]["LayerNumber"])
    for a in job["FilesAttributes"]:
        if a["FileFunction"].startswith("Copper,"):
            print(" ", a["Path"], "->", a["FileFunction"])
' Gerber_4L_RevC.zip
```
2. Export production package (Gerbers, Excellon drill, BOM, CPL/pick-and-place, IPC-2581 / IPC-D-356).
3. Upload to **JLCDFM** (or target fab CAM tool) and verify:
   - [ ] Zero solder-mask slivers / solder-mask bridges on fine-pitch IC pads
   - [ ] Zero silkscreen-on-pad clipping or obscured pin-1 / diode polarity markers
   - [ ] Copper-to-edge clearance and MLCC edge clearance ($\ge 1.5\;\text{mm}$ inward) pass
   - [ ] THT finished-hole `−0.08 mm` tolerance stack passes (e.g., JST XH 0.64 mm square pin = 0.905 mm diagonal $\Rightarrow \ge \varnothing 1.00\;\text{mm}$ nominal drill)
   - [ ] Stencil thickness specified with conservative rectangular area ratio $\ge 0.66$ on finest UQFN/QFN pads (e.g., `100 µm` vs `125 µm`) + quantitative X-ray void/bridge criteria
   - [ ] NPTH / plated slot tolerances and annular ring widths meet fab capability
   - [ ] Controlled-impedance stackup matches fab dielectric table & coupon notes
   - [ ] CPL component rotations & pin-1 orientations visually verified against assembly preview
   - [ ] Human signoff recorded in PR / release notes before ordering

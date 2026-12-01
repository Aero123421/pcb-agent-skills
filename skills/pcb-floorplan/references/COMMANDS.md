# PCB Floorplanning & Placement Commands Reference

## 1. Deterministic CP-SAT Feasibility & UNSAT Core (`scripts/unsat_check.py`)

Requires `ortools` (use `pcb-python` from `/home/admister/.local/bin/pcb-python` or `uv run --with ortools`).

```bash
# Run with installed pcb-python (ortools + scipy)
PY="${PCB_TOOLS_PYTHON:-pcb-python}"
"$PY" ~/.agents/skills/pcb-floorplan/scripts/unsat_check.py --input intent.json

# Or ad-hoc with uv
uv run --with ortools python3 ~/.agents/skills/pcb-floorplan/scripts/unsat_check.py --input intent.json

# Self-test (validates both SAT and UNSAT conflict core extraction)
"$PY" ~/.agents/skills/pcb-floorplan/scripts/unsat_check.py --self-test
```

### `intent.json` Schema
```json
{
  "board": { "width_mm": 60.0, "height_mm": 40.0, "origin_x_mm": 0.0, "origin_y_mm": 0.0 },
  "default_clearance_mm": 0.5,
  "components": [
    { "ref": "J1", "width_mm": 9.0, "height_mm": 7.5, "layer": "F.Cu", "fixed": true, "x_mm": 4.5, "y_mm": 20.0, "edge": "left", "edge_margin_mm": 0.0 },
    { "ref": "U1", "width_mm": 10.0, "height_mm": 10.0, "layer": "F.Cu" },
    { "ref": "Y1", "width_mm": 3.2, "height_mm": 2.5, "layer": "F.Cu" }
  ],
  "keepouts": [
    { "id": "ANT_KO", "x_min_mm": 48.0, "y_min_mm": 0.0, "width_mm": 12.0, "height_mm": 40.0, "layers": ["F.Cu", "B.Cu"] }
  ],
  "groups": [
    { "id": "CLK_CLUSTER", "members": ["U1", "Y1"], "max_center_dist_mm": 8.0 }
  ],
  "rigid_blocks": [
    { "id": "BUCK_HOTLOOP", "anchor": "U2", "members": [{ "ref": "L1", "dx_mm": 6.0, "dy_mm": 0.0 }, { "ref": "C_IN", "dx_mm": -4.0, "dy_mm": 0.0 }] }
  ]
}
```

Semantic exit codes:
- `0`: `SAT` (feasible placement found)
- `1`: `TOOL_MISSING_FAIL_CLOSED` (`ortools` missing and `--fallback-basic` not set)
- `3`: `UNSAT` (infeasible — inspect `conflict_core` array in JSON stdout)
- `4`: `VALIDATION_INCOMPLETE` (solver timeout / unknown / incomplete fallback)

## 2. Fast 2D Neumann Green's Function Thermal Surrogate (`scripts/thermal_green2d.py`)

Uses `scipy.special.k0` automatically when SciPy is installed, with a high-accuracy Abramowitz & Stegun fallback if SciPy is absent.

```bash
python3 ~/.agents/skills/pcb-floorplan/scripts/thermal_green2d.py --input thermal_spec.json
python3 ~/.agents/skills/pcb-floorplan/scripts/thermal_green2d.py --self-test
```

### `thermal_spec.json` Schema
```json
{
  "board": {
    "width_mm": 60.0,
    "height_mm": 40.0,
    "thickness_mm": 1.6,
    "copper_layers": [
      { "thickness_um": 35.0, "coverage": 0.45 },
      { "thickness_um": 35.0, "coverage": 0.85 },
      { "thickness_um": 35.0, "coverage": 0.70 },
      { "thickness_um": 35.0, "coverage": 0.45 }
    ],
    "h_top_W_m2K": 10.0,
    "h_bot_W_m2K": 8.0,
    "t_ambient_c": 25.0,
    "max_board_temp_c": 85.0
  },
  "sources": [
    { "ref": "U_BUCK", "x_mm": 15.0, "y_mm": 12.0, "width_mm": 4.0, "height_mm": 4.0, "power_w": 0.85, "max_temp_c": 95.0 },
    { "ref": "U_MCU",  "x_mm": 32.0, "y_mm": 20.0, "width_mm": 10.0, "height_mm": 10.0, "power_w": 0.45, "max_temp_c": 85.0 }
  ],
  "image_order": 3,
  "grid_nx": 25,
  "grid_ny": 17
}
```

## 3. Rigid Subcircuit Protection & Bounded Legalization

```bash
# Protect replicated/rigid subcircuits via BlockGroupDef / LayoutSync / replicate[]
# Then run bounded legalization (never let a legalizer silently teleport parts > 5mm!)
kce pcb legalize --max-move 5 --strict board.kicad_pcb
```

## 4. Multi-Stage Placement & 3D Height Verification

### Stage A & B: `krt-place` / `py_placer` + Rust A* Quick Score + BGA Fanout Clearance
```bash
# 12-seed simulated annealing with quick Rust A* routability scoring (via krt-place wrapper or krt-python)
krt-place board.kicad_pcb --seeds 12 --quick 2 --groups groups.json

# Validate fine-pitch BGA/QFN escape channels & fanout clearances
KRT_REPO="$HOME/.local/share/pcb-tools/repos/KiCadRoutingTools"
krt-python "$KRT_REPO/py_router/bga_fanout.py" board.kicad_pcb --component U1 --dry-run
krt-python "$KRT_REPO/py_placer/place_fanout_clearance.py" board.kicad_pcb --min-escape-channels 2
```

### Alternative: `tracemaker-place --mode routable` (+ Mandatory 3D Height Check)
```bash
tracemaker-place board.kicad_pcb --mode routable --output board_placed.kicad_pcb

# CAVEAT: tracemaker-place does NOT enforce 3D enclosure height envelopes!
# Always export STEP and verify component Z-heights against enclosure clearance zones:
kicad-cli pcb export step --subst-models --output /tmp/board.step board_placed.kicad_pcb
```

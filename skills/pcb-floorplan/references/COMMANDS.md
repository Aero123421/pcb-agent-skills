# PCB Floorplanning, Placement & Archetypes Reference

## 1. CP-SAT Feasibility & Minimal UNSAT Core (`scripts/unsat_check.py`)

Uses OR-Tools CP-SAT pure feasibility (`num_search_workers=1`, conservative `ceil` bounds), checks intra-`rigid_block` physical non-overlap (`internal_clearance_mm >= 0`), and pre-gates single-sided courtyard utilization (`>70%` warning, `>85%` early `exit 3`):

```bash
pcb-python ~/.agents/skills/pcb-floorplan/scripts/unsat_check.py --input intent.json
pcb-python ~/.agents/skills/pcb-floorplan/scripts/unsat_check.py --self-test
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
    {
      "id": "PWR_STAGE",
      "anchor": "U2",
      "internal_clearance_mm": 0.0,
      "members": [
        { "ref": "L1", "dx_mm": 6.0, "dy_mm": 0.0 },
        { "ref": "C_IN", "dx_mm": -4.0, "dy_mm": 0.0 }
      ]
    }
  ]
}
```

## 2. 2D Neumann Green's Function Thermal Surrogate (`scripts/thermal_green2d.py`)

Distinguishes `t_board_est_c` from IC junction temperature ($T_j = T_{\text{board}} + P \cdot \Psi_{JB}$). Rejects empty/non-positive power (`exit 4`) and warns (or fails under `--strict-cooling`) if $h > 25\;\text{W/(m}^2\cdot\text{K)}$ lacks explicit `board.cooling {mode, justification}`:

```bash
pcb-python ~/.agents/skills/pcb-floorplan/scripts/thermal_green2d.py --input thermal_spec.json --strict-cooling
pcb-python ~/.agents/skills/pcb-floorplan/scripts/thermal_green2d.py --self-test
```

## 3. Physical DFM, Spacing & VIPPO Gate (`scripts/placement_dfm_gate.py`)

```bash
# Single-sided Economic check (default)
pcb-python ~/.agents/skills/pcb-floorplan/scripts/placement_dfm_gate.py --pcb board.kicad_pcb

# Double-sided Standard PCBA with declared POFV/VIPPO
pcb-python ~/.agents/skills/pcb-floorplan/scripts/placement_dfm_gate.py \
  --pcb board.kicad_pcb --max-assembly-sides 2 --allow-vippo

pcb-python ~/.agents/skills/pcb-floorplan/scripts/placement_dfm_gate.py --self-test
```

### Official JLCPCB 2026-09-09 Package-Pair Minimum Spacing (mm)

| Pair | Min (mm) | Pair | Min (mm) |
|---|---:|---|---:|
| `0402 – 0402` | `0.15` | `0603 – 0603` / `0805` | `0.18` |
| `0402 – 0603` / `0805` | `0.18` | `1206 – 1206` | `0.35` |
| `0402 – 1206` | `0.25` | `SOP – SOP` | `0.50` |
| `0402 – SOT` | `0.20` | `QFN – QFN` | `1.00` |
| `0402 – SOP/SOIC` | `0.40` | `QFP – QFP` | `1.25` |
| `0402 – QFP` | `0.50` | `BGA – BGA` | `2.00` |
| `0402 – QFN` | `1.00` | | |

### Universal Physical DFM / DFA / DFT Rules
- **MLCC Edge Stress**: $\ge 1.5\;\text{mm}$ hard keepout from `Edge.Cuts`; `< 5.0 mm` review and orient capacitor body parallel to nearest edge.
- **0402 Tombstoning**: Keep pad areas and incoming trace widths balanced; use thermal necking before wide pours.
- **Exposed Thermal Pads (EP > 4 mm²)**: Segment solder paste into a `50–70%` window-pane stencil pattern (`> 75%` triggers voiding/floating risk).
- **VIPPO Discipline**: Never hide vias OR footprint-internal thru-hole thermal drills inside exposed SMD pads unless IPC-4761 Type VII resin+cap POFV is explicitly planned and budgeted.
- **THT Solderability & Drill Tolerance**: Apply thermal reliefs on poured pads and budget JLCPCB `±0.08 mm` finished-hole tolerance (e.g., `0.64 mm` square pin = `0.905 mm` diagonal $\Rightarrow \ge \varnothing 1.00\;\text{mm}$ nominal drill).
- **Fiducials & Tooling**: Include 3 asymmetric global fiducials (`1.0 mm` copper pad, `2.0 mm` mask opening, $\ge 3.8\;\text{mm}$ from board edge) for fine-pitch (`<= 0.5 mm`) SMT assembly.

## 4. Deterministic Zero Silkscreen-on-Pad (`scripts/silk_placer.py`)

```bash
# Audit only (exit 3 on any pad/mask/edge/text collision or <1.0mm / <0.15mm font)
pcb-python ~/.agents/skills/pcb-floorplan/scripts/silk_placer.py --pcb board.kicad_pcb

# Auto-reposition onto 0.10 mm grid (0°/90° only) into a new output file
pcb-python ~/.agents/skills/pcb-floorplan/scripts/silk_placer.py --pcb board.kicad_pcb --apply --out board_silk.kicad_pcb
pcb-python ~/.agents/skills/pcb-floorplan/scripts/silk_placer.py --self-test
```

## 5. Multi-Stage Placement & 3D Enclosure Check

```bash
# Fast global/refinement placement
tracemaker-place board.kicad_pcb --mode routable --output board_placed.kicad_pcb

# Bounded legalization (never allow silent component teleportation > 5 mm)
kce pcb legalize --max-move 5 --strict board_placed.kicad_pcb

# Dense BGA/QFN escape channel verification
KRT_REPO="$HOME/.local/share/pcb-tools/repos/KiCadRoutingTools"
krt-python "$KRT_REPO/py_router/bga_fanout.py" board_placed.kicad_pcb --component U1 --dry-run
krt-python "$KRT_REPO/py_placer/place_fanout_clearance.py" board_placed.kicad_pcb --min-escape-channels 2

# Mandatory 3D enclosure height check (tracemaker-place does not enforce 3D Z envelopes)
LC_ALL=C kicad10-cli pcb export step --subst-models --output /tmp/board.step board_placed.kicad_pcb
```

## 6. Three Generic Architecture Archetypes (Quantitative Floorplan Rules)

1. **Archetype A — High-Power Switching / Motor / Power-Delivery Boards**:
   - Partition into linear power-flow zones: `Input Terminal -> Protection/EMI -> Switching Stage -> Output Terminal`, keeping control/MCU and sensitive analog away from high-$di/dt$ loops.
   - Keep switching hot-loop area minimal (`C_in` directly across high/low switches), separate Kelvin current-sense/FB return from power GND, use stitched thermal via arrays (`0.3 mm` drill, tented/tented-outside-pad unless POFV), and verify copper current width (IPC-2152) + `thermal_green2d.py`.
2. **Archetype B — High-Voltage / Galvanically Isolated Boards**:
   - Enforce a dedicated, uninterrupted **isolation barrier corridor** across **ALL** copper, silkscreen, and internal plane layers (zero copper pour, zero silk, zero floating mounting hardware inside the barrier).
   - Size creepage and clearance strictly per applicable safety standard (e.g., IEC 60664-1 / IEC 62368-1 pollution degree & CTI); add routed air-gap slots only where mechanical strength permits; straddle only certified isolators/transformers/Y-caps across the barrier.
3. **Archetype C — Multi-RF & Low-Noise Analog / Mixed-Signal Boards**:
   - Place antennas at board corners/edges with full multi-layer copper keepouts matching datasheet ground-plane dimensions; isolate noisy switching supplies at the opposite end of the board.
   - Keep analog front-end (AFE), precision references, and crystals over an unbroken continuous reference plane (partition **placement zones**, not split GND planes under returning signals); shield RF feeds with 50 $\Omega$ CPWG + $\le \lambda/20$ GND via fences.

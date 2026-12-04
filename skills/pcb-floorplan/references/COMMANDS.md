# PCB Floorplanning, Placement & Archetypes Reference (v6.1)

## 1. CP-SAT Feasibility, Pose Export, Atomic PCB Apply & Cutline Capacity (`scripts/unsat_check.py`)

Uses exact unrounded fixed-part pre-checking + OR-Tools CP-SAT pure feasibility (`num_search_workers=1`, conservative outward `floor`/`ceil` bounds) with exact `sufficient_conflict_core` on UNSAT, Stage-2 deterministic pose polish on SAT, clipped union-merged courtyard utilization pre-gate (`>70%` warning, `>85%` `exit 3`), pre-routing **Cutline Routing Channel Capacity Gate** (`routing_budget`: `>85%` warn, `>100%` `exit 3 CONGESTION_CUTLINE_OVERFLOW`), fine-pitch escape-ring capacity gate, atomic `--export-poses`, and lossless `--apply-pcb` (which leaves `fixed: true` components untouched) with `kicad-cli` reload verification and automatic rollback:

```bash
PY="${PCB_TOOLS_PYTHON:-$(command -v pcb-python || command -v python3)}"

# Minute-1: Export enclosure height keepouts (returns EXPORTED_NOT_A_FIT_CHECK, never PASS)
mcad-python ~/.agents/skills/pcb-floorplan/scripts/mcad_fit_gate.py \
  --enclosure-step enc.step \
  --board-bounds-mm 0,0,60,40 \
  --export-height-keepouts keepouts.json \
  --out mcad-export-report.json

# Feasibility + height keepouts + cutline capacity check + export poses + atomically apply to board.kicad_pcb
"$PY" ~/.agents/skills/pcb-floorplan/scripts/unsat_check.py \
  --input intent.json \
  --height-keepouts keepouts.json \
  --export-poses poses.json \
  --apply-pcb board.kicad_pcb

"$PY" ~/.agents/skills/pcb-floorplan/scripts/unsat_check.py --self-test
```

Note: `--example-spec` emits a starter template marked `"_example_template": true`. Gates reject unmodified templates with `exit 4 (EXAMPLE_SPEC_UNMODIFIED)` — always edit for your project and remove `"_example_template"` before running.

### Runnable `intent.json` Schema Example (All Referenced Refs Defined + Optional `routing_budget`)
```json
{
  "board": { "width_mm": 60.0, "height_mm": 40.0, "origin_x_mm": 0.0, "origin_y_mm": 0.0 },
  "default_clearance_mm": 0.5,
  "components": [
    { "ref": "J1", "width_mm": 9.0, "depth_mm": 7.5, "mount_height_mm": 3.5, "layer": "F.Cu", "fixed": true, "x_mm": 4.5, "y_mm": 20.0, "edge": "left", "edge_margin_mm": 0.0 },
    { "ref": "U1", "width_mm": 10.0, "depth_mm": 10.0, "mount_height_mm": 1.2, "layer": "F.Cu" },
    { "ref": "Y1", "width_mm": 3.2, "depth_mm": 2.5, "mount_height_mm": 0.8, "layer": "F.Cu" },
    { "ref": "U2", "width_mm": 4.0, "depth_mm": 4.0, "mount_height_mm": 1.0, "layer": "F.Cu" },
    { "ref": "L1", "width_mm": 5.0, "depth_mm": 5.0, "mount_height_mm": 3.0, "layer": "F.Cu" },
    { "ref": "C_IN", "width_mm": 2.0, "depth_mm": 1.4, "mount_height_mm": 1.2, "layer": "F.Cu" }
  ],
  "keepouts": [
    { "id": "ANT_KO", "x_min_mm": 48.0, "y_min_mm": 0.0, "width_mm": 12.0, "height_mm": 40.0, "layers": ["F.Cu", "B.Cu"] }
  ],
  "groups": [
    { "id": "CLK_CLUSTER", "members": ["U1", "Y1"], "max_center_dist_mm": 10.0 }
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
  ],
  "routing_budget": {
    "signal_layers": 2,
    "min_pitch_mm": 0.30,
    "edge_clearance_mm": 0.30,
    "nets": [
      { "name": "HOST_IO", "endpoints": ["J1", "U1"], "width_tracks": 8 },
      ["U1", "Y1"],
      ["U1", "U2"]
    ]
  }
}
```

## 2. 2D Neumann Green's Function Thermal Surrogate (`scripts/thermal_green2d.py`)

Defaults to realistic natural convection (`h_top_W_m2K=10.0`, `h_bot_W_m2K=8.0`), supports optional `board.origin_x_mm` / `board.origin_y_mm` (default `0.0`) so KiCad absolute board coordinates (e.g. `(100, 100)`) work directly, supports `--layers 2|4|6` (or `board.layers`) for realistic copper spreading $k_{\text{eff}}$, rejects `NaN`/`Inf`, unmodified `--example-spec` templates, and out-of-board sources (`exit 4`), estimates **2D board-surface temperatures** (`t_board_est_c`, NOT $T_j$), and flags unbacked $h > 25\;\text{W/(m}^2\cdot\text{K)}$:

```bash
PY="${PCB_TOOLS_PYTHON:-$(command -v pcb-python || command -v python3)}"
"$PY" ~/.agents/skills/pcb-floorplan/scripts/thermal_green2d.py --input thermal_spec.json --layers 4 --strict-cooling
"$PY" ~/.agents/skills/pcb-floorplan/scripts/thermal_green2d.py --self-test
```

## 3. Physical DFM, Spacing, THT & Real-Disk / Capsule VIPPO Gate (`scripts/placement_dfm_gate.py`)

```bash
PY="${PCB_TOOLS_PYTHON:-$(command -v pcb-python || command -v python3)}"

# Single-sided Economic check (default; optional --parts-lock distinguishes MLCC vs electrolytic/tantalum)
"$PY" ~/.agents/skills/pcb-floorplan/scripts/placement_dfm_gate.py \
  --pcb board.kicad_pcb --sides single --parts-lock parts.lock.json

# With explicitly declared RF antenna overhang and per-pad POFV whitelist
"$PY" ~/.agents/skills/pcb-floorplan/scripts/placement_dfm_gate.py \
  --pcb board.kicad_pcb --sides single \
  --allowed-overhang-refs U1 \
  --allow-vippo-pads U2.25

"$PY" ~/.agents/skills/pcb-floorplan/scripts/placement_dfm_gate.py --self-test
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
- **MLCC Edge Stress**: $\ge 1.5\;\text{mm}$ hard keepout from `Edge.Cuts`; `< 5.0 mm` review and orient parallel to nearest edge.
- **0402 Tombstoning**: Balance pad areas, incoming trace widths, and avoid placing a direct thermal-sink via within `0.65 mm` of only one pad.
- **Exposed Thermal Pads (EP > 4 mm²)**: Segment solder paste to `50–70%` window-pane stencil coverage.
- **THT Solderability & Annular Rings**: Apply thermal reliefs on poured pads, meet `>= 0.18 mm` (2L) / `>= 0.13 mm` (4L+) copper annular ring, and budget `±0.08 mm` finished-hole tolerance.
- **Fiducials**: Include 3 asymmetric global fiducials (`1.0 mm` copper, `2.0 mm` mask opening, $\ge 3.8\;\text{mm}$ from board edge) for fine-pitch SMT.

## 4. Zero Silkscreen-on-Pad / Body / Keepout (`scripts/silk_placer.py`)

```bash
PY="${PCB_TOOLS_PYTHON:-pcb-python}"
"$PY" ~/.agents/skills/pcb-floorplan/scripts/silk_placer.py --pcb board.kicad_pcb
"$PY" ~/.agents/skills/pcb-floorplan/scripts/silk_placer.py --pcb board.kicad_pcb --apply --out board_silk.kicad_pcb
"$PY" ~/.agents/skills/pcb-floorplan/scripts/silk_placer.py --self-test
```

## 5. Multi-Stage Placement & 3D Enclosure Check

```bash
KICAD_CLI="${PCB_KICAD_CLI:-$(command -v kicad10-cli || command -v kicad-cli)}"
WORK_TMP="$(mktemp -d)"
trap 'rm -rf "$WORK_TMP"' EXIT

# Fast global/refinement placement (writes into board.kicad_pcb after backup)
cp board.kicad_pcb "$WORK_TMP/board.pre_place.kicad_pcb"
tracemaker-place board.kicad_pcb --mode routable --output board.kicad_pcb

# Bounded legalization on the same board (verified flag: --max-dist, never allow silent teleportation > 5 mm)
kce pcb legalize --max-dist 5 --strict

# Mandatory 3D enclosure height check on the same legalized board
LC_ALL=C "$KICAD_CLI" pcb export step --subst-models \
  --output "$WORK_TMP/board.step" board.kicad_pcb
```

## 6. Three Generic Architecture Archetypes
1. **Archetype A — High-Power Switching / Motor / Power-Delivery**: Linear power flow (`Input -> Protection/EMI -> Switching Stage -> Output`), minimal SW-node & hot-loop area, Kelvin sense separation, IPC-2152 copper width + `thermal_green2d.py`.
2. **Archetype B — High-Voltage / Galvanically Isolated**: Uninterrupted multi-layer isolation moat (zero copper/silk/mounting hardware inside barrier), creepage/clearance sized per IEC 60664-1 / IPC-2221C, only certified isolators/transformers/Y-caps straddling the boundary.
3. **Archetype C — Multi-RF & Low-Noise Analog / Mixed-Signal**: Corner/edge antennas with full multi-layer keepouts, switching supplies placed at opposite board end, continuous reference plane beneath analog front-end & clocks (partition placement zones, not split GND planes), 50 Ω CPWG + $\le \lambda/20$ GND via fences.


## 7. v7.1.0 Connector Mating-Vector, 3D Model & Silkscreen Association Gates
```bash
# DFM gate now checks outward connector mating vectors, >=4 mm wire-entry corridors,
# excessive un-declared edge protrusion, 3D model coverage, and single-side discipline:
pcbx check dfm --pcb board.kicad_pcb --parts-lock parts.lock.json --require-3d-models --out verify/dfm.json

# Association-bounded CP-SAT silkscreen (hard tether caps, same-moat domain lock,
# 3D overhang avoidance, colinear neighbor order, functional legend collision/anchor audit):
pcbx silk place --pcb board.kicad_pcb --max-passive-tether-mm 2.5 --max-ic-tether-mm 4.0 --body-overhang-margin-mm 0.4 --normalize-font --fix-graphic-stroke
pcbx silk place --pcb board.kicad_pcb --audit-only --out verify/silk_audit.json
```

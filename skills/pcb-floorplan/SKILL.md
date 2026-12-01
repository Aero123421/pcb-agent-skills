---
name: pcb-floorplan
description: "Neuro-symbolic PCB floorplanning, placement, and silkscreen automation: relational constraints (intent.json/groups.json), critical-20% anchor locking, rigid subcircuit protection, OR-Tools CP-SAT feasibility & UNSAT conflict cores (unsat_check.py), 2D Neumann Green's function thermal surrogate (thermal_green2d.py), physical/DFM/VIPPO/package-pair spacing gate (placement_dfm_gate.py), deterministic zero-overlap silkscreen placement (silk_placer.py), and multi-stage placement."
---

# PCB Neuro-Symbolic Floorplanning, Placement & Silkscreen (0->1 Stage 3)

Place components via declarative geometric/electrical constraints — never by guessing raw `(x, y)` coordinates on dense boards — then mechanically verify feasibility, thermal budget, DFM spacing, VIPPO hygiene, and zero-overlap silkscreen before routing.

## Core Principles

1. **Neuro-Symbolic Separation & Critical-20% Anchors**:
   - Author `intent.json` / `groups.json` (board outline, keepouts, edge-locked connectors, mounting holes, antennas, crystals, power hot loops, rigid blocks, clearances) and let deterministic solvers compute and validate poses.
   - Lock the critical 20% first: board-edge connectors, symmetric mounting holes, RF keepouts, clocks, switching stages, and central IC/BGA anchors.
   - Protect matched/replicated subcircuits with `rigid_blocks`, `replicate[]`, `BlockGroupDef`, and `LayoutSync`; bound legalization with `kce pcb legalize --max-move 5 --strict`.
2. **Pure Feasibility, Utilization & Minimal UNSAT Core (`scripts/unsat_check.py`)**:
   - Uses OR-Tools CP-SAT pure feasibility (`num_search_workers=1`, conservative `ceil` bounds) with named assumption literals to return `sufficient_conflict_core` on UNSAT (`exit 3`).
   - Enforces physical non-overlap (`internal_clearance_mm >= 0`) even inside `rigid_blocks` (blocking zero-distance collisions) and pre-gates single-sided courtyard utilization (`>70%` warning, `>85%` early `SINGLE_SIDE_AREA_OVERFLOW` `exit 3`).
   - **Never blindly retry UNSAT or break single-sided assembly**: Read `sufficient_conflict_core` and resolve the root cause (compact footprint/module choice, smaller keepout, or adjusted board outline) rather than running blind retry loops or spilling parts onto `B.Cu`.
3. **2D Neumann Green's Function Thermal Surrogate (`scripts/thermal_green2d.py`)**:
   - Evaluates board hotspot temperature $T_{\text{board}}$ (distinct from junction $T_j = T_{\text{board}} + P \cdot \Psi_{JB}$) in milliseconds using $K_0(m r)$ + insulated-edge method of images.
   - Rejects empty/non-positive power specs (`exit 4`) and flags unrealistic convection $h > 25\;\text{W/(m}^2\cdot\text{K)}$ unless explicit forced-air/heatsink cooling metadata is provided.
4. **Physical & DFM/DFA Placement Gate (`scripts/placement_dfm_gate.py`)**:
   - Directly audits `.kicad_pcb` for:
     - **Assembly Side Policy**: Enforces single-sided placement (`--max-assembly-sides 1`) for Economic PCBA unless double-sided Standard PCBA is explicitly selected.
     - **JLCPCB 2026-09-09 Package-Pair Spacing**: Enforces exact body/pad minimums (e.g. `0402-0402: 0.15 mm`, `0402-QFN: 1.00 mm`, `QFN-QFN: 1.00 mm`, `QFP-QFP: 1.25 mm`, `BGA-BGA: 2.00 mm`).
     - **MLCC Edge Stress**: `< 1.5 mm` from `Edge.Cuts` fails (`exit 3`); `< 5.0 mm` warns to orient parallel to nearest edge.
     - **0402 Tombstone Symmetry & Mounting-Hole Keepouts**: Flags asymmetric pad/trace thermal loads on 0402 passives and blocks pad intrusion into mounting-hole screw-head keepouts.
     - **Undeclared VIPPO Detector**: Detects vias landing inside exposed SMD pads from **BOTH** standalone `(via ...)` objects **AND** footprint-internal `(pad ... thru_hole ...)` thermal drills (`exit 3` unless `--allow-vippo` is intentionally declared and funded).
     - **Large Exposed Pad Paste**: Warns when EP `> 4.0 mm^2` exceeds `75%` solder paste coverage (use `50–70%` segmented window-pane apertures).
5. **Deterministic Zero Silkscreen-on-Pad (`scripts/silk_placer.py`)**:
   - Enforces zero overlap with solder-mask openings (`+0.20 mm` buffer), `>= 0.50 mm` edge inset, `>= 1.00 mm` font height, `>= 0.15 mm` stroke width, readable `0°/90°` orientation only, and `0.10 mm` grid snapping prioritized by `rating/polarity/Pin1 > block/connector > RefDes`.
6. **Multi-Stage Placement Pipeline**:
   - `tracemaker-place --mode routable` for fast global/refinement placement (**always** follow with 3D STEP enclosure Z-height check), `py_placer` + `bga_fanout.py` for dense BGA/QFN escape channels, and `krt-place` / `kce pcb legalize --max-move 5 --strict` for bounded surgical fixes.

## Workflow & Scripts

| Step | Tool / Script | Output & Gate |
|---|---|---|
| 1. Feasibility & Area | `scripts/unsat_check.py --input intent.json` | `SAT` (`0`) / `UNSAT` + `sufficient_conflict_core` (`3`) |
| 2. Thermal Surrogate | `scripts/thermal_green2d.py --input thermal_spec.json` | `t_board_est_c` hotspots (`0` pass / `3` over-temp / `4` invalid) |
| 3. Global & Legalize | `tracemaker-place --mode routable` + `kce pcb legalize --max-move 5 --strict` | Routable placement; rigid blocks intact; STEP Z-height verified |
| 4. Physical DFM Gate | `scripts/placement_dfm_gate.py --pcb board.kicad_pcb` | 0 spacing/edge/VIPPO/mounting-hole violations (`0` pass / `3` fail) |
| 5. Clean Silkscreen | `scripts/silk_placer.py --pcb board.kicad_pcb --apply` | 0 silk-on-pad/edge/text collisions, `0°/90°` only (`0` pass) |

## Reference

See [COMMANDS.md](references/COMMANDS.md) for JSON schemas, full JLCPCB package-pair spacing table, universal DFM/DFA/DFT rules (THT thermal reliefs & `±0.08 mm` hole tolerance), and the 3 generic board archetypes (`High-Power Switching`, `High-Voltage / Galvanically Isolated`, `Multi-RF & Low-Noise Analog`).

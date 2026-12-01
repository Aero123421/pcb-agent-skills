---
name: pcb-floorplan
description: "Neuro-symbolic KiCad PCB floorplanning, placement, DFM, and silkscreen automation (v4): relational constraints (intent.json/groups.json), OR-Tools CP-SAT feasibility & sufficient conflict cores (unsat_check.py), 2D Neumann Green's function thermal surrogate (thermal_green2d.py), real-disk VIPPO/package-pair/THT annular-ring DFM gate (placement_dfm_gate.py), component-body & keepout-aware zero-overlap silkscreen placer (silk_placer.py), and bounded kce legalize."
---

# PCB Neuro-Symbolic Floorplanning, Placement & Silkscreen (v4 — Stage 3)

## RUN CONTRACT v4
- **Declarative First**: Express floorplan intent in `intent.json` / `groups.json` rather than guessing dense raw `(x, y)` poses. Lock the critical 20% first (connectors, symmetric mounting holes, RF keepouts, crystals, switching hot loops, central IC/BGA anchors).
- **Zero Blind UNSAT Retries**: On `unsat_check.py` `UNSAT`, inspect `sufficient_conflict_core` and fix the root cause (compact package, keepout adjustment, or outline) — never blindly retry seeds or break single-sided assembly (`B.Cu` spill).
- **Bounded Legalization & 3D Check**: Always bound legalization (`kce pcb legalize --max-dist 5 --strict`) and export STEP for 3D enclosure clearance checks after `tracemaker-place`.

## Deterministic Floorplan & Placement Gates

1. **Pure Feasibility & Utilization Pre-Gate (`scripts/unsat_check.py`)**:
   - OR-Tools CP-SAT pure feasibility (`num_search_workers=1`, conservative `ceil` bounds) returning `sufficient_conflict_core` on UNSAT (`exit 3`).
   - Enforces physical non-overlap (`internal_clearance_mm >= 0`) inside `rigid_blocks` and warns/gates single-sided courtyard congestion (`>70%` warn / `>85%` `exit 3`).
2. **2D Neumann Green's Function Thermal Surrogate (`scripts/thermal_green2d.py`)**:
   - Computes board hotspot $T_{\text{board}}$ (distinct from junction $T_j = T_{\text{board}} + P \cdot \Psi_{JB}$) using natural convection defaults (`h_top=10, h_bot=8 W/m²K`).
   - Rejects `NaN`/`Inf`, out-of-board sources, `sources=[]`, or non-positive power (`exit 4`) and warns (or fails under `--strict-cooling`) on unbacked $h > 25\;\text{W/(m}^2\cdot\text{K)}$.
3. **Physical DFM, Spacing, THT & Real-Disk VIPPO Gate (`scripts/placement_dfm_gate.py`)**:
   - Audits `.kicad_pcb` for:
     - **Assembly Side Policy** (`--sides single|double`): enforces single-sided SMT for Economic PCBA.
     - **JLCPCB 2026-09-09 Package-Pair Spacing**: exact body/pad minimums (`0402-0402: 0.15 mm`, `0402-QFN: 1.00 mm`, `QFN-QFN: 1.00 mm`, `QFP-QFP: 1.25 mm`, `BGA-BGA: 2.00 mm`).
     - **Edge Stress & Declared Overhangs**: MLCC `< 1.5 mm` hard (`exit 3`), `< 5.0 mm` review; pass `--allowed-overhang-refs` for intentional RF module/connector edge overhangs.
     - **0402 Tombstone Symmetry**: flags asymmetric pads, wide/narrow trace imbalance, and one-sided direct thermal-sink vias within `0.65 mm`.
     - **Real-Disk + Tolerance VIPPO & Pad-Edge Encroachment**: checks oriented exposed SMD pads against real drill disks (`drill/2 + tol`) for BOTH standalone `(via ...)` AND footprint-internal plated `(pad ... thru_hole ...)` (excluding true `np_thru_hole` mechanical drills). Supports per-pad `--allow-vippo-pads Ref.Pad`.
     - **THT Annular Ring & `-0.08 mm` Hole Tolerance**: enforces `>= 0.18 mm` (2L) / `>= 0.13 mm` (4L+) PTH annular ring and flags tight finished holes.
     - **Large EP Paste (`> 4 mm^2`) & Placeholder 3D Models**: warns on `> 75%` paste coverage (use `50–70%` window-pane stencil) and `XXX`/`TBD` 3D model paths.
4. **Zero Silkscreen-on-Pad / Body / Keepout Placer (`scripts/silk_placer.py`)**:
   - Blocks silkscreen over solder-mask openings (`+0.20 mm`), OTHER component bodies (`*.Fab`/`*.CrtYd`), large module/connector housings (`>= 6 mm`), and board keepout zones (e.g., RF corridors).
   - Enforces `>= 0.30 mm` label-to-label spacing, `>= 0.50 mm` edge inset, `>= 1.00 mm` height / `>= 0.15 mm` stroke, `0°/90°` orientation only, atomic `--apply`, and blocks all-silk deletion cheats (`SILK_MISSING_ALL_LABELS`, `exit 3`).

## Workflow Table

| Step | Script / Tool | Exit Gate |
|---|---|---|
| 1. Feasibility | `scripts/unsat_check.py --input intent.json` | `0` SAT / `3` UNSAT (`sufficient_conflict_core`) |
| 2. Thermal | `scripts/thermal_green2d.py --input thermal_spec.json --strict-cooling` | `0` PASS / `3` over-temp / `4` invalid |
| 3. Place & Legalize | `tracemaker-place --mode routable` + `kce pcb legalize --max-dist 5 --strict` | Zero overlap; STEP 3D Z-height verified |
| 4. Physical DFM | `scripts/placement_dfm_gate.py --pcb board.kicad_pcb --sides single` | `0` PASS (0 spacing/VIPPO/annular/edge defects) |
| 5. Clean Silk | `scripts/silk_placer.py --pcb board.kicad_pcb --apply` | `0` PASS (0 pad/body/keepout/text collisions) |

## Reference
See [COMMANDS.md](references/COMMANDS.md) for runnable `intent.json`/`thermal_spec.json` schemas, package-pair spacing matrix, THT/fiducial DFM rules, and 3 generic architecture archetypes.

---
name: pcb-floorplan
description: "Neuro-symbolic KiCad PCB floorplanning, placement, DFM, 3D ECAD-MCAD fit, and silkscreen automation (v6.0): OR-Tools CP-SAT feasibility, pose export, atomic PCB apply, cutline & escape-ring capacity (unsat_check.py); 2D Neumann Green's thermal surrogate (thermal_green2d.py); 2-axis capsule slotted-PTH & VIPPO DFM gate (placement_dfm_gate.py); OCCT XCAF 3D enclosure collision/clearance/access/height-keepout gate (mcad_fit_gate.py); rollback-safe zero-overlap silkscreen placer (silk_placer.py); and bounded kce legalize."
---

# PCB Neuro-Symbolic Floorplanning, Placement, 3D MCAD Fit & Silkscreen (v6.0 — Stage 3)

## RUN CONTRACT v5
- **Declarative First + Zero Manual Pose Boilerplate**: Express floorplan intent and optional `routing_budget` in `intent.json`. Run `unsat_check.py --input intent.json --export-poses poses.json --apply-pcb board.kicad_pcb` to verify feasibility, check cutline routing congestion, and atomically write verified coordinates into `.kicad_pcb` with KiCad reload verification.
- **Zero Blind UNSAT Retries**: On `UNSAT` or `CONGESTION_CUTLINE_OVERFLOW` (`exit 3`), inspect `sufficient_conflict_core` or `cutline_capacity.recommendations` and fix the root cause (layer count, outline width, keepout/fixed layout) before starting autorouting.
- **Bounded Legalization & 3D Check**: Always bound legalization (`kce pcb legalize --max-dist 5 --strict`) and export STEP for 3D enclosure clearance checks after `tracemaker-place`.

## Deterministic Floorplan & Placement Gates

1. **CP-SAT Feasibility, Pose Export, Atomic PCB Apply, Cutline & Escape-Ring Capacity (`scripts/unsat_check.py`)**:
   - Stage-1 pure feasibility (`num_search_workers=1`, conservative `ceil` bounds with rotated bounding boxes) returning `sufficient_conflict_core` on UNSAT (`exit 3`); Stage-2 deterministic pose polish on SAT returning `poses: {ref: {x_mm, y_mm, rotation_deg, side}}`. Rejects `NaN`/`Inf` anywhere in spec (`exit 4`).
   - `--export-poses <poses.json>` writes solved poses atomically; `--apply-pcb <board.kicad_pcb>` losslessly updates footprint `(at x y rot)` AND rotates KiCad 9/10 board-absolute child `(pad)`/`(property)`/`(fp_text)` angles by `(new_rot - old_rot) % 360`, failing closed (`exit 4`) on side mismatch, missing refs, or failed `kicad-cli` reload.
   - Enforces physical non-overlap (`internal_clearance_mm >= 0`) inside `rigid_blocks`, clipped union-merged courtyard density pre-gate (`>70%` warn / `>85%` `exit 3`), **Cutline Routing Channel Capacity Gate** (`routing_budget`: `>85%` warn, `>100%` `exit 3 CONGESTION_CUTLINE_OVERFLOW`), and **Fine-Pitch Escape-Ring Gate** (`ESCAPE_RING_OVERFLOW` when component `pin_count`/`signal_pin_count` exceeds perimeter escape channels).
2. **2D Neumann Green's Function Thermal Surrogate (`scripts/thermal_green2d.py`)**:
   - Computes board hotspot $T_{\text{board}}$ (distinct from junction $T_j = T_{\text{board}} + P \cdot \Psi_{JB}$) using natural convection defaults (`h_top=10, h_bot=8 W/m²K`) and `--layers 2|4|6` (or `board.layers`) copper stackups.
   - Rejects `NaN`/`Inf`, out-of-board sources, `sources=[]`, or non-positive power (`exit 4`) and warns (or fails under `--strict-cooling`) on unbacked $h > 25\;\text{W/(m}^2\cdot\text{K)}$.
3. **Physical DFM, Spacing, THT & 2-Axis Capsule Slotted-PTH / VIPPO Gate (`scripts/placement_dfm_gate.py`)**:
   - Audits `.kicad_pcb` for:
     - **Assembly Side Policy** (`--sides single|double`): enforces single-sided SMT for Economic PCBA.
     - **JLCPCB 2026-09-09 Package-Pair Spacing**: exact body/pad minimums (`0402-0402: 0.15 mm`, `0402-QFN: 1.00 mm`, `QFN-QFN: 1.00 mm`, `QFP-QFP: 1.25 mm`, `BGA-BGA: 2.00 mm`).
     - **MLCC vs Electrolytic/Tantalum Edge Stress**: excludes electrolytic/tantalum/film caps and honors `--parts-lock parts.lock.json`; enforces MLCC `< 1.5 mm` hard (`exit 3`), `< 5.0 mm` review, and `--allowed-overhang-refs`.
     - **0402 Tombstone Symmetry**: flags asymmetric pads, wide/narrow trace imbalance, and one-sided direct thermal-sink vias within `0.65 mm`.
     - **Exact 2-Axis Capsule Slotted-PTH & Real-Disk VIPPO**: models round vias and rotated oval/slotted PTH pads accurately for BOTH annular ring (`>= 0.18 mm` 2L / `>= 0.13 mm` 4L+) and SMD pad-edge encroachment (excluding true `np_thru_hole` mechanical drills).
4. **3D ECAD-MCAD XCAF Enclosure Fit & Height-Keepout Gate (`scripts/mcad_fit_gate.py`)**:
   - Uses OpenCASCADE XCAF (`mcad-python` auto-re-exec from `pcb-python`) to preserve per-occurrence RefDes on shared STEP component prototypes (`C1..C5`), checking exact 3D collision (`MCAD_COLLISION`), full containment (`MCAD_CONTAINMENT`), exact minimum clearance (`MCAD_CLEARANCE_VIOLATION`), swept connector/plug insertion envelopes (`MCAD_ACCESS_ENVELOPE_VIOLATION`), and critical 3D model coverage (`exit 4`).
   - Exports enclosure lid/rib XY height-keepouts (`--export-height-keepouts`) directly consumable by `unsat_check.py`.
   - **KiCad STEP Export Contract**: ALWAYS export board STEP with `kicad-cli pcb export step --subst-models --user-origin 0x0mm --no-extra-pad-thickness`. **NEVER** pass `--fuse-shapes` (destroys RefDes occurrences) and **NEVER** treat `--min-distance` as a clearance guarantee!
5. **Zero Silkscreen-on-Pad / Body / Keepout Placer (`scripts/silk_placer.py`)**:
   - Blocks silkscreen over solder-mask openings (`+0.20 mm`), OTHER component bodies (`*.Fab`/`*.CrtYd`), large housings (`>= 6 mm`), and keepout zones (`F&B.Cu` inclusive).
   - Enforces exact `>= 0.30 mm` label-to-label gap, `>= 0.50 mm` edge inset, `>= 1.00 mm` height / `>= 0.15 mm` stroke, `0°/90°` orientation, rollback-safe `--apply` (never overwrites original PCB if post-audit fails), and zero-silk cheat guard (`exit 3`).

## Workflow Table

| Step | Script / Tool | Exit Gate |
|---|---|---|
| 1. Feasibility & Cutline | `scripts/unsat_check.py --input intent.json --export-poses poses.json --apply-pcb board.kicad_pcb` | `0` SAT+Applied / `3` UNSAT, Cutline or Escape-Ring Overflow |
| 2. 2D Thermal | `scripts/thermal_green2d.py --input thermal_spec.json --layers 4 --strict-cooling` | `0` PASS / `3` over-temp / `4` invalid |
| 3. Place & Legalize | `tracemaker-place --mode routable` + `kce pcb legalize --max-dist 5 --strict` | Zero overlap; STEP 3D Z-height verified |
| 4. Physical DFM | `scripts/placement_dfm_gate.py --pcb board.kicad_pcb --sides single --parts-lock parts.lock.json` | `0` PASS (0 spacing/VIPPO/annular/edge defects) |
| 5. 3D MCAD Fit | `scripts/mcad_fit_gate.py --board-step board.step --enclosure-step enc.step --pcb board.kicad_pcb` | `0` PASS / `3` collision, containment, clearance or access clash |
| 6. Clean Silk | `scripts/silk_placer.py --pcb board.kicad_pcb --apply` | `0` PASS (0 pad/body/keepout/text collisions) |

## Reference
See [COMMANDS.md](references/COMMANDS.md) for runnable `intent.json`/`routing_budget`/`thermal_spec.json` schemas, package-pair spacing matrix, THT/fiducial DFM rules, and 3 generic architecture archetypes.

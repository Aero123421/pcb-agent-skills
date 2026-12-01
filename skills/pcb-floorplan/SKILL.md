---
name: pcb-floorplan
description: Neuro-symbolic PCB floorplanning and placement using relational constraints (intent.json/groups.json), critical-20% anchor locking, rigid subcircuit protection (replicate[], BlockGroupDef, LayoutSync, bounded kce legalize), OR-Tools CP-SAT UNSAT conflict core analysis (unsat_check.py), 2D Neumann Green's function thermal surrogate (thermal_green2d.py), and multi-stage placement (py_placer, bga_fanout, tracemaker-place).
---

# PCB Neuro-Symbolic Floorplanning & Placement

Place components by emitting declarative geometric/electrical constraints — **never** by guessing raw `(x, y)` coordinates for dense boards — then verify feasibility, thermal budget, and routability deterministically.

## Core Principles

1. **Neuro-Symbolic Separation**:
   - The LLM authors `intent.json` / `groups.json` (board outline, keepouts, edge-locked connectors, proximity groups, rigid blocks, clearances, power dissipation).
   - Deterministic solvers (`unsat_check.py`, `thermal_green2d.py`, `py_placer`, `kce pcb legalize`) compute and validate coordinates.
2. **Critical 20% Lock, Edge-Stress Keepouts & Rigid Subcircuit Protection**:
   - First lock the critical 20%: board-edge connectors, mounting holes, antennas, crystals/oscillators, hot-loop buck/boost stages, and central MCU/BGA anchors.
   - Add perimeter edge-stress keepouts ($\ge 1.5\;\text{mm}$ inward from `Edge.Cuts`) for all **MLCC ceramic capacitors** to prevent depaneling flex cracks; place TVS/ESD clamps immediately adjacent to external connector pins.
   - Protect sensitive/replicated subcircuits using `replicate[]`, `BlockGroupDef`, and `LayoutSync` so placement optimization never tears apart matched analog/power topologies.
   - Always bound automated legalization: `kce pcb legalize --max-move 5 --strict` (prevents silent component teleportation).
3. **Pure Feasibility & Minimal UNSAT Core (`scripts/unsat_check.py`)**:
   - Runs OR-Tools CP-SAT in **pure feasibility mode** (NO objective function, `num_search_workers=1`) with named assumption literals on every constraint.
   - Automatically exempts intra-`rigid_block` component pairs from global `default_clearance_mm` overlap checks so tight buck/analog hot-loops with verified relative offsets do not trigger false UNSAT.
   - On UNSAT, `SufficientAssumptionsForInfeasibility()` returns the minimal conflicting constraint IDs — fix those specific constraints in `intent.json` instead of randomly nudging parts.
4. **Fast Thermal Surrogate (`scripts/thermal_green2d.py`)**:
   - Closed-form 2D Neumann Green's function ($K_0(m r)$ + method of images on insulated board edges) with effective FR-4/copper planar conductivity $k_{\text{eff}}$.
   - Evaluates hotspots and $\Delta T$ in milliseconds before committing to routing or 3D FEM.
5. **Multi-Stage Placement Pipeline (Placer Role Split)**:
   - **Global & Refinement Placement (`tracemaker-place --mode routable`)**: Primary fast global/refinement placer (<2 s, large HPWL and crossing reductions). **Explicit Caveat**: `tracemaker-place` does **NOT** enforce full 3D mechanical/enclosure height envelopes — always follow with a 3D STEP/courtyard Z-height check against the enclosure!
   - **Fine-Pitch Escape & Multi-Seed SA (`py_placer/place_simple.py` + `bga_fanout.py` + `place_fanout_clearance.py`)**: Use when 12-seed SA + Rust A* `--quick 2` routability scoring or dense BGA/QFN escape validation is needed.
   - **Surgical Single-Part Legality Gate (`krt-place` / `place_pose.py --snap`)**: Reserve for final single-component moves (~50 s on 200+ part boards); atomically refuses keepout/fiducial overlaps (`exit 4`) rather than silently violating rules.

## Workflow & Scripts

| Step | Tool / Script | Output & Gate |
|---|---|---|
| 1. Author intent | `intent.json`, `groups.json`, `thermal_spec.json` | Declarative constraints only; critical 20% locked |
| 2. Feasibility & UNSAT core | `scripts/unsat_check.py --input intent.json` | Pure JSON (`SAT` exit `0` / `UNSAT` + `conflict_core` exit `3`) |
| 3. Thermal screening | `scripts/thermal_green2d.py --input thermal_spec.json` | Pure JSON (`delta_t_c`, `hotspots`; exit `0` pass / `3` over-temp) |
| 4. Multi-stage placement | `py_placer` + `bga_fanout.py` + `place_fanout_clearance.py` (or `tracemaker-place --mode routable` + 3D height check) | Routable placement with verified escape channels |
| 5. Bounded legalize | `kce pcb legalize --max-move 5 --strict` + `LayoutSync` | Zero courtyard overlaps; rigid blocks intact |

## Reference

See [COMMANDS.md](references/COMMANDS.md) for `intent.json` and `thermal_spec.json` schemas, exact CLI flags, interpreter selection (`PCB_TOOLS_PYTHON`), and 3D height check commands.

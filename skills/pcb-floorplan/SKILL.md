---
name: pcb-floorplan
description: "Plan and verify KiCad PCB placement with enclosure STEP height keepouts, CP-SAT feasibility and pin escape capacity, pre-route thermal checks, assembly DFM, 3D clearance and access, and silkscreen placement."
---

# PCB floorplan and placement · v6.2.1

**Minute 1, before placing components.** When an enclosure STEP is supplied, extract conservatively inflated lid and rib height limits in KiCad board coordinates (`--board-bounds-mm` is required; returns `EXPORTED_NOT_A_FIT_CHECK`, never a full 3D fit `PASS`). Supply enclosure `registration` in `--spec` if its origin differs from the board. Feed the exported keepouts and each component's `depth_mm` + `mount_height_mm` into the first placement solve.

```sh
mcad-python scripts/mcad_fit_gate.py --enclosure-step enc.step --board-bounds-mm 0,0,65,45 --export-height-keepouts keepouts.json
pcb-python scripts/unsat_check.py --input intent.json --height-keepouts keepouts.json --export-poses poses.json --apply-pcb board.kicad_pcb
```

For JSON inputs, inspect [SCHEMAS.md](references/SCHEMAS.md) or generate a starter template with `--example-spec` (then customize for your board and remove `"_example_template": true`, which gates reject with exit 4). Never read Python source to guess keys. Check [TOOLCHAIN_GOTCHAS.md](references/TOOLCHAIN_GOTCHAS.md) for KiCad 10, OCCT 8 and `kce` pitfalls.

1. **Check fit and routing capacity.** Describe fixed connectors, rigid blocks, courtyards, cutlines and fine-pitch escapes (`pin_count`/`pitch_mm`; `pin_count: 0` is cleanly skipped for mechanical parts) in the intent. On exit 3 inspect `sufficient_conflict_core`, `CONGESTION_CUTLINE_OVERFLOW` or `ESCAPE_RING_OVERFLOW` and change the conflicting constraint. Inspect `FINE_PITCH_HEAVY_COPPER_ESCAPE_RISK` warnings when heavy-copper outer rules (`outer_copper_oz >= 2.0`, or both `track_width_mm >= 0.19` and `clearance_mm >= 0.19`) meet fine-pitch (`<= 0.55 mm`) QFN/LQFP/TSSOP packages, and note `SOLVER_VERIFY_ONLY_ALL_FIXED` when all components are locked. Pose application leaves `fixed: true` components untouched, rotates child pad and text angles, and reloads the PCB.
2. **Place and legalize.** Bound displacement with `kce pcb legalize --max-dist 5 --strict`. Recheck enclosure clearance and connector insertion after moving footprints. Export assembly STEP with `kicad-cli pcb export step --subst-models --user-origin 0x0mm --no-extra-pad-thickness`. Avoid `--fuse-shapes` so XCAF retains reference designators.
3. **Run the mandatory thermal check before bulk routing.** Use the placed coordinates (set `board.origin_x_mm` and `board.origin_y_mm` when using KiCad absolute coordinates), actual stackup, source power and applicable cooling conditions. Run `pcb-python scripts/thermal_green2d.py --input thermal_spec.json --strict-cooling`. Check the 2D board-surface hotspot estimate (not semiconductor $T_j$) and inspect `spec_relaxations` (`THERMAL_H_OPTIMISTIC` flags `h_top > 10` or `h_bot > 8 W/m²K` without `forced_airflow: true` or `heatsink_attached: true`). Move or spread hot components and rerun if the limit is exceeded.
4. **Audit the placed board.** Run `placement_dfm_gate.py --pcb board.kicad_pcb --sides single --parts-lock parts.lock.json` for single-sided assembly. Check package spacing, MLCC edge stress, tombstoning, slotted PTH annular rings, vias on pads, exposed-pad paste coverage, and `FINE_PITCH_HEAVY_COPPER_ESCAPE_RISK` (2oz outer + fine-pitch fanout). Run `mcad_fit_gate.py --board-step board.step --enclosure-step enc.step --pcb board.kicad_pcb --spec mcad_spec.json` for model coverage, collision, containment, clearance, connector-anchored access envelopes (`envelope_details`, `connector_ref`, `preset: "usb_c_overmold"` / `"terminal_block_plug"`, recess check `MCAD_RECEPTACLE_RECESS`), and `spec_relaxations` (`SPEC_RELAXED`, `MCAD_ZERO_TOLERANCE_ASSUMED`).
5. **Finish silkscreen after electrical routing checks.** Run `silk_placer.py --pcb board.kicad_pcb --apply` and inspect the post-apply audit for text, pads, housings, keepouts and edge clearances.

See the placement, thermal and assembly recipes in [COMMANDS.md](references/COMMANDS.md).

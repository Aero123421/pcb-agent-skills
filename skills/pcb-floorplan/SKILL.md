---
name: pcb-floorplan
description: "Plan and verify KiCad 9/10 placement via pcbx: STEP keepouts, 3-stage CP-SAT/CEGAR/LNS placement, connector mating-vector & 3D model checks, MCAD 3D fit, thermal, DFM, and association-bounded silkscreen."
---

# PCB Floorplan & Placement · v7.1.0

**Anti-abort rule:** Stop ONLY on exit 1 (no fallback), exit 5 (tamper/unsound), exit 6 (needs external/host signoff), or contradictory requirements; exit 3/4 means localized work remains — follow `CONTINUE:` / `next_actions`.

**Contract:** Use `pcbx place`, `pcbx silk`, `pcbx check`, and `pcbx edit` (`scripts/*.py` remain callable directly). Never read internal script source unless debugging a tool bug (`pcbx explain <CODE>`, `--help`, `--example-spec`). Never write custom CP-SAT, placement, or silkscreen scripts — `pcbx place solve` and `pcbx silk place` run inside atomic `BoardTransaction` mirrors.

```sh
pcbx check mcad --enclosure-step enc.step --board-bounds-mm 0,0,65,45 --export-height-keepouts verify/keepouts.json
pcbx place solve --from-pcb board.kicad_pcb --mode synthesize --height-keepouts verify/keepouts.json --apply-pcb board.kicad_pcb
pcbx check thermal --pcb board.kicad_pcb --spec sim/thermal_spec.json --strict-cooling
pcbx check dfm --pcb board.kicad_pcb --sides single --parts-lock parts.lock.json
pcbx check mcad --board-step board.step --enclosure-step enc.step --pcb board.kicad_pcb --spec verify/mcad_spec.json
pcbx silk place --pcb board.kicad_pcb --normalize-font --fix-graphic-stroke
```

1. **Minute-1 keepouts.** Export enclosure STEP height keepouts before placing (`--board-bounds-mm` required; returns `EXPORTED_NOT_A_FIT_CHECK`). Verify STEP Y-flip (`Y_step = -Y_kicad`) on an asymmetric feature.
2. **3-Stage Placement (`pcbx place solve`).** `--from-pcb` extracts rotated courtyards, exact polygons, pads, nets, and `edge_overhang`. Modes: `synthesize`, `legalize`, `refine`, `verify`. Prefer single-sided assembly; keep edge connector mouths facing outward with `>=4 mm` wire-entry clearance and real 3D STEP/WRL models (no bare pads).
3. **Thermal, DFM & MCAD.** Run `pcbx check thermal` (2D or `thermal-3d` FEM; never invent `h`) and `pcbx check dfm` (connector orientation, entry clearance, 3D model coverage, MLCC flex, VIPPO, 2 oz escape). Export STEP with `--subst-models --user-origin 0x0mm --no-extra-pad-thickness`; `pcbx check mcad` checks collision, clearance, and offset tamper.
4. **Association-bounded silkscreen.** Run `pcbx silk place` (`<=2.5 mm` passive / `<=4.0 mm` IC tether, same-moat domain lock, 3D overhang avoidance, monotonic edge order). Print `+`/`-` polarity & accurate port legends right beside their connectors (never swap `SWD`/`SPI` or leave stale titles). Never strip RefDes/Pin-1 silk.

Refs: [COMMANDS.md](references/COMMANDS.md), [SCHEMAS.md](references/SCHEMAS.md), [TOOLCHAIN_GOTCHAS.md](references/TOOLCHAIN_GOTCHAS.md).

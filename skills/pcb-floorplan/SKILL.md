---
name: pcb-floorplan
description: "Plan and verify KiCad 9/10 placement via pcbx: STEP height keepouts, 3-stage CP-SAT/CEGAR/LNS placement, MCAD 3D fit with counterfactual offset checks, 2D/3D thermal, DFM, and CP-SAT silkscreen."
---

# PCB Floorplan & Placement · v7.0.0

**Anti-abort rule:** Stop ONLY on exit 1 (no fallback), exit 5 (tamper/unsound), exit 6 (needs external/host signoff), or contradictory requirements; exit 3/4 means localized work remains — follow `CONTINUE:` / `next_actions`.

**Contract:** Use `pcbx place`, `pcbx silk`, `pcbx check`, and `pcbx edit` (underlying `scripts/*.py` remain callable directly). Never read internal skill script source unless debugging a tool bug (`pcbx explain <CODE>`, `--help`, `--example-spec`). Never write custom CP-SAT, placement, or silkscreen scripts — `pcbx place solve` and `pcbx silk place` run inside atomic `BoardTransaction` mirrors.

```sh
pcbx check mcad --enclosure-step enc.step --board-bounds-mm 0,0,65,45 --export-height-keepouts verify/keepouts.json
pcbx place solve --from-pcb board.kicad_pcb --mode synthesize --height-keepouts verify/keepouts.json --apply-pcb board.kicad_pcb
pcbx check thermal --pcb board.kicad_pcb --spec sim/thermal_spec.json --strict-cooling
pcbx check dfm --pcb board.kicad_pcb --sides single --parts-lock parts.lock.json
pcbx check mcad --board-step board.step --enclosure-step enc.step --pcb board.kicad_pcb --spec verify/mcad_spec.json
pcbx silk place --pcb board.kicad_pcb --normalize-font --fix-graphic-stroke
```

1. **Minute-1 keepouts.** Export enclosure STEP height keepouts before placing (`--board-bounds-mm` required; returns `EXPORTED_NOT_A_FIT_CHECK`). Verify STEP Y-flip (`Y_step = -Y_kicad`) on an asymmetric feature.
2. **3-Stage Placement (`pcbx place solve`).** `--from-pcb` extracts asymmetric rotated courtyards, exact polygons, pads, nets, and inferred `edge_overhang`. Modes: `synthesize` (Dirichlet Laplacian + thermal repulsion -> pin-center HPWL CP-SAT + exact-polygon/analytic-circle CEGAR), `legalize`, `refine` (LNS HPWL), `verify`. Check `sufficient_conflict_core`, `relaxation_suggestions`, cutlines, and `ESCAPE_RING_OVERFLOW` on exit 3.
3. **Pre-route thermal & DFM.** Run `pcbx check thermal` (2D fast or `thermal-3d` FEM with multi-wall enclosure $\Delta T$ and PCB auto-extract) before bulk routing; never assume unbacked `h`. Run `pcbx check dfm` for spacing, MLCC flex, slotted PTH, VIPPO, and 2 oz fine-pitch escape risk.
4. **3D MCAD & silkscreen.** Export STEP with `--subst-models --user-origin 0x0mm --no-extra-pad-thickness` (no `--fuse-shapes`); `pcbx check mcad` audits collision, containment, clearance, envelopes, and counterfactual offset tamper. Post-route, run `pcbx silk place` (ambiguity penalty, KiCad 10 `unlocked`, `--commit-feasible`). Never strip RefDes/Pin-1 silk.

Refs: [COMMANDS.md](references/COMMANDS.md), [SCHEMAS.md](references/SCHEMAS.md), [TOOLCHAIN_GOTCHAS.md](references/TOOLCHAIN_GOTCHAS.md).

---
name: pcb-floorplan
description: "Plan and verify KiCad 9/10 placement via pcbx: STEP keepouts, 3-stage CP-SAT/CEGAR/LNS placement, connector mating-vector & 3D model checks, MCAD 3D fit, thermal, DFM, and association-bounded silkscreen."
---

# PCB Floorplan & Placement · v7.2.0

**Anti-abort rule:** Stop ONLY on exit 1 (no fallback), exit 5 (tamper/unsound), exit 6 (needs external/host signoff), or contradictory requirements; exit 3/4 means localized work remains — follow `CONTINUE:` / `next_actions`.

**Contract:** Use `pcbx place`, `silk`, `check`, `board sync`, `edit` (`scripts/*.py` callable directly); inspect flags via `pcbx help <verb> --card` (`<=25` lines), `pcbx explain <CODE>`, `--example-spec`. **NEVER call raw `pcbnew` `BOARD.Remove()` or SWIG iterators (KiCad 10 SIGSEGV hazard) — use `pcbx board sync` / `pcbx edit`.** Never write custom CP-SAT/placement/silk scripts.

```sh
pcbx board sync --sch root.kicad_sch --pcb board.kicad_pcb
pcbx check mcad --enclosure-step enc.step --board-bounds-mm 0,0,65,45 --export-height-keepouts verify/keepouts.json
pcbx place solve --from-pcb board.kicad_pcb --mode synthesize --height-keepouts verify/keepouts.json --apply-pcb board.kicad_pcb
pcbx check thermal --pcb board.kicad_pcb --spec sim/thermal_spec.json --strict-cooling
pcbx check dfm --pcb board.kicad_pcb --sides single --parts-lock parts.lock.json
pcbx check mcad --board-step board.step --enclosure-step enc.step --pcb board.kicad_pcb --spec verify/mcad_spec.json
pcbx silk place --pcb board.kicad_pcb --normalize-font --fix-graphic-stroke
pcbx silk legend --pcb board.kicad_pcb --anchor J1 --text "USB-C"
```

1. **Minute-1 keepouts.** Export enclosure STEP keepouts first (`--board-bounds-mm`; returns `EXPORTED_NOT_A_FIT_CHECK`). Verify STEP Y-flip (`Y_step = -Y_kicad`) on an asymmetric feature.
2. **3-Stage Placement (`pcbx place solve`).** `--from-pcb` extracts courtyards, polygons, pads, nets, and `edge_overhang`. Modes: `synthesize`, `legalize`, `refine`, `verify`. Prefer single-sided assembly; face edge connector mouths outward with `>=4 mm` entry clearance and real 3D STEP/WRL models.
3. **Thermal, DFM & MCAD.** Run `pcbx check thermal` (2D/`thermal-3d`; never invent `h`) and `pcbx check dfm` (connector orientation, entry clearance, 3D models, MLCC flex, VIPPO, 2 oz escape). Export STEP with `--subst-models --user-origin 0x0mm --no-extra-pad-thickness`; `pcbx check mcad` audits fit and offset tamper.
4. **Same-side silkscreen.** Run `pcbx silk place` (`<=2.5 mm` passive / `<=4.0 mm` IC tether, same-moat lock, overhang avoidance, monotonic edge order). **NEVER move `F.Cu` RefDes onto `B.SilkS` (`SILK_OPPOSITE_MOUNT_SIDE`, max 5% explicit waiver).** Add port/polarity legends with `pcbx silk legend --anchor <REF> --text <TXT>`; never strip RefDes/Pin-1 silk.

Refs: [COMMANDS.md](references/COMMANDS.md), [SCHEMAS.md](references/SCHEMAS.md), [TOOLCHAIN_GOTCHAS.md](references/TOOLCHAIN_GOTCHAS.md).

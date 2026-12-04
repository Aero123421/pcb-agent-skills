---
name: pcb-route
description: "Route KiCad 9/10 PCBs via pcbx in isolated BoardTransactions: pre-route IPC-2152 power pours, layer-enforced routing, coupled diff-pairs, 2oz fanout, copper/isolation audits, stitching, via-banks, DC-IR, return-path, and EMC."
---

# PCB Routing & Copper Repair · v7.1.0

**Anti-abort rule:** Stop ONLY on exit 1 (no fallback), exit 5 (tamper/unsound), exit 6 (needs external/host signoff), or contradictory requirements; exit 3/4 means localized work remains — follow `CONTINUE:` / `next_actions`.

**Contract:** Use `pcbx route` and `pcbx check` (`scripts/*.py` remain callable directly). Never read internal script source unless debugging a tool bug (`pcbx explain <CODE>`, `--help`, `--example-spec`). Never write bespoke router/cleaner/stitcher/via-bank scripts — `pcbx route` runs atomically inside `BoardTransaction` mirrors with `.pcbx-tx.lock` / `.pcb-route.lock`.

```sh
pcbx route power-pour --pcb board.kicad_pcb --power-net VBUS:10.0 --copper-oz 2.0
pcbx route fanout --pcb board.kicad_pcb --fanout-refs U1
pcbx route run --pcb board.kicad_pcb --layers auto --diff-pairs DP,DN --emc-spec verify/emc_spec.json --lock-coupled-diff-pairs
pcbx route clean --pcb board.kicad_pcb
pcbx route stitch --pcb board.kicad_pcb --stitch-nets GND
pcbx route via-bank --pcb board.kicad_pcb --net VBUS --target-a 6.0 --near U2
pcbx check copper --pcb board.kicad_pcb --out verify/copper_audit.json
pcbx check dc-ir --pcb board.kicad_pcb --spec verify/dc_ir_spec.json --out verify/dc_ir.json
pcbx check return --pcb board.kicad_pcb --spec verify/return_spec.json --out verify/return.json
pcbx check emc --pcb board.kicad_pcb --spec verify/emc_spec.json --parts-lock parts.lock.json --out verify/emc.json
```

1. **Power pours & 2 oz fanout FIRST.** For `>=3 A` nets, run `pcbx route power-pour` before signal routing to synthesize single-piece IPC-2152 copper zones and outer-layer keepouts under power inductors. Size off-pad via banks (`N >= ceil(I / 0.8 A)`) and run `dc-ir --plan`. On 2 oz `<=0.5 mm` pitch ICs, run `pcbx route fanout` first.
2. **Layers & coupled diff chains.** Pass `--layers auto` (keep plane layers track-free: `FORBIDDEN_LAYER_TRACKS` / `VIPPO_INCREASE`). Never pre-lock uncoupled P/N traces; use `--diff-pairs` + `--emc-spec` + `--lock-coupled-diff-pairs` for octilinear chains + trombone skew.
3. **Repair & copper craftsmanship.** `route run` escalates on stagnation, refills zones, and ranks blockers. Follow with `clean`, `stitch` (`polylabel`), `via-bank`, and `pcbx check copper` (zone unity, inductor keepout, isolation-barrier mounting-hole/creepage pinch, Kelvin pair length, analog ground voids). Never export with `opens > 0`.
4. **Post-route gates.** Run `dc-ir`, `return` (`0.75 mm` launch exclusion, `2.5 mm` cap), and `emc` before silkscreen/Gerbers. Never relax thresholds.

Refs: [COMMANDS.md](references/COMMANDS.md), [SCHEMAS.md](references/SCHEMAS.md).

---
name: pcb-route
description: "Route KiCad 9/10 PCBs via pcbx in isolated BoardTransactions: layer-enforced routing, coupled diff-pair chains, 2oz fanout, copper cleanup, polylabel GND stitching, via-banks, DC-IR, return-path, and EMC/SI."
---

# PCB Routing & Copper Repair · v7.0.0

**Anti-abort rule:** Stop ONLY on exit 1 (no fallback), exit 5 (tamper/unsound), exit 6 (needs external/host signoff), or contradictory requirements; exit 3/4 means localized work remains — follow `CONTINUE:` / `next_actions`.

**Contract:** Use `pcbx route` and `pcbx check` (underlying `scripts/*.py` remain callable directly). Never read internal skill script source unless debugging a tool bug (`pcbx explain <CODE>`, `--help`, `--example-spec`). Never write bespoke router/cleaner/stitcher/via-bank scripts — `pcbx route` runs atomically inside `BoardTransaction` mirrors with `.pcbx-tx.lock` / `.pcb-route.lock`.

```sh
pcbx route fanout --pcb board.kicad_pcb --fanout-refs U1
pcbx route run --pcb board.kicad_pcb --layers auto --diff-pairs DP,DN --emc-spec verify/emc_spec.json --lock-coupled-diff-pairs
pcbx route clean --pcb board.kicad_pcb
pcbx route stitch --pcb board.kicad_pcb --stitch-nets GND
pcbx route via-bank --pcb board.kicad_pcb --net VBUS --target-a 6.0 --near U2
pcbx check dc-ir --pcb board.kicad_pcb --spec verify/dc_ir_spec.json --out verify/dc_ir.json
pcbx check return --pcb board.kicad_pcb --spec verify/return_spec.json --out verify/return.json
pcbx check emc --pcb board.kicad_pcb --spec verify/emc_spec.json --parts-lock parts.lock.json --out verify/emc.json
```

1. **Power vias & 2 oz fanout.** Size off-pad via banks (`N >= ceil(I / 0.8 A)`) and run `pcbx check dc-ir --pcb board.kicad_pcb --plan` for `power_path_nets` and `single_via_bottlenecks`. On 2 oz outer copper with `<= 0.5 mm` pitch ICs, run `pcbx route fanout` first.
2. **Layers & coupled diff chains.** Pass `--layers auto` (or `F.Cu,B.Cu`) so plane layers stay track-free (`FORBIDDEN_LAYER_TRACKS` / `VIPPO_INCREASE`). Never pre-lock uncoupled P/N traces. `--diff-pairs` + `--emc-spec` + `--lock-coupled-diff-pairs` infers `Connector -> TVS -> Series -> IC`, routes octilinear pairs + trombone skew, and locks passing spans.
3. **Stagnation ladder & repair.** `pcbx route run` escalates backends on `--stagnation-timeout-s`, enforces 2-strike anti-churn, refills/saves zones, and ranks `unrouted_blockers`. Use `pcbx route clean` (stubs/loops/dead vias), `stitch` (`polylabel` GND islands), and `via-bank` (parallel vias + dual-layer straps).
4. **Post-route gates.** Run `dc-ir` (multi-net `series_bridges`/`commutation_paths` + min-cut), `return` (`launch_pad_exclusion_mm` `0.75 mm`, cap `2.5 mm`), and `emc` before silkscreen/Gerbers. Never relax thresholds.

Refs: [COMMANDS.md](references/COMMANDS.md), [SCHEMAS.md](references/SCHEMAS.md), [TOOLCHAIN_GOTCHAS.md](references/TOOLCHAIN_GOTCHAS.md).

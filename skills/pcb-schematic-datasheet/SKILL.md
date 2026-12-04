---
name: pcb-schematic-datasheet
description: "Author and audit KiCad 9/10 schematics via pcbx: bounded datasheet fetch/attestation, parts.lock.json checks, schematic visual/wire-ratio DRC, Design IR and intent init, analog SPICE, and ERC."
---

# Schematic & Datasheet Grounding · v7.2.0

**Anti-abort rule:** Stop ONLY on exit 1 (no fallback), exit 5 (tamper/unsound), exit 6 (needs external/host signoff), or contradictory requirements; exit 3/4 means localized work remains — follow `CONTINUE:` / `next_actions`.

**Contract:** Use `pcbx` (`scripts/*.py` remain callable directly). Never read internal script source unless debugging a tool bug — use `pcbx help <verb> --card` (compact `<= 25`-line card; avoid huge `--help` dumps), `pcbx explain <CODE>`, and `--example-spec`. Remove `"_example_template": true` before running templates. Never re-invent placement/routing/silk/gate scripts.

```sh
pcbx doctor --project . && pcbx help datasheet --card
pcbx fetch-datasheet --url <URL> --mpn <MPN> --out datasheets/<MPN>.pdf
pcbx datasheet facts --input datasheets/<MPN>.pdf --require pin_configuration,abs_max_ratings,thermal_resistance --render-unresolved-pages [dir] --strict --out verify/ds_<MPN>.json
pcbx lib variants <MPN> && pcbx lib show-symbol <LIB:NAME>
pcbx lock check --lock parts.lock.json --project-dir . --out verify/parts_lock.json
pcbx check spice --input sim/afe.sim.json --sch root.kicad_sch --compat psa --out verify/spice.json
pcbx check sch-visual --sch root.kicad_sch --out verify/sch_visual.json
pcbx ir build --project-dir . && pcbx intent init --project-dir .
```

1. **Ground parts (L1–L6).** Fetch PDFs via `pcbx fetch-datasheet` (20 s timeout, `%PDF-`/`%%EOF` check, 3-retry part budget). Run `pcbx datasheet facts` with `--require` per part class. For graphical pinouts, pass `--render-unresolved-pages [dir]` (defaults to `verify/datasheet_pages`) and attest via `pcbx datasheet attest --attest pinmap.json --page <N>` (SHA-256). Never guess specs (`CANNOT_VERIFY` scopes to that part/block).
2. **Validate `parts.lock.json`.** Query symbols via `pcbx lib variants` / `show-symbol` / `diff-symbol` (SQLite cache; no Docker). `pcbx lock check` enforces pin/pad parity, `MPN_SYMBOL_VARIANT_MISMATCH`, local symbol fidelity, AF pins (`--firmware-pinout`), connector thickness, `OUTPUT_CAP_OUT_OF_RANGE`, isolation, MLCC derating (`>=1.5x`/`2x`), and JLC stock.
3. **Author readable schematics & build IR.** Wire intra-block loops directly (no pin-to-label "label-soup" grids), use `power:*` symbols, wire real hierarchical sheet pins (no empty boxes), and avoid text/wire overlaps. Run `pcbx check spice --compat psa` on analog blocks using vendor PSpice macro-models, `LC_ALL=C kicad-cli sch erc --format json --severity-all --exit-code-violations root.kicad_sch`, `pcbx check sch-visual`, then `pcbx ir build` + `pcbx intent init` (zero `"_todo"`).

Refs: [COMMANDS.md](references/COMMANDS.md), [SCHEMAS.md](references/SCHEMAS.md).

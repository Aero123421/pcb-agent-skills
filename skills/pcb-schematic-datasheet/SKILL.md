---
name: pcb-schematic-datasheet
description: "Author and audit KiCad 9/10 schematics via pcbx: bounded datasheet fetch/attestation, parts.lock.json variant/AF/cap/isolation checks, Design IR and intent init, analog SPICE, ERC, and firmware parity."
---

# Schematic & Datasheet Grounding · v7.0.0

**Anti-abort rule:** Stop ONLY on exit 1 (no fallback), exit 5 (tamper/unsound), exit 6 (needs external/host signoff), or contradictory requirements; exit 3/4 means localized work remains — follow `CONTINUE:` / `next_actions`.

**Contract:** Use `pcbx` (underlying `scripts/*.py` remain callable directly). Never read internal skill script source unless debugging a tool bug — `pcbx explain <CODE>`, `--help`, and `--example-spec` are the contract. Remove `"_example_template": true` before running any template. Never re-invent placement/routing/silk/gate scripts from scratch.

```sh
pcbx doctor --project .
pcbx fetch-datasheet --url <URL> --mpn <MPN> --out datasheets/<MPN>.pdf
pcbx datasheet facts --input datasheets/<MPN>.pdf --require pin_configuration,abs_max_ratings,thermal_resistance --strict --out verify/ds_<MPN>.json
pcbx lib variants <MPN> && pcbx lib show-symbol <LIB:NAME>
pcbx lock check --lock parts.lock.json --project-dir . --out verify/parts_lock.json
pcbx ir build --project-dir . && pcbx intent init --project-dir .
```

1. **Ground parts via L1–L6 ladder.** Fetch PDFs with `pcbx fetch-datasheet` (20 s timeout, `%PDF-`/`%%EOF` validation, 3-retry part-scoped budget). Run `pcbx datasheet facts` with `--require` scoped to part class. For graphical pinouts, render pages (`--render-unresolved-pages`) and verify deterministically via `pcbx datasheet attest --input datasheets/<MPN>.pdf --attest pinmap.json --page <N>` (SHA-256 bound). Never guess missing specs (`CANNOT_VERIFY` scopes to that part/block — continue independent work).
2. **Validate `parts.lock.json`.** Query official symbols via `pcbx lib variants` / `show-symbol` / `diff-symbol` (shared SQLite cache; never invoke Docker). `pcbx lock check` enforces pin/pad parity, MPN variant match (`MPN_SYMBOL_VARIANT_MISMATCH`), local symbol fidelity, alternate functions (`--firmware-pinout`), connector PCB thickness protrusion, netlist-computed output capacitance (`OUTPUT_CAP_OUT_OF_RANGE`), isolation withstand, MLCC derating (`>=1.5x`/`2x`), and JLC stock (`jlc-catalog`).
3. **Author, simulate analog blocks, and build IR.** Author deterministically (`kce` or ECO patch; use `pcbx archive` instead of `rm`). Run `pcbx check spice` on every analog amplifier, TIA, filter, current-sense, or reference circuit before freezing schematics. Run `LC_ALL=C kicad-cli sch erc --format json --severity-all --exit-code-violations root.kicad_sch`, then `pcbx ir build` and `pcbx intent init` (resolve all `"_todo"` entries in `design.intent.json`).

See [COMMANDS.md](references/COMMANDS.md), [SCHEMAS.md](references/SCHEMAS.md), and [TOOLCHAIN_GOTCHAS.md](references/TOOLCHAIN_GOTCHAS.md).

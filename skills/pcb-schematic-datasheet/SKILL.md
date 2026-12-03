---
name: pcb-schematic-datasheet
description: "Author and audit KiCad 9/10 schematics and ECOs using verified datasheet facts, a parts lock, symbol-to-footprint pin and package checks, deterministic authoring, ERC and firmware pinout comparison."
---

# Schematic and datasheet grounding · v6.2.1

Start a new board by checking the toolchain and datasheets, locking the selected parts, and saving and ERC-reloading the root schematic. For JSON inputs run `<script> --example-spec` or read [SCHEMAS.md](references/SCHEMAS.md). Never read Python source to guess keys. Every `--example-spec` template includes `"_example_template": true`; replace placeholder values with your actual design data and remove `"_example_template"` before running (unmodified templates fail closed with exit 4 `EXAMPLE_SPEC_UNMODIFIED`). Consult [TOOLCHAIN_GOTCHAS.md](../pcb-floorplan/references/TOOLCHAIN_GOTCHAS.md) for KiCad 10, OCCT 8 and `kce` pitfalls.

```sh
pcb-python scripts/extract_datasheet_facts.py --input datasheet.pdf \
  --require pin_configuration,abs_max_ratings,thermal_resistance --strict --out datasheet_facts.json
pcb-python scripts/parts_lock.py --example-spec > lock-template.json
# Edit lock-template.json for your board and remove "_example_template" -> parts.lock.json
pcb-python scripts/parts_lock.py --lock parts.lock.json --out parts-report.json
```

Use `--out <path>` for machine-readable reports. Preserve `tool_sha256`, `spec_sha256`, `findings`, status and exit code with the design evidence.

1. **Ground the circuit in the datasheet.** Verify pin numbers and functions, absolute maximum ratings, thermal pads, boot pulls, sequencing and feedback calculations. Scope `--require` to the part class (for example `pin_configuration,abs_max_ratings,thermal_resistance` for ICs/regulators, or `abs_max_ratings` for passives/connectors) because omitting `--require` demands all seven built-in keys. `extract_datasheet_facts.py` applies Unicode NFKC normalization so symbols such as `℃/W` normalize to `°C/W`. Pin configuration requires at least two distinct verified pin numbers in a pin table; `abs_max_ratings` requires `Absolute Maximum` section context (never Recommended Operating rows). Resolve `PARTIAL` or `CANNOT_VERIFY` using the pinout figure or official symbol. Scope unresolved evidence to the affected part or block and continue independent work.
2. **Validate the parts lock.** Use `jlc-catalog` for stock-tier lookup and `kicad-sym-pack` for project-local symbols. Confirm numbered symbol pins against footprint pads, polarity-sensitive pin functions, package span, resistance-value-specific shunt footprints (e.g., 2 mΩ vs 5 mΩ metal-strip shunts have different terminal pad lengths!), LDO/voltage-reference stability capacitance via `output_cap_uf_range` + `net_total_cap_uf` (`OUTPUT_CAP_OUT_OF_RANGE` exit 3), and MLCC derating. Record unresolved stock confirmation for release. Document assumptions and any safer higher-rated substitutions with the calculation.
3. **Author, simulate analog blocks, and reload early.** Use `kce project new`, `kce sch apply intent.json --power-flags`, an ECO patch or SKiDL. Back up before edits. **Mandatory analog functional gate:** run `spice_mc_gate.py` functional DC/AC transfer checks on ANY analog amplifier, TIA, active filter, current-sense, or voltage-reference circuit to verify non-zero signal gain/current and operating point BEFORE finalizing the schematic. Run `LC_ALL=C kicad-cli sch erc --format json --severity-all --exit-code-violations root.kicad_sch`. Resolve unwaived errors, verify KLC and firmware pin maps, and check connector → TVS → series protection → IC, bypass paths, Kelvin sensing, pulls and test access. Never strip component `SilkS` RefDes/Pin-1 markers or relax gate thresholds without explicit engineering justification.
4. **Choose the verification mode.** Use `modify` or `new-sealed` with a human/CI-sealed external oracle. For a 0→1 design without an oracle, target `--mode new-audit --tier milestone` (exit 0, `release_ready=false` until an external oracle is sealed by a human or CI). Never call `--generate-oracle` from an autonomous agent. Keep part, block, board and release blockers scoped. For a suspected parser defect, compare with native KiCad, time-box diagnosis to three minutes and record `TOOL_DEFECT_SUSPECTED`. Preserve the electrical intent and reserve time for verification and fab export.

See the authoring, ERC and netlist recipes in [COMMANDS.md](references/COMMANDS.md).

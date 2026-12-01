---
name: pcb-schematic-datasheet
description: "Author and audit KiCad schematics from 0->1 or incremental updates using quantitative pdftotext datasheet grounding (CANNOT_VERIFY gate), parts.lock.json validation (jlc-catalog offline lookup, kicad-sym-pack, mechanical symbol-vs-footprint pin/pad matching, MLCC derating), deterministic kce/SKiDL authoring, and multi-stage ERC/kicad-happy/KLC/firmware pinout verification. Use before PCB floorplanning or whenever selecting parts or editing schematics."
---

# PCB Schematic & Datasheet Grounding (0->1 Stages 1-2)

Produce verifiable, diff-clean schematics grounded strictly in primary datasheets, pinned libraries, and mechanically pin-checked footprints before touching PCB layout.

## 0->1 End-to-End Flow (Coarse-Grained Stages)

1. **Lock Parts & Datasheets** (`extract_datasheet_facts.py` + `parts_lock.py` + `jlc-catalog` + `kicad-sym-pack`)
2. **Author Deterministic Schematic** (`kce sch apply --stable-uuids` / `SKiDL`, ERC + `kicad-happy` + KLC + firmware pinout diff)
3. **Floorplan & Placement** (`pcb-floorplan`: `unsat_check.py`, `thermal_green2d.py`, `placement_dfm_gate.py`, `silk_placer.py`)
4. **Staged Routing & EMC** (`pcb-route`: solid reference planes, `krt-route --escalation none`, `tracemaker`, return-path & copper hygiene)
5. **Anti-Tamper Verify & Sim** (`pcb-verify-sim`: `verify.sh`, `sentinel_drc.py`, `spice_mc_gate.py`, `quarantine_review.py`)
6. **Fab Package & Order Gate** (`kce fab package --preset jlcpcb`, `jlc_order_gate.py`, `fab_geometry_gate.py`, JLCDFM + human signoff)

## Non-Negotiable Rules

1. **Quantitative Datasheet Grounding (Zero Guessing)**:
   - Never rely on memory for pinouts, pin numbers, absolute maximum ratings, thermal pads, boot/strapping states, power-sequencing windows, or feedback divider equations.
   - Run `scripts/extract_datasheet_facts.py --input <datasheet.pdf|cache.txt> --strict --out datasheet_facts.json`.
   - **Fail-Closed `CANNOT_VERIFY` Gate**: Bare section headings without quantitative values+units or structured pin-table rows are rejected; missing required facts or scanned/image-only PDFs exit `4`. Never fabricate values.
2. **Single-Source Parts Lock (`parts.lock.json` + `scripts/parts_lock.py`)**:
   - Lock every populated part's MPN, LCSC code, package, symbol, footprint, and capacitor voltage/dielectric ratings BEFORE authoring the schematic.
   - Use **`jlc-catalog`** (0.02 s offline SQLite Basic+Preferred lookup) to screen tier/cost/MOQ/attrition; treat rows >30 days old as stale snapshots requiring live JLCPCB verification before ordering.
   - Use **`kicad-sym-pack`** to normalize KiCad 10 `.kicad_symdir/` directories into project-local packed `.kicad_sym` files with `(extends ...)` inheritance resolved.
   - **Mechanical Pin/Pad Match Gate**: `parts_lock.py` parses `.kicad_sym` (resolving `(extends ...)`) against `.kicad_mod` numbered pads and blocks any mismatch (e.g. 8-pin IC mapped to 16-pin footprint) with `exit 3`.
   - **Capacitor & Package Discipline**: Enforce MLCC voltage rating $\ge 1.5\times$ working voltage (`exit 3`, $\ge 2.0\times$ recommended for DC-bias margin), reject lossy `Y5V`/`Z5U` dielectrics (use `C0G/NP0` for timing/RF/filters, `X7R`/`X5R` for bypass), and forbid `0201`/`01005` under Economic PCBA.
3. **Deterministic Authoring & Atomic Reload Contract**:
   - Use `kce sch apply --stable-uuids` / `kce pcb update` for surgical native edits (or `SKiDL` for parametric netlists). Pin all external symbol/footprint libraries by Git commit SHA or submodule.
   - Back up before every programmatic edit; immediately reload-check with `LC_ALL=C kicad10-cli sch erc --format json --severity-all` and roll back on parse failure.
4. **Execution Efficiency & Time-Box Discipline**:
   - Batch read-only part lookups (`jlc-catalog`) and datasheet extractions in parallel; cap external datasheet fetch retries so part selection never consumes the majority of wall-clock budget.
   - Prefer targeted incremental diffs with atomic rollback over full-board script regeneration loops, and always reserve the final 15–20% of budget for verification and fabrication package export.

## Pre-Layout Electrical & DFT Audit Checklist

Run all checks before handing off to `pcb-floorplan`:
- **ERC**: `LC_ALL=C kicad10-cli sch erc --format json --severity-all --exit-code-violations <board.kicad_sch>` (0 unwaived errors).
- **Electrical Physics (`kicad-happy sch`)**: Abs-max voltage/current/temperature, capacitor derating, regulator $V_{\text{out}}$ divider math, rail contention, and 2-pin shorts.
- **Universal Circuit Hygiene**:
  - Dedicated ESD/surge protection chain wired strictly `Terminal -> TVS -> Series R/Filter -> IC`.
  - Low-ESL bypass capacitors on every IC supply pin; separate Kelvin sense nets from high-current return paths.
  - Deterministic default pull-ups/pull-downs on reset, enable, I2C, and boot/strapping pins.
  - **DFT Test Points**: Exposed test pads on primary power rails, GND, reset/boot, debug (SWD/JTAG/UART), and key analog/sense nodes.
- **Library Hygiene (KLC)** & **Firmware Pinout Cross-Check**: Verify symbol pin types (`power_in`, `power_out`, `passive`, `bidirectional`), pin-1 polarity, and 100% agreement against firmware pin tables.

## Reference

See [COMMANDS.md](references/COMMANDS.md) for exact `extract_datasheet_facts.py`, `parts_lock.py`, `jlc-catalog`, `kicad-sym-pack`, `kce sch apply`, `kicad-happy`, KLC, and netlist cross-check commands.

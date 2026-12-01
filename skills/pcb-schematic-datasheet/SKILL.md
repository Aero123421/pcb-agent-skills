---
name: pcb-schematic-datasheet
description: Author and audit KiCad schematics using circuit-as-code (atopile, SKiDL, kce --stable-uuids), offline jlcparts, Git-pinned libraries, verbatim pdftotext datasheet grounding with CANNOT VERIFY gates, and multi-stage ERC/kicad-happy/KLC/firmware pinout verification. Use before PCB floorplanning or whenever editing schematics, parts, or pinouts.
---

# PCB Schematic & Datasheet Grounding

Produce verifiable, diff-clean schematics grounded strictly in primary datasheets and pinned component libraries before touching PCB layout.

## Non-Negotiable Rules

1. **Datasheet PDF Grounding (Zero Guessing)**:
   - Never rely on memory for pinouts, pin numbers, absolute maximum ratings, thermal pads, strapping pins, startup glitches, ADC startup windows, or regulator feedback equations.
   - Run `scripts/extract_datasheet_facts.py --input <datasheet.pdf|cache.txt> --strict --out datasheet_facts.json` (wrapping `pdftotext -layout`) to produce page-numbered verbatim citations for abs-max, $V_{IH}/V_{IL}$, slew-rate limits, startup glitches, ADC forbidden bands, strapping pins, and $R_{\theta JA}$.
   - **Hard `CANNOT_VERIFY` Gate**: Any ungrounded fact is emitted as `status: "CANNOT_VERIFY"`, and `--strict` fails closed (`exit 4`) on missing facts or scanned/image-only PDFs. Never guess or fabricate values.
2. **Deterministic Circuit-as-Code & Native KiCad Edits**:
   - Prefer `atopile` or `SKiDL` for parametric/reusable blocks, or `kce` for surgical native `.kicad_sch` edits.
   - **Always pass `--stable-uuids`** when updating `.kicad_sch` via `kce` (or preserve existing UUIDs) so Git diffs stay minimal and PCB footprint links do not churn.
   - Source parts from offline `jlcparts` catalogs and **Git-pinned** symbol/footprint/3D libraries (submodule or pinned commit SHA; never mutable unpinned URLs).
3. **Atomic Edit Contract**:
   - Backup before programmatic edits; immediately reload-check with `kicad-cli sch erc --format json` (and netlist export). Roll back immediately if KiCad fails to parse the schematic.

## Workflow Stages

| Stage | Goal | Primary Tools | Exit Gate |
|---|---|---|---|
| 1. Ground | Extract verbatim pinouts & abs-max ratings | `pdftotext -layout`, citation cache | Zero unverified pins; no `CANNOT VERIFY` blockers |
| 2. Select | Pick stocked parts & pinned footprints | Offline `jlcparts`, Git-pinned libs | Exact MPN/LCSC + verified footprint & pin-1 orientation |
| 3. Author | Build/update schematic deterministically | `atopile` / `SKiDL` / `kce --stable-uuids` | Clean parse & stable UUID diff |
| 4. Electrical Audit | Catch ERC, derating, rating & short bugs | `kicad-cli sch erc`, `kicad-happy`, `klc-check` | 0 unwaived ERC errors; all derating/abs-max checks pass |
| 5. Firmware Cross-Check | Match MCU pins to firmware definitions | Pinout table diff vs `pins.h`/DTS/CubeMX | 100% pin, polarity, pull-up, and boot-strap agreement |

## Pre-Layout Multi-Stage Audit Checklist

Run all four checks before handing off to `pcb-floorplan`:
- **ERC**: `kicad-cli sch erc --format json --exit-code-violations <board.kicad_sch>` (no silent waivers; record justified waivers in a tracked audit doc).
- **Electrical Physics (`kicad-happy`)**:
  - Absolute maximum voltage/current/temperature ratings on every IC, FET, diode, and rail.
  - Capacitor voltage & DC-bias derating (MLCC X5R/X7R rated $\ge 2\times$ working voltage, or verify effective capacitance at DC bias).
  - Regulator feedback divider & Vout calculation against datasheet $V_{\text{ref}}$ and allowable feedback current.
  - 2-pin short / power-rail contention / missing pull-up or decoupling detection.
- **Library Hygiene (KLC)**: Verify symbol pin electrical types (`power_in`, `power_out`, `passive`, `bidirectional`), footprint courtyard/fab/silk layers, and pin-1 markers.
- **Firmware-vs-Schematic Pinout Cross-Check**: Diff extracted netlist MCU pins against firmware pin config (SWD/JTAG, UART TX/RX crossover, I2C pull-ups, SPI CS/MISO/MOSI, ADC voltage range, boot/strapping resistors).

## Reference

See [COMMANDS.md](references/COMMANDS.md) for verbatim `pdftotext` caching recipes, `atopile`/`SKiDL`/`kce` flags, offline `jlcparts` lookup, `kicad-happy` invocation, KLC validation, and firmware cross-check commands.

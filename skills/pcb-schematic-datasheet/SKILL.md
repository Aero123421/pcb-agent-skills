---
name: pcb-schematic-datasheet
description: "Author and audit KiCad 9/10 schematics (0->1 or ECO) with quantitative pdftotext datasheet grounding (PARTIAL/CANNOT_VERIFY gate), parts.lock.json validation (jlc-catalog offline lookup, kicad-sym-pack, mechanical symbol-vs-footprint pin/pad and pin_functions alignment, MLCC derating), deterministic kce/SKiDL authoring, RUN CONTRACT v4 scoped blocking, and multi-stage ERC/kicad-happy/KLC/firmware pinout verification."
---

# PCB Schematic & Datasheet Grounding (v4 — Stages 1–2)

## RUN CONTRACT v4
- **Modes**: `modify` (existing board + external oracle), `new-sealed` (0→1 with pre-sealed spec oracle), `new-audit` (default when starting 0→1 without an oracle; sets `local_checks_passed` independently of `release_ready=false` — never deadlock on missing oracle!).
- **Scoped Blocking (`part < block < board < release`)**: Only `release`-scope items block final release; a single unresolved `part` or `block` item MUST NEVER halt the entire run. Document open items and continue independent blocks.
- **4-Tier Autonomous Engineering Judgment**: (1) If a spec detail conflicts with abs-max/safety, choose a conservative higher-rated equivalent and log `SPEC_DEVIATION` with math in `DESIGN_SUMMARY.md`; (2) If ambiguous, state explicit assumptions; (3) If a sub-block is blocked, proceed with unblocked blocks; (4) Only halt early if zero blocks can be designed or a required core tool is missing (`exit 1`).
- **Tool-Defect & Time-Box Discipline**: Never rewrite PCB/schematic syntax or downgrade pin electrical types merely to appease a suspected checker bug (`>=95%` identical failures or `PARSER_SUSPECT` → time-box diagnosis to 3 min, record `TOOL_DEFECT_SUSPECTED`, and continue). Target 15–20 min end-to-end; reserve the final 15–20% of budget for verification and fab export.

## Non-Negotiable Schematic & Parts Rules

1. **Quantitative Datasheet Grounding (`scripts/extract_datasheet_facts.py`)**:
   - Never rely on memory for pinouts, abs-max ratings, thermal pads, boot/strapping pins, sequencing delays, or feedback dividers.
   - Run `scripts/extract_datasheet_facts.py --input <datasheet.pdf|cache.txt> --strict --out datasheet_facts.json`.
   - Rejects bare headings lacking values+units; `pin_configuration` requires `>= 2` structured pin-table rows (single-line hits emit `PARTIAL`, not `VERIFIED`). If text extraction fails, visually inspect PDF pinout figures or cross-check an official symbol; if still unverified, mark `part`-scoped placeholder and continue independent blocks.
2. **Single-Source Parts Lock (`parts.lock.json` + `scripts/parts_lock.py`)**:
   - Batch-query `jlc-catalog search "<terms>"` / `jlc-catalog lookup --json <codes...>` (0.02 s offline SQLite Basic+Preferred subset; absence from subset means Extended or low stock, NOT non-existent — continue with full MPN lookup and defer live stock confirmation to release `exit 6`).
   - Use `kicad-sym-pack` to pack KiCad 10 `.kicad_symdir/` libraries into project-local `.kicad_sym` with `(extends ...)` resolved.
   - `parts_lock.py` mechanically checks: (a) `.kicad_sym` pins vs `.kicad_mod` numbered pads (`exit 3` on count/number mismatch), (b) optional `pin_functions` map (`pin -> expected name`) to catch package-column shifts (`SYMBOL_PIN_FUNCTION_MISMATCH`, `exit 3`), (c) MLCC voltage derating (`>= 1.5x` hard, `>= 2.0x` recommended) & dielectric (`C0G`/`X7R` vs forbidden `Y5V`/`Z5U`), and (d) Economic package floor (`>= 0402`). Unverifiable empty lock entries fail closed (`exit 4`).
3. **Deterministic Authoring & Atomic Reload**:
   - Use `kce sch apply <intent.json> --power-flags` (or `--patch` for ECO) / `kce pcb update` or `SKiDL`. Back up before programmatic edits and immediately reload-check with `LC_ALL=C kicad10-cli sch erc --format json --severity-all`.

## Pre-Layout Audit Checklist
- **ERC**: `0` unwaived errors (`kicad10-cli sch erc --format json --severity-all --exit-code-violations`).
- **Electrical Physics (`kicad-happy sch`)**: Abs-max margins, MLCC DC-bias derating, regulator $V_{\text{out}}$ math, rail contention, and 2-pin shorts.
- **Universal Circuit Hygiene & DFT**: `Terminal -> TVS -> Series R -> IC` protection order, low-ESL bypass caps at IC pins, Kelvin sense separation, deterministic reset/boot pulls, and exposed DFT test points on power/GND/debug/sense nodes.
- **KLC & Firmware Pinout Diff**: Verify symbol pin types, pin-1 orientation, and 100% agreement with firmware pin maps.

## Reference
See [COMMANDS.md](references/COMMANDS.md) for exact verified CLI recipes (`extract_datasheet_facts.py`, `parts_lock.py`, `jlc-catalog`, `kicad-sym-pack`, `kce sch apply`, `kicad-happy`, KLC, netlist export).

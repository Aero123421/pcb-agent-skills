---
name: pcb-schematic-datasheet
description: "Author and audit KiCad 9/10 schematics (0->1 or ECO) with quantitative pdftotext datasheet grounding (footer-safe PARTIAL/CANNOT_VERIFY gate), parts.lock.json validation (portable jlc-catalog, kicad-sym-pack, mechanical symbol-vs-footprint pin/pad, polarity-preserving pin_functions and package_span_mm alignment, MLCC derating), deterministic kce/SKiDL authoring, RUN CONTRACT v5 scoped blocking, and multi-stage ERC/kicad-happy/KLC/firmware pinout verification."
---

# PCB Schematic & Datasheet Grounding (v5 — Stages 1–2)

## RUN CONTRACT v5
- **Modes**: `modify` (existing board + external oracle), `new-sealed` (0→1 with pre-sealed spec oracle), `new-audit` (default when starting 0→1 without an oracle; sets `local_checks_passed` independently of `release_ready=false` — never deadlock on missing oracle!).
- **Scoped Blocking (`part < block < board < release`)**: Only `release`-scope items block final release; a single unresolved `part` or `block` item MUST NEVER halt the entire run. Document open items and continue independent blocks.
- **4-Tier Autonomous Engineering Judgment**: (1) If a spec detail conflicts with abs-max/safety, choose a conservative higher-rated equivalent and log `SPEC_DEVIATION` with math in `DESIGN_SUMMARY.md`; (2) If ambiguous, state explicit assumptions; (3) If a sub-block is blocked, proceed with unblocked blocks; (4) Only halt early if zero blocks can be designed or a required core tool is missing (`exit 1`). KiCad 9 and 10 are both officially supported — a 9-vs-10 version difference is NOT a missing core tool (record `SPEC_DEVIATION: kicad_version` and continue).
- **Tool-Defect & Budget-Percentage Discipline**: Never rewrite PCB/schematic syntax or downgrade pin electrical types merely to appease a suspected checker bug (`>=95%` identical failures or `PARSER_SUSPECT` → time-box diagnosis to 3 min, record `TOOL_DEFECT_SUSPECTED`, and continue). Allocate run budget by percentage (~80–85% for schematic, placement, routing, and DRC/EMC repair; reserve the final 15–20% for verification and fab export) and never stop early while release blockers remain. Start every 0→1 run with 3 decisive steps: (1) check toolchain & datasheet facts, (2) lock `parts.lock.json`, (3) save and ERC-reload the root schematic early.

## Non-Negotiable Schematic & Parts Rules

1. **Quantitative Datasheet Grounding (`scripts/extract_datasheet_facts.py`)**:
   - Never rely on memory for pinouts, abs-max ratings, thermal pads, boot/strapping pins, sequencing delays, or feedback dividers.
   - Run `scripts/extract_datasheet_facts.py --input <datasheet.pdf|cache.txt> --strict --out datasheet_facts.json`.
   - Rejects bare headings and page footers (e.g. `"1 of 18"`); `pin_configuration` requires `>= 2` distinct verified pin numbers (single-line hits emit `PARTIAL`, not `VERIFIED`). If text extraction fails, visually inspect PDF pinout figures or cross-check an official symbol; if still unverified, mark `part`-scoped placeholder and continue independent blocks.
2. **Single-Source Parts Lock (`parts.lock.json` + `scripts/parts_lock.py`)**:
   - Batch-query portable `jlc-catalog search "<terms>"` / `jlc-catalog lookup --json <codes...>` (offline SQLite Basic+Preferred subset; absence from subset means Extended or low stock, NOT non-existent — continue with full MPN lookup and defer live stock confirmation to release `exit 6`).
   - Use portable `kicad-sym-pack` to pack KiCad 9/10 `.kicad_symdir/` libraries into project-local `.kicad_sym` with inline & multiline `(extends ...)` resolved.
   - `parts_lock.py` mechanically checks: (a) `.kicad_sym` pins vs `.kicad_mod` numbered pads (`exit 3`), (b) polarity- & boundary-preserving `pin_functions` alignment (`IN-` vs `IN+`, `PB10` vs `PB1` → `SYMBOL_PIN_FUNCTION_MISMATCH`, `exit 3`), (c) optional `package_span_mm` / `body_width_mm` mechanical span check (`FOOTPRINT_PACKAGE_SPAN_MISMATCH`, `exit 3`), (d) MLCC voltage derating (`>= 1.5x` hard, `>= 2.0x` recommended) & dielectric (`C0G`/`X7R` vs forbidden `Y5V`/`Z5U`), and (e) Economic package floor (`>= 0402`). Unverifiable empty lock entries fail closed (`exit 4`).
3. **Deterministic Authoring & Atomic Reload**:
   - Start from an empty directory with `kce project new`, or author declaratively with `kce sch apply <intent.json> --power-flags` (or `--patch` for ECO) / `kce pcb update` or `SKiDL`. Back up before programmatic edits and immediately reload-check with `LC_ALL=C kicad-cli sch erc --format json --severity-all`.

## Pre-Layout Audit Checklist
- **ERC**: `0` unwaived errors (`kicad-cli sch erc --format json --severity-all --exit-code-violations`).
- **Electrical Physics (`kicad-happy sch`)**: Abs-max margins, MLCC DC-bias derating, regulator $V_{\text{out}}$ math, rail contention, and 2-pin shorts.
- **Universal Circuit Hygiene & DFT**: `Terminal -> TVS -> Series R -> IC` protection order, low-ESL bypass caps at IC pins, Kelvin sense separation, deterministic reset/boot pulls, and exposed DFT test points on power/GND/debug/sense nodes.
- **KLC & Firmware Pinout Diff**: Verify symbol pin types, pin-1 orientation, and 100% agreement with firmware pin maps.

## Reference
See [COMMANDS.md](references/COMMANDS.md) for exact verified CLI recipes (`extract_datasheet_facts.py`, `parts_lock.py`, `jlc-catalog`, `kicad-sym-pack`, `kce sch apply`, `kicad-happy`, KLC, netlist export).

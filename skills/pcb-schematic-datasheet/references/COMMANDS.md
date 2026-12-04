# Schematic & Datasheet Commands Reference (v4.1)

## 1. Quantitative Datasheet Grounding (`scripts/extract_datasheet_facts.py`)

Extracts page-cited verbatim facts into `datasheet_facts.json`, supports multi-column `pdftotext -layout` pin tables, rejects bare headings and page footers (e.g. `"1 of 18"`), and requires `>= 2` distinct pin numbers for `pin_configuration: VERIFIED` (otherwise `PARTIAL` or `CANNOT_VERIFY`):

```bash
PY="${PCB_TOOLS_PYTHON:-$(command -v pcb-python || command -v python3)}"
"$PY" ~/.agents/skills/pcb-schematic-datasheet/scripts/extract_datasheet_facts.py \
  --input docs/datasheets/ic_datasheet.pdf \
  --part GENERIC-IC-MPN \
  --require abs_max_ratings,operating_conditions,logic_thresholds,pin_configuration,thermal_resistance \
  --strict \
  --out docs/datasheet_cache/ic_datasheet.facts.json

"$PY" ~/.agents/skills/pcb-schematic-datasheet/scripts/extract_datasheet_facts.py --self-test
```

## 2. Offline Part Lookup (`jlc-catalog`) & Symbol Packing (`kicad-sym-pack`)

Both portable helper CLIs are bundled in `scripts/` (installable via `./scripts/install.sh --copy --with-tools`):

```bash
# Build/refresh offline Basic+Preferred SQLite catalog (optional; uses $JLC_CATALOG_DIR or ~/.local/share/pcb-tools/jlcparts)
jlc-catalog sync

# Offline Basic+Preferred SQLite search (supports both positional terms and -q/--query)
jlc-catalog search "10k 0603"
jlc-catalog search -q "100nF X7R" -p 0402,0603 -t basic,preferred --json
jlc-catalog lookup --json C25804 C14663
jlc-catalog audit

# Normalize KiCad 9/10 .kicad_symdir/ or .kicad_sym libraries (resolving inline & multiline extends) into a single project-local .kicad_sym
KICAD_SYM_DIR="${KICAD_SYMBOL_DIR:-/usr/share/kicad/symbols}"
kicad-sym-pack \
  --source "${KICAD_SYM_DIR}/Device.kicad_sym" \
  --symbol R --symbol C \
  --output libs/project_local.kicad_sym
```

## 3. Single-Source Parts Lock Gate (`scripts/parts_lock.py`)

Validates `parts.lock.json` per block/part before authoring that block (unverified parts block only their dependent block; design and verify independent blocks immediately): checks `.kicad_sym` pins vs `.kicad_mod` pads, polarity- & boundary-preserving `pin_functions` alignment (`IN-` vs `IN+`, `PB10` vs `PB1`), optional `package_span_mm` / `body_width_mm` mechanical width checks (blocking 208-mil vs 150-mil mismatches), MLCC voltage derating (`>= 1.5x` hard / `>= 2.0x` recommended), dielectric (`C0G`/`X7R` vs forbidden `Y5V`/`Z5U`), Economic package floor (`>= 0402`), and offline `jlc-catalog` tier/staleness:

```bash
PY="${PCB_TOOLS_PYTHON:-$(command -v pcb-python || command -v python3)}"
"$PY" ~/.agents/skills/pcb-schematic-datasheet/scripts/parts_lock.py \
  --lock parts.lock.json \
  --project-dir .

"$PY" ~/.agents/skills/pcb-schematic-datasheet/scripts/parts_lock.py --self-test
```

### `parts.lock.json` Minimal Schema
```json
{
  "assembly_tier": "economic",
  "parts": [
    {
      "ref": "U1",
      "mpn": "EXAMPLE-IC-8P",
      "lcsc": "C123456",
      "package": "SOIC-8",
      "symbol": "ExampleIC",
      "symbol_file": "libs/project_local.kicad_sym",
      "footprint_file": "libs/project_local.pretty/SOIC-8.kicad_mod",
      "expected_pin_count": 8,
      "package_span_mm": 5.3,
      "body_width_mm": 3.9,
      "pin_functions": { "2": "IN-", "3": "IN+", "4": "GND", "8": "VDD" }
    },
    {
      "ref": "C1",
      "mpn": "EXAMPLE-100N-25V-X7R",
      "lcsc": "C14663",
      "package": "0603",
      "category": "capacitor",
      "working_voltage_v": 5.0,
      "rated_voltage_v": 25.0,
      "dielectric": "X7R",
      "role": "bypass",
      "symbol": "C",
      "symbol_file": "libs/project_local.kicad_sym",
      "footprint_file": "libs/project_local.pretty/C_0603.kicad_mod"
    }
  ]
}
```

## 4. Deterministic Schematic Authoring & Atomic Reload

```bash
KICAD_CLI="${PCB_KICAD_CLI:-$(command -v kicad10-cli || command -v kicad-cli)}"
WORK_TMP="$(mktemp -d)"
trap 'rm -rf "$WORK_TMP"' EXIT

# Starting from an empty directory (0->1 new design): bootstrap project first
# kce project new my_board && cd my_board

# Back up existing schematic (if present) before applying declarative intent (--patch for ECO edits)
[[ -f board.kicad_sch ]] && cp board.kicad_sch "$WORK_TMP/board.bak.kicad_sch"
kce sch apply intent_sch.json --power-flags

# Atomic reload-check immediately after edit
if ! LC_ALL=C "$KICAD_CLI" sch erc --format json --severity-all --output "$WORK_TMP/erc.json" board.kicad_sch; then
  [[ -f "$WORK_TMP/board.bak.kicad_sch" ]] && cp "$WORK_TMP/board.bak.kicad_sch" board.kicad_sch
  exit 1
fi

# Sync schematic netlist & footprints forward into PCB
kce pcb update
```

## 5. Pre-Layout Multi-Stage Electrical, KLC & Firmware Audit

```bash
KICAD_CLI="${PCB_KICAD_CLI:-$(command -v kicad10-cli || command -v kicad-cli)}"
PY="${PCB_TOOLS_PYTHON:-$(command -v pcb-python || command -v python3)}"
WORK_TMP="$(mktemp -d)"
trap 'rm -rf "$WORK_TMP"' EXIT

# 1. KiCad ERC (JSON + exit on violations)
LC_ALL=C "$KICAD_CLI" sch erc --format json --severity-all --exit-code-violations \
  --output "$WORK_TMP/erc.json" board.kicad_sch

# 2. kicad-happy schematic & BOM audit
kicad-happy sch board.kicad_sch --output "$WORK_TMP/kh_sch.json"
kicad-happy bom analyze board.kicad_sch --json > "$WORK_TMP/kh_bom.json"

# 3. KiCad Library Convention (KLC) check on local symbols & footprints
"$PY" -m klc_check.check_symbol libs/project_local.kicad_sym
"$PY" -m klc_check.check_footprint libs/project_local.pretty/*.kicad_mod

# 4. Export machine-readable KiCad XML netlist for firmware pinout cross-check
LC_ALL=C "$KICAD_CLI" sch export netlist --format kicadxml \
  --output "$WORK_TMP/netlist.xml" board.kicad_sch
```


## 5. v7.1.0 Schematic Visual & Wire-Connectivity Gate
```bash
# Audit intra-block direct wiring (anti-label-soup), power:* symbols, hierarchical sheet pins,
# text/wire collisions, title block completeness, and sheet utilization:
pcbx check sch-visual --sch board.kicad_sch --out verify/sch_visual.json
pcbx check sch-visual --sch board.kicad_sch --check-svg --strict --out verify/sch_visual.json
```

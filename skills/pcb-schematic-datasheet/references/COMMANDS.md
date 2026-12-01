# Schematic & Datasheet Commands Reference (v4)

## 1. Quantitative Datasheet Grounding (`scripts/extract_datasheet_facts.py`)

Extracts page-cited verbatim facts into `datasheet_facts.json`, supports multi-column `pdftotext -layout` pin tables, rejects bare section headings, and marks single-line pin matches as `PARTIAL` (requiring `>= 2` pin-table rows for `VERIFIED`):

```bash
PY="${PCB_TOOLS_PYTHON:-pcb-python}"
"$PY" ~/.agents/skills/pcb-schematic-datasheet/scripts/extract_datasheet_facts.py \
  --input docs/datasheets/ic_datasheet.pdf \
  --part GENERIC-IC-MPN \
  --require abs_max_ratings,operating_conditions,logic_thresholds,pin_configuration,thermal_resistance \
  --strict \
  --out docs/datasheet_cache/ic_datasheet.facts.json

"$PY" ~/.agents/skills/pcb-schematic-datasheet/scripts/extract_datasheet_facts.py --self-test
```

## 2. Offline Part Lookup (`jlc-catalog`) & Symbol Packing (`kicad-sym-pack`)

```bash
# Offline Basic+Preferred SQLite search (supports both positional terms and -q/--query)
jlc-catalog search "10k 0603"
jlc-catalog search -q "100nF X7R" -p 0402,0603 -t basic,preferred --json
jlc-catalog lookup --json C25804 C14663
jlc-catalog audit

# Normalize KiCad 10 .kicad_symdir/ or library symbols (resolving extends) into a single project-local .kicad_sym
kicad-sym-pack \
  --source /usr/share/kicad/symbols/Device.kicad_sym \
  --symbol R --symbol C \
  --output libs/project_local.kicad_sym
```

## 3. Single-Source Parts Lock Gate (`scripts/parts_lock.py`)

Validates `parts.lock.json` BEFORE schematic/PCB authoring: checks `.kicad_sym` pins vs `.kicad_mod` pads, optional `pin_functions` symbol pin-name alignment (blocking package-column shifts), MLCC voltage derating (`>= 1.5x` hard / `>= 2.0x` recommended), dielectric (`C0G`/`X7R` vs forbidden `Y5V`/`Z5U`), Economic package floor (`>= 0402`), and offline `jlc-catalog` tier/staleness:

```bash
PY="${PCB_TOOLS_PYTHON:-pcb-python}"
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
      "pin_functions": { "4": "GND", "8": "VDD" }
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
# Apply declarative schematic intent (use --patch for ECO edits so existing refs are never pruned)
cp board.kicad_sch board.kicad_sch.bak
kce sch apply intent_sch.json --power-flags

# Atomic reload-check immediately after edit (PID-scoped temp file avoids parallel collisions)
TMP_ERC="${TMPDIR:-/tmp}/erc_${$}.json"
if ! LC_ALL=C kicad10-cli sch erc --format json --severity-all --output "$TMP_ERC" board.kicad_sch; then
  mv board.kicad_sch.bak board.kicad_sch
  rm -f "$TMP_ERC"
  exit 1
fi
rm -f board.kicad_sch.bak "$TMP_ERC"

# Sync schematic netlist & footprints forward into PCB
kce pcb update
```

## 5. Pre-Layout Multi-Stage Electrical, KLC & Firmware Audit

```bash
TMP_PREFIX="${TMPDIR:-/tmp}/sch_audit_$$"

# 1. KiCad ERC (JSON + exit on violations)
LC_ALL=C kicad10-cli sch erc --format json --severity-all --exit-code-violations \
  --output "${TMP_PREFIX}_erc.json" board.kicad_sch

# 2. kicad-happy schematic & BOM audit
kicad-happy sch board.kicad_sch --output "${TMP_PREFIX}_kh_sch.json"
kicad-happy bom board.kicad_sch --output "${TMP_PREFIX}_kh_bom.json"

# 3. KiCad Library Convention (KLC) check on local symbols & footprints
pcb-python -m klc_check.check_symbol libs/project_local.kicad_sym
pcb-python -m klc_check.check_footprint libs/project_local.pretty/*.kicad_mod

# 4. Export machine-readable KiCad XML netlist for firmware pinout cross-check
LC_ALL=C kicad10-cli sch export netlist --format kicadxml \
  --output "${TMP_PREFIX}_netlist.xml" board.kicad_sch
```

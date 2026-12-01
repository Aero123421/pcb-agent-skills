# Schematic & Datasheet Commands Reference

## 1. Quantitative Datasheet Grounding (`scripts/extract_datasheet_facts.py`)

Extracts page-cited verbatim facts into `datasheet_facts.json` and rejects bare section headings lacking quantitative values+units or pin-table rows (`--strict` exits `4` on `CANNOT_VERIFY` or scanned PDFs):

```bash
pcb-python ~/.agents/skills/pcb-schematic-datasheet/scripts/extract_datasheet_facts.py \
  --input docs/datasheets/ic_datasheet.pdf \
  --part GENERIC-IC-MPN \
  --require abs_max_ratings,operating_conditions,logic_thresholds,pin_configuration,thermal_resistance \
  --strict \
  --out docs/datasheet_cache/ic_datasheet.facts.json

pcb-python ~/.agents/skills/pcb-schematic-datasheet/scripts/extract_datasheet_facts.py --self-test
```

Manual `pdftotext -layout` extraction for full pin-table audits:

```bash
mkdir -p docs/datasheet_cache
pdftotext -layout docs/datasheets/ic_datasheet.pdf docs/datasheet_cache/ic_datasheet.txt
grep -n -C 3 -E "Absolute Maximum|Pin Configuration|Thermal Resistance|Recommended Operating" docs/datasheet_cache/ic_datasheet.txt

# Reject scanned/image-only PDFs (<100 non-whitespace chars)
test "$(pdftotext docs/datasheets/ic_datasheet.pdf - | tr -d '[:space:]' | wc -c)" -gt 100 \
  || echo "CANNOT_VERIFY: PDF has no extractable text layer"
```

## 2. Offline Part Selection (`jlc-catalog`) & Symbol Packing (`kicad-sym-pack`)

```bash
# Fast offline Basic+Preferred SQLite lookup (~0.02 s; always note >30d staleness warning)
jlc-catalog search "10k 0603"
jlc-catalog lookup --json C25804 C14663
jlc-catalog audit

# Normalize KiCad 10 .kicad_symdir/ or library symbols (resolving extends) into a single project-local .kicad_sym
kicad-sym-pack \
  --source /usr/share/kicad/symbols/Device.kicad_sym \
  --symbol R --symbol C \
  --output libs/project_local.kicad_sym
```

## 3. Single-Source Parts Lock Gate (`scripts/parts_lock.py`)

Validates `parts.lock.json` BEFORE schematic/PCB authoring: checks symbol-vs-footprint pin/pad count & numbering (resolving `(extends ...)`), capacitor voltage derating (`>= 1.5x` hard / `>= 2.0x` recommended), dielectric (`C0G`/`X7R` vs forbidden `Y5V`/`Z5U`), Economic package eligibility (`>= 0402`), and `jlc-catalog` tier/staleness:

```bash
pcb-python ~/.agents/skills/pcb-schematic-datasheet/scripts/parts_lock.py \
  --lock parts.lock.json \
  --project-dir .

pcb-python ~/.agents/skills/pcb-schematic-datasheet/scripts/parts_lock.py --self-test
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
      "expected_pin_count": 8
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

### `kce` (Native `.kicad_sch` Edits with Stable UUIDs)
```bash
cp board.kicad_sch board.kicad_sch.bak
kce sch apply --stable-uuids --input changes.json board.kicad_sch

# Atomic reload-check immediately after edit
if ! LC_ALL=C kicad10-cli sch erc --format json --severity-all --output /tmp/erc.json board.kicad_sch; then
  mv board.kicad_sch.bak board.kicad_sch
  exit 1
fi
rm -f board.kicad_sch.bak

# Sync schematic netlist/footprints forward into PCB
kce pcb update board.kicad_pcb
```

### `SKiDL` (Parametric Netlist Generation)
```bash
pcb-python generate_netlist.py  # emits deterministic KiCad XML/netlist
```

## 5. Pre-Layout Multi-Stage Electrical, KLC & Firmware Audit

```bash
# 1. KiCad ERC (JSON + exit on violations)
LC_ALL=C kicad10-cli sch erc \
  --format json \
  --severity-all \
  --exit-code-violations \
  --output /tmp/erc_report.json \
  board.kicad_sch

# 2. kicad-happy electrical & BOM audit
kicad-happy sch board.kicad_sch --output /tmp/kicad_happy_sch.json
kicad-happy bom board.kicad_sch --output /tmp/kicad_happy_bom.json

# 3. KiCad Library Convention (KLC) check on local symbols & footprints
pcb-python -m klc_check.check_symbol libs/project_local.kicad_sym
pcb-python -m klc_check.check_footprint libs/project_local.pretty/*.kicad_mod

# 4. Export machine-readable KiCad XML netlist for firmware pinout cross-check
LC_ALL=C kicad10-cli sch export netlist --format kicadxml --output /tmp/netlist.xml board.kicad_sch
```

Firmware cross-check items:
1. Power/GND/analog-supply pins match datasheet & low-ESL decoupling present.
2. UART TX/RX crossover, SPI MISO/MOSI/CS, and I2C pull-ups match target rail & firmware pin map.
3. Boot/strapping/reset/enable pins have deterministic default pull states and timing.
4. Debug header (SWD/JTAG) and DFT test points are exposed on accessible rails/signals.

# Schematic & Datasheet Commands Reference

## 1. Datasheet PDF Grounding & Citation Cache (`scripts/extract_datasheet_facts.py`)

Extract verbatim page-cited facts directly into structured `datasheet_facts.json` (fails closed `exit 4` under `--strict` if any required fact is `CANNOT_VERIFY` or the PDF is scanned/unreadable):

```bash
pcb-python ~/.agents/skills/pcb-schematic-datasheet/scripts/extract_datasheet_facts.py \
  --input docs/datasheets/ESP32-S3.pdf \
  --part ESP32-S3-WROOM-1-N8R2 \
  --require abs_max_ratings,logic_thresholds,startup_glitch,adc_forbidden_band,strapping_pins \
  --strict \
  --out docs/datasheet_cache/ESP32-S3.facts.json

# Built-in self-test (verifies page-cited extraction + strict CANNOT_VERIFY blocking)
pcb-python ~/.agents/skills/pcb-schematic-datasheet/scripts/extract_datasheet_facts.py --self-test
```

Manual `pdftotext -layout` extraction when inspecting full pin tables:

```bash
mkdir -p docs/datasheet_cache
pdftotext -layout docs/datasheets/STM32G431.pdf docs/datasheet_cache/STM32G431.txt

# Search with page breaks (\f) or line numbers for verbatim citations
grep -n -C 3 -E "Absolute maximum|Pin definitions|VREF|BOOT0" docs/datasheet_cache/STM32G431.txt
```

Check if a PDF is a scanned image (no extractable text -> trigger `CANNOT VERIFY` until OCR'd and human-checked):

```bash
test "$(pdftotext docs/datasheets/part.pdf - | tr -d '[:space:]' | wc -c)" -gt 100 || echo "CANNOT VERIFY: PDF has no extractable text layer"
```

Citation format to embed in design notes / PR review:
```text
[CITE] docs/datasheets/TPS54302.pdf p.4 (cache L182): "VIN: -0.3 V to 30 V (Abs Max)"
[CITE] docs/datasheets/TPS54302.pdf p.12 (cache L540): "V_FB = 0.596 V typical"
```

## 2. Circuit-as-Code & Native KiCad Schematic Updates

### `kce` (Native `.kicad_sch` edits with stable UUIDs)
```bash
# Always backup and pass --stable-uuids
cp board.kicad_sch board.kicad_sch.bak
kce sch update --stable-uuids --input changes.json board.kicad_sch

# Atomic reload-check immediately after edit
kicad-cli sch erc --format json --output /tmp/erc.json board.kicad_sch || {
  mv board.kicad_sch.bak board.kicad_sch
  exit 1
}
rm -f board.kicad_sch.bak
```

### `atopile`
```bash
ato create project my-board
ato install <package>@<pinned-version>
ato build
```

### `SKiDL`
```bash
python3 generate_netlist.py  # emits deterministic KiCad netlist / XML
```

## 3. Offline `jlcparts` & Git-Pinned Libraries

```bash
# Query local offline jlcparts SQLite / index (no mutable network fetches during CI)
jlcparts search --offline --category "MLCC" --package "0402" --voltage ">=16V" --dielectric "X7R"

# Pin external KiCad symbol/footprint libraries via Git submodules or explicit commit SHA
git submodule status libs/
# Verify no unpinned floating refs
```

## 4. Pre-Layout Multi-Stage Electrical Audit

### KiCad ERC (JSON + exit on violations)
```bash
kicad-cli sch erc \
  --format json \
  --severity-all \
  --exit-code-violations \
  --output /tmp/erc_report.json \
  board.kicad_sch
```

### `kicad-happy` Pre-Layout Audit
Checks absolute max ratings, capacitor voltage/DC-bias derating, regulator output calculation, and 2-pin short/rail errors:
```bash
kicad-happy sch board.kicad_sch --output /tmp/kicad_happy_sch.json
# Also available: kicad-happy bom, kicad-happy cross, kicad-happy spice
jq '{abs_max: .abs_max_violations, derating: .capacitor_derating, regulators: .regulators, shorts: .two_pin_shorts}' /tmp/kicad_happy_sch.json
```

### KiCad Library Convention (KLC) Check
```bash
python3 -m klc_check.check_symbol libs/custom.kicad_sym
python3 -m klc_check.check_footprint libs/custom.pretty/*.kicad_mod
```

### Firmware-vs-Schematic Pinout Cross-Check
```bash
# Export machine-readable KiCad netlist
kicad-cli sch export netlist --format kicadxml --output /tmp/netlist.xml board.kicad_sch

# Compare MCU netlist pins against firmware pin header / devicetree
# Verify:
# 1. Power/GND/VDDA/VBAT pins match datasheet & decoupling present
# 2. UART TX->RX / RX->TX crossover is correct
# 3. I2C SDA/SCL have pull-ups to the right IO rail
# 4. Boot/strapping pins (BOOT0, GPIO0, etc.) have deterministic default states
# 5. SWD/JTAG debug header pinout & target VTref match probe standard
```

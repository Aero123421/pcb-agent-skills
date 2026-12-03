# Schematic and datasheet CLI schemas · v6.2.0

Run these commands from the repository root (or replace `S` with `$HOME/.agents/skills/pcb-schematic-datasheet/scripts`). Both scripts accept `--help`, `--example-spec`, `--out REPORT`, and `--self-test`.

> **Template poison guard:** `--example-spec` emits a template containing `"_example_template": true`. Do **not** run an unmodified template directly — replace placeholder values with your real design data and delete `"_example_template"`, otherwise the gate fails closed with `exit 4` (`EXAMPLE_SPEC_UNMODIFIED`).

## Parts lock

```sh
S=skills/pcb-schematic-datasheet/scripts
pcb-python "$S/parts_lock.py" --example-spec > parts.lock.template.json
# Replace placeholders with your actual BOM/library entries and remove "_example_template" -> parts.lock.json
pcb-python "$S/parts_lock.py" --lock parts.lock.json --out parts-report.json
```

`--example-spec` prints a minimal template document and exits 0. After removing `"_example_template"` and populating real design entries, the schema checks dielectric, package, symbol/footprint pin match, and capacitor voltage derating:

```json
{
  "_example_template": true,
  "parts": [{
    "ref": "C1",
    "mpn": "MLCC-100N-16V",
    "package": "0603",
    "category": "capacitor",
    "working_voltage_v": 3.3,
    "rated_voltage_v": 16,
    "dielectric": "X7R"
  }]
}
```

- `--lock FILE [--project-dir DIR] [--no-catalog] [--strict-tier] [--out REPORT]` validates the lock. Relative library paths resolve against the project directory or the lock’s directory.
- `--pack-symbols OUT [--sym-source LIB …] [--sym-name NAME …]` packs symbols. Repeat either option for multiple inputs. Combine with `--lock` to validate after packing.
- `parts` is a nonempty array. Each populated entry needs a unique `ref`, an `mpn`, and verifiable part data. For pin/pad checks supply `symbol_file`, `symbol`, and `footprint_file`. Optional `pin_functions` maps pin numbers to pin names. Optional `package_span_mm` / `body_width_mm` catch package width and resistance-value-specific shunt terminal-length mismatches. Optional `lcsc` and `expected_tier` enable catalog checks.
- **LDO / voltage-reference stability capacitance check (v6.2.0):** Supply `output_cap_uf_range: [min_uf, max_uf]` and `net_total_cap_uf: float` on any LDO or voltage reference entry. If `net_total_cap_uf` falls outside `[min_uf, max_uf]`, `parts_lock.py` emits `OUTPUT_CAP_OUT_OF_RANGE` (`DESIGN_VIOLATION`, exit 3):

```json
{
  "assembly_tier": "economic",
  "parts": [{
    "ref": "U_REF",
    "mpn": "GENERIC-VREF-2V5",
    "package": "SOT-23-5",
    "output_cap_uf_range": [0.1, 10.0],
    "net_total_cap_uf": 2.2
  }]
}
```

## Datasheet evidence

```sh
S=skills/pcb-schematic-datasheet/scripts
pcb-python "$S/extract_datasheet_facts.py" --input datasheet.pdf \
  --require pin_configuration,abs_max_ratings,thermal_resistance --strict --out facts.json
```

`--input PDF_OR_TXT [--part ID] [--require KEY,KEY] [--spec JSON] [--strict] [--out REPORT]` accepts PDFs and cached text with form-feed page breaks. Run `--example-spec` to print a custom `--spec` template (remove `"_example_template"` before passing `--spec`):

```json
{
  "_example_template": true,
  "settling_time": {
    "description": "Output settling time",
    "patterns": ["settling\\s+time"],
    "require_quantitative": true
  }
}
```

Built-in keys are `abs_max_ratings`, `operating_conditions`, `logic_thresholds`, `timing_slew_limits`, `power_sequencing_reset`, `pin_configuration`, and `thermal_resistance`. Omitting `--require` requires every built-in and custom fact; scope `--require` by part class (for example `pin_configuration,abs_max_ratings,thermal_resistance` for regulators/ICs, or `abs_max_ratings` for passives/connectors).

For PDFs the extractor tries plain Poppler text, then retries with `pdftotext -layout` when facts are missing or partial. Extracted text is Unicode NFKC-normalized before regex matching so compatibility symbols (such as `℃/W` U+2103 → `°C/W`) are reliably matched alongside `RθJA` / `K/W`. A fact’s `source_type` identifies the extraction used for its citations. Line numbers are global within that extraction, and page numbers start at 1. Pin verification requires structured evidence on at least two matching lines and at least two distinct pin numbers; name-first rows, multi-column rows, and single-character pin names require a pin-table section heading (`Pin Configuration`, `Pin Functions`, `Pin Description`, `Pinout`) and reject footer/prose metadata. `abs_max_ratings` requires `Absolute Maximum` section context and rejects `Recommended Operating Conditions` or `typ` rows. Footer lines and bare headings cannot establish a built-in fact.

## Reading report JSON

Both CLI reports include `status` (string), `exit_code` (integer), `tool_sha256` (full 64-character lowercase SHA-256 hex digest of the script bytes), `spec_sha256` (when a JSON lock/spec file is provided), `findings` (list), and `summary` (object). The fallback summary contains `finding_count`. `--out` writes the same report as stdout.

| Script | Additional result keys | Result interpretation |
| --- | --- | --- |
| Parts lock | `parts_checked`, `parts`, `violations`, `incomplete`, `warnings`, `violation_count`, `incomplete_count`, `warning_count`, `spec_sha256` | `findings` includes violations and incomplete checks. Exit 0 passes, 3 flags a violation, and 4 indicates incomplete validation (including `EXAMPLE_SPEC_UNMODIFIED`). Symbol packing can also exit 1 for missing tooling. |
| Datasheet facts | `part`, `source`, `source_sha256`, `source_type`, `pages_indexed`, `required_facts`, `missing_required_facts`, `facts`, `spec_sha256` (when `--spec` used) | Each fact is `VERIFIED`, `PARTIAL`, or `CANNOT_VERIFY`. Each accepted match contains `page`, `line`, and `quote`. With `--strict`, any unresolved required fact exits 4. Read `status` even on exit 0 in advisory mode. Missing Poppler exits 1 for a PDF. |

Early failures may include `error` or `reason` before analysis-specific keys are available.

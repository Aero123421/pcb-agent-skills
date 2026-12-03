# Schematic and datasheet CLI schemas · v6.1.0

Run these commands from the repository root. Both scripts accept `--help` and `--self-test`.

## Parts lock

```sh
S=skills/pcb-schematic-datasheet/scripts
pcb-python "$S/parts_lock.py" --example-spec > parts.lock.json
pcb-python "$S/parts_lock.py" --lock parts.lock.json --out parts-report.json
```

`--example-spec` prints a minimal input document and exits 0. The example checks a populated capacitor’s dielectric, package, and voltage derating.

```json
{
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
- `parts` is a nonempty array. Each populated entry needs a unique `ref`, an `mpn`, and verifiable part data. For pin/pad checks supply `symbol_file`, `symbol`, and `footprint_file`. Optional `pin_functions` maps pin numbers to pin names. Optional `lcsc` and `expected_tier` enable catalog checks.

## Datasheet evidence

```sh
S=skills/pcb-schematic-datasheet/scripts
pcb-python "$S/extract_datasheet_facts.py" --input datasheet.pdf \
  --require pin_configuration,abs_max_ratings,thermal_resistance --strict --out facts.json
```

`--input PDF_OR_TXT [--part ID] [--require KEY,KEY] [--spec JSON] [--strict] [--out REPORT]` accepts PDFs and cached text with form-feed page breaks. The optional custom spec maps a fact key to extraction patterns. For example, save this as `facts-spec.json` and pass `--spec facts-spec.json --require settling_time`.

```json
{
  "settling_time": {
    "description": "Output settling time",
    "patterns": ["settling\\s+time"],
    "require_quantitative": true
  }
}
```

Built-in keys are `abs_max_ratings`, `operating_conditions`, `logic_thresholds`, `timing_slew_limits`, `power_sequencing_reset`, `pin_configuration`, and `thermal_resistance`. The default requires every built-in and custom fact.

For PDFs the extractor tries plain Poppler text, then retries with `pdftotext -layout` when facts are missing or partial. A fact’s `source_type` identifies the extraction used for its citations. Line numbers are global within that extraction, and page numbers start at 1. Pin verification requires structured evidence on at least two matching lines and at least two distinct pin numbers. Footer lines and bare headings cannot establish a built-in fact.

## Reading report JSON

Both CLI reports include `status` (string), `exit_code` (integer), `tool_sha256` (full 64-character lowercase SHA-256 hex digest of the script bytes), `findings` (list), and `summary` (object). The fallback summary contains `finding_count`. `--out` writes the same report as stdout.

| Script | Additional result keys | Result interpretation |
| --- | --- | --- |
| Parts lock | `parts_checked`, `parts`, `violations`, `incomplete`, `warnings`, `violation_count`, `incomplete_count`, `warning_count` | `findings` includes violations and incomplete checks. Exit 0 passes, 3 flags a violation, and 4 indicates incomplete validation. Symbol packing can also exit 1 for missing tooling. |
| Datasheet facts | `part`, `source`, `source_sha256`, `source_type`, `pages_indexed`, `required_facts`, `missing_required_facts`, `facts` | Each fact is `VERIFIED`, `PARTIAL`, or `CANNOT_VERIFY`. Each accepted match contains `page`, `line`, and `quote`. With `--strict`, any unresolved required fact exits 4. Read `status` even on exit 0 in advisory mode. Missing Poppler exits 1 for a PDF. |

Early failures may include `error` or `reason` before analysis-specific keys are available.

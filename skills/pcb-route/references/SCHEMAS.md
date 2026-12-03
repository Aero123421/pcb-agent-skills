# Routing JSON and CLI · v6.1.0

Run these commands from the `pcb-route` skill directory (or resolve via `PCB_SKILLS="${PCB_SKILLS:-$HOME/.agents/skills}"`). Substitute the exact net and reference names on your board. Each gate prints one JSON report to stdout. `--out <path>` saves the same report, including `status`, `exit_code`, `tool_sha256` (SHA-256 of the script), `summary`, and `findings` (plus `spec_sha256` for spec-taking gates). Standalone `--example-spec` prints the input template and exits 0.

> **Important:** `--example-spec` templates for `return_path_gate.py` and `emc_si_gate.py` include `"_example_template": true`. Customize the file with your board's actual nets/references and **remove `"_example_template"`** before running the gate; passing an unmodified template exits 4 (`EXAMPLE_SPEC_UNMODIFIED`).

## Staged routing

```sh
pcb-python scripts/staged_route.py --example-spec
pcb-python scripts/staged_route.py --pcb board.kicad_pcb --critical-nets CLK --diff-pairs DP_P:DP_N --out route.json
```

The example describes CLI arguments. Supply comma-separated board net names to `--critical-nets` and comma-separated distinct `P:N` tokens to `--diff-pairs` (nonexistent board nets or `P == N` exit 4). The example contains this JSON shape.

```json
{"cli":"pcb-python scripts/staged_route.py --pcb board.kicad_pcb --critical-nets CLK --diff-pairs DP_P:DP_N --out route.json","critical_nets":["CLK"],"diff_pairs":["DP_P:DP_N"]}
```

Validate the emitted template with this JSON Schema.

```json
{"type":"object","required":["cli","critical_nets","diff_pairs"],"properties":{"cli":{"type":"string"},"critical_nets":{"type":"array","items":{"type":"string"}},"diff_pairs":{"type":"array","items":{"type":"string","pattern":"^[^:,]+:[^:,]+$"}}}}
```

| Report field | Interpretation |
|---|---|
| `diff_pair_diagnostics[]` | One row per declared pair. Computed after Stage 1 (streamed to stderr and stored under `stages.stage1_critical.diff_pair_diagnostics`) and **recomputed on the final routed/refilled board** before live promotion (stored at top-level `diff_pair_diagnostics` and `stages.stage4_audit.diff_pair_diagnostics`). Segment counts include each arc once. `locked_before_stage1` and `locked_after` separate pre-existing locks from post-Stage-1 locks (`locked_segments` is the larger of the two). `skew_mm` includes multi-layer via Z-barrel span (`layer_z_span_mm` from board stackup, or `1.6 mm` board-thickness fallback). Coupling uses same-layer parallel overlap normalized by the longer trace with `1e-9` boundary tolerance at `0.50`. When Stage 1 defers diff pairs to Stage 2, unlocked pairs report `DEFERRED` at Stage 1 instead of a false warning. Below `0.50`, `status` distinguishes `DIFF_PAIR_PRELOCKED_LOW_COUPLING` (locked before Stage 1), `DIFF_PAIR_LOCKED_POST_STAGE1_LOW_COUPLING` (locked only after Stage 1), and `DIFF_PAIR_LOW_COUPLING_POST_STAGE1` / `DIFF_PAIR_LOW_COUPLING` (unlocked). |
| `unrouted_blockers[]` | Up to 20 distinct DRC witnesses on the final audited board, ranked by occurrence count with pads first on ties. Preserves bracketed bus net names such as `BUS[0]`. `ref`, `pin`, `x_mm` and `y_mm` locate the endpoint. Track/via witnesses use null ref and pin. `nearest_foreign_nets` ranks up to three foreign nets by copper distance on overlapping layers. `is_isolated_gnd_pad` marks a reported GND pad without touching same-net copper on its layers. |
| `congestion_report.unrouted_blockers[]` | Geometry at the stalled pass, including a candidate that failed promotion. On a budget stall the top-level report describes the best retained snapshot or its final refill. |
| `summary` | Compact status object (`status`, `exit_code`, baseline/final DRC errors & opens, `diff_pairs_checked`, `unrouted_blocker_count`, `finding_count`, `rolled_back`, `two_strike_triggered`, `budget_starved`). |

## Return path

```sh
pcb-python scripts/return_path_gate.py --example-spec > return.json
# Edit return.json with your board's routed signals/reference nets and remove "_example_template".
pcb-python scripts/return_path_gate.py --pcb board.kicad_pcb --spec return.json --out return-report.json
```

Emitted template (`--example-spec`):

```json
{"_example_template":true,"signals":[{"net":"CLK"}],"reference_nets":["GND"],"max_void_mm":0.5,"max_stitch_via_mm":2.0}
```

Strict JSON Schema for customized `return.json` (rejects unknown keys and unmodified `_example_template: true` with exit 4):

```json
{
  "type": "object",
  "required": ["signals"],
  "additionalProperties": false,
  "properties": {
    "schema_version": {"type": "string"},
    "description": {"type": "string"},
    "notes": {"type": "string"},
    "reference_nets": {"type": "array", "minItems": 1, "items": {"type": "string", "minLength": 1}},
    "allow_cap_bridge_nets": {"type": "array", "items": {"type": "string", "minLength": 1}},
    "max_void_mm": {"type": "number", "minimum": 0},
    "max_stitch_via_mm": {"type": "number", "exclusiveMinimum": 0},
    "max_stitch_mm": {"type": "number", "exclusiveMinimum": 0},
    "require_filled_zones": {"type": "boolean"},
    "signals": {
      "type": "array",
      "minItems": 1,
      "items": {
        "type": "object",
        "required": ["net"],
        "additionalProperties": false,
        "properties": {
          "net": {"type": "string", "minLength": 1},
          "reference_nets": {"type": "array", "minItems": 1, "items": {"type": "string", "minLength": 1}},
          "allow_cap_bridge_nets": {"type": "array", "items": {"type": "string", "minLength": 1}},
          "max_void_mm": {"type": "number", "minimum": 0},
          "max_stitch_via_mm": {"type": "number", "exclusiveMinimum": 0},
          "max_stitch_mm": {"type": "number", "exclusiveMinimum": 0},
          "notes": {"type": "string"}
        }
      }
    },
    "cap_bridges": {
      "type": "array",
      "items": {
        "type": "object",
        "additionalProperties": false,
        "properties": {
          "ref": {"type": "string", "minLength": 1},
          "net_a": {"type": "string", "minLength": 1},
          "net_b": {"type": "string", "minLength": 1},
          "pad_a": {"type": "string", "minLength": 1},
          "pad_b": {"type": "string", "minLength": 1},
          "notes": {"type": "string"}
        }
      }
    }
  }
}
```

Each signal must exist in the PCB and have routed copper. Use `cap_bridges[]` together with `allow_cap_bridge_nets[]` to declare explicit decoupling capacitors bridging cross-net reference transitions (e.g., `GND` <-> `VCC_3V3`); 2-terminal `C*` capacitors are also auto-discovered. Save filled reference pours before checking. `--ir board-ir.json` can supply pre-extracted geometry. Inspect `signals`, `summary`, `spec_sha256`, `findings`, and `validation_errors` for net names, layers, witness coordinates, and incomplete scope.

## EMC and signal integrity

```sh
pcb-python scripts/emc_si_gate.py --example-spec > emc.json
# Edit emc.json with your board's actual nets/components and remove "_example_template".
pcb-python scripts/emc_si_gate.py --pcb board.kicad_pcb --spec emc.json --parts-lock parts.lock.json --out emc-report.json
```

`--spec` is required by default: omitting `--spec` exits 4 (`MISSING_EMC_SPEC`) to prevent vacuous PASS (pass `--allow-empty-spec` only to explicitly opt out).

Emitted template (`--example-spec`):

```json
{"_example_template":true,"diff_pairs":[{"p":"DP_P","n":"DP_N","max_skew_mm":0.5,"min_coupling":0.5}],"reference_nets":["GND"]}
```

Strict JSON Schema for customized `emc.json` (enforces `min_coupling` in `[0, 1]`, `max_skew_mm >= 0`, `target_gap_mm > 0`, distinct `p != n`, existing PCB nets/refs, and rejects unmodified `_example_template: true` with exit 4):

```json
{
  "type": "object",
  "additionalProperties": false,
  "properties": {
    "schema_version": {"type": "string"},
    "description": {"type": "string"},
    "notes": {"type": "string"},
    "reference_nets": {"type": "array", "items": {"type": "string", "minLength": 1}},
    "reference_layers": {"type": "array", "items": {"type": "string", "minLength": 1}},
    "broadside_layer_pairs": {"type": "array", "items": {"type": "array", "minItems": 2, "maxItems": 2, "items": {"type": "string"}}},
    "diff_pairs": {
      "type": "array",
      "items": {
        "type": "object",
        "required": ["p", "n"],
        "additionalProperties": false,
        "properties": {
          "p": {"type": "string", "minLength": 1},
          "n": {"type": "string", "minLength": 1},
          "name": {"type": "string"},
          "max_skew_mm": {"type": "number", "minimum": 0},
          "target_gap_mm": {"type": "number", "exclusiveMinimum": 0},
          "min_coupling": {"type": "number", "minimum": 0, "maximum": 1},
          "edge_rate_ns": {"type": "number", "exclusiveMinimum": 0},
          "notes": {"type": "string"}
        }
      }
    },
    "esd_nets": {
      "type": "array",
      "items": {
        "type": "object",
        "required": ["net", "connector_ref", "tvs_ref"],
        "additionalProperties": false,
        "properties": {
          "net": {"type": "string", "minLength": 1},
          "connector_ref": {"type": "string", "minLength": 1},
          "tvs_ref": {"type": "string", "minLength": 1},
          "ic_ref": {"type": "string", "minLength": 1},
          "downstream_ref": {"type": "string", "minLength": 1},
          "series_r_ref": {"type": "string", "minLength": 1},
          "max_esd_pf": {"type": "number", "minimum": 0},
          "capacitance_pf": {"type": "number", "minimum": 0},
          "max_tvs_gnd_via_mm": {"type": "number", "minimum": 0},
          "notes": {"type": "string"}
        }
      }
    },
    "esd_components": {
      "type": "array",
      "items": {
        "type": "object",
        "required": ["ref"],
        "additionalProperties": false,
        "properties": {
          "ref": {"type": "string", "minLength": 1},
          "capacitance_pf": {"type": "number", "minimum": 0},
          "max_esd_pf": {"type": "number", "minimum": 0},
          "notes": {"type": "string"}
        }
      }
    },
    "switching_nets": {
      "type": "array",
      "items": {
        "oneOf": [
          {"type": "string", "minLength": 1},
          {
            "type": "object",
            "required": ["net"],
            "additionalProperties": false,
            "properties": {
              "net": {"type": "string", "minLength": 1},
              "max_len_mm": {"type": "number", "minimum": 0},
              "max_area_mm2": {"type": "number", "minimum": 0},
              "notes": {"type": "string"}
            }
          }
        ]
      }
    },
    "clock_nets": {"type": "array", "items": {"type": "string", "minLength": 1}},
    "high_speed_nets": {"type": "array", "items": {"type": "string", "minLength": 1}},
    "sensitive_nets": {"type": "array", "items": {"type": "string", "minLength": 1}},
    "analog_nets": {"type": "array", "items": {"type": "string", "minLength": 1}},
    "aggressor_nets": {"type": "array", "items": {"type": "string", "minLength": 1}},
    "analog_rails": {"type": "array", "items": {"type": "string", "minLength": 1}},
    "digital_aggressor_refs": {"type": "array", "items": {"type": "string", "minLength": 1}},
    "allowed_analog_refs": {"type": "array", "items": {"type": "string", "minLength": 1}},
    "max_esd_pf": {"type": "number", "minimum": 0},
    "clock_spacing_mult": {"type": "number", "minimum": 0},
    "min_clock_spacing_mm": {"type": "number", "minimum": 0},
    "edge_rate_ns": {"type": "number", "exclusiveMinimum": 0},
    "er_eff": {"type": "number", "minimum": 1},
    "max_return_detour_mm": {"type": "number", "minimum": 0},
    "max_sw_len_mm": {"type": "number", "minimum": 0},
    "max_stitch_mm": {"type": "number", "minimum": 0},
    "min_diff_coupling": {"type": "number", "minimum": 0, "maximum": 1},
    "max_broadside_mm2": {"type": "number", "minimum": 0}
  }
}
```

Supply `--parts-lock parts.lock.json` for component domain and TVS capacitance evidence. Each EMC design violation appears in both `findings` and `violations`, alongside `spec_sha256` and `summary`. See the extended EMC example in [COMMANDS.md](COMMANDS.md#extended-emcsi-spec-example).

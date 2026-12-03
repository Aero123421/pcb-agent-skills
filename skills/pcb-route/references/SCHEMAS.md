# Routing JSON and CLI · v6.1.0

Run these commands from the `pcb-route` skill directory. Substitute the exact net and reference names on your board. Each gate prints one JSON report to stdout. `--out <path>` saves the same report, including `status`, `exit_code`, `tool_sha256` (SHA-256 of the script) and `findings`. Standalone `--example-spec` prints the input template and exits 0.

## Staged routing

```sh
pcb-python scripts/staged_route.py --example-spec
pcb-python scripts/staged_route.py --pcb board.kicad_pcb --critical-nets CLK --diff-pairs DP_P:DP_N --out route.json
```

The example describes CLI arguments. Supply comma-separated names to `--critical-nets` and comma-separated `P:N` tokens to `--diff-pairs`. The example contains this JSON shape.

```json
{"cli":"pcb-python scripts/staged_route.py --pcb board.kicad_pcb --critical-nets CLK --diff-pairs DP_P:DP_N --out route.json","critical_nets":["CLK"],"diff_pairs":["DP_P:DP_N"]}
```

Validate the emitted template with this JSON Schema.

```json
{"type":"object","required":["cli","critical_nets","diff_pairs"],"properties":{"cli":{"type":"string"},"critical_nets":{"type":"array","items":{"type":"string"}},"diff_pairs":{"type":"array","items":{"type":"string","pattern":"^[^:,]+:[^:,]+$"}}}}
```

| Report field | Interpretation |
|---|---|
| `diff_pair_diagnostics[]` | One row per declared pair when Stage 1 completes, streamed to stderr before Stage 2. Segment counts include each arc once. `locked_segments` is the larger of the before and after pair lock counts. Coupling and skew describe the board selected for bulk routing. Coupling uses same-layer parallel overlap, normalized by the longer trace. Below 0.50, `status` gives the warning code. |
| `unrouted_blockers[]` | Up to 20 distinct DRC witnesses on the final audited board, ranked by occurrence count with pads first on ties. `ref`, `pin`, `x_mm` and `y_mm` locate the endpoint. Track/via witnesses use null ref and pin. `nearest_foreign_nets` ranks up to three nets by copper distance on overlapping layers. `is_isolated_gnd_pad` marks a reported GND pad without touching same-net copper on its layers. |
| `congestion_report.unrouted_blockers[]` | Geometry at the stalled pass, including a candidate that failed promotion. On a budget stall the top-level report describes the best retained snapshot or its final refill. |

## Return path

```sh
pcb-python scripts/return_path_gate.py --example-spec > return.json
pcb-python scripts/return_path_gate.py --pcb board.kicad_pcb --spec return.json --out return-report.json
```

```json
{"signals":[{"net":"CLK"}],"reference_nets":["GND"],"max_void_mm":0.5,"max_stitch_via_mm":2.0}
```

This JSON Schema covers the global-reference template.

```json
{
  "type":"object","required":["signals","reference_nets"],"additionalProperties":false,
  "properties":{
    "signals":{"type":"array","minItems":1,"items":{"type":"object","required":["net"],"properties":{"net":{"type":"string","minLength":1}}}},
    "reference_nets":{"type":"array","minItems":1,"items":{"type":"string","minLength":1}},
    "max_void_mm":{"type":"number","minimum":0},
    "max_stitch_via_mm":{"type":"number","exclusiveMinimum":0}
  }
}
```

The gate also accepts per-signal reference nets, void and stitch limits, and explicit `cap_bridges` with `allow_cap_bridge_nets`. Each signal must exist and have routed copper. Save the reference pours before checking. `--ir board-ir.json` can supply pre-extracted geometry. Inspect `signals`, `findings` and `validation_errors` for net names, layers, witness coordinates and incomplete scope.

## EMC and signal integrity

```sh
pcb-python scripts/emc_si_gate.py --example-spec > emc.json
pcb-python scripts/emc_si_gate.py --pcb board.kicad_pcb --spec emc.json --out emc-report.json
```

```json
{"diff_pairs":[{"p":"DP_P","n":"DP_N","max_skew_mm":0.5,"min_coupling":0.5}],"reference_nets":["GND"]}
```

This JSON Schema covers the differential-pair template.

```json
{
  "type":"object","required":["diff_pairs"],"additionalProperties":false,
  "properties":{
    "reference_nets":{"type":"array","items":{"type":"string"}},
    "diff_pairs":{"type":"array","minItems":1,"items":{
      "type":"object","required":["p","n"],"additionalProperties":false,
      "properties":{"p":{"type":"string"},"n":{"type":"string"},"max_skew_mm":{"type":"number","minimum":0},"target_gap_mm":{"type":"number","exclusiveMinimum":0},"min_coupling":{"type":"number","minimum":0,"maximum":1}}
    }}
  }
}
```

The gate also accepts `clock_nets`, `high_speed_nets`, `sensitive_nets`, `aggressor_nets`, `analog_rails`, `switching_nets` and `esd_nets` for other checks. Supply `--parts-lock parts.lock.json` for component evidence. Each EMC design violation appears in both `findings` and the original `violations` list. See the extended EMC example in [COMMANDS.md](COMMANDS.md).

# PCB Routing & EMC/SI Commands Reference (v6.1)

## 1. Automated Staged Autorouting Orchestrator (`scripts/staged_route.py`)

Standard v6.1 routing entry point: snapshots `.kicad_pcb` + `.kicad_pro` + `.kicad_dru` SHA-256 (aborts with `exit 5` + rollback if rule files are mutated!), validates that all declared `--critical-nets` and `--diff-pairs` exist in the PCB (`exit 4` if missing or `P == N`), routes critical/diff-pair nets in Stage 1, executes bulk routing (`tracemaker` or `freerouting`) with **2-strike anti-churn cutoff**, refills and **saves** all copper zones into `.kicad_pcb`, recomputes `diff_pair_diagnostics` on the final board (with multi-layer via Z-barrel span in `skew_mm`), verifies `kicad-cli` reload (atomic rollback on error), and runs return-path & `check_weird` hygiene:

```bash
PY="${PCB_TOOLS_PYTHON:-$(command -v pcb-python || command -v python3)}"

# End-to-end staged autorouting + mandatory zone refill-and-SAVE
"$PY" ~/.agents/skills/pcb-route/scripts/staged_route.py \
  --pcb board.kicad_pcb \
  --critical-nets "CLK_MAIN,SW_NODE,ISENSE_P,ISENSE_N" \
  --diff-pairs "USB_D_P:USB_D_N" \
  --router auto \
  --max-passes 2 \
  --out verify/staged_route.json

"$PY" ~/.agents/skills/pcb-route/scripts/staged_route.py --self-test
```

## 2. Mechanical 7-Pillar EMC/SI Geometry Gate (`scripts/emc_si_gate.py`)

Mechanically checks `.kicad_pcb` against `emc_spec.json` (and optional `parts.lock.json`) for:
1. ESD `Connector -> TVS -> Series R/IC` topology (`ESD_TVS_BYPASSED`).
2. Kelvin-over-SW projection (`KELVIN_SW_PROJECTION_OVERLAP`) & adjacent-layer broadside parallel overlap (`BROADSIDE_CROSSTALK_OVERLAP`).
3. Differential pair layer splits (`DIFF_PAIR_SPLIT_LAYER`), coupling ratio (`DIFF_PAIR_LOW_COUPLING`), and multi-layer skew (`DIFF_PAIR_SKEW`).
4. Switching-node routed length/area (`SW_NODE_TOO_LONG`) & high-speed layer-transition GND stitch vias (`MISSING_STITCH_VIA`).
5. Analog rail digital load leakage (`AVDD_DIGITAL_LEAKAGE`) & TVS parasitic capacitance (`ESD_CAPACITANCE_EXCEEDED`).
6. Same-layer 3W clock/aggressor-to-sensitive spacing (`CLOCK_3W_SPACING_VIOLATION`).
7. Return-path detour & missing adjacent reference planes (`RETURN_PATH_DETOUR`, `MISSING_REFERENCE_PLANE`).

`--spec emc_spec.json` is required by default (missing `--spec` exits 4 with `MISSING_EMC_SPEC`; pass `--allow-empty-spec` only to explicitly opt out). When starting from `--example-spec`, remove `"_example_template": true` after customizing for your board (otherwise the gate exits 4 with `EXAMPLE_SPEC_UNMODIFIED`).

```bash
PY="${PCB_TOOLS_PYTHON:-$(command -v pcb-python || command -v python3)}"

# Generate starter template, customize for your board, and remove "_example_template"
"$PY" ~/.agents/skills/pcb-route/scripts/emc_si_gate.py --example-spec > emc_spec.json

# Standalone 7-pillar EMC/SI audit
"$PY" ~/.agents/skills/pcb-route/scripts/emc_si_gate.py \
  --pcb board.kicad_pcb \
  --spec emc_spec.json \
  --parts-lock parts.lock.json \
  --out verify/emc_si.json

"$PY" ~/.agents/skills/pcb-route/scripts/emc_si_gate.py --self-test
```

### Extended EMC/SI Spec Example

Customize all net names and reference designators to match your board (do **not** include `"_example_template": true`):

```json
{
  "reference_nets": ["GND"],
  "diff_pairs": [
    {
      "p": "USB_D_P",
      "n": "USB_D_N",
      "max_skew_mm": 0.5,
      "target_gap_mm": 0.2,
      "min_coupling": 0.5
    }
  ],
  "esd_nets": [
    {
      "net": "USB_D_P",
      "connector_ref": "J1",
      "tvs_ref": "D1",
      "ic_ref": "U1",
      "max_esd_pf": 3.0
    }
  ],
  "esd_components": [
    {
      "ref": "D1",
      "capacitance_pf": 1.2,
      "max_esd_pf": 3.0
    }
  ],
  "switching_nets": [
    {
      "net": "SW_NODE",
      "max_len_mm": 12.0,
      "max_area_mm2": 25.0
    }
  ],
  "clock_nets": ["CLK_MAIN"],
  "high_speed_nets": ["SPI_SCK"],
  "sensitive_nets": ["ISENSE_P", "ISENSE_N"],
  "aggressor_nets": ["SW_NODE"],
  "analog_rails": ["AVDD_3V3"],
  "digital_aggressor_refs": ["U3"],
  "max_stitch_mm": 2.0
}
```

## 3. Real-Copper Return-Path Continuity Gate (`scripts/return_path_gate.py`)

Checks connected-component reference plane continuity, void limits, layer-transition stitch vias, and cross-net decoupling capacitor bridges (`cap_bridges[]` + `allow_cap_bridge_nets[]`). Remove `"_example_template": true` when customizing `--example-spec` output.

```bash
PY="${PCB_TOOLS_PYTHON:-$(command -v pcb-python || command -v python3)}"

"$PY" ~/.agents/skills/pcb-route/scripts/return_path_gate.py --example-spec > return_spec.json
# Edit return_spec.json with actual routed signals/reference nets and remove "_example_template"
"$PY" ~/.agents/skills/pcb-route/scripts/return_path_gate.py \
  --pcb board.kicad_pcb \
  --spec return_spec.json \
  --out verify/return_path.json

"$PY" ~/.agents/skills/pcb-route/scripts/return_path_gate.py --self-test
```

## 4. Low-Level Atomic Edit Wrapper Pattern

Always back up and reload-check after any manual router import or script edit (private `mktemp -d` temp dir prevents parallel collisions):

```bash
PCB="board.kicad_pcb"
KICAD_CLI="${PCB_KICAD_CLI:-$(command -v kicad10-cli || command -v kicad-cli)}"
WORK_TMP="$(mktemp -d)"
trap 'rm -rf "$WORK_TMP"' EXIT
cp "$PCB" "$WORK_TMP/board.bak.kicad_pcb"

# ... run routing step writing to "$PCB" ...

if ! LC_ALL=C "$KICAD_CLI" pcb drc --refill-zones --format json --output "$WORK_TMP/drc_reload.json" "$PCB" >/dev/null 2>&1; then
  echo "ERROR: KiCad failed to reload $PCB — rolling back" >&2
  cp "$WORK_TMP/board.bak.kicad_pcb" "$PCB"
  exit 1
fi
```

## 5. Direct Router Backends (Reference Recipes)

### `KiCadRoutingTools` (Rule Escalation Strictly Disabled!)
```bash
# High-level deterministic routing plan (2 positional args: input_file output_file; preserves board rules & fills zones)
krt-route board.kicad_pcb board_routed.kicad_pcb --board-rules --keep-placement --write-fill

# Low-level per-net / diff-pair routing (rule escalation strictly disabled!)
KRT_REPO="${KRT_REPO:-$HOME/.local/share/pcb-tools/repos/KiCadRoutingTools}"
krt-python "$KRT_REPO/py_router/route.py" board.kicad_pcb \
  --output board_crit.kicad_pcb \
  --nets DIFF_P DIFF_N CLK_MAIN \
  --escalation off
```

### `TraceMaker` (Primary Bulk Router)
```bash
tracemaker route board.kicad_pcb \
  --output board_routed.kicad_pcb \
  --relax \
  --si-rules \
  --split-cost 4
```

### `kce pcb dsn` + `Freerouting v2.6.0` + `kce pcb ses` (Fallback Bulk Router)
```bash
WORK_TMP="$(mktemp -d)"
DSN_PATH="$WORK_TMP/board.dsn"
SES_PATH="$WORK_TMP/board.ses"

kce pcb dsn -o "$DSN_PATH"
grep -n -E '^\s*\(class ' "$DSN_PATH"

freerouting-cli \
  -de "$DSN_PATH" \
  -do "$SES_PATH" \
  --router.max_threads=1 \
  --router.autorouter.max_passes=5 \
  --router.fanout.enabled=false \
  --router.optimizer.enabled=false

kce pcb ses "$SES_PATH"
LC_ALL=C "${PCB_KICAD_CLI:-$(command -v kicad10-cli || command -v kicad-cli)}" pcb drc \
  --refill-zones --format json --output "$WORK_TMP/drc_ses.json" board.kicad_pcb
rm -rf "$WORK_TMP"
```

## 6. Manual Refill-and-SAVE Zones, Return-Path Audit & Copper Hygiene

```bash
# Refill all copper zones AND save into board.kicad_pcb via kicad10-python / pcbnew
KICAD_PY="${PCB_KICAD_PYTHON:-$(command -v kicad10-python || command -v python3)}"
"$KICAD_PY" -c '
import pcbnew, sys
b = pcbnew.LoadBoard(sys.argv[1])
pcbnew.ZONE_FILLER(b).Fill(b.Zones())
pcbnew.SaveBoard(sys.argv[1], b, True)
' board.kicad_pcb

# Return-path continuity audit (verified CLI: --nets wildcard)
tracemaker return-paths --nets '*' board.kicad_pcb

# Copper hygiene check (require native rc=0 and stacked-copper=0, dangling-end=0, dangling-via=0, soft-joint=0)
KRT_REPO="${KRT_REPO:-$HOME/.local/share/pcb-tools/repos/KiCadRoutingTools}"
krt-python "$KRT_REPO/py_router/check_weird.py" board.kicad_pcb
```


## v7.1.0 Pre-Route Power-Pour & Copper Craftsmanship Audit
```bash
# Synthesize IPC-2152 single-piece power polygons + outer-layer inductor signal keepouts BEFORE signal routing:
pcbx route power-pour --pcb board.kicad_pcb --power-net VBUS:10.0 --power-net SW:10.0 --copper-oz 2.0 --temp-rise-c 20.0

# Audit power-pour adequacy, zone unity (no multi-island fragmentation), traces under power inductors,
# isolation-barrier mounting-hole/creepage pinch, Kelvin pair length matching, and analog ground voids:
pcbx check copper --pcb board.kicad_pcb --power-net VBUS:10.0 --copper-oz 2.0 --out verify/copper_audit.json
```

# PCB Routing & EMC/SI Commands Reference (v5)

## 1. Automated Staged Autorouting Orchestrator (`scripts/staged_route.py`)

Standard v5 routing entry point: snapshots `.kicad_pcb` + `.kicad_pro` SHA-256 (aborts with `exit 5` + rollback if `.kicad_pro` is mutated!), routes critical/diff-pair nets in Stage 1, executes bulk routing (`tracemaker` or `freerouting`) with **2-strike anti-churn cutoff**, refills and **saves** all copper zones into `.kicad_pcb`, verifies `kicad-cli` reload (atomic rollback on error), and runs return-path & `check_weird` hygiene:

```bash
PY="${PCB_TOOLS_PYTHON:-$(command -v pcb-python || command -v python3)}"

# End-to-end staged autorouting + mandatory zone refill-and-SAVE
"$PY" ~/.agents/skills/pcb-route/scripts/staged_route.py \
  --pcb board.kicad_pcb \
  --critical-nets "CLK_MAIN,SW_NODE,ISENSE_P,ISENSE_N" \
  --diff-pairs "USB_D_P:USB_D_N" \
  --router auto \
  --max-passes 2 \
  --output-json verify/staged_route.json

"$PY" ~/.agents/skills/pcb-route/scripts/staged_route.py --self-test
```

## 2. Mechanical 5-Pillar EMC/SI Geometry Gate (`scripts/emc_si_gate.py`)

Mechanically checks `.kicad_pcb` (and optional `emc_spec.json` / `parts.lock.json`) for:
1. ESD `Connector -> TVS -> Series R/IC` topology (`ESD_TVS_BYPASSED`) & TVS capacitance (`ESD_CAPACITANCE_EXCEEDED`).
2. Kelvin-over-SW projection (`KELVIN_SW_PROJECTION_OVERLAP`) & adjacent-layer broadside parallel overlap (`BROADSIDE_CROSSTALK_OVERLAP`).
3. Differential pair layer splits (`DIFF_PAIR_SPLIT_LAYER`), coupling ratio (`DIFF_PAIR_LOW_COUPLING`), and skew (`DIFF_PAIR_SKEW`).
4. Switching-node routed length (`SW_NODE_TOO_LONG`) & high-speed layer-transition GND stitch vias (`MISSING_STITCH_VIA`).
5. Analog rail digital load leakage (`AVDD_DIGITAL_LEAKAGE`).

```bash
PY="${PCB_TOOLS_PYTHON:-$(command -v pcb-python || command -v python3)}"

# Standalone 5-pillar EMC/SI audit (also auto-run inside verify.sh --tier release!)
"$PY" ~/.agents/skills/pcb-route/scripts/emc_si_gate.py \
  --pcb board.kicad_pcb \
  --parts-lock parts.lock.json

# With explicit emc_spec.json overrides
"$PY" ~/.agents/skills/pcb-route/scripts/emc_si_gate.py \
  --pcb board.kicad_pcb \
  --spec emc_spec.json \
  --parts-lock parts.lock.json

"$PY" ~/.agents/skills/pcb-route/scripts/emc_si_gate.py --self-test
```

## 3. Low-Level Atomic Edit Wrapper Pattern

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

## 4. Direct Router Backends (Reference Recipes)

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

## 5. Manual Refill-and-SAVE Zones, Return-Path Audit & Copper Hygiene

```bash
# Refill all copper zones AND save into board.kicad_pcb via kicad10-python / pcbnew
KICAD_PY="${PCB_KICAD_PYTHON:-$(command -v kicad10-python || command -v python3)}"
"$KICAD_PY" -c '
import pcbnew, sys
b = pcbnew.LoadBoard(sys.argv[1])
pcbnew.ZONE_FILLER(b).Fill(b.Zones())
b.Save(sys.argv[1])
' board.kicad_pcb

# Return-path continuity audit (verified CLI: --nets wildcard)
tracemaker return-paths --nets '*' board.kicad_pcb

# Copper hygiene check (require native rc=0 and stacked-copper=0, dangling-end=0, dangling-via=0, soft-joint=0)
KRT_REPO="${KRT_REPO:-$HOME/.local/share/pcb-tools/repos/KiCadRoutingTools}"
krt-python "$KRT_REPO/py_router/check_weird.py" board.kicad_pcb
```

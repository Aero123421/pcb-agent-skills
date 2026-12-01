# PCB Routing Commands Reference

## 1. Atomic Edit Wrapper Pattern

Always back up and reload-check after every automated routing import or script edit:

```bash
PCB="board.kicad_pcb"
cp "$PCB" "${PCB}.bak"

# ... run routing step writing to "$PCB" ...

if ! LC_ALL=C kicad10-cli pcb drc --refill-zones --format json --output /tmp/drc_reload.json "$PCB" >/dev/null 2>&1; then
  echo "ERROR: KiCad failed to reload $PCB — rolling back" >&2
  mv "${PCB}.bak" "$PCB"
  exit 1
fi
rm -f "${PCB}.bak"
```

## 2. Stage 1: Critical Nets, Diff Pairs & Length Matching (`KiCadRoutingTools`)

> **WARNING (`.kicad_pro` Tampering Guard)**: `KiCadRoutingTools` defaults to `--escalation fab`, which silently relaxes `.kicad_pro` clearance/via/drill/annular rules! Always pass `--escalation none` and verify `.kicad_pro` via `sentinel_drc.py` against `PCB_ORACLE_DIR`.

```bash
# Rust 45-degree A* routing for critical diff pairs & clocks (escalation disabled!)
krt-route board.kicad_pcb --escalation none --nets "DIFF_P,DIFF_N,CLK_MAIN" --diff-pair --dubins

# Length / delay matching with trombone meanders
krt-route board.kicad_pcb --escalation none --length-match --group "BUS_DATA" --tolerance-mm 0.25 --trombone

# Dense fine-pitch escape fallback
KRT_REPO="$HOME/.local/share/pcb-tools/repos/KiCadRoutingTools"
krt-python "$KRT_REPO/py_router/finer_grid_rung.py" board.kicad_pcb --component U1 --grid-step-mm 0.05
```

## 3. Stage 2: Bulk General Nets

### Primary: `TraceMaker` (Fast, Low Via Count, Zero `.kicad_pro` Mutation)
```bash
tracemaker route board.kicad_pcb \
  --output board_routed.kicad_pcb \
  --relax \
  --si-rules \
  --split-cost 4
```

### Fallback: `kce pcb dsn` + `Freerouting v2.6.0` (`freerouting-cli`)

Export Specctra DSN using **`kce pcb dsn`** (KiCad CLI does not provide a Specctra DSN export subcommand), then inspect `(class ...)` tokens for KiCad 10 multi-netclass token splitting:

```bash
# 1. Export Specctra DSN via kce
kce pcb dsn board.kicad_pcb --output /tmp/board.dsn

# 2. Preflight: verify every (class ...) name is a single unsplit token
grep -n -E '^\s*\(class ' /tmp/board.dsn

# 3. Route deterministically with Freerouting v2.6.0
#    ALWAYS disable fanout & optimizer on partially-routed boards to prevent 60-90s hangs!
freerouting-cli \
  -de /tmp/board.dsn \
  -do /tmp/board.ses \
  --router.max_threads=1 \
  --router.autorouter.max_passes=5 \
  --router.fanout.enabled=false \
  --router.optimizer.enabled=false
```

## 4. Stage 3: Return-Path Audit, Copper Hygiene & Zone-Refill DRC

```bash
# Return-path continuity audit over L2 GND plane
tracemaker return-paths board.kicad_pcb --ref-layer In1.Cu --format json --output /tmp/return_paths.json
jq '{splits: .split_crossings, missing_stitch_vias: .missing_return_vias}' /tmp/return_paths.json

# Copper hygiene check (require stacked-copper=0, dangling-end=0, dangling-via=0, soft-joint=0)
KRT_REPO="$HOME/.local/share/pcb-tools/repos/KiCadRoutingTools"
krt-python "$KRT_REPO/py_router/check_weird.py" board.kicad_pcb

# TraceMaker DRC (require 0 items_not_allowed)
tracemaker drc board.kicad_pcb --json

# Zone-refill DRC + schematic parity check
LC_ALL=C kicad10-cli pcb drc \
  --refill-zones \
  --schematic-parity \
  --severity-all \
  --format json \
  --output /tmp/drc_post_route.json \
  board.kicad_pcb

jq '{violations: (.violations | length), unconnected: (.unconnected_items | length), parity: (.schematic_parity | length)}' /tmp/drc_post_route.json
```

Always finish by running `pcb-verify-sim`'s `scripts/verify.sh` before declaring routing complete.

# PCB Routing Commands Reference

## Atomic Edit Wrapper Pattern

Use this pattern around every routing import or programmatic `.kicad_pcb` modification:

```bash
PCB="board.kicad_pcb"
cp "$PCB" "${PCB}.bak"

# ... run routing step writing to "$PCB" ...

# Reload-check with KiCad CLI (must parse cleanly!)
if ! kicad-cli pcb drc --refill-zones --format json --output /tmp/drc_reload.json "$PCB" >/dev/null 2>&1; then
  # Note: exit code 5 from --exit-code-violations is normal; here we omit --exit-code-violations
  # so non-zero specifically means parse/load/CLI failure.
  echo "ERROR: KiCad failed to reload $PCB — rolling back" >&2
  mv "${PCB}.bak" "$PCB"
  exit 1
fi
rm -f "${PCB}.bak"
```

## Stage 1: Critical Planes, Diff Pairs & Length Matching (`KiCadRoutingTools`)

> **WARNING (`.kicad_pro` Silent Tampering)**: `KiCadRoutingTools` defaults to `--escalation fab`, which silently weakens `.kicad_pro` clearance/via/drill/annular rules! Always pass `--escalation none` and verify `.kicad_pro` via `sentinel_drc.py` against `PCB_ORACLE_DIR`.

```bash
# Rust 45-degree A* routing for critical nets (explicitly disabling fab rule escalation!)
krt-route board.kicad_pcb --escalation none --nets "USB_D_P,USB_D_N,CLK_24M" --diff-pair --dubins

# Length / delay matching with trombone meanders
krt-route board.kicad_pcb --escalation none --length-match --group "DDR_DATA" --tolerance-mm 0.25 --trombone

# Dense escape fallback with finer grid rung
KRT_REPO="$HOME/.local/share/pcb-tools/repos/KiCadRoutingTools"
krt-python "$KRT_REPO/py_router/finer_grid_rung.py" board.kicad_pcb --component U1 --grid-step-mm 0.05
```

## Stage 2: Bulk General Nets

### Option A: `TraceMaker` (Primary — Fast, Fewest Vias, Zero `.kicad_pro` Tampering)
```bash
tracemaker route board.kicad_pcb \
  --output board_routed.kicad_pcb \
  --relax \
  --si-rules \
  --split-cost 4
```

### Option B: `Freerouting v2.6.0` Native CLI (`freerouting-cli`, Specctra Fallback)

**Preflight check for KiCad 10 multi-netclass DSN token-split bug:**
```bash
# Inspect exported Specctra DSN for split/malformed class tokens before routing
kicad10-cli pcb export specctra-dsn --output /tmp/board.dsn board.kicad_pcb
grep -n -E '^\s*\(class ' /tmp/board.dsn
# Confirm no netclass name contains spaces or split composite tokens (e.g. "ClassA, ClassB" unquoted).
# If present, assign explicit single-token netclasses in KiCad before exporting DSN.
```

Run Freerouting deterministically (use v2.6.0 flags; **disable fanout & optimizer on partially-routed boards** to avoid 60–90 s hang with empty `.ses`):
```bash
freerouting-cli \
  -de /tmp/board.dsn \
  -do /tmp/board.ses \
  --router.max_threads=1 \
  --router.autorouter.max_passes=5 \
  --router.fanout.enabled=false \
  --router.optimizer.enabled=false

# Import Specctra session back into KiCad PCB via kicad10-python / pcbnew script, then reload-check!
```

## Stage 3: Return-Path Audit & Zone-Refill DRC

### Return-Path Continuity Audit
```bash
tracemaker return-paths board.kicad_pcb --ref-layer In1.Cu --format json --output /tmp/return_paths.json
jq '{splits: .split_crossings, missing_stitch_vias: .missing_return_vias}' /tmp/return_paths.json
```
Check manually/programmatically for every high-speed net (USB, SPI, clocks, SW node):
- Continuous L2 GND plane directly beneath signal trace (no cutouts, thermal slots, or power-plane splits).
- GND stitching via within <= 2 mm of every signal layer transition.

### Copper Hygiene Check (`KRT check_weird.py` + `TraceMaker drc`)
```bash
KRT_REPO="$HOME/.local/share/pcb-tools/repos/KiCadRoutingTools"
krt-python "$KRT_REPO/py_router/check_weird.py" board.kicad_pcb
# Require: stacked-copper=0, dangling-end=0, dangling-via=0, zero-length segments=0
tracemaker drc board.kicad_pcb --json
# Require: 0 items_not_allowed (no vias inside vias_no keepouts)
```

### Zone-Refill DRC
```bash
kicad-cli pcb drc \
  --refill-zones \
  --severity-all \
  --format json \
  --output /tmp/drc_post_route.json \
  board.kicad_pcb

jq '{violations: (.violations | length), unconnected: (.unconnected_items | length)}' /tmp/drc_post_route.json
```
Always hand off to `pcb-verify-sim` (`sentinel_drc.py` / `verify.sh`) before declaring routing complete.

# PCB Routing Commands Reference (v4)

## 1. Atomic Edit Wrapper Pattern

Always back up and reload-check after every automated routing import or script edit (PID-scoped temp files prevent parallel collisions):

```bash
PCB="board.kicad_pcb"
TMP_DRC="${TMPDIR:-/tmp}/drc_reload_$$.json"
cp "$PCB" "${PCB}.bak"

# ... run routing step writing to "$PCB" ...

if ! LC_ALL=C kicad10-cli pcb drc --refill-zones --format json --output "$TMP_DRC" "$PCB" >/dev/null 2>&1; then
  echo "ERROR: KiCad failed to reload $PCB — rolling back" >&2
  mv "${PCB}.bak" "$PCB"
  rm -f "$TMP_DRC"
  exit 1
fi
rm -f "${PCB}.bak" "$TMP_DRC"
```

## 2. Stage 1: Critical Nets, Diff Pairs & Length Matching (`KiCadRoutingTools`)

> **WARNING (`.kicad_pro` Tampering Guard)**: `KiCadRoutingTools` defaults to `--escalation fab`, which silently relaxes `.kicad_pro` clearance/via/drill/annular rules! Always pass **`--escalation off`** and verify `.kicad_pro` via `sentinel_drc.py`.

```bash
# Rust 45-degree A* routing for critical nets (rule escalation strictly disabled!)
krt-route board.kicad_pcb --escalation off --nets "DIFF_P,DIFF_N,CLK_MAIN" --diff-pair --dubins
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
```bash
BOARD_NAME="$(basename board.kicad_pcb .kicad_pcb)"
DSN_PATH="${TMPDIR:-/tmp}/${BOARD_NAME}_$$.dsn"
SES_PATH="${TMPDIR:-/tmp}/${BOARD_NAME}_$$.ses"

# 1. Export Specctra DSN via kce (KiCad CLI has no Specctra DSN export)
kce pcb dsn -o "$DSN_PATH"

# 2. Preflight: verify every (class ...) name is a single unsplit token
grep -n -E '^\s*\(class ' "$DSN_PATH"

# 3. Route deterministically (disable fanout & optimizer on partially-routed boards to avoid hangs)
freerouting-cli \
  -de "$DSN_PATH" \
  -do "$SES_PATH" \
  --router.max_threads=1 \
  --router.autorouter.max_passes=5 \
  --router.fanout.enabled=false \
  --router.optimizer.enabled=false
```

## 4. Stage 3: Refill-and-SAVE Zones, Return-Path Audit & Copper Hygiene

> **CRITICAL**: `kicad10-cli pcb drc --refill-zones` refills zones ONLY in memory! Before exporting Gerbers, refill and SAVE zones into `.kicad_pcb` (verified by `fab_geometry_gate.py` `UNFILLED_ZONE_GERBER`).

```bash
# Refill all copper zones AND save into board.kicad_pcb via kicad10-python / pcbnew
kicad10-python -c '
import pcbnew, sys
b = pcbnew.LoadBoard(sys.argv[1])
pcbnew.ZONE_FILLER(b).Fill(b.Zones())
b.Save(sys.argv[1])
' board.kicad_pcb

# Return-path continuity audit (verified CLI: --nets wildcard)
tracemaker return-paths --nets '*' board.kicad_pcb

# Copper hygiene check (require stacked-copper=0, dangling-end=0, dangling-via=0, soft-joint=0)
KRT_REPO="${KRT_REPO:-$HOME/.local/share/pcb-tools/repos/KiCadRoutingTools}"
krt-python "$KRT_REPO/py_router/check_weird.py" board.kicad_pcb

# Zone-refill DRC + schematic parity check
TMP_DRC="${TMPDIR:-/tmp}/drc_post_route_$$.json"
LC_ALL=C kicad10-cli pcb drc \
  --refill-zones \
  --schematic-parity \
  --severity-all \
  --format json \
  --output "$TMP_DRC" \
  board.kicad_pcb
jq '{violations: (.violations | length), unconnected: (.unconnected_items | length), parity: (.schematic_parity | length)}' "$TMP_DRC"
rm -f "$TMP_DRC"
```

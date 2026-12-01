# PCB Routing Commands Reference (v4.1)

## 1. Atomic Edit Wrapper Pattern

Always back up and reload-check after every automated routing import or script edit (private `mktemp -d` temp dir prevents parallel collisions):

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

## 2. Stage 1: Critical Nets, Diff Pairs & Length Matching (`KiCadRoutingTools`)

> **WARNING (`.kicad_pro` Tampering Guard)**: Low-level `KiCadRoutingTools` routing scripts default to `--escalation fab`, which can silently relax `.kicad_pro` clearance/via/drill/annular rules! Use `--board-rules --keep-placement --write-fill` with high-level `krt-route` (`autoroute.py`) or explicitly pass **`--escalation off`** to low-level `py_router/route.py`, and always verify `.kicad_pro` via `sentinel_drc.py`.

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

## 3. Stage 2: Bulk General Nets

### Primary: `TraceMaker` (Fast, Low Via Count, Zero `.kicad_pro` Mutation)
```bash
tracemaker route board.kicad_pcb \
  --output board_routed.kicad_pcb \
  --relax \
  --si-rules \
  --split-cost 4
```

### Fallback: `kce pcb dsn` + `Freerouting v2.6.0` (`freerouting-cli`) + `kce pcb ses`
```bash
WORK_TMP="$(mktemp -d)"
DSN_PATH="$WORK_TMP/board.dsn"
SES_PATH="$WORK_TMP/board.ses"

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

# 4. Import Specctra SES back into board.kicad_pcb and immediately reload-check via KiCad CLI
kce pcb ses "$SES_PATH"
LC_ALL=C "${PCB_KICAD_CLI:-$(command -v kicad10-cli || command -v kicad-cli)}" pcb drc \
  --refill-zones --format json --output "$WORK_TMP/drc_ses.json" board.kicad_pcb
rm -rf "$WORK_TMP"
```

## 4. Stage 3: Refill-and-SAVE Zones, Return-Path Audit & Copper Hygiene

> **CRITICAL**: `kicad-cli pcb drc --refill-zones` refills zones ONLY in memory! Before exporting Gerbers, refill and SAVE zones into `.kicad_pcb` (verified by `fab_geometry_gate.py` `UNFILLED_ZONE_GERBER`).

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

# Zone-refill DRC + schematic parity check
WORK_TMP="$(mktemp -d)"
LC_ALL=C "${PCB_KICAD_CLI:-$(command -v kicad10-cli || command -v kicad-cli)}" pcb drc \
  --refill-zones \
  --schematic-parity \
  --severity-all \
  --format json \
  --output "$WORK_TMP/drc_post_route.json" \
  board.kicad_pcb
jq '{violations: (.violations | length), unconnected: (.unconnected_items | length), parity: (.schematic_parity | length)}' "$WORK_TMP/drc_post_route.json"
rm -rf "$WORK_TMP"
```

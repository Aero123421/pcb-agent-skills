#!/usr/bin/env bash
# Unified Cross-Harness PCB Verification Gate v4.0.0 (fail-closed, anti-reward-hacking).
#
# Unified Semantic Exit Code Precedence:
#   5 (UNSOUND_TAMPER) > 1 (TOOL_MISSING) > 4 (VALIDATION_INCOMPLETE) > 3 (DESIGN_VIOLATION) > 6 (EXTERNAL_CONFIRMATION) > 0 (PASS)
# CRITICAL:
#   - Any unknown non-zero child exit code (2, 124, 127, 137, etc.) ALWAYS maps to 4 (VALIDATION_INCOMPLETE), NEVER 0.
#   - Any missing or unrecognized stage JSON `status` ALWAYS maps to 4 (VALIDATION_INCOMPLETE), NEVER 0.
#   - Supports 3 explicit modes (--mode auto|modify|new-sealed|new-audit) and 3 tiers (--tier fast|milestone|release).
#   - Claude Code Hook Mode (--claude-hook): maps any non-zero failure to exit 2 with stderr feedback.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKILLS_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
PROJECT_DIR="."
PCB_FILE=""
SCH_FILE=""
ORACLE_FILE=""
BASE_REF=""
SIM_SPEC=""
JLC_ORDER_SPEC=""
FAB_GERBER=""
MODE="auto"
TIER="milestone"
COPPER_OZ="1.0"
MASK_COLOR="green"
SIDES="single"
ALLOW_VIPPO=0
ALLOW_VIPPO_PADS=""
ALLOWED_OVERHANG_REFS=""
CLAUDE_HOOK=0
REQUIRE_ORACLE=0
ALLOW_IN_WORKSPACE_ORACLE=0
BOARD_ONLY=0
REQUIRE_CHECK_COMPLETE=0
SKIP_CHECK_COMPLETE=0
RUN_CHECK_WEIRD=0
RUN_PLACEMENT_DFM=0
REQUIRE_KICADIFF=0
SKIP_ERC=0

usage() {
  cat <<'EOF'
Usage: verify.sh [options]

Options:
  --project-dir DIR             Project root directory (default: .)
  --pcb FILE                    Explicit .kicad_pcb file (auto-discovered if single PCB in project)
  --sch FILE                    Explicit .kicad_sch file (auto-discovered if omitted)
  --mode MODE                   auto|modify|new-sealed|new-audit (default: auto)
  --tier TIER                   fast|milestone|release (default: milestone)
  --oracle FILE                 Explicit read-only oracle JSON (overrides PCB_ORACLE_DIR)
  --require-oracle              Fail closed (exit 5) if no oracle is configured
  --allow-in-workspace-oracle   Allow oracle inside project dir (NOT recommended for agents)
  --board-only                  Skip schematic parity requirement (board-only mode)
  --base-ref REF                Git base ref for kicadiff regression check (e.g. main)
  --sim-spec FILE               Optional .sim.json spec for ngspice Monte Carlo gate
  --check-weird                 Run KRT py_router/check_weird.py copper hygiene gate
  --placement-dfm               Run placement_dfm_gate.py on board
  --sides single|double         Assembly side policy passed to placement_dfm_gate.py (default: single)
  --allow-vippo                 Allow declared VIPPO in placement_dfm_gate.py
  --allow-vippo-pads LIST       Comma-separated Ref.Pad whitelist for declared VIPPO
  --allowed-overhang-refs LIST  Comma-separated Refs allowed to overhang board edge
  --jlc-order FILE              Run jlc_order_gate.py with order_spec.json
  --fab-gerber FILE             Run fab_geometry_gate.py on Gerber ZIP/dir
  --copper-oz FLOAT             Outer copper weight oz for fab_geometry_gate.py (default: 1.0)
  --mask-color COLOR            Solder mask color for fab_geometry_gate.py (default: green)
  --require-check-complete      Fail closed (exit 1) if check_complete.py is unavailable
  --skip-check-complete         Skip check_complete.py for fast inner-loop verification
  --require-kicadiff            Fail closed (exit 1) if kicadiff is unavailable
  --skip-erc                    Skip schematic ERC even if .kicad_sch exists
  --claude-hook                 Map any non-zero failure to exit code 2 (Claude Code Stop/PostToolUse hook)
  -h, --help                    Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --project-dir) PROJECT_DIR="$2"; shift 2 ;;
    --pcb) PCB_FILE="$2"; shift 2 ;;
    --sch) SCH_FILE="$2"; shift 2 ;;
    --mode) MODE="$2"; shift 2 ;;
    --tier) TIER="$2"; shift 2 ;;
    --oracle) ORACLE_FILE="$2"; shift 2 ;;
    --require-oracle) REQUIRE_ORACLE=1; shift ;;
    --allow-in-workspace-oracle) ALLOW_IN_WORKSPACE_ORACLE=1; shift ;;
    --board-only) BOARD_ONLY=1; shift ;;
    --base-ref) BASE_REF="$2"; shift 2 ;;
    --sim-spec) SIM_SPEC="$2"; shift 2 ;;
    --check-weird) RUN_CHECK_WEIRD=1; shift ;;
    --placement-dfm) RUN_PLACEMENT_DFM=1; shift ;;
    --sides) SIDES="$2"; shift 2 ;;
    --allow-vippo) ALLOW_VIPPO=1; shift ;;
    --allow-vippo-pads) ALLOW_VIPPO_PADS="$2"; shift 2 ;;
    --allowed-overhang-refs) ALLOWED_OVERHANG_REFS="$2"; shift 2 ;;
    --jlc-order) JLC_ORDER_SPEC="$2"; shift 2 ;;
    --fab-gerber) FAB_GERBER="$2"; shift 2 ;;
    --copper-oz) COPPER_OZ="$2"; shift 2 ;;
    --mask-color) MASK_COLOR="$2"; shift 2 ;;
    --require-check-complete) REQUIRE_CHECK_COMPLETE=1; shift ;;
    --skip-check-complete) SKIP_CHECK_COMPLETE=1; shift ;;
    --require-kicadiff) REQUIRE_KICADIFF=1; shift ;;
    --skip-erc) SKIP_ERC=1; shift ;;
    --claude-hook) CLAUDE_HOOK=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 4 ;;
  esac
done

# Tier presets: fast skips check_complete; release enforces check_weird + placement_dfm
if [[ "$TIER" == "fast" ]]; then
  SKIP_CHECK_COMPLETE=1
elif [[ "$TIER" == "release" ]]; then
  RUN_CHECK_WEIRD=1
  RUN_PLACEMENT_DFM=1
fi

PROJECT_DIR="$(cd "$PROJECT_DIR" && pwd)"

resolve_python() {
  if [[ -n "${PCB_TOOLS_PYTHON:-}" && -x "${PCB_TOOLS_PYTHON}" ]]; then
    echo "$PCB_TOOLS_PYTHON"
  elif command -v pcb-python >/dev/null 2>&1; then
    command -v pcb-python
  elif [[ -x "$HOME/.local/bin/pcb-python" ]]; then
    echo "$HOME/.local/bin/pcb-python"
  elif [[ -x "$HOME/.local/share/pcb-tools/venvs/pcb-py/bin/python" ]]; then
    echo "$HOME/.local/share/pcb-tools/venvs/pcb-py/bin/python"
  else
    command -v python3 || true
  fi
}

PYTHON_BIN="$(resolve_python)"
if [[ -z "$PYTHON_BIN" ]]; then
  echo '{"status":"TOOL_MISSING_FAIL_CLOSED","error":"python3 not found"}'
  [[ "$CLAUDE_HOOK" -eq 1 ]] && { echo "PCB verify failed: python3 not found" >&2; exit 2; }
  exit 1
fi

resolve_kicad_cli() {
  if [[ -n "${PCB_KICAD_CLI:-}" && -x "${PCB_KICAD_CLI}" ]]; then
    echo "$PCB_KICAD_CLI"
  elif command -v kicad10-cli >/dev/null 2>&1; then
    command -v kicad10-cli
  elif [[ -x "$HOME/.local/bin/kicad10-cli" ]]; then
    echo "$HOME/.local/bin/kicad10-cli"
  elif command -v kicad-cli >/dev/null 2>&1; then
    command -v kicad-cli
  elif [[ -x "$HOME/.local/bin/kicad-cli" ]]; then
    echo "$HOME/.local/bin/kicad-cli"
  else
    echo ""
  fi
}

KICAD_CLI="$(resolve_kicad_cli)"

if [[ -z "$PCB_FILE" ]]; then
  PCB_FILE="$(find "$PROJECT_DIR" -maxdepth 2 -name '*.kicad_pcb' ! -name '*-backups*' | sort | head -n 1 || true)"
fi
if [[ -z "$SCH_FILE" && -n "$PCB_FILE" ]]; then
  CAND_SCH="${PCB_FILE%.kicad_pcb}.kicad_sch"
  if [[ -f "$CAND_SCH" ]]; then
    SCH_FILE="$CAND_SCH"
  fi
fi

normalize_rc() {
  case "$1" in
    0|1|3|4|5|6) echo "$1" ;;
    *) echo 4 ;;
  esac
}

severity_rank() {
  case "$1" in
    5) echo 5 ;;
    1) echo 4 ;;
    4) echo 3 ;;
    3) echo 2 ;;
    6) echo 1 ;;
    0) echo 0 ;;
    *) echo 3 ;;
  esac
}

FINAL_RC=0
update_rc() {
  local norm
  norm="$(normalize_rc "$1")"
  if [[ "$(severity_rank "$norm")" -gt "$(severity_rank "$FINAL_RC")" ]]; then
    FINAL_RC="$norm"
  fi
}

TMP_DIR="$(mktemp -d -t pcb_verify_v4_XXXXXX)"
ERC_LOCAL_PATH=""
CREATED_PRLS=()

for f in "$PCB_FILE" "$SCH_FILE"; do
  if [[ -n "$f" ]]; then
    prl="${f%.*}.kicad_prl"
    if [[ ! -e "$prl" ]]; then
      CREATED_PRLS+=("$prl")
    fi
  fi
done

cleanup() {
  [[ -n "$ERC_LOCAL_PATH" ]] && rm -f "$ERC_LOCAL_PATH"
  for prl in "${CREATED_PRLS[@]}"; do
    [[ -f "$prl" ]] && rm -f "$prl"
  done
  rm -rf "$TMP_DIR"
}
trap cleanup EXIT

# Stage 1: Sentinel DRC + Parity + Oracle (with 3-mode contract)
DRC_OUT="$TMP_DIR/drc.json"
DRC_RC=0
if [[ -z "$PCB_FILE" || ! -f "$PCB_FILE" ]]; then
  echo '{"status":"VALIDATION_INCOMPLETE","error":"No .kicad_pcb file found in project"}' > "$DRC_OUT"
  DRC_RC=4
else
  DRC_ARGS=(--pcb "$PCB_FILE" --mode "$MODE")
  [[ -n "$KICAD_CLI" ]] && DRC_ARGS+=(--kicad-cli "$KICAD_CLI")
  [[ -n "$ORACLE_FILE" ]] && DRC_ARGS+=(--oracle "$ORACLE_FILE")
  [[ "$REQUIRE_ORACLE" -eq 1 ]] && DRC_ARGS+=(--require-oracle)
  [[ "$ALLOW_IN_WORKSPACE_ORACLE" -eq 0 ]] && DRC_ARGS+=(--strict-oracle-path)
  [[ "$BOARD_ONLY" -eq 1 ]] && DRC_ARGS+=(--board-only)

  "$PYTHON_BIN" "$SCRIPT_DIR/sentinel_drc.py" "${DRC_ARGS[@]}" > "$DRC_OUT" 2>"$TMP_DIR/drc.stderr"
  DRC_RC=$?
fi
update_rc "$DRC_RC"

# Stage 2: Schematic ERC
ERC_OUT="$TMP_DIR/erc.json"
ERC_RC=0
if [[ "$SKIP_ERC" -eq 1 || "$BOARD_ONLY" -eq 1 ]]; then
  echo '{"status":"SKIPPED","reason":"--skip-erc or --board-only set"}' > "$ERC_OUT"
elif [[ -z "$SCH_FILE" || ! -f "$SCH_FILE" ]]; then
  echo '{"status":"VALIDATION_INCOMPLETE","error":"Matching .kicad_sch not found"}' > "$ERC_OUT"
  ERC_RC=4
elif [[ -z "$KICAD_CLI" ]]; then
  echo '{"status":"TOOL_MISSING_FAIL_CLOSED","error":"kicad-cli / kicad10-cli not found"}' > "$ERC_OUT"
  ERC_RC=1
else
  ERC_RAW="$TMP_DIR/erc_raw.json"
  SCH_DIR="$(cd "$(dirname "$SCH_FILE")" && pwd)"
  SCH_NAME="$(basename "$SCH_FILE")"
  if [[ -w "$SCH_DIR" ]]; then
    ERC_LOCAL_NAME=".pcb_verify_erc_tmp_$$.json"
    ERC_LOCAL_PATH="$SCH_DIR/$ERC_LOCAL_NAME"
    (cd "$SCH_DIR" && LC_ALL=C "$KICAD_CLI" sch erc --format json --severity-all --output "$ERC_LOCAL_NAME" "$SCH_NAME") >"$TMP_DIR/erc.stdout" 2>"$TMP_DIR/erc.stderr"
    CLI_RC=$?
    [[ -f "$ERC_LOCAL_PATH" ]] && mv "$ERC_LOCAL_PATH" "$ERC_RAW"
    ERC_LOCAL_PATH=""
  else
    (cd "$SCH_DIR" && LC_ALL=C "$KICAD_CLI" sch erc --format json --severity-all --output "$ERC_RAW" "$SCH_NAME") >"$TMP_DIR/erc.stdout" 2>"$TMP_DIR/erc.stderr"
    CLI_RC=$?
  fi
  if [[ "$CLI_RC" -ne 0 || ! -f "$ERC_RAW" ]]; then
    "$PYTHON_BIN" -c 'import json,sys; print(json.dumps({"status":"VALIDATION_INCOMPLETE","error":sys.argv[1]}))' \
      "$(cat "$TMP_DIR/erc.stderr" "$TMP_DIR/erc.stdout" | tr '\n' ' ')" > "$ERC_OUT"
    ERC_RC=4
  else
    "$PYTHON_BIN" - "$ERC_RAW" "$ERC_OUT" <<'PYEOF'
import json, sys
from pathlib import Path
raw = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
if "sheets" not in raw or not isinstance(raw["sheets"], list):
    Path(sys.argv[2]).write_text(json.dumps({"status": "VALIDATION_INCOMPLETE", "error": "ERC JSON missing 'sheets' array"}), encoding="utf-8")
    sys.exit(4)
errors = 0
warnings = 0
exclusions = 0
for sheet in raw["sheets"]:
    for v in sheet.get("violations", []) or []:
        if v.get("excluded"):
            exclusions += 1
            continue
        sev = str(v.get("severity", "error")).lower()
        if sev == "error":
            errors += 1
        elif sev == "warning":
            warnings += 1
status = "DESIGN_VIOLATION" if errors > 0 else "PASS"
Path(sys.argv[2]).write_text(json.dumps({"status": status, "errors": errors, "warnings": warnings, "exclusions": exclusions}), encoding="utf-8")
sys.exit(3 if errors > 0 else 0)
PYEOF
    ERC_RC=$?
  fi
fi
update_rc "$ERC_RC"

# Stage 3: check_complete.py
CC_OUT="$TMP_DIR/check_complete.json"
CC_RC=0
CHECK_COMPLETE_BIN=""
for cand in \
  "$(command -v check_complete.py 2>/dev/null || true)" \
  "$HOME/.local/share/pcb-tools/repos/KiCadRoutingTools/check_complete.py" \
  "$HOME/.local/share/pcb-tools/bin/check_complete.py"; do
  if [[ -n "$cand" && -f "$cand" ]]; then
    CHECK_COMPLETE_BIN="$cand"
    break
  fi
done
KRT_PYTHON_BIN="$PYTHON_BIN"
if command -v krt-python >/dev/null 2>&1; then
  KRT_PYTHON_BIN="$(command -v krt-python)"
elif [[ -x "$HOME/.local/bin/krt-python" ]]; then
  KRT_PYTHON_BIN="$HOME/.local/bin/krt-python"
fi

if [[ "$SKIP_CHECK_COMPLETE" -eq 1 ]]; then
  echo '{"status":"SKIPPED","reason":"--skip-check-complete or --tier fast set"}' > "$CC_OUT"
elif [[ -n "$CHECK_COMPLETE_BIN" && -n "$PCB_FILE" && -f "$PCB_FILE" ]]; then
  "$KRT_PYTHON_BIN" "$CHECK_COMPLETE_BIN" "$PCB_FILE" >"$TMP_DIR/cc.stdout" 2>"$TMP_DIR/cc.stderr"
  CC_RC=$?
  "$PYTHON_BIN" - "$CC_RC" "$TMP_DIR/cc.stdout" "$TMP_DIR/cc.stderr" "$CC_OUT" <<'PYEOF'
import json, sys
from pathlib import Path
rc = int(sys.argv[1])
stdout = Path(sys.argv[2]).read_text(encoding="utf-8", errors="replace").strip()
stderr = Path(sys.argv[3]).read_text(encoding="utf-8", errors="replace").strip()
status = {0: "PASS", 3: "DESIGN_VIOLATION", 4: "VALIDATION_INCOMPLETE", 5: "UNSOUND_TAMPER"}.get(rc, "VALIDATION_INCOMPLETE")
Path(sys.argv[4]).write_text(json.dumps({"status": status, "native_rc": rc, "stdout": stdout[:1000], "stderr": stderr[:1000]}), encoding="utf-8")
PYEOF
elif [[ "$REQUIRE_CHECK_COMPLETE" -eq 1 ]]; then
  echo '{"status":"TOOL_MISSING_FAIL_CLOSED","error":"check_complete.py not found"}' > "$CC_OUT"
  CC_RC=1
else
  echo '{"status":"SKIPPED","reason":"check_complete.py not installed"}' > "$CC_OUT"
fi
update_rc "$CC_RC"

# Stage 4: Optional KRT check_weird.py copper hygiene (preserves real rc & fails closed if unparseable!)
CW_OUT="$TMP_DIR/check_weird.json"
CW_RC=0
if [[ "$RUN_CHECK_WEIRD" -eq 1 && -n "$PCB_FILE" && -f "$PCB_FILE" ]]; then
  CW_BIN="$HOME/.local/share/pcb-tools/repos/KiCadRoutingTools/py_router/check_weird.py"
  if [[ -f "$CW_BIN" ]]; then
    "$KRT_PYTHON_BIN" "$CW_BIN" "$PCB_FILE" >"$TMP_DIR/cw.stdout" 2>"$TMP_DIR/cw.stderr"
    CW_RAW=$?
    "$PYTHON_BIN" - "$CW_RAW" "$TMP_DIR/cw.stdout" "$TMP_DIR/cw.stderr" "$CW_OUT" <<'PYEOF'
import json, re, sys
from pathlib import Path
raw_rc = int(sys.argv[1])
txt = Path(sys.argv[2]).read_text(encoding="utf-8", errors="replace")
err = Path(sys.argv[3]).read_text(encoding="utf-8", errors="replace").strip()
no_weird = "NO WEIRD THINGS FOUND" in txt.upper()
counts = {}
for k in ("stacked-copper", "dangling-end", "dangling-via", "soft-joint", "redundant-cycle", "removable-segment"):
    m = re.search(rf"{re.escape(k)}:\s*(\d+)", txt)
    if m:
        counts[k] = int(m.group(1))
if not no_weird and not counts:
    Path(sys.argv[4]).write_text(json.dumps({"status": "VALIDATION_INCOMPLETE", "native_rc": raw_rc, "error": err or "Unparseable check_weird output", "stdout_tail": txt[-300:]}), encoding="utf-8")
    sys.exit(4)
fatal = sum(counts.get(k, 0) for k in ("stacked-copper", "dangling-end", "dangling-via", "soft-joint"))
if fatal > 0:
    status, rc = "DESIGN_VIOLATION", 3
elif raw_rc not in (0, 1):
    status, rc = "VALIDATION_INCOMPLETE", 4
else:
    status, rc = "PASS", 0
Path(sys.argv[4]).write_text(json.dumps({"status": status, "native_rc": raw_rc, "no_weird": no_weird, "fatal_count": fatal, "counts": counts}), encoding="utf-8")
sys.exit(rc)
PYEOF
    CW_RC=$?
  else
    echo '{"status":"TOOL_MISSING_FAIL_CLOSED","error":"check_weird.py not found"}' > "$CW_OUT"
    CW_RC=1
  fi
else
  echo '{"status":"SKIPPED","reason":"--check-weird not set"}' > "$CW_OUT"
fi
update_rc "$CW_RC"

# Stage 5: Optional placement_dfm_gate.py
PDFM_OUT="$TMP_DIR/placement_dfm.json"
PDFM_RC=0
if [[ "$RUN_PLACEMENT_DFM" -eq 1 && -n "$PCB_FILE" && -f "$PCB_FILE" ]]; then
  PDFM_ARGS=(--pcb "$PCB_FILE" --sides "$SIDES")
  [[ "$ALLOW_VIPPO" -eq 1 ]] && PDFM_ARGS+=(--allow-vippo)
  [[ -n "$ALLOW_VIPPO_PADS" ]] && PDFM_ARGS+=(--allow-vippo-pads "$ALLOW_VIPPO_PADS")
  [[ -n "$ALLOWED_OVERHANG_REFS" ]] && PDFM_ARGS+=(--allowed-overhang-refs "$ALLOWED_OVERHANG_REFS")
  "$PYTHON_BIN" "$SKILLS_ROOT/pcb-floorplan/scripts/placement_dfm_gate.py" "${PDFM_ARGS[@]}" > "$PDFM_OUT" 2>"$TMP_DIR/pdfm.stderr"
  PDFM_RC=$?
else
  echo '{"status":"SKIPPED","reason":"--placement-dfm not set"}' > "$PDFM_OUT"
fi
update_rc "$PDFM_RC"

# Stage 6: Optional jlc_order_gate.py
JLC_OUT="$TMP_DIR/jlc_order.json"
JLC_RC=0
if [[ -n "$JLC_ORDER_SPEC" ]]; then
  "$PYTHON_BIN" "$SCRIPT_DIR/jlc_order_gate.py" --input "$JLC_ORDER_SPEC" > "$JLC_OUT" 2>"$TMP_DIR/jlc.stderr"
  JLC_RC=$?
else
  echo '{"status":"SKIPPED","reason":"--jlc-order not set"}' > "$JLC_OUT"
fi
update_rc "$JLC_RC"

# Stage 7: Optional fab_geometry_gate.py (propagates --copper-oz, --mask-color, and --pcb for zone-fill check!)
FABG_OUT="$TMP_DIR/fab_geom.json"
FABG_RC=0
if [[ -n "$FAB_GERBER" ]]; then
  FABG_ARGS=(--gerber "$FAB_GERBER" --copper-oz "$COPPER_OZ" --mask-color "$MASK_COLOR")
  [[ -n "$PCB_FILE" && -f "$PCB_FILE" ]] && FABG_ARGS+=(--pcb "$PCB_FILE")
  "$PYTHON_BIN" "$SCRIPT_DIR/fab_geometry_gate.py" "${FABG_ARGS[@]}" > "$FABG_OUT" 2>"$TMP_DIR/fabg.stderr"
  FABG_RC=$?
else
  echo '{"status":"SKIPPED","reason":"--fab-gerber not set"}' > "$FABG_OUT"
fi
update_rc "$FABG_RC"

# Stage 8: Optional kicadiff regression gate
KD_OUT="$TMP_DIR/kicadiff.json"
KD_RC=0
KICADIFF_BIN="$(command -v kicadiff 2>/dev/null || true)"
[[ -z "$KICADIFF_BIN" && -x "$HOME/.local/bin/kicadiff" ]] && KICADIFF_BIN="$HOME/.local/bin/kicadiff"
if [[ -n "$BASE_REF" ]]; then
  if [[ -n "$KICADIFF_BIN" && -n "$PCB_FILE" && -f "$PCB_FILE" ]]; then
    (cd "$PROJECT_DIR" && "$KICADIFF_BIN" check "$BASE_REF" "$PCB_FILE") >"$TMP_DIR/kd.stdout" 2>"$TMP_DIR/kd.stderr"
    KD_RAW=$?
    "$PYTHON_BIN" - "$KD_RAW" "$TMP_DIR/kd.stdout" "$TMP_DIR/kd.stderr" "$KD_OUT" <<'PYEOF'
import json, sys
from pathlib import Path
rc = int(sys.argv[1])
stdout = Path(sys.argv[2]).read_text(encoding="utf-8", errors="replace").strip()
stderr = Path(sys.argv[3]).read_text(encoding="utf-8", errors="replace").strip()
payload = {"native_rc": rc, "status": "PASS" if rc == 0 else ("DESIGN_VIOLATION" if rc == 1 else "VALIDATION_INCOMPLETE"), "raw_stdout": stdout[:1000]}
if stderr:
    payload["stderr"] = stderr[:1000]
Path(sys.argv[4]).write_text(json.dumps(payload), encoding="utf-8")
PYEOF
    if [[ "$KD_RAW" -eq 0 ]]; then KD_RC=0
    elif [[ "$KD_RAW" -eq 1 ]]; then KD_RC=3
    else KD_RC=4; fi
  elif [[ "$REQUIRE_KICADIFF" -eq 1 ]]; then
    echo '{"status":"TOOL_MISSING_FAIL_CLOSED","error":"kicadiff not found"}' > "$KD_OUT"
    KD_RC=1
  else
    echo '{"status":"SKIPPED","reason":"kicadiff not installed"}' > "$KD_OUT"
  fi
else
  echo '{"status":"SKIPPED","reason":"--base-ref not provided"}' > "$KD_OUT"
fi
update_rc "$KD_RC"

# Stage 9: Optional ngspice Monte Carlo gate
SIM_OUT="$TMP_DIR/spice_mc.json"
SIM_RC=0
if [[ -n "$SIM_SPEC" ]]; then
  "$PYTHON_BIN" "$SCRIPT_DIR/spice_mc_gate.py" --input "$SIM_SPEC" > "$SIM_OUT" 2>"$TMP_DIR/sim.stderr"
  SIM_RC=$?
else
  echo '{"status":"SKIPPED","reason":"--sim-spec not provided"}' > "$SIM_OUT"
fi
update_rc "$SIM_RC"

# Aggregate with STRICT fail-closed JSON integrity check (unknown/missing status ALWAYS escalates to 4!)
AGG_RC=0
"$PYTHON_BIN" - "$FINAL_RC" "$MODE" "$TIER" "$PROJECT_DIR" "$PCB_FILE" "$SCH_FILE" \
  "$DRC_OUT" "$ERC_OUT" "$CC_OUT" "$CW_OUT" "$PDFM_OUT" "$JLC_OUT" "$FABG_OUT" "$KD_OUT" "$SIM_OUT" <<'PYEOF'
import json, sys
from pathlib import Path

rank = {5: 5, 1: 4, 4: 3, 3: 2, 6: 1, 0: 0}
status_map = {
    0: "PASS",
    1: "TOOL_MISSING_FAIL_CLOSED",
    3: "DESIGN_VIOLATION",
    4: "VALIDATION_INCOMPLETE",
    5: "UNSOUND_TAMPER",
    6: "EXTERNAL_CONFIRMATION",
}
# ONLY "PASS" and "SKIPPED" map to 0; ANY unknown or missing status maps to 4 (fail closed)!
stage_status_rc = {
    "PASS": 0,
    "SKIPPED": 0,
    "UNSOUND_TAMPER": 5,
    "TOOL_MISSING_FAIL_CLOSED": 1,
    "VALIDATION_INCOMPLETE": 4,
    "CANNOT_VERIFY": 4,
    "QUARANTINE_PENDING": 4,
    "DESIGN_VIOLATION": 3,
    "EXTERNAL_CONFIRMATION": 6,
}

final_rc = int(sys.argv[1])
if final_rc not in rank:
    final_rc = 4

names = [
    "sentinel_drc", "schematic_erc", "check_complete", "check_weird",
    "placement_dfm", "jlc_order", "fab_geometry", "kicadiff", "spice_mc",
]
stages = {}
executed = []
for name, path in zip(names, sys.argv[7:]):
    try:
        obj = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(obj, dict):
            raise ValueError("stage JSON is not an object")
    except Exception as exc:
        obj = {"status": "VALIDATION_INCOMPLETE", "parse_error": str(exc)}
    stages[name] = obj
    st = str(obj.get("status", ""))
    if st != "SKIPPED":
        executed.append(name)
    cand = stage_status_rc.get(st, 4)  # UNKNOWN/MISSING -> 4, NEVER 0!
    if rank[cand] > rank[final_rc]:
        final_rc = cand

drc_stage = stages.get("sentinel_drc", {})
oracle_verified = bool(drc_stage.get("oracle_verified", False))
local_passed = final_rc in (0, 6)
release_ready = (final_rc == 0) and oracle_verified

report = {
    "status": status_map.get(final_rc, "VALIDATION_INCOMPLETE"),
    "exit_code": final_rc,
    "mode": drc_stage.get("mode", sys.argv[2]),
    "tier": sys.argv[3],
    "local_checks_passed": local_passed,
    "oracle_verified": oracle_verified,
    "release_ready": release_ready,
    "executed_gates": executed,
    "project_dir": sys.argv[4],
    "pcb": sys.argv[5] or None,
    "schematic": sys.argv[6] or None,
    "stages": stages,
}
print(json.dumps(report, indent=2))
sys.exit(final_rc)
PYEOF
AGG_RC=$?

if [[ "$CLAUDE_HOOK" -eq 1 && "$AGG_RC" -ne 0 ]]; then
  echo "PCB verification gate FAILED (semantic exit=$AGG_RC). Fix violations/tampering/incomplete checks before stopping." >&2
  exit 2
fi

exit "$AGG_RC"

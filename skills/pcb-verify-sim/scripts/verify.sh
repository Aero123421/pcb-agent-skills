#!/usr/bin/env bash
# Unified Cross-Harness PCB Verification Gate (fail-closed, anti-reward-hacking).
# Usable by Claude Code Stop/FileChanged hooks (--claude-hook -> exit 2 on failure),
# Codex, agy, Git pre-commit, and worktree CI.
#
# Semantic Exit Codes (standard mode):
#   0 = PASS
#   1 = TOOL_MISSING_FAIL_CLOSED
#   3 = DESIGN_VIOLATION
#   4 = VALIDATION_INCOMPLETE (parse error or .kicad_dru sentinel failed to fire)
#   5 = UNSOUND_TAMPER (oracle rule relaxation, exclusion inflation, or check_complete tamper)
# Claude Hook Mode (--claude-hook):
#   0 = PASS
#   2 = BLOCK & FORCE FIX (any non-zero verification failure, with actionable summary on stderr)

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="."
PCB_FILE=""
SCH_FILE=""
ORACLE_FILE=""
BASE_REF=""
SIM_SPEC=""
CLAUDE_HOOK=0
REQUIRE_ORACLE=0
ALLOW_IN_WORKSPACE_ORACLE=0
REQUIRE_CHECK_COMPLETE=0
SKIP_CHECK_COMPLETE=0
REQUIRE_KICADIFF=0
SKIP_ERC=0

usage() {
  cat <<'EOF'
Usage: verify.sh [options]

Options:
  --project-dir DIR             Project root directory (default: .)
  --pcb FILE                    Explicit .kicad_pcb file (auto-discovered if omitted)
  --sch FILE                    Explicit .kicad_sch file (auto-discovered if omitted)
  --oracle FILE                 Explicit read-only oracle JSON (overrides PCB_ORACLE_DIR)
  --require-oracle              Fail closed (exit 5) if no oracle is configured
  --allow-in-workspace-oracle   Allow oracle inside project dir (NOT recommended for agents)
  --base-ref REF                Git base ref for kicadiff regression check (e.g. main)
  --sim-spec FILE               Optional .sim.json spec to run ngspice Monte Carlo gate (spice_mc_gate.py)
  --require-check-complete      Fail closed (exit 1) if check_complete.py is unavailable
  --skip-check-complete         Skip check_complete.py for fast inner-loop ERC+Sentinel-DRC
  --require-kicadiff            Fail closed (exit 1) if kicadiff is unavailable
  --skip-erc                    Skip schematic ERC even if .kicad_sch exists
  --claude-hook                 Map any non-zero failure to exit code 2 (Claude Code Stop/FileChanged)
  -h, --help                    Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --project-dir) PROJECT_DIR="$2"; shift 2 ;;
    --pcb) PCB_FILE="$2"; shift 2 ;;
    --sch) SCH_FILE="$2"; shift 2 ;;
    --oracle) ORACLE_FILE="$2"; shift 2 ;;
    --require-oracle) REQUIRE_ORACLE=1; shift ;;
    --allow-in-workspace-oracle) ALLOW_IN_WORKSPACE_ORACLE=1; shift ;;
    --base-ref) BASE_REF="$2"; shift 2 ;;
    --sim-spec) SIM_SPEC="$2"; shift 2 ;;
    --require-check-complete) REQUIRE_CHECK_COMPLETE=1; shift ;;
    --skip-check-complete) SKIP_CHECK_COMPLETE=1; shift ;;
    --require-kicadiff) REQUIRE_KICADIFF=1; shift ;;
    --skip-erc) SKIP_ERC=1; shift ;;
    --claude-hook) CLAUDE_HOOK=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 4 ;;
  esac
done

PROJECT_DIR="$(cd "$PROJECT_DIR" && pwd)"

# Resolve Python interpreter cleanly (preferring pcb-python from pcb-tools)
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

# Resolve kicad-cli / kicad10-cli (also checking ~/.local/bin)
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

# Auto-discover board & schematic if not explicitly provided
if [[ -z "$PCB_FILE" ]]; then
  PCB_FILE="$(find "$PROJECT_DIR" -maxdepth 2 -name '*.kicad_pcb' ! -name '*-backups*' | sort | head -n 1 || true)"
fi
if [[ -z "$SCH_FILE" && -n "$PCB_FILE" ]]; then
  CAND_SCH="${PCB_FILE%.kicad_pcb}.kicad_sch"
  if [[ -f "$CAND_SCH" ]]; then
    SCH_FILE="$CAND_SCH"
  fi
fi
if [[ -z "$SCH_FILE" ]]; then
  SCH_FILE="$(find "$PROJECT_DIR" -maxdepth 2 -name '*.kicad_sch' ! -name '*-backups*' | sort | head -n 1 || true)"
fi

# Precedence helper: 5 (TAMPER) > 1 (TOOL_MISSING) > 4 (INCOMPLETE) > 3 (VIOLATION) > 0 (PASS)
severity_rank() {
  case "$1" in
    5) echo 4 ;;
    1) echo 3 ;;
    4) echo 2 ;;
    3) echo 1 ;;
    *) echo 0 ;;
  esac
}

FINAL_RC=0
update_rc() {
  local cand="$1"
  if [[ "$(severity_rank "$cand")" -gt "$(severity_rank "$FINAL_RC")" ]]; then
    FINAL_RC="$cand"
  fi
}

TMP_DIR="$(mktemp -d -t pcb_verify_XXXXXX)"
ERC_LOCAL_PATH=""
CREATED_PRLS=()

# Track pre-existing .kicad_prl files so KiCad CLI side-effects never pollute git status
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

# ---------------------------------------------------------------------------
# Stage 1: Sentinel DRC + Oracle Anti-Tamper Check
# ---------------------------------------------------------------------------
DRC_OUT="$TMP_DIR/drc.json"
DRC_RC=0
if [[ -z "$PCB_FILE" || ! -f "$PCB_FILE" ]]; then
  echo '{"status":"VALIDATION_INCOMPLETE","error":"No .kicad_pcb file found in project"}' > "$DRC_OUT"
  DRC_RC=4
else
  DRC_ARGS=(--pcb "$PCB_FILE")
  [[ -n "$KICAD_CLI" ]] && DRC_ARGS+=(--kicad-cli "$KICAD_CLI")
  [[ -n "$ORACLE_FILE" ]] && DRC_ARGS+=(--oracle "$ORACLE_FILE")
  [[ "$REQUIRE_ORACLE" -eq 1 ]] && DRC_ARGS+=(--require-oracle)
  [[ "$ALLOW_IN_WORKSPACE_ORACLE" -eq 0 ]] && DRC_ARGS+=(--strict-oracle-path)

  "$PYTHON_BIN" "$SCRIPT_DIR/sentinel_drc.py" "${DRC_ARGS[@]}" > "$DRC_OUT" 2>"$TMP_DIR/drc.stderr"
  DRC_RC=$?
fi
update_rc "$DRC_RC"

# ---------------------------------------------------------------------------
# Stage 2: Schematic ERC (JSON)
# ---------------------------------------------------------------------------
ERC_OUT="$TMP_DIR/erc.json"
ERC_RC=0
if [[ "$SKIP_ERC" -eq 1 || -z "$SCH_FILE" || ! -f "$SCH_FILE" ]]; then
  echo '{"status":"SKIPPED","reason":"No schematic file or --skip-erc set"}' > "$ERC_OUT"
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
    (cd "$SCH_DIR" && "$KICAD_CLI" sch erc --format json --severity-all --output "$ERC_LOCAL_NAME" "$SCH_NAME") >"$TMP_DIR/erc.stdout" 2>"$TMP_DIR/erc.stderr"
    CLI_RC=$?
    [[ -f "$ERC_LOCAL_PATH" ]] && mv "$ERC_LOCAL_PATH" "$ERC_RAW"
    ERC_LOCAL_PATH=""
  else
    (cd "$SCH_DIR" && "$KICAD_CLI" sch erc --format json --severity-all --output "$ERC_RAW" "$SCH_NAME") >"$TMP_DIR/erc.stdout" 2>"$TMP_DIR/erc.stderr"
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
errors = 0
warnings = 0
for sheet in raw.get("sheets", []) or []:
    for v in sheet.get("violations", []) or []:
        if v.get("excluded"):
            continue
        sev = str(v.get("severity", "error")).lower()
        if sev == "error":
            errors += 1
        elif sev == "warning":
            warnings += 1
status = "DESIGN_VIOLATION" if errors > 0 else "PASS"
Path(sys.argv[2]).write_text(json.dumps({"status": status, "errors": errors, "warnings": warnings}), encoding="utf-8")
sys.exit(3 if errors > 0 else 0)
PYEOF
    ERC_RC=$?
  fi
fi
update_rc "$ERC_RC"

# ---------------------------------------------------------------------------
# Stage 3: check_complete.py (Anti-Tamper / Unrouted Completeness)
# ---------------------------------------------------------------------------
CC_OUT="$TMP_DIR/check_complete.json"
CC_RC=0
CHECK_COMPLETE_BIN=""
for cand in \
  "$(command -v check_complete.py 2>/dev/null || true)" \
  "$HOME/.local/share/pcb-tools/repos/KiCadRoutingTools/check_complete.py" \
  "$HOME/.local/share/pcb-tools/bin/check_complete.py" \
  "$PROJECT_DIR/scripts/check_complete.py"; do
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
  echo '{"status":"SKIPPED","reason":"--skip-check-complete set"}' > "$CC_OUT"
elif [[ -n "$CHECK_COMPLETE_BIN" && -n "$PCB_FILE" && -f "$PCB_FILE" ]]; then
  "$KRT_PYTHON_BIN" "$CHECK_COMPLETE_BIN" "$PCB_FILE" >"$TMP_DIR/cc.stdout" 2>"$TMP_DIR/cc.stderr"
  CC_RC=$?
  "$PYTHON_BIN" - "$CC_RC" "$TMP_DIR/cc.stdout" "$TMP_DIR/cc.stderr" "$CC_OUT" <<'PYEOF'
import json, sys
from pathlib import Path
rc = int(sys.argv[1])
stdout = Path(sys.argv[2]).read_text(encoding="utf-8", errors="replace").strip()
stderr = Path(sys.argv[3]).read_text(encoding="utf-8", errors="replace").strip()
status = {0: "PASS", 3: "DESIGN_VIOLATION", 4: "VALIDATION_INCOMPLETE", 5: "UNSOUND_TAMPER"}.get(rc, "DESIGN_VIOLATION")
Path(sys.argv[4]).write_text(json.dumps({"status": status, "exit_code": rc, "stdout": stdout[:1000], "stderr": stderr[:1000]}), encoding="utf-8")
PYEOF
elif [[ "$REQUIRE_CHECK_COMPLETE" -eq 1 ]]; then
  echo '{"status":"TOOL_MISSING_FAIL_CLOSED","error":"check_complete.py requested via --require-check-complete but not found"}' > "$CC_OUT"
  CC_RC=1
else
  echo '{"status":"SKIPPED","reason":"check_complete.py not installed (optional unless --require-check-complete)"}' > "$CC_OUT"
fi
update_rc "$CC_RC"

# ---------------------------------------------------------------------------
# Stage 4: kicadiff Regression-Only CI Gate (when --base-ref provided)
# ---------------------------------------------------------------------------
KD_OUT="$TMP_DIR/kicadiff.json"
KD_RC=0
KICADIFF_BIN="$(command -v kicadiff 2>/dev/null || true)"
[[ -z "$KICADIFF_BIN" && -x "$HOME/.local/bin/kicadiff" ]] && KICADIFF_BIN="$HOME/.local/bin/kicadiff"

if [[ -n "$BASE_REF" ]]; then
  if [[ -n "$KICADIFF_BIN" && -n "$PCB_FILE" && -f "$PCB_FILE" ]]; then
    (cd "$PROJECT_DIR" && "$KICADIFF_BIN" check "$BASE_REF" "$PCB_FILE") >"$TMP_DIR/kd.stdout" 2>"$TMP_DIR/kd.stderr"
    KD_RC=$?
    "$PYTHON_BIN" - "$KD_RC" "$TMP_DIR/kd.stdout" "$TMP_DIR/kd.stderr" "$KD_OUT" <<'PYEOF'
import json, sys
from pathlib import Path
rc = int(sys.argv[1])
stdout = Path(sys.argv[2]).read_text(encoding="utf-8", errors="replace").strip()
stderr = Path(sys.argv[3]).read_text(encoding="utf-8", errors="replace").strip()
try:
    payload = json.loads(stdout) if stdout else {}
except Exception:
    payload = {"raw_stdout": stdout[:1000]}
payload["exit_code"] = rc
if "status" not in payload:
    payload["status"] = "PASS" if rc == 0 else "DESIGN_VIOLATION"
if stderr:
    payload["stderr"] = stderr[:1000]
Path(sys.argv[4]).write_text(json.dumps(payload), encoding="utf-8")
PYEOF
    [[ "$KD_RC" -ne 0 ]] && KD_RC=3
  elif [[ "$REQUIRE_KICADIFF" -eq 1 ]]; then
    echo '{"status":"TOOL_MISSING_FAIL_CLOSED","error":"kicadiff requested via --require-kicadiff but not found"}' > "$KD_OUT"
    KD_RC=1
  else
    echo '{"status":"SKIPPED","reason":"kicadiff not installed (optional unless --require-kicadiff)"}' > "$KD_OUT"
  fi
else
  echo '{"status":"SKIPPED","reason":"--base-ref not provided"}' > "$KD_OUT"
fi
update_rc "$KD_RC"

# ---------------------------------------------------------------------------
# Stage 5: ngspice Monte Carlo Gate (when --sim-spec provided)
# ---------------------------------------------------------------------------
SIM_OUT="$TMP_DIR/spice_mc.json"
SIM_RC=0
if [[ -n "$SIM_SPEC" ]]; then
  "$PYTHON_BIN" "$SCRIPT_DIR/spice_mc_gate.py" --input "$SIM_SPEC" > "$SIM_OUT" 2>"$TMP_DIR/sim.stderr"
  SIM_RC=$?
else
  echo '{"status":"SKIPPED","reason":"--sim-spec not provided"}' > "$SIM_OUT"
fi
update_rc "$SIM_RC"

# ---------------------------------------------------------------------------
# Aggregate Final JSON Report
# ---------------------------------------------------------------------------
"$PYTHON_BIN" - "$FINAL_RC" "$PROJECT_DIR" "$PCB_FILE" "$SCH_FILE" "$DRC_OUT" "$ERC_OUT" "$CC_OUT" "$KD_OUT" "$SIM_OUT" <<'PYEOF'
import json, sys
from pathlib import Path

final_rc = int(sys.argv[1])
status_map = {
    0: "PASS",
    1: "TOOL_MISSING_FAIL_CLOSED",
    3: "DESIGN_VIOLATION",
    4: "VALIDATION_INCOMPLETE",
    5: "UNSOUND_TAMPER",
}

def load_json(p: str):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except Exception as exc:
        return {"status": "VALIDATION_INCOMPLETE", "parse_error": str(exc)}

report = {
    "status": status_map.get(final_rc, "VALIDATION_INCOMPLETE"),
    "exit_code": final_rc,
    "project_dir": sys.argv[2],
    "pcb": sys.argv[3] or None,
    "schematic": sys.argv[4] or None,
    "stages": {
        "sentinel_drc": load_json(sys.argv[5]),
        "schematic_erc": load_json(sys.argv[6]),
        "check_complete": load_json(sys.argv[7]),
        "kicadiff": load_json(sys.argv[8]),
        "spice_mc": load_json(sys.argv[9]),
    },
}
print(json.dumps(report, indent=2))
PYEOF

if [[ "$CLAUDE_HOOK" -eq 1 && "$FINAL_RC" -ne 0 ]]; then
  echo "PCB verification gate FAILED (semantic exit=$FINAL_RC). Inspect JSON output above and fix violations/tampering before stopping." >&2
  exit 2
fi

exit "$FINAL_RC"

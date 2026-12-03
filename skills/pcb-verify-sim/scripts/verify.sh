#!/usr/bin/env bash
# Unified Cross-Harness 17-Stage PCB Verification Gate v6.2.1 (fail-closed, anti-reward-hacking).
#
# Unified Semantic Exit Code Precedence:
#   5 (UNSOUND_TAMPER) > 1 (TOOL_MISSING) > 4 (VALIDATION_INCOMPLETE) > 3 (DESIGN_VIOLATION) > 6 (EXTERNAL_CONFIRMATION) > 0 (PASS)
# CRITICAL:
#   - Any unknown non-zero child exit code (2, 124, 127, 137, etc.) ALWAYS maps to 4 (VALIDATION_INCOMPLETE), NEVER 0.
#   - Any missing or unrecognized stage JSON `status` ALWAYS maps to 4 (VALIDATION_INCOMPLETE), NEVER 0.
#   - Under `--tier release`, missing/SKIPPED mandatory gates (--fab-gerber, --jlc-order, --placement-dfm, --check-weird,
#     --run-emc with --emc-spec unless --allow-no-emc-spec, schematic_erc unless --board-only) ALWAYS escalate to
#     exit 4 (VALIDATION_INCOMPLETE) and NEVER emit release_ready=true.
#   - `release_ready=true` requires `--tier release`, `final_rc == 0`, `oracle_verified == true`, and 0 missing release stages.
#   - Supports 3 explicit modes (--mode auto|modify|new-sealed|new-audit) and 3 tiers (--tier fast|milestone|release).
#   - Integrates full-stack v6.1 gates (17 stages) and `--out <path>` machine-readable report output.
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
EMC_SPEC=""
PDN_SPEC=""
EYE_SPEC=""
THERMAL_3D_SPEC=""
RETURN_PATH_SPEC=""
DC_IR_SPEC=""
STENCIL_THICKNESS_MM=""
STENCIL_SPEC=""
MCAD_ENCLOSURE=""
MCAD_BOARD_STEP=""
MCAD_SPEC=""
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
PARTS_LOCK=""
CLAUDE_HOOK=0
REQUIRE_ORACLE=0
ALLOW_IN_WORKSPACE_ORACLE=0
ALLOW_WRITABLE_ORACLE=0
BOARD_ONLY=0
REQUIRE_CHECK_COMPLETE=0
SKIP_CHECK_COMPLETE=0
RUN_CHECK_WEIRD=0
RUN_PLACEMENT_DFM=0
RUN_EMC=0
ALLOW_NO_EMC_SPEC=0
REQUIRE_KICADIFF=0
SKIP_ERC=0
OUT_FILE=""
V7_MODE=0

emit_early_json() {
  local payload="$1"
  if [[ -n "$OUT_FILE" ]]; then
    mkdir -p "$(dirname "$OUT_FILE")" 2>/dev/null || true
    printf '%s\n' "$payload" > "$OUT_FILE" 2>/dev/null || true
  fi
  printf '%s\n' "$payload"
}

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
  --allow-writable-oracle       Do not fail with exit 5 on writable oracle permissions
  --board-only                  Skip schematic parity requirement (board-only mode)
  --base-ref REF                Git base ref for kicadiff regression check (e.g. main)
  --sim-spec FILE               Optional .sim.json spec for ngspice Monte Carlo gate
  --run-emc                     Run 7-pillar EMC/SI geometry gate (emc_si_gate.py; auto-enabled under --tier release)
  --emc-spec FILE               emc_spec.json for emc_si_gate.py (implies --run-emc; required under --tier release unless --allow-no-emc-spec)
  --allow-no-emc-spec           Explicitly allow --tier release to run emc_si_gate.py without --emc-spec
  --pdn-spec FILE               Optional pdn_spec.json for ngspice PDN AC/transient gate (pdn_sim_gate.py)
  --eye-spec FILE               Optional eye_spec.json for EM + PyBERT Eye Diagram gate (em_eye_gate.py)
  --thermal-3d-spec FILE        Optional thermal_spec.json for 3D orthotropic FEM gate (thermal_3d_fem.py)
  --return-path-spec FILE       Optional return_spec.json for real-copper return-path gate (return_path_gate.py)
  --dc-ir-spec FILE             Optional dc_ir_spec.json for real-copper DC IR-drop & via current gate (dc_ir_gate.py)
  --stencil-thickness-mm FLOAT  Optional stencil foil thickness mm for paste stencil CAM gate (stencil_gate.py)
  --stencil-spec FILE           Optional stencil_spec.json for step-stencil CAM gate (stencil_gate.py)
  --mcad-enclosure FILE         Enclosure STEP file (required when any MCAD option is supplied)
  --mcad-board-step FILE        Optional board assembly STEP file (auto-exported via kicad-cli if omitted)
  --mcad-spec FILE              Optional mcad_spec.json forwarded to mcad_fit_gate.py
  --check-weird                 Run KRT py_router/check_weird.py copper hygiene gate
  --placement-dfm               Run placement_dfm_gate.py on board
  --parts-lock FILE             Optional parts.lock.json forwarded to placement_dfm_gate.py & emc_si_gate.py
  --sides single|double         Assembly side policy passed to placement_dfm_gate.py (default: single)
  --allow-vippo                 Allow declared VIPPO in placement_dfm_gate.py
  --allow-vippo-pads LIST       Comma-separated Ref.Pad whitelist for declared VIPPO
  --allowed-overhang-refs LIST  Comma-separated Refs allowed to overhang board edge
  --jlc-order FILE              Run jlc_order_gate.py with order_spec.json (mandatory under --tier release; alias: --jlc-spec)
  --jlc-spec FILE               Alias for --jlc-order
  --fab-gerber FILE             Run fab_geometry_gate.py on Gerber ZIP/dir (mandatory under --tier release)
  --copper-oz FLOAT             Outer copper weight oz for fab_geometry_gate.py (default: 1.0)
  --mask-color COLOR            Solder mask color for fab_geometry_gate.py (default: green)
  --require-check-complete      Fail closed (exit 1) if check_complete.py is unavailable
  --skip-check-complete         Skip check_complete.py (allowed ONLY under --tier fast; fails closed exit 4 in milestone/release)
  --require-kicadiff            Fail closed (exit 1) if kicadiff is unavailable
  --skip-erc                    Skip schematic ERC even if .kicad_sch exists
  --out FILE                    Optional output path for JSON report (also printed to stdout)
  --v7                          Delegate to v7.0.0 12-stage parallel cached runner (`pcbx verify`)
  --claude-hook                 Map any non-zero failure to exit code 2 (Claude Code Stop/PostToolUse hook)
  --self-test                   Test MCAD, release EMC fail-closed, and --out validation and exit
  -h, --help                    Show this help
EOF
}

require_arg() {
  if [[ $# -lt 2 || -z "$2" || "$2" == --* ]]; then
    echo "Missing value for option: $1" >&2
    [[ "$CLAUDE_HOOK" -eq 1 ]] && exit 2
    exit 4
  fi
}

if [[ $# -eq 1 && "$1" == --self-test ]]; then
  test_dir="$(mktemp -d)" || exit 4
  trap 'rm -rf "$test_dir"' EXIT
  for option in --mcad-spec --mcad-board-step --mcad-enclosure; do
    output="$(bash "${BASH_SOURCE[0]}" --project-dir "$test_dir" "$option" "$test_dir/missing")"
    rc=$?
    if [[ "$rc" -ne 4 || "$output" != *'"stage":"mcad_fit"'* ]]; then
      echo "MCAD input self-test failed for $option (exit $rc)" >&2
      exit 4
    fi
  done
  # Test --tier release without --emc-spec fails closed with exit 4 (MISSING_EMC_SPEC_FOR_RELEASE) and writes --out
  touch "$test_dir/dummy.kicad_pcb"
  out_path="$test_dir/sub/verify_out.json"
  rel_out="$(bash "${BASH_SOURCE[0]}" --project-dir "$test_dir" --pcb "$test_dir/dummy.kicad_pcb" --mode new-audit --tier release --out "$out_path")"
  rel_rc=$?
  if [[ "$rel_rc" -ne 4 || "$rel_out" != *'MISSING_EMC_SPEC_FOR_RELEASE'* || ! -s "$out_path" ]]; then
    echo "Release fail-closed EMC / --out self-test failed (exit $rel_rc)" >&2
    exit 4
  fi
  # Test --out on early exit too
  early_out_path="$test_dir/early_out.json"
  bash "${BASH_SOURCE[0]}" --project-dir "$test_dir" --mcad-enclosure "$test_dir/missing" --out "$early_out_path" >/dev/null
  if [[ ! -s "$early_out_path" ]]; then
    echo "Early --out self-test failed" >&2
    exit 4
  fi
  # Test --skip-check-complete disallowed under --tier milestone and --tier release (exit 4 SKIP_FLAG_DISALLOWED_IN_TIER)
  for bad_tier in milestone release; do
    skip_out="$(bash "${BASH_SOURCE[0]}" --project-dir "$test_dir" --pcb "$test_dir/dummy.kicad_pcb" --mode new-audit --tier "$bad_tier" --skip-check-complete)"
    skip_rc=$?
    if [[ "$skip_rc" -ne 4 || "$skip_out" != *'SKIP_FLAG_DISALLOWED_IN_TIER'* || "$skip_out" != *'"local_checks_passed":false'* ]]; then
      echo "--skip-check-complete tier guard self-test failed for tier=$bad_tier (exit $skip_rc)" >&2
      exit 4
    fi
  done
  echo '{"self_test":"PASS","mcad_fail_closed":true,"release_missing_emc_spec_fail_closed":true,"skip_check_complete_tier_guard":true,"out_file_written":true}'
  exit 0
fi

# Pre-scan --claude-hook so even early argument/security exits return 2 in hook mode
for _arg in "$@"; do
  if [[ "$_arg" == "--claude-hook" ]]; then
    CLAUDE_HOOK=1
  fi
done

while [[ $# -gt 0 ]]; do
  case "$1" in
    --project-dir) require_arg "$@"; PROJECT_DIR="$2"; shift 2 ;;
    --pcb) require_arg "$@"; PCB_FILE="$2"; shift 2 ;;
    --sch) require_arg "$@"; SCH_FILE="$2"; shift 2 ;;
    --mode) require_arg "$@"; MODE="$2"; shift 2 ;;
    --tier) require_arg "$@"; TIER="$2"; shift 2 ;;
    --oracle) require_arg "$@"; ORACLE_FILE="$2"; shift 2 ;;
    --require-oracle) REQUIRE_ORACLE=1; shift ;;
    --allow-in-workspace-oracle) ALLOW_IN_WORKSPACE_ORACLE=1; shift ;;
    --allow-writable-oracle) ALLOW_WRITABLE_ORACLE=1; shift ;;
    --board-only) BOARD_ONLY=1; shift ;;
    --base-ref) require_arg "$@"; BASE_REF="$2"; shift 2 ;;
    --sim-spec) require_arg "$@"; SIM_SPEC="$2"; shift 2 ;;
    --run-emc) RUN_EMC=1; shift ;;
    --emc-spec) require_arg "$@"; EMC_SPEC="$2"; RUN_EMC=1; shift 2 ;;
    --allow-no-emc-spec) ALLOW_NO_EMC_SPEC=1; shift ;;
    --pdn-spec) require_arg "$@"; PDN_SPEC="$2"; shift 2 ;;
    --eye-spec) require_arg "$@"; EYE_SPEC="$2"; shift 2 ;;
    --thermal-3d-spec) require_arg "$@"; THERMAL_3D_SPEC="$2"; shift 2 ;;
    --return-path-spec) require_arg "$@"; RETURN_PATH_SPEC="$2"; shift 2 ;;
    --dc-ir-spec) require_arg "$@"; DC_IR_SPEC="$2"; shift 2 ;;
    --stencil-thickness-mm) require_arg "$@"; STENCIL_THICKNESS_MM="$2"; shift 2 ;;
    --stencil-spec) require_arg "$@"; STENCIL_SPEC="$2"; shift 2 ;;
    --mcad-enclosure) require_arg "$@"; MCAD_ENCLOSURE="$2"; shift 2 ;;
    --mcad-board-step) require_arg "$@"; MCAD_BOARD_STEP="$2"; shift 2 ;;
    --mcad-spec) require_arg "$@"; MCAD_SPEC="$2"; shift 2 ;;
    --check-weird) RUN_CHECK_WEIRD=1; shift ;;
    --placement-dfm) RUN_PLACEMENT_DFM=1; shift ;;
    --parts-lock) require_arg "$@"; PARTS_LOCK="$2"; shift 2 ;;
    --sides) require_arg "$@"; SIDES="$2"; shift 2 ;;
    --allow-vippo) ALLOW_VIPPO=1; shift ;;
    --allow-vippo-pads) require_arg "$@"; ALLOW_VIPPO_PADS="$2"; shift 2 ;;
    --allowed-overhang-refs) require_arg "$@"; ALLOWED_OVERHANG_REFS="$2"; shift 2 ;;
    --jlc-order|--jlc-spec) require_arg "$@"; JLC_ORDER_SPEC="$2"; shift 2 ;;
    --fab-gerber) require_arg "$@"; FAB_GERBER="$2"; shift 2 ;;
    --copper-oz) require_arg "$@"; COPPER_OZ="$2"; shift 2 ;;
    --mask-color) require_arg "$@"; MASK_COLOR="$2"; shift 2 ;;
    --require-check-complete) REQUIRE_CHECK_COMPLETE=1; shift ;;
    --skip-check-complete) SKIP_CHECK_COMPLETE=1; shift ;;
    --require-kicadiff) REQUIRE_KICADIFF=1; shift ;;
    --skip-erc) SKIP_ERC=1; shift ;;
    --out) require_arg "$@"; OUT_FILE="$2"; shift 2 ;;
    --v7) V7_MODE=1; shift ;;
    --claude-hook) CLAUDE_HOOK=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; [[ "$CLAUDE_HOOK" -eq 1 ]] && exit 2; exit 4 ;;
  esac
done

case "$MODE" in
  auto|modify|new-sealed|new-audit) ;;
  *) echo "Invalid --mode '$MODE' (expected auto|modify|new-sealed|new-audit)" >&2; [[ "$CLAUDE_HOOK" -eq 1 ]] && exit 2; exit 4 ;;
esac
case "$TIER" in
  fast|milestone|release) ;;
  *) echo "Invalid --tier '$TIER' (expected fast|milestone|release)" >&2; [[ "$CLAUDE_HOOK" -eq 1 ]] && exit 2; exit 4 ;;
esac
case "$SIDES" in
  single|double) ;;
  *) echo "Invalid --sides '$SIDES' (expected single|double)" >&2; [[ "$CLAUDE_HOOK" -eq 1 ]] && exit 2; exit 4 ;;
esac
if [[ "$REQUIRE_KICADIFF" -eq 1 && -z "$BASE_REF" ]]; then
  echo "Conflicting arguments: --require-kicadiff requires --base-ref REF" >&2
  [[ "$CLAUDE_HOOK" -eq 1 ]] && exit 2
  exit 4
fi

# Strict anti-tamper guards for PCB_AGENT_MODE=1 and --tier release
AGENT_MODE=0
[[ "${PCB_AGENT_MODE:-}" == "1" ]] && AGENT_MODE=1

if [[ "$AGENT_MODE" -eq 1 ]]; then
  if [[ "$MODE" == "new-audit" && -n "${PCB_ORACLE_DIR:-}" ]]; then
    emit_early_json '{"status":"UNSOUND_TAMPER","exit_code":5,"reason":"MODE_DOWNGRADE_WITH_ORACLE_PRESENT","release_ready":false,"error":"--mode new-audit is forbidden when PCB_AGENT_MODE=1 and PCB_ORACLE_DIR is set."}'
    [[ "$CLAUDE_HOOK" -eq 1 ]] && { echo "PCB verify tamper blocked: mode downgrade under PCB_AGENT_MODE=1" >&2; exit 2; }
    exit 5
  fi
  if [[ "$ALLOW_IN_WORKSPACE_ORACLE" -eq 1 || "$ALLOW_WRITABLE_ORACLE" -eq 1 ]]; then
    emit_early_json '{"status":"UNSOUND_TAMPER","exit_code":5,"reason":"AGENT_MODE_RELAXATION_FORBIDDEN","release_ready":false,"error":"--allow-in-workspace-oracle and --allow-writable-oracle are forbidden when PCB_AGENT_MODE=1."}'
    [[ "$CLAUDE_HOOK" -eq 1 ]] && { echo "PCB verify tamper blocked: oracle relaxation flag under PCB_AGENT_MODE=1" >&2; exit 2; }
    exit 5
  fi
fi

if [[ "$TIER" == "release" ]]; then
  if [[ "$ALLOW_IN_WORKSPACE_ORACLE" -eq 1 || "$ALLOW_WRITABLE_ORACLE" -eq 1 || "$BOARD_ONLY" -eq 1 || "$SKIP_ERC" -eq 1 ]]; then
    emit_early_json '{"status":"UNSOUND_TAMPER","exit_code":5,"reason":"RELAXATION_FLAG_FORBIDDEN_IN_RELEASE","release_ready":false,"error":"--allow-in-workspace-oracle, --allow-writable-oracle, --board-only, and --skip-erc are forbidden under --tier release."}'
    [[ "$CLAUDE_HOOK" -eq 1 ]] && { echo "PCB verify tamper blocked: relaxation flag under --tier release" >&2; exit 2; }
    exit 5
  fi
fi
if [[ "$SKIP_CHECK_COMPLETE" -eq 1 && "$TIER" != "fast" ]]; then
  emit_early_json '{"status":"VALIDATION_INCOMPLETE","exit_code":4,"reason":"SKIP_FLAG_DISALLOWED_IN_TIER","code":"SKIP_FLAG_DISALLOWED_IN_TIER","tier":"'"$TIER"'","local_checks_passed":false,"release_ready":false,"error":"--skip-check-complete is only allowed under --tier fast (disallowed under --tier '"$TIER"')."}'
  [[ "$CLAUDE_HOOK" -eq 1 ]] && { echo "PCB verify failed: --skip-check-complete disallowed under --tier $TIER" >&2; exit 2; }
  exit 4
fi

if [[ ! -d "$PROJECT_DIR" ]]; then
  emit_early_json '{"status":"VALIDATION_INCOMPLETE","error":"--project-dir does not exist"}'
  [[ "$CLAUDE_HOOK" -eq 1 ]] && { echo "PCB verify failed: project dir not found" >&2; exit 2; }
  exit 4
fi

# Tier presets: fast skips check_complete; release enforces check_weird + placement_dfm + emc_si + fab_geometry + jlc_order
if [[ "$TIER" == "fast" ]]; then
  SKIP_CHECK_COMPLETE=1
elif [[ "$TIER" == "release" ]]; then
  RUN_CHECK_WEIRD=1
  RUN_PLACEMENT_DFM=1
  RUN_EMC=1
fi

PROJECT_DIR="$(cd "$PROJECT_DIR" && pwd)"

resolve_rel_path() {
  local raw="$1"
  if [[ -z "$raw" ]]; then
    echo ""
  elif [[ "$raw" == /* ]]; then
    echo "$raw"
  elif [[ -e "$PROJECT_DIR/$raw" ]]; then
    echo "$PROJECT_DIR/$raw"
  else
    echo "$raw"
  fi
}

PCB_FILE="$(resolve_rel_path "$PCB_FILE")"
SCH_FILE="$(resolve_rel_path "$SCH_FILE")"
ORACLE_FILE="$(resolve_rel_path "$ORACLE_FILE")"
SIM_SPEC="$(resolve_rel_path "$SIM_SPEC")"
EMC_SPEC="$(resolve_rel_path "$EMC_SPEC")"
PDN_SPEC="$(resolve_rel_path "$PDN_SPEC")"
EYE_SPEC="$(resolve_rel_path "$EYE_SPEC")"
THERMAL_3D_SPEC="$(resolve_rel_path "$THERMAL_3D_SPEC")"
RETURN_PATH_SPEC="$(resolve_rel_path "$RETURN_PATH_SPEC")"
DC_IR_SPEC="$(resolve_rel_path "$DC_IR_SPEC")"
STENCIL_SPEC="$(resolve_rel_path "$STENCIL_SPEC")"
MCAD_ENCLOSURE="$(resolve_rel_path "$MCAD_ENCLOSURE")"
MCAD_BOARD_STEP="$(resolve_rel_path "$MCAD_BOARD_STEP")"
MCAD_SPEC="$(resolve_rel_path "$MCAD_SPEC")"
MCAD_REQUESTED=0
if [[ -n "$MCAD_ENCLOSURE" || -n "$MCAD_BOARD_STEP" || -n "$MCAD_SPEC" ]]; then
  MCAD_REQUESTED=1
  if [[ ! -f "$MCAD_ENCLOSURE" ]]; then
    emit_early_json '{"status":"VALIDATION_INCOMPLETE","stage":"mcad_fit","exit_code":4,"release_ready":false,"error":"MCAD options require --mcad-enclosure pointing to an existing file"}'
    [[ "$CLAUDE_HOOK" -eq 1 ]] && { echo "PCB verify failed: missing MCAD enclosure" >&2; exit 2; }
    exit 4
  fi
fi
JLC_ORDER_SPEC="$(resolve_rel_path "$JLC_ORDER_SPEC")"
FAB_GERBER="$(resolve_rel_path "$FAB_GERBER")"
PARTS_LOCK="$(resolve_rel_path "$PARTS_LOCK")"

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

if [[ "$V7_MODE" -eq 1 ]]; then
  PCBX_BIN=""
  REPO_PCBX="$SKILLS_ROOT/../bin/pcbx"
  if [[ -x "$REPO_PCBX" ]]; then
    PCBX_BIN="$REPO_PCBX"
  elif command -v pcbx >/dev/null 2>&1; then
    PCBX_BIN="$(command -v pcbx)"
  elif [[ -x "$HOME/.local/bin/pcbx" ]]; then
    PCBX_BIN="$HOME/.local/bin/pcbx"
  fi
  V7_ARGS=(verify --project-dir "$PROJECT_DIR" --tier "$TIER")
  [[ -n "$PCB_FILE" ]] && V7_ARGS+=(--pcb "$PCB_FILE")
  [[ -n "$OUT_FILE" ]] && V7_ARGS+=(--out "$OUT_FILE")
  [[ "$BOARD_ONLY" -eq 1 ]] && V7_ARGS+=(--board-only)
  [[ "$SKIP_ERC" -eq 1 ]] && V7_ARGS+=(--skip-erc)
  [[ -n "$PARTS_LOCK" ]] && V7_ARGS+=(--parts-lock "$PARTS_LOCK")
  [[ -n "$MCAD_ENCLOSURE" ]] && V7_ARGS+=(--mcad-enclosure "$MCAD_ENCLOSURE")
  [[ -n "$MCAD_SPEC" ]] && V7_ARGS+=(--mcad-spec "$MCAD_SPEC")
  [[ -n "$DC_IR_SPEC" ]] && V7_ARGS+=(--dc-ir-spec "$DC_IR_SPEC")
  [[ -n "$PDN_SPEC" ]] && V7_ARGS+=(--pdn-spec "$PDN_SPEC")
  [[ -n "$RETURN_PATH_SPEC" ]] && V7_ARGS+=(--return-path-spec "$RETURN_PATH_SPEC")
  [[ -n "$EMC_SPEC" ]] && V7_ARGS+=(--emc-spec "$EMC_SPEC")
  [[ -n "$THERMAL_3D_SPEC" ]] && V7_ARGS+=(--thermal-spec "$THERMAL_3D_SPEC" --thermal-fidelity fem)
  [[ -n "$SIM_SPEC" ]] && V7_ARGS+=(--sim-spec "$SIM_SPEC")
  [[ -n "$FAB_GERBER" ]] && V7_ARGS+=(--fab-gerber "$FAB_GERBER")
  [[ -n "$JLC_ORDER_SPEC" ]] && V7_ARGS+=(--jlc-order "$JLC_ORDER_SPEC")
  if [[ -n "$PCBX_BIN" ]]; then
    "$PCBX_BIN" "${V7_ARGS[@]}"
    V7_RC=$?
  else
    RUNNER_PY="$SKILLS_ROOT/../core/pcbkit/verify_runner.py"
    if [[ ! -f "$RUNNER_PY" ]]; then
      RUNNER_PY="${XDG_DATA_HOME:-$HOME/.local/share}/pcb-agent-skills/core/pcbkit/verify_runner.py"
    fi
    if [[ -f "$RUNNER_PY" ]]; then
      "$PYTHON_BIN" "$RUNNER_PY" --project-dir "$PROJECT_DIR" --tier "$TIER" ${PCB_FILE:+--pcb "$PCB_FILE"} ${OUT_FILE:+--out "$OUT_FILE"}
      V7_RC=$?
    else
      emit_early_json '{"status":"TOOL_MISSING_FAIL_CLOSED","exit_code":1,"error":"pcbx / verify_runner.py not found for --v7 mode"}'
      V7_RC=1
    fi
  fi
  if [[ "$CLAUDE_HOOK" -eq 1 && "$V7_RC" -ne 0 ]]; then
    echo "PCB v7 verification gate FAILED (semantic exit=$V7_RC)." >&2
    exit 2
  fi
  exit "$V7_RC"
fi

AMBIGUOUS_PCB_ERR=""
if [[ -z "$PCB_FILE" ]]; then
  mapfile -t FOUND_PCBS < <(find "$PROJECT_DIR" -maxdepth 2 -name '*.kicad_pcb' \
    ! -path '*/archive/*' ! -path '*/archives/*' ! -path '*/backup/*' ! -path '*/backups/*' \
    ! -path '*-backups*' ! -path '*/.pcb-route-mirror/*' ! -path '*/.pcbx-tx/*' ! -path '*/.pcbx/*' \
    ! -name '_autosave-*' ! -name '*.bak' | sort)
  if [[ "${#FOUND_PCBS[@]}" -eq 1 ]]; then
    PCB_FILE="${FOUND_PCBS[0]}"
  elif [[ "${#FOUND_PCBS[@]}" -gt 1 ]]; then
    AMBIGUOUS_PCB_ERR="Multiple .kicad_pcb files found in $PROJECT_DIR (${FOUND_PCBS[*]}); pass explicit --pcb FILE."
  fi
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

TMP_DIR="$(mktemp -d -t pcb_verify_v5_XXXXXX)" || {
  echo '{"status":"VALIDATION_INCOMPLETE","error":"Failed to create temporary directory"}'
  [[ "$CLAUDE_HOOK" -eq 1 ]] && exit 2
  exit 4
}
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

# Stage 1: Sentinel DRC + Parity + Oracle (with 3-mode contract & strict oracle guards)
DRC_OUT="$TMP_DIR/drc.json"
DRC_RC=0
if [[ -n "$AMBIGUOUS_PCB_ERR" ]]; then
  "$PYTHON_BIN" -c 'import json,sys; print(json.dumps({"status":"VALIDATION_INCOMPLETE","error":sys.argv[1]}))' "$AMBIGUOUS_PCB_ERR" > "$DRC_OUT"
  DRC_RC=4
elif [[ -z "$PCB_FILE" || ! -f "$PCB_FILE" ]]; then
  echo '{"status":"VALIDATION_INCOMPLETE","error":"No .kicad_pcb file found in project"}' > "$DRC_OUT"
  DRC_RC=4
else
  DRC_ARGS=(--pcb "$PCB_FILE" --mode "$MODE")
  [[ -n "$KICAD_CLI" ]] && DRC_ARGS+=(--kicad-cli "$KICAD_CLI")
  [[ -n "$ORACLE_FILE" ]] && DRC_ARGS+=(--oracle "$ORACLE_FILE")
  [[ "$REQUIRE_ORACLE" -eq 1 ]] && DRC_ARGS+=(--require-oracle)
  [[ "$ALLOW_IN_WORKSPACE_ORACLE" -eq 0 ]] && DRC_ARGS+=(--strict-oracle-path)
  [[ "$ALLOW_WRITABLE_ORACLE" -eq 1 ]] && DRC_ARGS+=(--allow-writable-oracle)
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
    "$PYTHON_BIN" - "$ERC_RAW" "$ERC_OUT" "$SCH_FILE" "$TIER" "$AGENT_MODE" <<'PYEOF'
import json, sys
from pathlib import Path
raw = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
tier = sys.argv[4]
agent_mode = sys.argv[5] == "1"
if "sheets" not in raw or not isinstance(raw["sheets"], list):
    Path(sys.argv[2]).write_text(json.dumps({"status": "VALIDATION_INCOMPLETE", "reason": "ERC_JSON_MISSING_SHEETS", "error": "ERC JSON missing 'sheets' array"}), encoding="utf-8")
    sys.exit(4)
if len(raw["sheets"]) == 0:
    Path(sys.argv[2]).write_text(json.dumps({"status": "VALIDATION_INCOMPLETE", "reason": "EMPTY_ERC_SHEETS", "error": "ERC JSON contains 0 sheets for an existing schematic (vacuous ERC rejected)"}), encoding="utf-8")
    sys.exit(4)
errors = 0
warnings = 0
excluded_errors = 0
excluded_warnings = 0
exclusions = 0
for idx, sheet in enumerate(raw["sheets"]):
    if not isinstance(sheet, dict) or not isinstance(sheet.get("violations"), list):
        Path(sys.argv[2]).write_text(json.dumps({"status": "VALIDATION_INCOMPLETE", "reason": "MALFORMED_ERC_SHEET", "error": f"ERC sheet[{idx}] missing 'violations' list"}), encoding="utf-8")
        sys.exit(4)
    for v in sheet["violations"]:
        if not isinstance(v, dict):
            continue
        sev = str(v.get("severity", "error")).lower()
        if v.get("excluded"):
            exclusions += 1
            if sev == "error":
                excluded_errors += 1
            elif sev == "warning":
                excluded_warnings += 1
            continue
        if sev == "error":
            errors += 1
        elif sev == "warning":
            warnings += 1
if excluded_errors > 0 and (tier == "release" or agent_mode):
    Path(sys.argv[2]).write_text(json.dumps({
        "status": "UNSOUND_TAMPER",
        "reason": "ERC_EXCLUSION_UNSEALED",
        "schematic": sys.argv[3],
        "errors": errors,
        "warnings": warnings,
        "exclusions": exclusions,
        "excluded_errors": excluded_errors,
        "excluded_warnings": excluded_warnings,
        "error": f"ERC contains {excluded_errors} excluded error(s) under {tier}/agent_mode.",
    }), encoding="utf-8")
    sys.exit(5)
status = "DESIGN_VIOLATION" if errors > 0 else "PASS"
Path(sys.argv[2]).write_text(json.dumps({
    "status": status,
    "schematic": sys.argv[3],
    "sheet_count": len(raw["sheets"]),
    "errors": errors,
    "warnings": warnings,
    "exclusions": exclusions,
    "excluded_errors": excluded_errors,
    "excluded_warnings": excluded_warnings,
}), encoding="utf-8")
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
  "${KRT_REPO:-$HOME/.local/share/pcb-tools/repos/KiCadRoutingTools}/check_complete.py" \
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
  CC_RAW=$?
  "$PYTHON_BIN" - "$CC_RAW" "$TMP_DIR/cc.stdout" "$TMP_DIR/cc.stderr" "$CC_OUT" <<'PYEOF'
import json, re, sys
from pathlib import Path
rc = int(sys.argv[1])
stdout = Path(sys.argv[2]).read_text(encoding="utf-8", errors="replace").strip()
stderr = Path(sys.argv[3]).read_text(encoding="utf-8", errors="replace").strip()
only_weird_copper = False
if rc in (1, 3, 4):
    verdict_m = re.search(r"^\s*VERDICT:\s*(\w+)\s*--\s*(.+)$", stdout, re.MULTILINE)
    if verdict_m:
        verdict_word = verdict_m.group(1).strip().upper()
        reason_line = verdict_m.group(2).strip()
        if verdict_word != "UNSOUND":
            active_reason = re.split(
                r"\.\s*(?:DISCLOSED,\s*not counted:|DECLARED,\s*AND BROKEN BY THE REFERENCE TOO|UNEXAMINED,\s*and not passed:)",
                reason_line,
                maxsplit=1,
            )[0].strip()
            parts = [p.strip() for p in active_reason.split(";") if p.strip()]
            if len(parts) == 1 and re.fullmatch(r"weird_copper:\s*not\s+clean\s*\(exit\s*1\)", parts[0], re.IGNORECASE):
                only_weird_copper = True
    else:
        non_empty = [ln.strip() for ln in stdout.splitlines() if ln.strip()]
        if len(non_empty) == 1 and re.fullmatch(r"weird_copper:\s*not\s+clean\s*\(exit\s*1\)", non_empty[0], re.IGNORECASE):
            only_weird_copper = True
if rc == 0:
    status, norm = "PASS", 0
elif rc in (1, 3):
    status, norm = "DESIGN_VIOLATION", 3
elif rc == 5:
    status, norm = "UNSOUND_TAMPER", 5
else:
    status, norm = "VALIDATION_INCOMPLETE", 4
Path(sys.argv[4]).write_text(json.dumps({
    "status": status,
    "native_rc": rc,
    "only_weird_copper": only_weird_copper,
    "stdout": stdout[:1000],
    "stderr": stderr[:1000],
}), encoding="utf-8")
sys.exit(norm)
PYEOF
  CC_RC=$?
elif [[ "$REQUIRE_CHECK_COMPLETE" -eq 1 ]]; then
  echo '{"status":"TOOL_MISSING_FAIL_CLOSED","error":"check_complete.py not found"}' > "$CC_OUT"
  CC_RC=1
else
  echo '{"status":"SKIPPED","reason":"check_complete.py not installed"}' > "$CC_OUT"
fi

# Stage 4: Optional KRT check_weird.py copper hygiene (splits fatal copper defects vs non-fatal redundant loops/segments)
CW_OUT="$TMP_DIR/check_weird.json"
CW_RC=0
CW_BIN="${KRT_REPO:-$HOME/.local/share/pcb-tools/repos/KiCadRoutingTools}/py_router/check_weird.py"
if [[ ! -f "$CW_BIN" && -n "$CHECK_COMPLETE_BIN" ]]; then
  CW_CAND="$(dirname "$CHECK_COMPLETE_BIN")/py_router/check_weird.py"
  [[ -f "$CW_CAND" ]] && CW_BIN="$CW_CAND"
fi
if [[ "$RUN_CHECK_WEIRD" -eq 1 && -n "$PCB_FILE" && -f "$PCB_FILE" ]]; then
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
for m in re.finditer(r"^\s*([a-z0-9\-]+):\s*(\d+)\b", txt, re.MULTILINE):
    counts[m.group(1)] = int(m.group(2))
if not no_weird and not counts and raw_rc == 0:
    Path(sys.argv[4]).write_text(json.dumps({"status": "VALIDATION_INCOMPLETE", "native_rc": raw_rc, "error": err or "Unparseable check_weird output", "stdout_tail": txt[-300:]}), encoding="utf-8")
    sys.exit(4)
NON_FATAL_KEYS = {"redundant-cycle", "removable-segment", "collinear-segment", "zero-length-segment"}
fatal_counts = {k: v for k, v in counts.items() if v > 0 and k not in NON_FATAL_KEYS}
warning_counts = {k: v for k, v in counts.items() if v > 0 and k in NON_FATAL_KEYS}
fatal = sum(fatal_counts.values())
non_fatal = sum(warning_counts.values())
cw_warnings = []
if non_fatal > 0:
    cw_warnings.append({
        "code": "CHECK_WEIRD_NON_FATAL",
        "severity": "warning",
        "counts": warning_counts,
        "detail": f"Non-fatal copper hygiene items ({non_fatal}): {warning_counts}",
    })
if fatal > 0 or (raw_rc == 1 and non_fatal == 0):
    status, rc = "DESIGN_VIOLATION", 3
elif raw_rc == 1 and fatal == 0 and non_fatal > 0:
    status, rc = "PASS", 0
elif raw_rc != 0:
    status, rc = "VALIDATION_INCOMPLETE", 4
else:
    status, rc = "PASS", 0
Path(sys.argv[4]).write_text(json.dumps({
    "status": status,
    "native_rc": raw_rc,
    "no_weird": no_weird,
    "fatal_count": fatal,
    "non_fatal_count": non_fatal,
    "fatal_counts": fatal_counts,
    "warning_counts": warning_counts,
    "counts": counts,
    "warnings": cw_warnings,
}), encoding="utf-8")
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

# Align check_complete with check_weird when check_complete failed SOLELY on non-fatal weird_copper
if [[ "$CC_RC" -eq 3 || "$CC_RC" -eq 4 ]]; then
  CW_ALIGN_SRC="$CW_OUT"
  if [[ "$RUN_CHECK_WEIRD" -ne 1 && -f "$CW_BIN" && -n "$PCB_FILE" && -f "$PCB_FILE" ]]; then
    "$KRT_PYTHON_BIN" "$CW_BIN" "$PCB_FILE" >"$TMP_DIR/cw_align.stdout" 2>"$TMP_DIR/cw_align.stderr"
    CW_ALIGN_RAW=$?
    "$PYTHON_BIN" - "$CW_ALIGN_RAW" "$TMP_DIR/cw_align.stdout" "$TMP_DIR/cw_align.stderr" "$TMP_DIR/cw_align.json" <<'PYEOF'
import json, re, sys
from pathlib import Path
raw_rc = int(sys.argv[1])
txt = Path(sys.argv[2]).read_text(encoding="utf-8", errors="replace")
no_weird = "NO WEIRD THINGS FOUND" in txt.upper()
counts = {}
for m in re.finditer(r"^\s*([a-z0-9\-]+):\s*(\d+)\b", txt, re.MULTILINE):
    counts[m.group(1)] = int(m.group(2))
NON_FATAL_KEYS = {"redundant-cycle", "removable-segment", "collinear-segment", "zero-length-segment"}
fatal_counts = {k: v for k, v in counts.items() if v > 0 and k not in NON_FATAL_KEYS}
warning_counts = {k: v for k, v in counts.items() if v > 0 and k in NON_FATAL_KEYS}
fatal = sum(fatal_counts.values())
non_fatal = sum(warning_counts.values())
if fatal > 0 or (raw_rc == 1 and non_fatal == 0):
    status = "DESIGN_VIOLATION"
elif raw_rc == 1 and fatal == 0 and non_fatal > 0:
    status = "PASS"
elif raw_rc != 0:
    status = "VALIDATION_INCOMPLETE"
else:
    status = "PASS"
Path(sys.argv[4]).write_text(json.dumps({
    "status": status,
    "no_weird": no_weird,
    "fatal_count": fatal,
    "non_fatal_count": non_fatal,
    "warning_counts": warning_counts,
}), encoding="utf-8")
PYEOF
    CW_ALIGN_SRC="$TMP_DIR/cw_align.json"
  fi
  "$PYTHON_BIN" - "$CC_OUT" "$CW_ALIGN_SRC" <<'PYEOF'
import json, sys
from pathlib import Path
cc_p, cw_p = Path(sys.argv[1]), Path(sys.argv[2])
try:
    cc = json.loads(cc_p.read_text(encoding="utf-8"))
    cw = json.loads(cw_p.read_text(encoding="utf-8"))
except Exception:
    sys.exit(1)
if (
    isinstance(cc, dict)
    and isinstance(cw, dict)
    and cc.get("only_weird_copper") is True
    and cw.get("status") == "PASS"
    and int(cw.get("fatal_count", 1)) == 0
    and (int(cw.get("non_fatal_count", 0)) > 0 or cw.get("no_weird") is True)
):
    prev_status = cc.get("status")
    w_counts = cw.get("warning_counts") or {}
    cc["status"] = "PASS"
    cc["exit_code"] = 0
    cc["downgraded_from"] = prev_status
    cc["weird_copper_non_fatal"] = True
    cc.setdefault("warnings", []).append({
        "code": "CHECK_COMPLETE_WEIRD_NON_FATAL",
        "severity": "warning",
        "counts": w_counts,
        "detail": (
            f"check_complete failed solely due to non-fatal weird_copper (fatal_count=0, "
            f"non_fatal={w_counts}); downgraded to PASS warning aligned with check_weird."
        ),
    })
    cc_p.write_text(json.dumps(cc), encoding="utf-8")
    sys.exit(0)
sys.exit(1)
PYEOF
  if [[ $? -eq 0 ]]; then
    CC_RC=0
  fi
fi
update_rc "$CC_RC"
update_rc "$CW_RC"

# Stage 5: Optional placement_dfm_gate.py
PDFM_OUT="$TMP_DIR/placement_dfm.json"
PDFM_RC=0
if [[ "$RUN_PLACEMENT_DFM" -eq 1 && -n "$PCB_FILE" && -f "$PCB_FILE" ]]; then
  PDFM_ARGS=(--pcb "$PCB_FILE" --sides "$SIDES")
  [[ "$ALLOW_VIPPO" -eq 1 ]] && PDFM_ARGS+=(--allow-vippo)
  [[ -n "$ALLOW_VIPPO_PADS" ]] && PDFM_ARGS+=(--allow-vippo-pads "$ALLOW_VIPPO_PADS")
  [[ -n "$ALLOWED_OVERHANG_REFS" ]] && PDFM_ARGS+=(--allowed-overhang-refs "$ALLOWED_OVERHANG_REFS")
  [[ -n "$PARTS_LOCK" ]] && PDFM_ARGS+=(--parts-lock "$PARTS_LOCK")
  "$PYTHON_BIN" "$SKILLS_ROOT/pcb-floorplan/scripts/placement_dfm_gate.py" "${PDFM_ARGS[@]}" > "$PDFM_OUT" 2>"$TMP_DIR/pdfm.stderr"
  PDFM_RC=$?
else
  echo '{"status":"SKIPPED","reason":"--placement-dfm not set"}' > "$PDFM_OUT"
fi
update_rc "$PDFM_RC"

# Stage 6: 7-pillar EMC/SI geometry gate (emc_si_gate.py; auto-enabled & fail-closed for --emc-spec under --tier release!)
EMC_OUT="$TMP_DIR/emc_si.json"
EMC_RC=0
if [[ "$TIER" == "release" && -z "$EMC_SPEC" && "$ALLOW_NO_EMC_SPEC" -eq 0 ]]; then
  echo '{"status":"VALIDATION_INCOMPLETE","reason":"MISSING_EMC_SPEC_FOR_RELEASE","code":"MISSING_EMC_SPEC_FOR_RELEASE","exit_code":4,"error":"--tier release requires --emc-spec <emc_spec.json> (or explicit --allow-no-emc-spec) so EMC/SI cannot vacuous-PASS with {}."}' > "$EMC_OUT"
  EMC_RC=4
elif [[ "$RUN_EMC" -eq 1 && -n "$PCB_FILE" && -f "$PCB_FILE" ]]; then
  EMC_SCRIPT="$SKILLS_ROOT/pcb-route/scripts/emc_si_gate.py"
  if [[ -f "$EMC_SCRIPT" ]]; then
    EMC_ARGS=(--pcb "$PCB_FILE")
    [[ -n "$EMC_SPEC" ]] && EMC_ARGS+=(--spec "$EMC_SPEC")
    [[ -n "$PARTS_LOCK" ]] && EMC_ARGS+=(--parts-lock "$PARTS_LOCK")
    "$PYTHON_BIN" "$EMC_SCRIPT" "${EMC_ARGS[@]}" > "$EMC_OUT" 2>"$TMP_DIR/emc.stderr"
    EMC_RC=$?
  else
    echo '{"status":"TOOL_MISSING_FAIL_CLOSED","error":"emc_si_gate.py not found"}' > "$EMC_OUT"
    EMC_RC=1
  fi
else
  echo '{"status":"SKIPPED","reason":"--run-emc / --emc-spec not set"}' > "$EMC_OUT"
fi
update_rc "$EMC_RC"

# Stage 7: Optional jlc_order_gate.py (mandatory under --tier release; forwards --tier release!)
JLC_OUT="$TMP_DIR/jlc_order.json"
JLC_RC=0
if [[ -n "$JLC_ORDER_SPEC" ]]; then
  JLC_ARGS=(--input "$JLC_ORDER_SPEC")
  [[ "$TIER" == "release" ]] && JLC_ARGS+=(--tier release)
  "$PYTHON_BIN" "$SCRIPT_DIR/jlc_order_gate.py" "${JLC_ARGS[@]}" > "$JLC_OUT" 2>"$TMP_DIR/jlc.stderr"
  JLC_RC=$?
else
  echo '{"status":"SKIPPED","reason":"--jlc-order not set"}' > "$JLC_OUT"
fi
update_rc "$JLC_RC"

# Stage 8: Optional fab_geometry_gate.py (mandatory under --tier release; propagates --copper-oz, --mask-color, --pcb)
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

# Stage 9: Optional kicadiff regression gate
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

# Stage 10: Optional ngspice Monte Carlo gate (CAD-bound with --pcb and --sch when available)
SIM_OUT="$TMP_DIR/spice_mc.json"
SIM_RC=0
if [[ -n "$SIM_SPEC" ]]; then
  SIM_ARGS=(--input "$SIM_SPEC")
  [[ -n "$PCB_FILE" && -f "$PCB_FILE" ]] && SIM_ARGS+=(--pcb "$PCB_FILE")
  [[ -n "$SCH_FILE" && -f "$SCH_FILE" ]] && SIM_ARGS+=(--sch "$SCH_FILE")
  [[ "$TIER" == "release" ]] && SIM_ARGS+=(--strict)
  "$PYTHON_BIN" "$SCRIPT_DIR/spice_mc_gate.py" "${SIM_ARGS[@]}" > "$SIM_OUT" 2>"$TMP_DIR/sim.stderr"
  SIM_RC=$?
else
  echo '{"status":"SKIPPED","reason":"--sim-spec not provided"}' > "$SIM_OUT"
fi
update_rc "$SIM_RC"

# Stage 11: Optional ngspice PDN AC & load-step transient gate (pdn_sim_gate.py; CAD-bound with --pcb)
PDN_OUT="$TMP_DIR/pdn_sim.json"
PDN_RC=0
if [[ -n "$PDN_SPEC" ]]; then
  PDN_ARGS=(--spec "$PDN_SPEC")
  [[ -n "$PCB_FILE" && -f "$PCB_FILE" ]] && PDN_ARGS+=(--pcb "$PCB_FILE")
  "$PYTHON_BIN" "$SCRIPT_DIR/pdn_sim_gate.py" "${PDN_ARGS[@]}" > "$PDN_OUT" 2>"$TMP_DIR/pdn.stderr"
  PDN_RC=$?
else
  echo '{"status":"SKIPPED","reason":"--pdn-spec not provided"}' > "$PDN_OUT"
fi
update_rc "$PDN_RC"

# Stage 12: Optional EM + PyBERT Eye Diagram gate (em_eye_gate.py)
EYE_OUT="$TMP_DIR/em_eye.json"
EYE_RC=0
if [[ -n "$EYE_SPEC" ]]; then
  "$PYTHON_BIN" "$SCRIPT_DIR/em_eye_gate.py" --spec "$EYE_SPEC" > "$EYE_OUT" 2>"$TMP_DIR/eye.stderr"
  EYE_RC=$?
else
  echo '{"status":"SKIPPED","reason":"--eye-spec not provided"}' > "$EYE_OUT"
fi
update_rc "$EYE_RC"

# Stage 13: Optional 3D orthotropic PCB thermal FEM gate (thermal_3d_fem.py; CAD-bound with --pcb)
T3D_OUT="$TMP_DIR/thermal_3d.json"
T3D_RC=0
if [[ -n "$THERMAL_3D_SPEC" ]]; then
  T3D_ARGS=(--spec "$THERMAL_3D_SPEC")
  [[ -n "$PCB_FILE" && -f "$PCB_FILE" ]] && T3D_ARGS+=(--pcb "$PCB_FILE")
  [[ "$TIER" == "release" ]] && T3D_ARGS+=(--strict-cooling)
  "$PYTHON_BIN" "$SCRIPT_DIR/thermal_3d_fem.py" "${T3D_ARGS[@]}" > "$T3D_OUT" 2>"$TMP_DIR/t3d.stderr"
  T3D_RC=$?
else
  echo '{"status":"SKIPPED","reason":"--thermal-3d-spec not provided"}' > "$T3D_OUT"
fi
update_rc "$T3D_RC"

# Stage 14: Optional Real-Copper Return-Path Continuity gate (return_path_gate.py, v6.0)
RP_OUT="$TMP_DIR/return_path.json"
RP_RC=0
if [[ -n "$RETURN_PATH_SPEC" ]]; then
  RP_SCRIPT="$SKILLS_ROOT/pcb-route/scripts/return_path_gate.py"
  if [[ -z "$PCB_FILE" || ! -f "$PCB_FILE" ]]; then
    echo '{"status":"VALIDATION_INCOMPLETE","error":"--return-path-spec requires a valid .kicad_pcb file"}' > "$RP_OUT"
    RP_RC=4
  elif [[ -f "$RP_SCRIPT" ]]; then
    "$PYTHON_BIN" "$RP_SCRIPT" --pcb "$PCB_FILE" --spec "$RETURN_PATH_SPEC" > "$RP_OUT" 2>"$TMP_DIR/rp.stderr"
    RP_RC=$?
  else
    echo '{"status":"TOOL_MISSING_FAIL_CLOSED","error":"return_path_gate.py not found"}' > "$RP_OUT"
    RP_RC=1
  fi
else
  echo '{"status":"SKIPPED","reason":"--return-path-spec not provided"}' > "$RP_OUT"
fi
update_rc "$RP_RC"

# Stage 15: Optional Real-Copper Multi-Layer DC IR-Drop & Via Current gate (dc_ir_gate.py, v6.0)
DCIR_OUT="$TMP_DIR/dc_ir.json"
DCIR_RC=0
if [[ -n "$DC_IR_SPEC" ]]; then
  if [[ -z "$PCB_FILE" || ! -f "$PCB_FILE" ]]; then
    echo '{"status":"VALIDATION_INCOMPLETE","error":"--dc-ir-spec requires a valid .kicad_pcb file"}' > "$DCIR_OUT"
    DCIR_RC=4
  elif [[ -f "$SCRIPT_DIR/dc_ir_gate.py" ]]; then
    "$PYTHON_BIN" "$SCRIPT_DIR/dc_ir_gate.py" --pcb "$PCB_FILE" --spec "$DC_IR_SPEC" > "$DCIR_OUT" 2>"$TMP_DIR/dcir.stderr"
    DCIR_RC=$?
  else
    echo '{"status":"TOOL_MISSING_FAIL_CLOSED","error":"dc_ir_gate.py not found"}' > "$DCIR_OUT"
    DCIR_RC=1
  fi
else
  echo '{"status":"SKIPPED","reason":"--dc-ir-spec not provided"}' > "$DCIR_OUT"
fi
update_rc "$DCIR_RC"

# Stage 16: Optional Exact Paste Stencil CAM gate (stencil_gate.py, v6.0)
STENCIL_OUT="$TMP_DIR/stencil_cam.json"
STENCIL_RC=0
if [[ -n "$STENCIL_THICKNESS_MM" || -n "$STENCIL_SPEC" ]]; then
  if [[ -z "$FAB_GERBER" ]]; then
    echo '{"status":"VALIDATION_INCOMPLETE","error":"--stencil-thickness-mm / --stencil-spec requires --fab-gerber"}' > "$STENCIL_OUT"
    STENCIL_RC=4
  elif [[ -f "$SCRIPT_DIR/stencil_gate.py" ]]; then
    ST_ARGS=(--gerber "$FAB_GERBER")
    [[ -n "$STENCIL_THICKNESS_MM" ]] && ST_ARGS+=(--thickness-mm "$STENCIL_THICKNESS_MM")
    [[ -n "$STENCIL_SPEC" ]] && ST_ARGS+=(--spec "$STENCIL_SPEC")
    "$PYTHON_BIN" "$SCRIPT_DIR/stencil_gate.py" "${ST_ARGS[@]}" > "$STENCIL_OUT" 2>"$TMP_DIR/stencil.stderr"
    STENCIL_RC=$?
  else
    echo '{"status":"TOOL_MISSING_FAIL_CLOSED","error":"stencil_gate.py not found"}' > "$STENCIL_OUT"
    STENCIL_RC=1
  fi
else
  echo '{"status":"SKIPPED","reason":"--stencil-thickness-mm / --stencil-spec not provided"}' > "$STENCIL_OUT"
fi
update_rc "$STENCIL_RC"

# Stage 17: Optional 3D ECAD-MCAD XCAF Enclosure Fit gate (mcad_fit_gate.py, v6.0)
MCAD_OUT="$TMP_DIR/mcad_fit.json"
MCAD_RC=0
if [[ "$MCAD_REQUESTED" -eq 1 ]]; then
  MCAD_SCRIPT="$SKILLS_ROOT/pcb-floorplan/scripts/mcad_fit_gate.py"
  EFF_BOARD_STEP="$MCAD_BOARD_STEP"
  if [[ -z "$EFF_BOARD_STEP" ]]; then
    if [[ -z "$PCB_FILE" || ! -f "$PCB_FILE" ]]; then
      echo '{"status":"VALIDATION_INCOMPLETE","error":"--mcad-enclosure requires --mcad-board-step or a valid .kicad_pcb"}' > "$MCAD_OUT"
      MCAD_RC=4
    elif [[ -z "$KICAD_CLI" ]]; then
      echo '{"status":"TOOL_MISSING_FAIL_CLOSED","error":"kicad-cli not found to auto-export board STEP (or pass --mcad-board-step)"}' > "$MCAD_OUT"
      MCAD_RC=1
    else
      EFF_BOARD_STEP="$TMP_DIR/board_auto_export.step"
      LC_ALL=C "$KICAD_CLI" pcb export step --subst-models --user-origin 0x0mm --no-extra-pad-thickness --output "$EFF_BOARD_STEP" "$PCB_FILE" >"$TMP_DIR/step_exp.stdout" 2>"$TMP_DIR/step_exp.stderr"
      EXP_RC=$?
      if [[ "$EXP_RC" -ne 0 || ! -s "$EFF_BOARD_STEP" ]]; then
        echo '{"status":"VALIDATION_INCOMPLETE","error":"Failed to auto-export board STEP via kicad-cli"}' > "$MCAD_OUT"
        MCAD_RC=4
        EFF_BOARD_STEP=""
      fi
    fi
  fi
  if [[ "$MCAD_RC" -eq 0 && -n "$EFF_BOARD_STEP" ]]; then
    if [[ -f "$MCAD_SCRIPT" ]]; then
      MCAD_ARGS=(--board-step "$EFF_BOARD_STEP" --enclosure-step "$MCAD_ENCLOSURE")
      [[ -n "$PCB_FILE" && -f "$PCB_FILE" ]] && MCAD_ARGS+=(--pcb "$PCB_FILE")
      [[ -n "$MCAD_SPEC" ]] && MCAD_ARGS+=(--spec "$MCAD_SPEC")
      "$PYTHON_BIN" "$MCAD_SCRIPT" "${MCAD_ARGS[@]}" > "$MCAD_OUT" 2>"$TMP_DIR/mcad.stderr"
      MCAD_RC=$?
    else
      echo '{"status":"TOOL_MISSING_FAIL_CLOSED","error":"mcad_fit_gate.py not found"}' > "$MCAD_OUT"
      MCAD_RC=1
    fi
  fi
else
  echo '{"status":"SKIPPED","reason":"No MCAD options provided"}' > "$MCAD_OUT"
fi
update_rc "$MCAD_RC"

# Aggregate with STRICT fail-closed JSON integrity & release-tier mandatory-stage enforcement!
AGG_RC=0
"$PYTHON_BIN" - "$FINAL_RC" "$MODE" "$TIER" "$BOARD_ONLY" "$PROJECT_DIR" "$PCB_FILE" "$SCH_FILE" "$OUT_FILE" \
  "$DRC_OUT" "$ERC_OUT" "$CC_OUT" "$CW_OUT" "$PDFM_OUT" "$EMC_OUT" "$JLC_OUT" "$FABG_OUT" "$KD_OUT" \
  "$SIM_OUT" "$PDN_OUT" "$EYE_OUT" "$T3D_OUT" "$RP_OUT" "$DCIR_OUT" "$STENCIL_OUT" "$MCAD_OUT" <<'PYEOF'
import hashlib, json, sys, tempfile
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
stage_status_rc = {
    "PASS": 0,
    "SKIPPED": 0,
    "UNSOUND_TAMPER": 5,
    "TOOL_MISSING_FAIL_CLOSED": 1,
    "TOOL_MISSING": 1,
    "VALIDATION_INCOMPLETE": 4,
    "CANNOT_VERIFY": 4,
    "QUARANTINE_PENDING": 4,
    "ERROR": 4,
    "DESIGN_VIOLATION": 3,
    "EXTERNAL_CONFIRMATION": 6,
}

raw_final_rc = int(sys.argv[1])
if raw_final_rc not in rank:
    raw_final_rc = 4

req_mode = sys.argv[2]
tier = sys.argv[3]
board_only = sys.argv[4] == "1"
out_file = sys.argv[8]

names = [
    "sentinel_drc", "schematic_erc", "check_complete", "check_weird",
    "placement_dfm", "emc_si", "jlc_order", "fab_geometry", "kicadiff",
    "spice_mc", "pdn_sim", "em_eye", "thermal_3d",
    "return_path", "dc_ir", "stencil_cam", "mcad_fit",
]
stages = {}
executed = []
any_tool_missing = False
any_confirmations = False
derived_rc = 0
spec_relaxations_total = 0
relaxed_gates = []
summary_warnings = []
for name, path in zip(names, sys.argv[9:]):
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
        sr = obj.get("spec_relaxations")
        if isinstance(sr, list) and len(sr) > 0:
            spec_relaxations_total += len(sr)
            relaxed_gates.append({"gate": name, "count": len(sr), "relaxations": sr})
        if name in ("check_weird", "check_complete"):
            for w in (obj.get("warnings") or []):
                if isinstance(w, dict):
                    summary_warnings.append(w)
    if st in ("TOOL_MISSING", "TOOL_MISSING_FAIL_CLOSED"):
        any_tool_missing = True
    cand = stage_status_rc.get(st, 4)
    # Propagate non-empty confirmations_required (e.g. jlc_order_gate)
    confs = obj.get("confirmations_required")
    if isinstance(confs, list) and len(confs) > 0:
        any_confirmations = True
        if rank[6] > rank[cand]:
            cand = 6
    # Propagate explicit non-zero stage exit_code if stricter
    stg_ec = obj.get("exit_code")
    if isinstance(stg_ec, int) and stg_ec in rank and rank[stg_ec] > rank[cand]:
        cand = stg_ec
    if rank[cand] > rank[derived_rc]:
        derived_rc = cand

# Audit sibling verify/*.json & evidence/*.json for STALE_REPORT (recorded PCB SHA-256 != current .kicad_pcb SHA-256)
project_root = Path(sys.argv[5]).resolve()
pcb_path_str = sys.argv[6]
current_pcb_name = Path(pcb_path_str).name if pcb_path_str else None
current_pcb_sha = None
if pcb_path_str and Path(pcb_path_str).is_file():
    try:
        current_pcb_sha = hashlib.sha256(Path(pcb_path_str).read_bytes()).hexdigest()
    except OSError:
        current_pcb_sha = None
sch_path_str = sys.argv[7]
current_sch_sha = None
if sch_path_str and Path(sch_path_str).is_file():
    try:
        current_sch_sha = hashlib.sha256(Path(sch_path_str).read_bytes()).hexdigest()
    except OSError:
        current_sch_sha = None

_EXCLUDED_SEGMENTS = {"archive", "archives", "backup", "backups", ".cache", ".pcb-route-mirror", ".pcbx-tx", ".pcbx"}


def _is_archived_path(rp):
    try:
        parts = rp.relative_to(project_root).parts[:-1]
    except ValueError:
        parts = rp.parts[:-1]
    return any(p.lower() in _EXCLUDED_SEGMENTS or p.lower().endswith("-backups") for p in parts)

shared_excluded_dirs = {
    Path("/").resolve(),
    Path(tempfile.gettempdir()).resolve(),
    Path.home().resolve(),
}
out_resolved = Path(out_file).resolve() if out_file else None
scan_dirs = []
for sub_name in ("verify", "evidence"):
    sub_d = project_root / sub_name
    if sub_d.is_dir() and sub_d.resolve() not in scan_dirs:
        scan_dirs.append(sub_d.resolve())
if out_resolved is not None and out_resolved.parent.is_dir():
    od = out_resolved.parent.resolve()
    in_project = (od != project_root) and (project_root in od.parents)
    named_report_dir = od.name in ("verify", "evidence")
    if od not in shared_excluded_dirs and (in_project or named_report_dir) and od not in scan_dirs:
        scan_dirs.append(od)


def _extract_report_pcb_name(robj):
    board_meta = robj.get("board_meta") if isinstance(robj.get("board_meta"), dict) else {}
    board_obj = robj.get("board") if isinstance(robj.get("board"), dict) else {}
    for cand in (
        robj.get("pcb_file"),
        robj.get("pcb"),
        board_meta.get("source_file"),
        board_meta.get("pcb_file"),
        board_obj.get("pcb"),
    ):
        if isinstance(cand, str) and cand.strip():
            return Path(cand.strip()).name
    return None


stale_reports = []
seen_report_files = set()
if current_pcb_sha:
    for sdir in scan_dirs:
        for jp in sorted(sdir.glob("*.json")):
            rp = jp.resolve()
            if _is_archived_path(rp) or rp in seen_report_files or (out_resolved is not None and rp == out_resolved):
                continue
            seen_report_files.add(rp)
            try:
                robj = json.loads(rp.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(robj, dict):
                continue
            rec_pcb_name = _extract_report_pcb_name(robj)
            if current_pcb_name and rec_pcb_name and rec_pcb_name != current_pcb_name:
                continue
            rec_sha = (
                robj.get("pcb_sha256")
                or (robj.get("hashes") or {}).get("pcb")
                or (robj.get("input_hashes") or {}).get("pcb_sha256")
                or (robj.get("board_meta") or {}).get("source_sha256")
            )
            if isinstance(rec_sha, str) and rec_sha.strip() and rec_sha.strip().lower() != current_pcb_sha.lower():
                try:
                    rel_lbl = str(rp.relative_to(project_root))
                except ValueError:
                    rel_lbl = str(rp)
                stale_reports.append({
                    "file": rel_lbl,
                    "recorded_pcb_sha256": rec_sha.strip(),
                    "current_pcb_sha256": current_pcb_sha,
                })

if stale_reports:
    summary_warnings.append({
        "code": "STALE_REPORT",
        "severity": "warning",
        "count": len(stale_reports),
        "detail": f"{len(stale_reports)} sibling report(s) reference an older .kicad_pcb SHA-256 and should be re-run.",
        "files": [s["file"] for s in stale_reports],
    })

if spec_relaxations_total > 0:
    summary_warnings.append({
        "code": "SPEC_RELAXATIONS_DETECTED",
        "severity": "warning",
        "total": spec_relaxations_total,
        "gates": [g["gate"] for g in relaxed_gates],
        "detail": f"{spec_relaxations_total} spec threshold relaxation(s) recorded across gates: {[g['gate'] for g in relaxed_gates]}.",
    })

# Audit verify/datasheet*/*.json, evidence/datasheet*/*.json, and evidence/*.facts.json for CANNOT_VERIFY notices
datasheet_cannot_verify_files = []
ds_candidates = []
for sdir in scan_dirs:
    for dd in sorted(sdir.glob("datasheet*")):
        if dd.is_dir():
            ds_candidates.extend(sorted(dd.glob("*.json")))
    ds_candidates.extend(sorted(sdir.glob("*.facts.json")))
seen_ds_files = set()
for jp in ds_candidates:
    rp = jp.resolve()
    if rp in seen_ds_files:
        continue
    seen_ds_files.add(rp)
    try:
        dobj = json.loads(rp.read_text(encoding="utf-8"))
    except Exception:
        continue
    if isinstance(dobj, dict) and str(dobj.get("status", "")).upper() == "CANNOT_VERIFY":
        try:
            rel_lbl = str(rp.relative_to(project_root))
        except ValueError:
            rel_lbl = str(rp)
        datasheet_cannot_verify_files.append(rel_lbl)

if datasheet_cannot_verify_files:
    summary_warnings.append({
        "code": "DATASHEET_CANNOT_VERIFY",
        "severity": "warning",
        "count": len(datasheet_cannot_verify_files),
        "files": datasheet_cannot_verify_files,
        "detail": f"{len(datasheet_cannot_verify_files)} datasheet extraction report(s) have status CANNOT_VERIFY.",
    })

# Prevent uncaught rc=1 (without TOOL_MISSING JSON status) from masking as TOOL_MISSING
final_rc = derived_rc
if raw_final_rc == 1 and not any_tool_missing:
    eff_raw = 4
else:
    eff_raw = raw_final_rc
if rank[eff_raw] > rank[final_rc]:
    final_rc = eff_raw

# Under --tier release, EVERY mandatory release gate must actually execute (no SKIPPED -> PASS!)
missing_release_stages = []
release_blockers = []
if tier == "release":
    required_release = ["sentinel_drc", "placement_dfm", "emc_si", "jlc_order", "fab_geometry", "check_weird"]
    if not board_only:
        required_release.append("schematic_erc")
    for req_name in required_release:
        st = str(stages.get(req_name, {}).get("status", ""))
        if st == "SKIPPED" or not st:
            missing_release_stages.append(req_name)
    if missing_release_stages and rank[4] > rank[final_rc]:
        final_rc = 4

drc_stage = stages.get("sentinel_drc", {})
oracle_verified = drc_stage.get("oracle_verified") is True
if tier == "release":
    if not oracle_verified:
        release_blockers.append("oracle_not_verified")
    if missing_release_stages:
        release_blockers.append(f"missing_release_stages:{','.join(missing_release_stages)}")
    if any_confirmations:
        release_blockers.append("external_confirmations_required")

release_ready = (
    tier == "release"
    and final_rc == 0
    and oracle_verified
    and not missing_release_stages
    and not any_confirmations
)

# Hard invariant for --tier release: exit 0 MUST guarantee release_ready == true!
if tier == "release" and final_rc == 0 and not release_ready:
    final_rc = 4

local_passed = final_rc in (0, 6)

report = {
    "status": status_map.get(final_rc, "VALIDATION_INCOMPLETE"),
    "exit_code": final_rc,
    "mode": drc_stage.get("mode", req_mode),
    "tier": tier,
    "local_checks_passed": local_passed,
    "oracle_verified": oracle_verified,
    "release_ready": release_ready,
    "release_blockers": release_blockers,
    "executed_gates": executed,
    "missing_release_stages": missing_release_stages,
    "pcb_sha256": current_pcb_sha,
    "sch_sha256": current_sch_sha,
    "stale_reports": stale_reports,
    "spec_relaxations_total": spec_relaxations_total,
    "relaxed_gates": relaxed_gates,
    "datasheet_cannot_verify_files": datasheet_cannot_verify_files,
    "warnings": summary_warnings,
    "project_dir": sys.argv[5],
    "pcb": sys.argv[6] or None,
    "schematic": sys.argv[7] or None,
    "stages": stages,
}
payload = json.dumps(report, indent=2)
if out_file:
    op = Path(out_file)
    op.parent.mkdir(parents=True, exist_ok=True)
    op.write_text(payload + "\n", encoding="utf-8")
print(payload)
sys.exit(final_rc)
PYEOF
AGG_RC=$?

if [[ "$CLAUDE_HOOK" -eq 1 && "$AGG_RC" -ne 0 ]]; then
  echo "PCB verification gate FAILED (semantic exit=$AGG_RC). Fix violations/tampering/incomplete checks before stopping." >&2
  exit 2
fi

exit "$AGG_RC"

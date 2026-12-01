#!/usr/bin/env bash
# Diagnostic checker for the headless PCB toolchain used by pcb-agent-skills.

set -uo pipefail
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"

check_bin() {
  local label="$1"
  local bin="$2"
  local required="$3"
  local path
  path="$(command -v "$bin" 2>/dev/null || true)"
  if [[ -n "$path" ]]; then
    printf "  [OK]       %-22s -> %s\n" "$label" "$path"
  elif [[ "$required" == "required" ]]; then
    printf "  [MISSING!] %-22s (REQUIRED)\n" "$label"
    MISSING_REQ=$((MISSING_REQ + 1))
  else
    printf "  [optional] %-22s (not installed)\n" "$label"
  fi
}

MISSING_REQ=0

echo "=== Core Verification & Grounding Tools ==="
check_bin "kicad10-cli / kicad-cli" "kicad-cli" "required"
check_bin "pcb-python (solver env)" "pcb-python" "required"
check_bin "ngspice" "ngspice" "required"
check_bin "pdftotext" "pdftotext" "required"
check_bin "jq" "jq" "optional"

echo "=== Floorplan, Routing & Analysis Tools ==="
check_bin "kce" "kce" "optional"
check_bin "kicad-happy" "kicad-happy" "optional"
check_bin "pcb-inspector" "pcb-inspector" "optional"
check_bin "kicadiff" "kicadiff" "optional"
check_bin "lineforge" "lineforge" "optional"
check_bin "tracemaker" "tracemaker" "optional"
check_bin "tracemaker-place" "tracemaker-place" "optional"
check_bin "krt-route" "krt-route" "optional"
check_bin "krt-place" "krt-place" "optional"
check_bin "freerouting-cli" "freerouting-cli" "optional"
check_bin "gmsh" "gmsh" "optional"
check_bin "pcb-thermal" "pcb-thermal" "optional"

echo "=== Python Solver Packages ==="
PY_BIN="$(command -v pcb-python 2>/dev/null || command -v python3)"
"$PY_BIN" - <<'PYEOF'
for mod in ("ortools", "scipy", "numpy", "yaml", "shapely"):
    try:
        m = __import__(mod)
        ver = getattr(m, "__version__", "ok")
        print(f"  [OK]       {mod:22s} -> {ver}")
    except ImportError:
        print(f"  [missing]  {mod:22s}")
PYEOF

echo ""
if [[ "$MISSING_REQ" -gt 0 ]]; then
  echo "Toolchain check finished with $MISSING_REQ required tool(s) missing."
  exit 1
fi
echo "Toolchain check: ALL REQUIRED TOOLS PRESENT."
exit 0

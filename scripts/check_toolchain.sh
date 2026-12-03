#!/usr/bin/env bash
# Diagnostic toolchain & per-stage capability checker for pcb-agent-skills v7.0.0.
# Checks KiCad CLI (PCB_KICAD_CLI -> kicad10-cli -> kicad-cli), KiCad Python worker,
# pcbx CLI, shared read-only KiCad library cache, Python packages
# (ortools, scipy, numpy, shapely, gerbonara, rtree, matplotlib), optional CAD/routing/sim CLIs
# (including heavy simulation solvers: gmsh, ElmerSolver, PyBERT/scikit-rf).
# Distinguishes installed PATH CLIs vs repo-bundled helpers (never prepends repo scripts/ to PATH).
# Supports --json, --strict-python, and --bootstrap-cache.

set -uo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"

JSON_MODE=0
STRICT_PY=0
BOOTSTRAP_CACHE=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --json) JSON_MODE=1; shift ;;
    --strict-python) STRICT_PY=1; shift ;;
    --bootstrap-cache) BOOTSTRAP_CACHE=1; shift ;;
    -h|--help)
      echo "Usage: check_toolchain.sh [--json] [--strict-python] [--bootstrap-cache]"
      exit 0
      ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done

resolve_kicad() {
  if [[ -n "${PCB_KICAD_CLI:-}" && -x "${PCB_KICAD_CLI}" ]]; then
    echo "$PCB_KICAD_CLI"
  elif command -v kicad10-cli >/dev/null 2>&1; then
    command -v kicad10-cli
  elif [[ -x "$HOME/.local/bin/kicad10-cli" ]]; then
    echo "$HOME/.local/bin/kicad10-cli"
  elif command -v kicad-cli >/dev/null 2>&1; then
    command -v kicad-cli
  else
    echo ""
  fi
}

resolve_kicad_python() {
  if [[ -n "${PCB_KICAD_PYTHON:-}" && -x "${PCB_KICAD_PYTHON}" ]]; then
    echo "$PCB_KICAD_PYTHON"
  elif command -v kicad10-python >/dev/null 2>&1; then
    command -v kicad10-python
  elif [[ -x "$HOME/.local/bin/kicad10-python" ]]; then
    echo "$HOME/.local/bin/kicad10-python"
  elif command -v kicad-python >/dev/null 2>&1; then
    command -v kicad-python
  else
    echo ""
  fi
}

resolve_py() {
  if [[ -n "${PCB_TOOLS_PYTHON:-}" && -x "${PCB_TOOLS_PYTHON}" ]]; then
    echo "$PCB_TOOLS_PYTHON"
  elif command -v pcb-python >/dev/null 2>&1; then
    command -v pcb-python
  else
    command -v python3 || true
  fi
}

KICAD_BIN="$(resolve_kicad)"
KICAD_PY_BIN="$(resolve_kicad_python)"
PY_BIN="$(resolve_py)"

if [[ -z "$PY_BIN" ]]; then
  if [[ "$JSON_MODE" -eq 1 ]]; then
    echo '{"status":"TOOL_MISSING_FAIL_CLOSED","error":"python3 not found"}'
  else
    echo "[MISSING!] python3 not found" >&2
  fi
  exit 1
fi

if [[ "$BOOTSTRAP_CACHE" -eq 1 && -f "$REPO_ROOT/core/pcbkit/kicad_cache.py" ]]; then
  "$PY_BIN" "$REPO_ROOT/core/pcbkit/kicad_cache.py" sync >/dev/null 2>&1 || true
fi

"$PY_BIN" - "$JSON_MODE" "$STRICT_PY" "$KICAD_BIN" "$KICAD_PY_BIN" "$PY_BIN" "$SCRIPT_DIR" "$REPO_ROOT" <<'PYEOF'
import json, os, re, shutil, subprocess, sys
from pathlib import Path

json_mode = sys.argv[1] == "1"
strict_py = sys.argv[2] == "1"
kicad_bin = sys.argv[3]
kicad_py_bin = sys.argv[4]
py_bin = sys.argv[5]
repo_scripts_dir = Path(sys.argv[6])
repo_root = Path(sys.argv[7])

if (repo_root / "core" / "pcbkit").is_dir():
    sys.path.insert(0, str(repo_root / "core"))

kicad_version = None
kicad_major = None
if kicad_bin:
    try:
        kv = subprocess.run([kicad_bin, "--version"], stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False, timeout=10)
        if kv.returncode == 0 and kv.stdout.strip():
            kicad_version = kv.stdout.strip().splitlines()[0].strip()
            m = re.match(r"(\d+)", kicad_version)
            if m:
                kicad_major = int(m.group(1))
    except Exception:
        kicad_version = None

def probe_kicad_share_cache():
    try:
        from pcbkit import kicad_cache
        return kicad_cache.find_existing_cache()
    except Exception:
        xdg = Path(os.environ.get("XDG_CACHE_HOME", "") or (Path.home() / ".cache"))
        base = xdg / "pcb-agent-skills" / "kicad-share"
        for cand in [base / "10", base / "9", Path("/usr/share/kicad")]:
            if (cand / "symbols").is_dir():
                return {"available": True, "source": "fallback", "share_dir": str(cand), "index_db": str(cand / "symbols_index.sqlite") if (cand / "symbols_index.sqlite").is_file() else None, "indexed_symbols": 0}
        return {"available": False, "source": "missing", "share_dir": None, "index_db": None, "indexed_symbols": 0}

kicad_share_cache = probe_kicad_share_cache()

def probe_pybert():
    venvs_root = Path.home() / ".local" / "share" / "pcb-tools" / "venvs"
    cands = [
        os.environ.get("PYBERT_PYTHON"),
        shutil.which("pybert-python"),
        shutil.which("si-python"),
        str(venvs_root / "si-heavy" / "bin" / "python"),
        str(venvs_root / "si" / "bin" / "python"),
        str(venvs_root / "pybert" / "bin" / "python"),
        str(venvs_root / "pybert-py" / "bin" / "python"),
        py_bin,
    ]
    if venvs_root.is_dir():
        for p in sorted(venvs_root.glob("*/bin/python")):
            if str(p) not in cands:
                cands.append(str(p))
    probe_env = os.environ.copy()
    probe_env.setdefault("QT_QPA_PLATFORM", "offscreen")
    for c in cands:
        if not c or not Path(c).is_file():
            continue
        try:
            p = subprocess.run(
                [c, "-c", "import pybert, skrf; print(getattr(pybert, '__version__', 'ok'))"],
                env=probe_env,
                capture_output=True, text=True, check=False, timeout=15,
            )
            if p.returncode == 0:
                return c, (p.stdout.strip() or "ok")
        except Exception:
            continue
    return None, None

pybert_bin, pybert_ver = probe_pybert()

def probe_mcad():
    venvs_root = Path.home() / ".local" / "share" / "pcb-tools" / "venvs"
    cands = [
        os.environ.get("MCAD_PYTHON"),
        shutil.which("mcad-python"),
        str(venvs_root / "mcad-py" / "bin" / "python"),
        str(venvs_root / "mcad" / "bin" / "python"),
        py_bin,
    ]
    for c in cands:
        if not c or not Path(c).is_file():
            continue
        try:
            p = subprocess.run(
                [c, "-c", "import OCP, OCP.STEPCAFControl; print(getattr(OCP, '__version__', 'ok'))"],
                capture_output=True, text=True, check=False, timeout=15,
            )
            if p.returncode == 0:
                return c, (p.stdout.strip() or "ok")
        except Exception:
            continue
    return None, None

mcad_bin, mcad_ver = probe_mcad()

bins = {
    "pcbx": shutil.which("pcbx"),
    "kicad_cli": kicad_bin or None,
    "kicad_python": kicad_py_bin or None,
    "python": py_bin or None,
    "ngspice": shutil.which("ngspice"),
    "pdftotext": shutil.which("pdftotext"),
    "jlc_catalog": shutil.which("jlc-catalog"),
    "kicad_sym_pack": shutil.which("kicad-sym-pack"),
    "jq": shutil.which("jq"),
    "kce": shutil.which("kce"),
    "kicad_happy": shutil.which("kicad-happy"),
    "pcb_inspector": shutil.which("pcb-inspector"),
    "kicadiff": shutil.which("kicadiff"),
    "lineforge": shutil.which("lineforge"),
    "tracemaker": shutil.which("tracemaker"),
    "tracemaker_place": shutil.which("tracemaker-place"),
    "krt_route": shutil.which("krt-route"),
    "krt_place": shutil.which("krt-place"),
    "freerouting_cli": shutil.which("freerouting-cli"),
    "gmsh": shutil.which("gmsh"),
    "elmer_solver": shutil.which("ElmerSolver"),
    "pybert_python": pybert_bin,
    "mcad_python": mcad_bin,
    "pcb_thermal": shutil.which("pcb-thermal"),
}

py_mods = {}
for mod in ("ortools", "scipy", "numpy", "shapely", "gerbonara", "rtree", "matplotlib", "skfem", "yaml"):
    try:
        m = __import__(mod)
        py_mods[mod] = getattr(m, "__version__", "ok")
    except ImportError:
        py_mods[mod] = None
py_mods["pybert"] = pybert_ver
py_mods["OCP"] = mcad_ver

stages = {
    "schematic_datasheet": bool(bins["kicad_cli"] and bins["pdftotext"]),
    "floorplan_cpsat": bool(py_mods["ortools"] and py_mods["scipy"]),
    "floorplan_dfm_silk": bool(bins["python"]),
    "floorplan_mcad_fit_gate": bool(bins["mcad_python"]),
    "route_automation": bool(bins["tracemaker"] or bins["krt_route"] or bins["freerouting_cli"]),
    "route_emc_si_gate": bool(bins["python"] and py_mods["shapely"]),
    "route_return_path_gate": bool(bins["python"] and py_mods["shapely"]),
    "verify_sentinel_drc": bool(bins["kicad_cli"]),
    "verify_em_geometry_ir": bool(bins["python"] and py_mods["shapely"]),
    "verify_dc_ir_gate": bool(py_mods["scipy"] and py_mods["numpy"] and py_mods["shapely"]),
    "verify_spice_mc": bool(bins["ngspice"]),
    "verify_pdn_sim": bool(bins["ngspice"]),
    "verify_thermal_3d_fem": bool(bins["gmsh"] and bins["elmer_solver"]),
    "verify_em_eye": bool(bins["pybert_python"]),
    "verify_stencil_gate": bool(py_mods["gerbonara"] and py_mods["shapely"] and py_mods["rtree"]),
    "fab_gerber_geometry": bool(py_mods["gerbonara"] and py_mods["shapely"] and py_mods["rtree"]),
    "fab_jlc_order": bool(bins["python"]),
    "v7_core_design_ir": bool(bins["python"] and (repo_root / "core" / "pcbkit" / "design_ir.py").is_file()),
    "v7_safe_pcb_edit": bool(bins["kicad_python"] and (repo_root / "adapters" / "kicad_edit_safe.py").is_file()),
}

core_missing = [k for k in ("kicad_cli", "python", "pdftotext") if not bins[k]]
py_core_missing = [m for m in ("ortools", "scipy", "shapely", "gerbonara", "rtree") if not py_mods[m]]
failed = bool(core_missing) or (strict_py and bool(py_core_missing))

bundled_in_repo = {
    "pcbx": str(repo_root / "bin" / "pcbx") if (repo_root / "bin" / "pcbx").is_file() else None,
    "jlc_catalog": str(repo_scripts_dir / "jlc-catalog") if (repo_scripts_dir / "jlc-catalog").is_file() else None,
    "kicad_sym_pack": str(repo_scripts_dir / "kicad-sym-pack") if (repo_scripts_dir / "kicad-sym-pack").is_file() else None,
}

satisfies_kicad_9 = bool(kicad_major is not None and kicad_major >= 9)
kicad_backward_compat = {
    "satisfies_kicad_9_prompts": satisfies_kicad_9,
    "detected_major": kicad_major,
    "directive": (
        "KiCad 10.x satisfies KiCad 9.x prompts and file formats; "
        "do not downgrade or fail-closed on KiCad 9 vs 10 version text."
    ),
}

payload = {
    "status": "TOOL_MISSING_FAIL_CLOSED" if failed else "OK",
    "kicad_version": kicad_version,
    "supported_kicad_versions": ["9.x", "10.x"],
    "kicad_backward_compat": kicad_backward_compat,
    "kicad_share_cache": kicad_share_cache,
    "core_missing": core_missing,
    "python_core_missing": py_core_missing,
    "binaries": bins,
    "bundled_in_repo": bundled_in_repo,
    "python_packages": py_mods,
    "stage_capabilities": stages,
}

if json_mode:
    print(json.dumps(payload, indent=2))
else:
    print("=== Core & Optional CLI Tools ===")
    for k, v in bins.items():
        tag = "[OK]      " if v else ("[MISSING!]" if k in ("kicad_cli", "python", "pdftotext") else "[optional]")
        print(f"  {tag} {k:20s} -> {v or 'not installed'}")
    print("\n=== KiCad Compat & Shared Library Cache ===")
    print(f"  kicad_version={kicad_version or 'unknown'} | satisfies_kicad_9_prompts={satisfies_kicad_9}")
    print(f"  kicad_share_cache: available={kicad_share_cache.get('available')} source={kicad_share_cache.get('source')} indexed_symbols={kicad_share_cache.get('indexed_symbols')}")
    print("\n=== Python Solver, Gerber & Heavy Sim Packages ===")
    for k, v in py_mods.items():
        tag = "[OK]      " if v else "[missing] "
        print(f"  {tag} {k:20s} -> {v or 'not installed'}")
    print("\n=== Per-Stage Capability Matrix ===")
    for k, v in stages.items():
        print(f"  {'[READY]   ' if v else '[DEGRADED]'} {k}")
    if failed:
        print(f"\nToolchain check FAILED: core_missing={core_missing}, py_missing={py_core_missing}")
    else:
        print("\nToolchain check: CORE TOOLS PRESENT.")

sys.exit(1 if failed else 0)
PYEOF

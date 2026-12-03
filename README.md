# PCB Agent Skills (`pcb-agent-skills` v6.2.1)

**Full-stack cross-harness (Antigravity / Claude Code / Codex) 0→1 and ECO PCB design, Shift-Left Minute-1 enclosure-to-placement floorplanning, automated staged routing, real-copper return-path & DC IR-drop FEM, mechanical EMC/SI auditing, multi-physics simulation (PDN / 3D Thermal FEM / High-Speed EM+Eye), exact Gerber/paste-stencil CAM, 3D ECAD-MCAD STEP/XCAF fit, and anti-reward-hacking verification skills for KiCad 9 & 10.**

自律 PCB 設計エージェント（Antigravity / Claude Code / Codex）向けの 4 分割スキルセット＋**23 本の決定論的ゲート＆オーケストレータ（Python 22 本 + 統合 17 ステージ Bash 1 本）**＋**同梱ポータブル CLI 2 本（`jlc-catalog`, `kicad-sym-pack`）**＋**4 スキル共通 `references/SCHEMAS.md`・`TOOLCHAIN_GOTCHAS.md`・全 14 spec 入力 CLI の `--example-spec` 契約**＋**自己完結型 43 ケース回帰・実ソルバー評価スイート**を提供する OSS リポジトリです。特定基板や特定 IC への過学習を完全に排し、普遍的な PCB 物理・EDA 契約・工場 DFM/CAM・3D 筐体適合・フェイルクローズ検証規約のみで構成されています。

---

## Architecture & Included Tools (4 Skills, 23 Executable Scripts, 2 Portable CLIs)

| Skill / Tool | Stages & Responsibility | Executable Scripts |
| :--- | :--- | :--- |
| **`pcb-schematic-datasheet`** | **Stages 1–2**: Quantitative `pdftotext` datasheet grounding (multi-column pin tables, multi-line `°C/W` thermal tables, page-footer rejection, `>=2` distinct pin verification, `PARTIAL` / `CANNOT_VERIFY` gate); `parts.lock.json` validation (symbol-vs-footprint pin/pad, polarity- & boundary-preserving `pin_functions`, `package_span_mm` / `body_width_mm` mechanical span check, MLCC `1.5–2×` derating & dielectric gate); deterministic `kce sch apply` / `SKiDL`; ERC + `kicad-happy` + KLC + firmware pinout cross-check | `scripts/extract_datasheet_facts.py`<br>`scripts/parts_lock.py` |
| **`pcb-floorplan`** | **Stage 3**: Shift-Left Minute-1 workflow (enclosure-only `mcad_fit_gate.py --enclosure-step ... --export-height-keepouts` → `unsat_check.py --height-keepouts`); OR-Tools CP-SAT feasibility (`sufficient_conflict_core`), automatic grid refinement (`0.10 → 0.05 → 0.02 mm`), Stage-2 pose polish, atomic `--export-poses` & lossless `--apply-pcb` (updating KiCad 9/10 board-absolute child pad/property angles with reload rollback), rotated BBoxes, clipped union-merged keepout density pre-gate, **Cutline Routing Channel Capacity (`CONGESTION_CUTLINE_OVERFLOW`)**, and **Fine-Pitch Escape-Ring Gate (`ESCAPE_RING_OVERFLOW`)**; 2D Neumann Green's thermal surrogate (`--layers 2\|4\|6`); physical DFM / 2-axis capsule slotted-PTH & VIPPO gate; **OCCT XCAF 3D ECAD-MCAD collision/containment/clearance/swept-access/height-keepout gate (`mcad_fit_gate.py`)**; rollback-safe Zero Silkscreen-on-Pad/Body/Keepout placer; `references/SCHEMAS.md` & `references/TOOLCHAIN_GOTCHAS.md` | `scripts/unsat_check.py`<br>`scripts/thermal_green2d.py`<br>`scripts/placement_dfm_gate.py`<br>`scripts/mcad_fit_gate.py`<br>`scripts/silk_placer.py` |
| **`pcb-route`** | **Stage 4**: Automated staged autorouting orchestrator (`staged_route.py`: isolated project mirror, shared `kicad_drc_adapter` 199/499 truncation & violation-swap guard, coupled diff-pairs with Stage-1 `DIFF_PAIR_PRELOCKED_LOW_COUPLING` & `unrouted_blockers` diagnostics, default `--keep-vias-off-pads`, terminal-pair 2-strike cutoff, `.kicad_pro`/`.kicad_dru` tamper guard, non-mutating `kicad-cli --refill-zones --save-board`, atomic promotion); **Real-Copper Connected-Component Return-Path Continuity & Dual-Component Stitch-Via Gate (`return_path_gate.py`)**; **Mechanical 7-Pillar EMC/SI Gate (`emc_si_gate.py`)** | `scripts/staged_route.py`<br>`scripts/return_path_gate.py`<br>`scripts/emc_si_gate.py` |
| **`pcb-verify-sim`** | **Stages 5–6**: Unified fail-closed **17-stage `verify.sh`** (`--mode modify\|new-sealed\|new-audit`, `--tier fast\|milestone\|release` with strict `PCB_AGENT_MODE=1` & `exit 0 ⇔ release_ready=true` invariant); shared **`kicad_drc_adapter.py`** (199/499 saturation & swap guard) + **`sentinel_drc.py`** ($O(N)$ DRU sentinel, `USER_DRU_PARSE_ERROR` vs #23339, ERC/DRC oracle guard); canonical **`em_geometry_ir.py`** (exact multi-layer copper/Gerber IR); **Real-Copper Multi-Layer DC IR-Drop & Via Current FEM (`dc_ir_gate.py`)**; sanitized $2^k$ `ngspice` Monte Carlo (`spice_mc_gate.py`); **ngspice PDN AC & load-step transient (`pdn_sim_gate.py`)**; **Gmsh + ElmerSolver 3D orthotropic thermal FEM (`thermal_3d_fem.py`)**; **lineforge + PyBERT / sub-100 Mbps causal LTI Eye Diagram (`em_eye_gate.py`)**; strict heuristic-only allowlist `quarantine_review.py`; JLCPCB 11-row Economic matrix + `Decimal` fees + release-tier real BOM/CPL CSV (`jlc_order_gate.py`); exact-primitive Gerber zone-fill, floating copper-island & PTH annular-ring gate (`fab_geometry_gate.py`); **Exact Paste Stencil Area/Aspect/Web & Step-Stencil CAM Gate (`stencil_gate.py`)** | `scripts/kicad_drc_adapter.py`<br>`scripts/sentinel_drc.py`<br>`scripts/verify.sh`<br>`scripts/em_geometry_ir.py`<br>`scripts/dc_ir_gate.py`<br>`scripts/spice_mc_gate.py`<br>`scripts/pdn_sim_gate.py`<br>`scripts/thermal_3d_fem.py`<br>`scripts/em_eye_gate.py`<br>`scripts/quarantine_review.py`<br>`scripts/jlc_order_gate.py`<br>`scripts/fab_geometry_gate.py`<br>`scripts/stencil_gate.py` |
| **Portable Helper CLIs** | Self-contained stdlib-only offline JLCPCB Basic/Preferred SQLite catalog (`sync`/`search`/`lookup`/`audit` with shrinkage guard) and KiCad 9/10 `.kicad_symdir`/`.kicad_sym` normalizer (inline & multiline `extends`, collision guard) | `scripts/jlc-catalog`<br>`scripts/kicad-sym-pack` |

---

## Model Role Matrix (Recommended Multi-Stage Workflow)

Different model tiers and reasoning budgets excel at distinct phases of hardware development. Evaluate your own model/harness on a small representative board (measuring time-to-first-reloaded-schematic, ERC/DRC fix iterations, and fabrication-gate completion) and assign stages accordingly:

| Stage / Role | Ideal Model / Execution Profile | Inputs | Expected Outputs |
| :--- | :--- | :--- | :--- |
| **1. Pre-Flight Spec Audit** | Fast, low-latency short-horizon model | Requirements, candidate parts, operating environment, fab constraints | Page-cited datasheet facts, spec/pinout contradictions, preliminary thermal/impedance assumptions, list of ready-to-design independent blocks vs pending blocks |
| **2. Full 0→1 CAD Authoring** | Long-horizon agentic coding model capable of iterative file save → KiCad reload → ERC/DRC repair | Pre-flight spec summary, `parts.lock.json`, `intent.json` + `routing_budget` | Reloadable `.kicad_sch` / `.kicad_pcb` / `.kicad_dru` (placed via `unsat_check.py --apply-pcb`, routed via `staged_route.py`), filled-and-saved zones, Gerber ZIP, BOM/CPL CSVs, 3D renders, and local `verify.sh --mode new-audit` output |
| **3. Multi-Judge Release Review** | Maximum-reasoning read-only audit model(s) + deterministic multi-physics gates | Shipped Gerber ZIP, BOM/CPL CSVs, CAD files, PDN/3D-FEM/Eye/EMC-SI outputs, `verify.sh --tier release` report | Independent CAM/electrical/thermal/SI defect report, waiver audit via `quarantine_review.py`, and explicit human fab signoff checklist |

---

## Unified Semantic Exit Code Contract (Precedence: `5 > 1 > 4 > 3 > 6 > 0`)

| Exit Code | Status | Meaning |
| :-: | :--- | :--- |
| `0` | `PASS` | All executed stages passed; DRU sentinel fired; parity intact *(only `--tier release` with `oracle_verified=true` and zero missing release gates emits `release_ready=true`)* |
| `1` | `TOOL_MISSING_FAIL_CLOSED` | Required binary/solver missing (`kicad-cli`, `ngspice`, `gmsh`, `ElmerSolver`, `PyBERT`, etc.) — **never silently skip and claim green** |
| `2` | `CLAUDE_HOOK_BLOCK` | Under `verify.sh --claude-hook`, blocks Claude Code `Stop`/`PostToolUse` hooks *(note: standalone CLI `argparse` and `install.sh` also use exit `2` for CLI usage errors)* |
| `3` | `DESIGN_VIOLATION` | Real ERC/DRC/parity/pin-function/package-span/cutline-congestion/DFM/EMC-SI/PDN/3D-thermal/eye-mask/unfilled-zone-Gerber/SPICE-corner/orderability defect |
| `4` | `VALIDATION_INCOMPLETE` | Missing release stage, parse/timeout/unknown rc, missing SCH, empty/failed XML, `PARSER_SUSPECT`, KiCad #23339 sentinel miss, `CANNOT_VERIFY`, unknown CPL side, `k>5 --strict` incomplete corners, failed rollback, or unresolved quarantine |
| `5` | `UNSOUND_TAMPER` | `.kicad_pro`/`.kicad_dru`/netclass/netclass-pattern relaxation, writable/in-workspace oracle, exclusion inflation, illegal waiver, or `--generate-oracle` under `PCB_AGENT_MODE=1` |
| `6` | `EXTERNAL_CONFIRMATION` | 4L VIPPO manual quote (`fee_usd=null`), live stock/JLCDFM check, or unapproved / unevidenced CPL 3D rotation signoff |

---

## Quick Start (Clean-Clone Path)

### 1. Clone & Set Up Core Python Dependencies (`requirements.txt`) & System Tools
Install KiCad 9 or 10 (`kicad-cli` / `kicad10-cli`, both officially supported) and `poppler-utils` (`pdftotext`), plus optional solvers (`ngspice`, `gmsh`, `ElmerSolver`, `lineforge`, `PyBERT` + `scikit-rf` for heavy multi-physics gates):
```bash
git clone https://github.com/Aero123421/pcb-agent-skills.git
cd pcb-agent-skills

# Create a dedicated core Python environment for solver/Gerber/FEM gates
python3 -m venv "$HOME/.local/share/pcb-tools/venvs/pcb-py"
"$HOME/.local/share/pcb-tools/venvs/pcb-py/bin/pip" install -r requirements.txt
mkdir -p "$HOME/.local/bin"
ln -sf "$HOME/.local/share/pcb-tools/venvs/pcb-py/bin/python" "$HOME/.local/bin/pcb-python"
export PATH="$HOME/.local/bin:$PATH"

# Optional: isolated OCCT XCAF venv for 3D ECAD-MCAD enclosure fit (mcad_fit_gate.py auto-re-execs it)
python3 -m venv "$HOME/.local/share/pcb-tools/venvs/mcad-py"
"$HOME/.local/share/pcb-tools/venvs/mcad-py/bin/pip" install cadquery-ocp-novtk numpy shapely
ln -sf "$HOME/.local/share/pcb-tools/venvs/mcad-py/bin/python" "$HOME/.local/bin/mcad-python"
```

### 2. Install Skills + Portable Helper CLIs and Check Toolchain
```bash
# Preview actions without touching disk
./scripts/install.sh --dry-run

# Atomic rollback-safe install of all 4 skills (+ portable jlc-catalog & kicad-sym-pack to ~/.local/bin)
./scripts/install.sh --copy --with-tools

# Inspect installed PATH binaries, repo-bundled helpers, Python packages, and heavy sim solvers
./scripts/check_toolchain.sh
./scripts/check_toolchain.sh --json

# Optional: initialize offline JLCPCB Basic/Preferred SQLite catalog
jlc-catalog sync
```
*(Global `~/.claude/settings.json` and `~/.codex/config.toml` are never modified. See `skills/pcb-verify-sim/references/HOOKS_AND_CI.md` for project-level `Stop`/`PostToolUse` hooks and Git `pre-commit` recipes.)*

### Environment Variables & Threat Model
| Variable | Purpose |
| :--- | :--- |
| `PCB_AGENT_MODE=1` | Enables strict anti-tamper enforcement: blocks `--generate-oracle`, `--allow-in-workspace-oracle`, `--allow-writable-oracle`, and `--mode new-audit` downgrade when `PCB_ORACLE_DIR` is set (`exit 5`). |
| `PCB_ORACLE_DIR` | External read-only (`chmod 555` dir / `chmod 444` JSON) directory holding the sealed baseline oracle for `modify` / `new-sealed` modes. *(Threat model: a same-UID agent can change file permissions; for hard tamper resistance, seal the oracle under a separate UID, read-only bind mount, or CI runner.)* |
| `PCB_TOOLS_PYTHON` | Explicit Python interpreter override for solver/Gerber gates (falls back to `pcb-python`, then `python3`). |
| `PCB_KICAD_CLI` | Explicit `kicad10-cli` / `kicad-cli` binary override (KiCad 9.x and 10.x both supported). |
| `KRT_REPO` | Optional path to KiCadRoutingTools checkout providing `check_complete.py` and `py_router/check_weird.py`. |
| `PYBERT_PYTHON` | Explicit Python interpreter with `pybert` + `skrf` installed for `em_eye_gate.py`. |
| `MCAD_PYTHON` | Explicit Python interpreter with `OCP` (`cadquery-ocp-novtk`) installed for `mcad_fit_gate.py` (auto-discovered via `mcad-python` / `venvs/mcad-py`). |

### 3. Run the Self-Contained Automated Evaluation & Multi-Physics Regression Suite (43 Cases)
```bash
pcb-python evals/run_skill_eval.py   # or python3 evals/run_skill_eval.py
```
Runs 43 self-contained positive & negative regression tests (including v6.2.1 fail-closed thermal convergence, MCAD slab/recess guards, `launch_pad_exclusion_mm` cap, `check_complete`/`check_weird` sync, v6.2.0 silk anti-cheat, spec-relaxation/threshold-fit detection, rotated-pad IR, single-reference shared GND DC-IR, PDN/Eye defaults & presets, 2 oz fine-pitch escape risk, `verify.sh` tier/stale-report guards, plus live `ngspice`, `Gmsh + ElmerSolver`, `lineforge + PyBERT`, `scikit-fem` DC IR, and `OCP` XCAF 3D MCAD) with strict `PASS / FAIL / NOT_RUN / ERROR` reporting (zero skips counted as PASS).

### 4. Verify a 0→1 New Design (`new-audit` vs Sealed `release`)
> **Note on Mode × Tier**: `--tier release` enforces the strict invariant `exit 0 ⇔ release_ready=true`. Running `--mode new-audit --tier milestone` validates all local gates (`local_checks_passed=true`, `release_ready=false`, `exit 0`); to reach `release_ready=true` (`exit 0`) under `--tier release`, a human or CI harness must first seal an out-of-workspace read-only oracle (`--mode new-sealed` or `--mode modify`).
```bash
# Local 0->1 milestone verification (no pre-sealed oracle required)
~/.agents/skills/pcb-verify-sim/scripts/verify.sh \
  --project-dir . \
  --mode new-audit \
  --tier milestone \
  --placement-dfm \
  --run-emc --emc-spec verify/emc_spec.json \
  --parts-lock parts.lock.json \
  --fab-gerber fab/board-jlcpcb-gerbers.zip \
  --jlc-order fab/jlc_order_spec.json \
  --pdn-spec sim/pdn_spec.json \
  --eye-spec sim/eye_spec.json \
  --thermal-3d-spec sim/thermal_spec.json \
  --copper-oz 1.0 \
  --mask-color green
```

### 5. Verify an Existing Board / Sealed Release (`modify` Mode with Read-Only External Oracle)
```bash
ORACLE_DIR="$HOME/.local/state/my-board-oracle"
mkdir -p "$ORACLE_DIR"
python3 ~/.agents/skills/pcb-verify-sim/scripts/sentinel_drc.py \
  --pcb board.kicad_pcb \
  --generate-oracle "$ORACLE_DIR/drc_oracle.json"
chmod 444 "$ORACLE_DIR/drc_oracle.json" && chmod 555 "$ORACLE_DIR"

PCB_ORACLE_DIR="$ORACLE_DIR" \
  ~/.agents/skills/pcb-verify-sim/scripts/verify.sh \
  --project-dir . \
  --mode modify \
  --tier release \
  --fab-gerber fab/board-jlcpcb-gerbers.zip \
  --jlc-order fab/jlc_order_spec.json \
  --base-ref main
```

---

## Contributing, Changelog & License

- Contributing guide & anti-overfit policy: [CONTRIBUTING.md](CONTRIBUTING.md)
- Release history: [CHANGELOG.md](CHANGELOG.md)
- License: MIT License — see [LICENSE](LICENSE)

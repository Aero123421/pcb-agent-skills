# PCB Agent Skills (`pcb-agent-skills`)

[![Version](https://img.shields.io/badge/version-v7.0.2-blue.svg)](CHANGELOG.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![KiCad](https://img.shields.io/badge/KiCad-9%20%26%2010-314CB0.svg)](https://www.kicad.org/)
[![Evals](https://img.shields.io/badge/evals-72%2F72%20PASS-brightgreen.svg)](evals/run_skill_eval.py)
[![P0 Suite](https://img.shields.io/badge/P0%20injection-25%2F25%20TP%20%7C%200%20FP-brightgreen.svg)](evals/run_p0_injection_suite.py)
[![Skill Footprint](https://img.shields.io/badge/SKILL.md-11.8%20KB%20total-informational.svg)](skills/)

**Production-grade, fail-closed KiCad 9 & 10 PCB design, placement, routing, multi-physics verification, and host-sealed release signoff skills for autonomous coding agents (Antigravity, Claude Code, Codex, Cursor).**

自律 AI エージェント向けの **KiCad 9 / 10 フルスタック PCB 設計・検証スキル集**（MIT ライセンス）です。統一 CLI **`pcbx`** と純標準ライブラリ MIT コア **`core/pcbkit`** を中核に、**3 段階部品配置エンジン**、**6 アルゴリズム配線＆銅箔修復スイート**、**大域 CP-SAT シルク配置**、**CAD 直結マルチフィジックス 12 段並列キャッシュ検証**、**別 UID ホスト封印監査 (`host/pcbx-release-audit`)**、**合計 11.8 KB の軽量 `SKILL.md`（4 本）**、および **72 ケース回帰スイート＋25 クラス P0 欠陥注入スイート** を備えています。

---

## End-to-End Architecture

```mermaid
flowchart LR
    A["1. Schematic & Datasheet<br/>fetch-datasheet / attest / parts.lock<br/>Design IR + design.intent.json"] --> B["2. 3-Stage Placement<br/>STEP Keepouts → Laplacian<br/>→ CP-SAT + CEGAR → LNS"]
    B --> C["3. 6-Algo Routing & Repair<br/>BoardTransaction / Diff Chains<br/>Fanout / Clean / Stitch / Via-Bank"]
    C --> D["4. Global Silkscreen<br/>CP-SAT + Ambiguity J(p)<br/>KiCad 10 unlocked + Via Avoidance"]
    D --> E["5. 12-Stage Cached Verify<br/>ERC / DRC / Parity / MCAD / SPICE<br/>DC-IR / PDN / Thermal / EMC / Fab"]
    E --> F["6. Host Release Audit<br/>Separate-UID / RO Snapshot<br/>HMAC Sealed Attestation"]
```

---

## What Is `pcbx`?

`pcbx` ([bin/pcbx](bin/pcbx)) is this repository's **pure-MIT unified CLI frontend**—so agents never have to guess deep script paths, inconsistent flags, or mixed exit codes:

- **One entrypoint** for every design stage: `pcbx doctor`, `ir build`, `intent init|check`, `fetch-datasheet`, `datasheet facts|attest`, `lock check`, `place solve`, `route run|fanout|clean|stitch|via-bank`, `silk place`, `check <gate>`, `verify`, `next`, `status`, `archive`, `explain <CODE>`.
- **Machine-clean output**: pure JSON on `stdout`, plus `PCBX_RESULT ... budget=<elapsed>s/<total>s` and recoverable `CONTINUE: <next command>` directives on `stderr`.
- **Tamper-evident ledger**: automatically logs attempts and numeric gate thresholds to `.pcbx/ledger.jsonl` to catch threshold-loosening loops.
- **Full compatibility**: every underlying script under `skills/*/scripts/*.py` and `verify.sh` remains directly callable.

---

## Quick Install

### Option A: Vercel `skills.sh` CLI (Skills) + Local `pcbx` Toolchain
```bash
# 1. Install all 4 skills into your agent harness (.agents/skills, .claude/skills, .codex/skills, ...)
npx skills add Aero123421/pcb-agent-skills

# 2. Install pcbx, core/pcbkit, host/pcbx-release-audit, and local KiCad/solver helpers
git clone https://github.com/Aero123421/pcb-agent-skills.git
cd pcb-agent-skills
./scripts/install.sh --copy --with-tools --with-kicad-share
```
> **Note:** `npx skills add` installs only `skills/<name>/` directories. Step 2 installs `bin/pcbx`, `core/pcbkit/`, `adapters/`, `host/pcbx-release-audit`, and optional solver helpers.

### Option B: Ask Your AI Coding Agent to Install Everything
Paste this into Antigravity, Claude Code, or Codex:
```text
Clone https://github.com/Aero123421/pcb-agent-skills.git, create the pcb-py (and optional mcad-py) virtualenvs per README.md, run ./scripts/install.sh --copy --with-tools --with-kicad-share, and verify with pcbx doctor.
```

### Option C: Full Manual Setup (Python Venvs + Solvers)
Install KiCad 9 or 10 (`kicad-cli` / `kicad10-cli`) and `poppler-utils` (`pdftotext`, `pdftoppm`), plus optional open-source solvers (`ngspice`, `gmsh`, `ElmerSolver`, `lineforge`, `PyBERT` + `scikit-rf`):

```bash
git clone https://github.com/Aero123421/pcb-agent-skills.git
cd pcb-agent-skills

python3 -m venv "$HOME/.local/share/pcb-tools/venvs/pcb-py"
"$HOME/.local/share/pcb-tools/venvs/pcb-py/bin/pip" install -r requirements.txt
mkdir -p "$HOME/.local/bin"
ln -sf "$HOME/.local/share/pcb-tools/venvs/pcb-py/bin/python" "$HOME/.local/bin/pcb-python"
export PATH="$HOME/.local/bin:$PATH"

# Optional: isolated OCCT XCAF venv for 3D ECAD-MCAD enclosure fit
python3 -m venv "$HOME/.local/share/pcb-tools/venvs/mcad-py"
"$HOME/.local/share/pcb-tools/venvs/mcad-py/bin/pip" install cadquery-ocp-novtk numpy shapely
ln -sf "$HOME/.local/share/pcb-tools/venvs/mcad-py/bin/python" "$HOME/.local/bin/mcad-python"

./scripts/install.sh --dry-run
./scripts/install.sh --copy --with-tools --with-kicad-share

pcbx doctor
pcbx lib sync-cache
jlc-catalog sync
```
*(Global `~/.claude/settings.json` and `~/.codex/config.toml` are never modified. See [references/HOOKS_AND_CI.md](references/HOOKS_AND_CI.md) for project-level hooks, CI workflows, and separate-UID host signoff.)*

---

## The 4 Skills (`11.8 KB` Combined Token Budget)

All 4 `SKILL.md` files stay strictly under `3.0 KB` each (`11,818 B` combined, `<= 250`-char YAML descriptions), embedding a one-sentence anti-abort rule and linking cleanly to `pcbx explain <CODE>` (365 registered codes).

| Skill | Size | Scope & Key Capabilities | Primary `pcbx` Commands |
| :--- | :---: | :--- | :--- |
| **[`pcb-schematic-datasheet`](skills/pcb-schematic-datasheet/SKILL.md)** | 2.9 KB | Bounded 20 s PDF fetch (`--lcsc` + CDN fallback), L1–L6 extraction + multi-page SHA-256 visual `--attest`, `parts.lock.json` MPN variant / AF / connector thickness / auto output-cap / isolation / MLCC derating, Design IR & unified 7-section `design.intent.json` | `pcbx fetch-datasheet`<br>`pcbx datasheet facts\|attest`<br>`pcbx lock check`<br>`pcbx ir build` / `intent init\|check` |
| **[`pcb-floorplan`](skills/pcb-floorplan/SKILL.md)** | 2.9 KB | Minute-1 STEP height-keepout extraction (conservative polygon simplification, 0 uncovered area), 3-stage CP-SAT/CEGAR/LNS placement & congestion/escape gates, 2D thermal, DFM, and global CP-SAT silkscreen placement | `pcbx check mcad\|thermal\|dfm`<br>`pcbx place solve`<br>`pcbx silk place` |
| **[`pcb-route`](skills/pcb-route/SKILL.md)** | 2.8 KB | Isolated `BoardTransaction` routing (`--layers`), coupled octilinear diff-pair chains + inline TVS + trombone skew + auto-lock, 2 oz staggered dogbone fanout, pure-MIT redundant copper cleaner, `polylabel` GND island stitcher, off-pad parallel via-bank + VIPPO nudger, return-path & 7-pillar EMC/SI | `pcbx route run\|fanout`<br>`pcbx route clean\|stitch\|via-bank`<br>`pcbx check return\|emc` |
| **[`pcb-verify-sim`](skills/pcb-verify-sim/SKILL.md)** | 2.9 KB | 12-stage parallel content-addressed cached verification (`75–84×` warm speedup), sanitized `.kicad_pro` DRC/ERC + `erc.pin_map` audit + sentinel DRC, CAD-bound SPICE / DC-IR / PDN / 3D Thermal FEM / Eye / Fab CAM / Stencil / JLC gates, `pcbx next` / `status`, and external host release audit | `pcbx verify` / `next` / `status`<br>`pcbx check spice\|dc-ir\|pdn\|fab`<br>`host/pcbx-release-audit` |

---

## Core Algorithmic & Physics Engines

### 1. 3-Stage Placement Engine (`pcbx place solve`)
1. **Stage 1 (`synthesize`)**: Dirichlet quadratic Laplacian + thermal-repulsion continuous seed with fixed boundary anchors and role-weighted net hypergraph.
2. **Stage 2 (`legalize` / `synthesize`)**: Deterministic pin-center HPWL OR-Tools CP-SAT (`num_search_workers=1`) with asymmetric 4-rotation courtyards, `.kicad_pro` `copper_edge_clearance` enforcement, inferred `edge_overhang`, NPTH mounting-hole boss exemption, and **sound inflated-polygon / analytic-circle CEGAR lazy cuts** with exact sub-grid fixed residuals.
3. **Stage 3 (`refine`)**: Deterministic Large Neighborhood Search (LNS) over worst-HPWL clusters, plus `sufficient_conflict_core` and quantitative `relaxation_suggestions[]` on UNSAT.

### 2. 6-Algorithm Routing & Copper Repair Suite (`pcbx route`)
1. **Isolated `BoardTransaction`**: Mirrors schematics, libraries, and board rules under persistent `.pcbx-tx.lock`, verifies frozen candidate bytes before atomic promotion, and rejects mid-flight `.kicad_pro`/`.kicad_dru`/`.kicad_sch` tamper (`exit 5`).
2. **Coupled Multi-Pad Diff-Pair Chains**: Octilinear centerline A\* (`Connector → TVS → Series → IC`) with inline TVS ordering checks, chamfered trombone skew compensation, and verified segment auto-locking.
3. **2 oz Staggered Outward Fanout (`pcbx route fanout`)**: Multi-row heavy-copper dogbone breakout avoiding existing vias and drills.
4. **Pure-MIT Graph Copper Cleaner (`pcbx route clean`)**: Collinear merge, 3D dangling stub & dead-via pruning, T-junction pad preservation, and post-edit connectivity verification.
5. **`polylabel` GND Island Stitcher (`pcbx route stitch`)**: Maximum-inscribed-circle stitching with fail-closed regression protection.
6. **Parallel Via-Bank & Off-Pad VIPPO Nudger (`pcbx route via-bank`, `nudge_vippos_off_pads`)**: Off-pad parallel via arrays + dual-layer copper straps for high-current bottlenecks, plus automatic SMD-pad VIPPO relocation (preserving baseline thermal vias and B.Cu arcs) backed by a 3-router ladder (`tracemaker → krt → freerouting`) with progress-aware stagnation detection.

### 3. Global CP-SAT Silkscreen Placer (`pcbx silk place`)
- Multi-ring 8-direction `{0°, 90°}` candidate generation, neighbor-ambiguity penalty $J(p)$, KiCad 10 `(at x y unlocked)` support, top-level via/graphic/NPTH avoidance, `--commit-feasible`, and proven-unplaceable certificates.

### 4. CAD-Bound Multi-Physics Gates & Two-Layer Release Signoff
- **SPICE**: Separate ngspice (`M`=milli / `MEG`=mega) vs KiCad (`20mR` / `4k7`) parsers, 4-terminal Kelvin shunts, multi-unit IC support, differential `par(...)` measurements, Union-Find `testbench_refs` external-boundary verification, `diff_amp_cmrr` / `fullscale_saturation` / `logic_threshold_margin`, and sensitivity top-5 + adverse-vertex Monte Carlo.
- **MCAD**: Full `(model ...)` counterfactual audit (`path`, `offset`, `rotate`, `scale`, `hide`, KiCad `Rz·Ry·Rx` Euler order, multi-model solid count), conservative zero-uncovered STEP keepouts, and OCCT B-Rep collision/envelope checks.
- **DC-IR**: Simultaneous multi-net `series_bridges` / `commutation_paths` sheet FEM + hollow barrel R + zero-config max-flow/min-cut `SINGLE_VIA_SERIES_BOTTLENECK`.
- **Thermal 2D & 3D FEM**: Multi-wall parallel enclosure resistance with internal film & radiation, aspect-ratio 2D image grid + exact rectangular continuum tail + $T_{\text{mean}}$ lower bound, PCB-constrained geometry/$k_{\text{eff}}$, bottom-side 3D meshing, and fail-closed fine-mesh convergence.
- **PDN & EMC/SI & Fab CAM**: 1-to-1 bipartite BOM capacitor value matching + physical nodal shared-via ngspice topology; driver-to-receiver copper-graph path skew (excluding TP stubs and shunt ESD taps); KiCad 10 X2 `MixedPlating` NPTH drill parsing, baseline-orthogonal glyph height, and medial-axis neck width.
- **Separate-UID Host Release Auditor (`host/pcbx-release-audit`)**: Full-tree non-writable + non-owner / `ST_RDONLY` isolation, workspace snapshot + TOCTOU re-hash, sanitized DRC/ERC + `erc.pin_map` release-tier replay, Gerber X2 `FilePolarity` + `--subtract-soldermask` + shipping `.zip` parity, bidirectional BOM/CPL check, and external HMAC-SHA256 signing & `--verify-attestation` authorization.

---

## Pure-MIT License Boundary

`pcb-agent-skills` is MIT-licensed and enforces a strict process-level boundary so GPL/LGPL native libraries never taint the MIT core:

| Layer / Module | License | Permitted Dependencies | Isolation Guarantee |
| :--- | :---: | :--- | :--- |
| `bin/pcbx`, `core/pcbkit/*`, `host/pcbx-release-audit` | **MIT** | Python 3 stdlib only | **0** third-party, GPL, or LGPL imports (enforced by AST eval Case 72). |
| `adapters/kicad_edit_safe.py` | **MIT** | Runs inside external `kicad-python` (`pcbnew`, GPL) | Isolated subprocess worker; prevents SWIG `SIGSEGV` and keeps `pcbnew` out of core. |
| Geometry / FEM / MCAD workers | **MIT** scripts | External optional runtimes (`shapely`/GEOS LGPL, `OCP`/OCCT LGPL, `gmsh`/Elmer GPL, `poppler` GPL, `ngspice` BSD) | Invoked strictly across CLI subprocess boundaries in dedicated venvs. |
| Excluded non-OSS / copyleft-incompatible tools | N/A | `FastHenry2`, `KiPI`, `Triangle` | Permanently excluded from both core and workers. |

---

## Unified Semantic Exit Code Contract

Precedence: `5 > 1 > 4 > 3 > 6 > 0`

| Exit | Status | Meaning |
| :-: | :--- | :--- |
| `0` | `PASS` | All executed checks passed (`release_ready=true` ONLY after external host seal via `host/pcbx-release-audit`). |
| `1` | `TOOL_MISSING` | Required runtime/solver missing (`pcbx doctor`) — never silently skips and reports green. |
| `2` | `CLAUDE_HOOK_BLOCK` | Under `--claude-hook`, blocks Claude Code `Stop` / `PostToolUse` hooks. |
| `3` | `DESIGN_VIOLATION` | Localized hardware/physics/CAM defect — follow finding witness and `CONTINUE:`. |
| `4` | `VALIDATION_INCOMPLETE` | Missing scope, unresolved `"_todo"`, malformed input, solver stall, lock conflict, or failed convergence. |
| `5` | `UNSOUND_TAMPER` | Rule/`pin_map`/offset tamper, `PROVENANCE_GAP`, `CLAIM_NOT_REPRODUCED`, or out-of-bounds relaxation. |
| `6` | `EXTERNAL_CONFIRMATION` | Unsealed local audit or manual fabrication/stock/3D-rotation signoff required. |

---

## Standard `pcbx` Design-to-Release Workflow

```bash
# 1. Ground parts & build unified Design IR + single intent file
pcbx lock check --lock parts.lock.json --project-dir .
pcbx ir build --project-dir .
pcbx intent init --project-dir .
pcbx intent check --project-dir . --strict

# 2. Place, route, clean, stitch, reinforce via-banks & place silkscreen
pcbx place solve --from-pcb board.kicad_pcb --mode synthesize --apply-pcb board.kicad_pcb
pcbx route run --pcb board.kicad_pcb --layers auto --lock-coupled-diff-pairs
pcbx route clean --pcb board.kicad_pcb
pcbx route stitch --pcb board.kicad_pcb --stitch-nets GND
pcbx silk place --pcb board.kicad_pcb --normalize-font --fix-graphic-stroke

# 3. 12-stage parallel cached verification & triage
pcbx verify --project-dir . --tier milestone
pcbx next --project-dir .
pcbx status --project-dir . --write

# 4. External separate-UID / CI sealed release attestation (human / CI host only)
host/pcbx-release-audit \
  --workspace /path/to/readonly-workspace \
  --isolation uid \
  --hmac-key-file "$HOME/.local/state/pcb-attestations/host_hmac.key" \
  --out "$HOME/.local/state/pcb-attestations/release_attestation.json"

# 5. Downstream CI authorization check (exits 0 ONLY when HMAC valid + sealed + release_ready)
host/pcbx-release-audit \
  --verify-attestation "$HOME/.local/state/pcb-attestations/release_attestation.json" \
  --hmac-key-file "$HOME/.local/state/pcb-attestations/host_hmac.key"
```

---

## Automated Verification Suites

Run both self-contained suites locally (verified 100% PASS on both repo `skills/` and installed `~/.agents/skills/`):

```bash
# 72-case deterministic & live-solver regression suite (72/72 PASS)
pcb-python evals/run_skill_eval.py

# 25-class P0 hardware & anti-cheat defect injection benchmark (25/25 TP, 0/25 FP)
pcb-python evals/run_p0_injection_suite.py
```

---

## Documentation, Contributing & License

- **Canonical v7 Schemas & Report Envelope**: [references/SCHEMAS.md](references/SCHEMAS.md)
- **Two-Layer Host Release Signoff, Oracle Modes & CI Hooks**: [references/HOOKS_AND_CI.md](references/HOOKS_AND_CI.md)
- **KiCad 9/10, OCCT 8, SWIG & MIT-Boundary Gotchas**: [references/TOOLCHAIN_GOTCHAS.md](references/TOOLCHAIN_GOTCHAS.md)
- **Contributing Guide & Anti-Overfit Policy**: [CONTRIBUTING.md](CONTRIBUTING.md)
- **Full Release History (`v1.0` – `v7.0.2`)**: [CHANGELOG.md](CHANGELOG.md)
- **License**: MIT License — see [LICENSE](LICENSE)

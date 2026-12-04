# PCB Agent Skills (`pcb-agent-skills` v7.0.2)

**Full-stack cross-harness (Antigravity / Claude Code / Codex) 0→1 and ECO PCB synthesis, repair, multi-physics verification, and two-layer release signoff for KiCad 9 & 10 — centered on a unified `pcbx` CLI and pure-stdlib MIT `core/pcbkit` engine.**

自律 PCB 設計エージェント（Antigravity / Claude Code / Codex）向けに、**単一入口 `pcbx` CLI・純 MIT 標準ライブラリ `core/pcbkit`（統一 Design IR / 単一 `design.intent.json` / 単一既定値表 `defaults.v7.json` / 原子的 `BoardTransaction` / ハッシュ鎖来歴台帳）**、**3 段配置合成エンジン**、**6 アルゴリズム配線＆銅箔修復スイート**、**大域 CP-SAT シルク配置**、**CAD 直結マルチフィジックス＆アンチチート検証（12 段並列キャッシュ）**、**別 UID ホスト封印監査 (`host/pcbx-release-audit`)**、**合計 `<= 12 KB` 軽量 `SKILL.md`（4 本）**、および **72 ケース自己完結回帰スイート＋25 クラス P0 注入欠陥スイート** を提供する OSS リポジトリです。特定基板・特定 IC への過学習は完全に排除されています。

---

## What's New in `v7.0.2`, `v7.0.1` & `v7.0.0`

- **`v7.0.2` Final Astra #4 Micro-Closure**: Sign-preserving PDN rail claim qualifiers (`+5V`→`pos_5v`, `-5V`→`neg_5v`) + exact `spec_sha256`/`fidelity` claim verification, `G04 #@!` Gerber X2 polarity preservation + empty shipping ZIP rejection, MCAD multi-model restored solid count verification, aspect-ratio 2D thermal image grid with exact rectangular continuum tail + explicit FEM/2D `h` intent audit, true physical nodal shared-via PDN ngspice topology, shunt ESD/TVS & intermediate-tap exclusion in EMC diff-pair skew, non-connector `fixed=true` SMD pad edge clearance, and `searches`/`expansions` stagnation handling (`72/72` evals, `25/25 TP / 0/25 FP`).

- **`v7.0.1` Mathematical, Physics, Geometry, Routing & Host-Audit Hardening**: Closed all Astra #3 P0/P1 findings — `erc.pin_map` matrix tamper audit, multi-PDN rail keying, `%TF.FilePolarity` + `.zip` CAM parity, downstream `--verify-attestation` release authorization, Union-Find `testbench_refs` subcircuit boundary audit, sub-grid fixed residual CEGAR + edge-pad clearance, KiCad XYZ Euler rotation + model identity, Dijkstra driver-to-receiver EMC path skew, 2D thermal mean floor + 3D FEM intent/bottom-side/refinement, anonymous PDN 1-to-1 bipartite cap matching, VIPPO `(arc ...)` connectivity, DRC error-capable saturation fail-closed, and **25-class** P0 defect injection coverage (`72/72` evals, `25/25 TP / 0/25 FP`).

- **Unified `pcbx` CLI & Pure-MIT `core/pcbkit`**: One entrypoint (`pcbx doctor`, `ir build`, `intent init/check`, `lib variants/show-symbol/diff-symbol/sync-cache`, `fetch-datasheet`, `datasheet facts/attest`, `lock check`, `place solve`, `route run/fanout/clean/stitch/via-bank`, `silk place`, `check <gate>`, `verify`, `next`, `status`, `edit`, `py`, `archive`, `explain <CODE>`). Underlying `skills/*/scripts/*.py` and `verify.sh` remain directly callable for full v6 compatibility.
- **3-Stage Placement Engine (`pcbx place solve`)**:
  1. *Stage 1 (`synthesize`)*: Dirichlet Laplacian + thermal-repulsion continuous seed with fixed boundary anchors and role-weighted net hypergraph.
  2. *Stage 2 (`legalize` / `synthesize`)*: Deterministic pin-center HPWL OR-Tools CP-SAT (`num_search_workers=1`) with `--from-pcb` asymmetric 4-rotation courtyards, inferred `edge_overhang`, and **sound exact-polygon / analytic-circle CEGAR lazy cuts** (zero false UNSAT on circular holes, zero false SAT).
  3. *Stage 3 (`refine`)*: Deterministic Large Neighborhood Search (LNS) over worst-HPWL clusters, plus `sufficient_conflict_core` and quantitative `relaxation_suggestions[]` on UNSAT.
- **6-Algorithm Routing & Copper Repair Suite (`pcbx route`)**:
  1. Layer-enforced isolated `BoardTransaction` routing (`--layers auto|F.Cu,B.Cu`, persistent `.pcbx-tx.lock` + `.pcb-route.lock`, `FORBIDDEN_LAYER_TRACKS` & `VIPPO_INCREASE` rejection).
  2. Octilinear multi-pad differential-pair chains (`Connector → TVS → Series → IC`) with inline TVS ordering checks, chamfered trombone skew compensation, and verified segment auto-locking (`--lock-coupled-diff-pairs`).
  3. 2 oz heavy-copper staggered outward dogbone fanout (`pcbx route fanout`).
  4. Pure-MIT graph-theoretic redundant copper cleaner (`pcbx route clean`: collinear merge, 3D dangling stub & dead-via pruning, connectivity-preserving loop cleanup).
  5. `polylabel` maximum-inscribed-circle isolated GND island stitcher (`pcbx route stitch`).
  6. Off-pad parallel via-bank + dual-layer strap reinforcer (`pcbx route via-bank`) & stagnation-aware multi-backend escalation ladder.
- **Global CP-SAT Silkscreen Placer (`pcbx silk place`)**: Multi-ring 8-direction `{0°, 90°}` candidate generation, neighbor-ambiguity penalty, KiCad 10 `(at x y unlocked)` preservation, top-level via/graphic avoidance, `--commit-feasible` partial commit, and proven-unplaceable certificates.
- **CAD-Bound Physics & Anti-Cheat Signoff**:
  - **SPICE**: Schematic-derived DUT & topology isomorphism verification, `diff_amp_cmrr`, `fullscale_saturation`, `logic_threshold_margin`, and top-5 sensitivity corners.
  - **MCAD**: Counterfactual 3D offset tamper verification, derived connector mating datum (`<= 0.25 mm` axial), and XCAF B-Rep collision/containment/envelope checks.
  - **DC-IR**: Simultaneous multi-net `series_bridges` / `commutation_paths` sheet FEM + hollow barrel R + zero-config `maximum_flow` min-cut `SINGLE_VIA_SERIES_BOTTLENECK` audit (`--plan`).
  - **Thermal**: Auto-extracted PCB heat sources, multi-wall parallel enclosure resistance $\Delta T_{\text{enclosure}}$, and fail-closed fine-mesh FEM convergence (`< 5 °C` margin).
  - **PDN**: IR-derived BOM capacitor table with shared-via parasitic deduplication.
  - **Fab CAM**: Exact Gerber primitives, baseline-orthogonal glyph height, and medial-axis neck-width (`SILK_POLYGON_THIN_FEATURE`) blocking polygon-silk bypasses.
  - **Two-Layer Release Audit**: Separate-UID / read-only `host/pcbx-release-audit` emitting sealed `release_attestation.json` (`ATTESTATION_UNSEALED`, `CLAIM_NOT_REPRODUCED`).
- **Slim `<= 12 KB` Skill Token Footprint**: All 4 `SKILL.md` files combined are `<= 12.0 KB` (`<= 3.0 KB` each, `<= 250`-char frontmatter descriptions) with a one-sentence anti-abort rule and `CONTINUE:` / `PCBX_RESULT` sentinels.

---

## Architecture & Included Components

| Component | Scope & Key Capabilities | Entrypoints / Paths |
| :--- | :--- | :--- |
| **`pcbx` & `core/pcbkit`** | Pure-stdlib MIT core: S-expression parser (`sexpr.py`), unified Design IR (`design_ir.py`), `design.intent.json`, `defaults.v7.json`, canonical `pcb.report.v7` (`report.py`), hash-chained provenance & streak/threshold-fit ledger (`ledger.py`), atomic mirror (`transaction.py`), SQLite KiCad symbol index (`kicad_cache.py`), 12-stage parallel cached `pcbx verify`, `pcbx next`, `pcbx status` | `bin/pcbx`<br>`core/pcbkit/*.py`<br>`core/pcbkit/defaults.v7.json`<br>`adapters/kicad_edit_safe.py` |
| **`pcb-schematic-datasheet`** | Bounded 20 s PDF fetch (`fetch_datasheet.py`), L1–L6 extraction ladder + SHA-256 visual `--attest` (`extract_datasheet_facts.py`), `parts.lock.json` MPN variant / AF / connector PCB thickness / auto output-cap / isolation / MLCC derating (`parts_lock.py`), `jlc-catalog`, `kicad-sym-pack` | `skills/pcb-schematic-datasheet/SKILL.md`<br>`pcbx fetch-datasheet` / `datasheet` / `lib` / `lock check` |
| **`pcb-floorplan`** | Minute-1 STEP height-keepouts (`mcad_fit_gate.py`), 3-stage CP-SAT/CEGAR/LNS placement & congestion/escape gates (`unsat_check.py`), 2D thermal (`thermal_green2d.py`), DFM (`placement_dfm_gate.py`), global CP-SAT silkscreen (`silk_placer.py`) | `skills/pcb-floorplan/SKILL.md`<br>`pcbx place solve` / `silk place` / `check mcad\|thermal\|dfm` |
| **`pcb-route`** | Isolated `BoardTransaction` staged router, coupled diff-pair chains + trombone + auto-lock, 2 oz staggered fanout, pure-MIT copper cleaner, `polylabel` GND stitcher, off-pad via-banks (`staged_route.py`, `route_algorithms.py`), return-path (`return_path_gate.py`), 7-pillar EMC/SI (`emc_si_gate.py`) | `skills/pcb-route/SKILL.md`<br>`pcbx route run\|fanout\|clean\|stitch\|via-bank`<br>`pcbx check return\|emc` |
| **`pcb-verify-sim`** | 12-stage parallel cached `pcbx verify` (+ v6 `verify.sh` shim), sentinel DRC & `kicad_drc_adapter.py`, `em_geometry_ir.py`, multi-net `dc_ir_gate.py`, CAD-bound `spice_mc_gate.py`, `pdn_sim_gate.py`, `thermal_3d_fem.py`, `em_eye_gate.py`, `fab_geometry_gate.py`, `stencil_gate.py`, `jlc_order_gate.py`, `quarantine_review.py` | `skills/pcb-verify-sim/SKILL.md`<br>`pcbx verify` / `next` / `status` / `check <gate>` |
| **Host Release Auditor** | Separate-UID / read-only host signoff: independent CAM regeneration, provenance verification, workspace claim reproduction, and sealed `release_attestation.json` | `host/pcbx-release-audit`<br>`references/HOOKS_AND_CI.md` |

---

## Pure-MIT License Boundary Table

`pcb-agent-skills` is MIT-licensed and enforces a strict process-level license boundary so GPL/LGPL native libraries never taint the MIT core:

| Layer / Module | License | Permitted Dependencies | Isolation Guarantee |
| :--- | :---: | :--- | :--- |
| `bin/pcbx`, `core/pcbkit/*` | **MIT** | Python 3 stdlib only | Zero third-party, GPL, or LGPL imports (audited by SBOM eval). |
| `adapters/kicad_edit_safe.py` | **MIT** | Runs inside external `kicad-python` (`pcbnew`, GPL) | Isolated subprocess worker; prevents SWIG `SIGSEGV` and keeps `pcbnew` out of core. |
| Geometry / FEM / MCAD workers (`mcad_fit_gate.py`, `dc_ir_gate.py`, `fab_geometry_gate.py`, `thermal_3d_fem.py`) | **MIT** scripts | External optional runtimes (`shapely`/GEOS LGPL, `OCP`/OCCT LGPL, `gmsh`/Elmer GPL, `poppler` GPL, `ngspice` BSD) | Invoked strictly across CLI subprocess boundaries in dedicated venvs; never imported by `core/pcbkit`. |
| Excluded non-OSS / copyleft-incompatible tools | N/A | `FastHenry2`, `KiPI`, `Triangle` | Permanently excluded from both core and workers. |

---

## Unified Semantic Exit Code Contract (Precedence: `5 > 1 > 4 > 3 > 6 > 0`)

| Exit Code | Status | Meaning |
| :-: | :--- | :--- |
| `0` | `PASS` | All executed checks passed (`release_ready=true` ONLY after external host seal via `host/pcbx-release-audit`) |
| `1` | `TOOL_MISSING` | Required runtime/solver missing (`pcbx doctor`) — never silently skip and report green |
| `2` | `CLAUDE_HOOK_BLOCK` | Under `--claude-hook`, blocks Claude Code `Stop` / `PostToolUse` hooks (also standard CLI usage error) |
| `3` | `DESIGN_VIOLATION` | Localized hardware/physics/CAM defect — inspect finding witness, `repair`, and `CONTINUE:` |
| `4` | `VALIDATION_INCOMPLETE` | Missing scope, unresolved `"_todo"`, malformed input, solver stall, lock conflict, or failed convergence |
| `5` | `UNSOUND_TAMPER` | Rule/oracle/offset tamper, `PROVENANCE_GAP`, `CLAIM_NOT_REPRODUCED`, or out-of-bounds relaxation |
| `6` | `EXTERNAL_CONFIRMATION` | Manual fab quote, live stock check, custom connector thickness, or CPL 3D rotation signoff |

---

## Quick Start

### 1. Clone & Set Up Python Environments
Install KiCad 9 or 10 (`kicad-cli` / `kicad10-cli`) and `poppler-utils` (`pdftotext`, `pdftoppm`), plus optional solvers (`ngspice`, `gmsh`, `ElmerSolver`, `lineforge`, `PyBERT` + `scikit-rf`):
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
```

### 2. Install `pcbx`, Skills, Shared KiCad Cache & Verify Toolchain
```bash
./scripts/install.sh --dry-run
./scripts/install.sh --copy --with-tools --with-kicad-share

pcbx doctor
pcbx lib sync-cache
jlc-catalog sync
```
*(Global `~/.claude/settings.json` and `~/.codex/config.toml` are never modified. See [references/HOOKS_AND_CI.md](references/HOOKS_AND_CI.md) for project-level hooks, CI workflows, and separate-UID host release signoff.)*

### 3. Run the Automated Evaluation & P0 Defect Injection Suites
```bash
# 72-case self-contained deterministic & live-solver regression suite (0 FAIL, 0 NOT_RUN, 0 ERROR)
pcb-python evals/run_skill_eval.py

# 25-class P0 hardware/anti-cheat defect injection benchmark
pcb-python evals/run_p0_injection_suite.py
```

### 4. Standard `pcbx` Design-to-Release Workflow
```bash
# 1. Ground parts & build unified Design IR + single intent file
pcbx lock check --lock parts.lock.json --project-dir .
pcbx ir build --project-dir .
pcbx intent init --project-dir .

# 2. Place, route, clean, stitch, reinforce via-banks & place silkscreen
pcbx place solve --from-pcb board.kicad_pcb --mode synthesize --apply-pcb board.kicad_pcb
pcbx route run --pcb board.kicad_pcb --layers auto --lock-coupled-diff-pairs
pcbx route clean --pcb board.kicad_pcb
pcbx route stitch --pcb board.kicad_pcb --stitch-nets GND
pcbx silk place --pcb board.kicad_pcb --normalize-font --fix-graphic-stroke

# 3. 12-stage parallel cached milestone verification & actionable triage
pcbx verify --project-dir . --tier milestone
pcbx next --project-dir .
pcbx status --project-dir . --write

# 4. External separate-UID / CI sealed release attestation (human/CI only)
host/pcbx-release-audit \
  --workspace . \
  --isolation uid \
  --hmac-key-file "$HOME/.local/state/pcb-attestations/host_hmac.key" \
  --out "$HOME/.local/state/pcb-attestations/release_attestation.json"
```

---

## Reference Documentation, Contributing & License

- Canonical v7.0.0 Schemas & Report Envelope: [references/SCHEMAS.md](references/SCHEMAS.md)
- Two-Layer Host Release Signoff, Oracle Modes & CI Hooks: [references/HOOKS_AND_CI.md](references/HOOKS_AND_CI.md)
- KiCad 9/10, OCCT 8, SWIG & MIT-Boundary Gotchas: [references/TOOLCHAIN_GOTCHAS.md](references/TOOLCHAIN_GOTCHAS.md)
- Contributing guide & anti-overfit policy: [CONTRIBUTING.md](CONTRIBUTING.md)
- Release history: [CHANGELOG.md](CHANGELOG.md)
- License: MIT License — see [LICENSE](LICENSE)

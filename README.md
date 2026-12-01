# PCB Agent Skills (`pcb-agent-skills` v4.1.0)

**Cross-harness (Antigravity / Claude Code / Codex) 0→1 and ECO PCB design, DFM/Gerber geometry, and anti-reward-hacking verification skills for KiCad 9 & 10.**

自律 PCB 設計エージェント（Antigravity / Claude Code / Codex）向けの 4 分割スキルセット＋**12 本の決定論的ゲート（Python 11 本 + 統合 Bash 1 本）**＋**同梱ポータブル CLI 2 本（`jlc-catalog`, `kicad-sym-pack`）**＋**自己完結型回帰・反チート評価スイート**を提供する OSS リポジトリです。特定基板や特定 IC への過学習を完全に排し、普遍的な PCB 物理・EDA 契約・工場 DFM・フェイルクローズ検証規約のみで構成されています。

---

## Architecture & Included Tools (4 Skills, 12 Gates, 2 Portable CLIs)

| Skill / Tool | Stages & Responsibility | Executable Scripts |
| :--- | :--- | :--- |
| **`pcb-schematic-datasheet`** | **Stages 1–2**: Quantitative `pdftotext` datasheet grounding (multi-column pin tables, page-footer rejection, `>=2` distinct pin verification, `PARTIAL` / `CANNOT_VERIFY` gate); `parts.lock.json` validation (symbol-vs-footprint pin/pad, polarity- & boundary-preserving `pin_functions` check, `package_span_mm` / `body_width_mm` mechanical span check, MLCC `1.5–2×` derating & dielectric gate); deterministic `kce sch apply` / `SKiDL`; ERC + `kicad-happy` + KLC + firmware pinout cross-check | `scripts/extract_datasheet_facts.py`<br>`scripts/parts_lock.py` |
| **`pcb-floorplan`** | **Stage 3**: Neuro-symbolic constraint placement (`intent.json`/`groups.json`); OR-Tools CP-SAT feasibility (`sufficient_conflict_core`, clipped union-merged keepout density pre-gate, intra-`rigid_block` non-overlap); 2D Neumann Green's function thermal surrogate (`--layers 2\|4\|6`, strict finite/bounds checks, $T_{\text{board}}$ vs $T_j$); physical DFM/package-pair spacing/MLCC vs electrolytic classification (`--parts-lock`)/0402 tombstone/exact 2-axis capsule slotted-PTH annular ring & VIPPO gate; Zero Silkscreen-on-Pad/Body/Keepout placer (exact `0.30 mm` gap, rollback on failed audit) | `scripts/unsat_check.py`<br>`scripts/thermal_green2d.py`<br>`scripts/placement_dfm_gate.py`<br>`scripts/silk_placer.py` |
| **`pcb-route`** | **Stage 4**: Universal EMC/SI routing rules (SW node, hot loop, low-ESL bypass, Kelvin sense, 3W & zero broadside crosstalk, `Terminal→TVS→R→IC`, CPWG via fence); `krt-route` (`--board-rules --keep-placement --write-fill`) & `py_router/route.py --escalation off`; `tracemaker route` primary / `kce pcb dsn` + `freerouting-cli` v2.6.0 + `kce pcb ses` fallback; `tracemaker return-paths` + `check_weird.py`; refill-and-SAVE zone discipline + atomic rollback | *(workflow & verified CLI recipes in `references/COMMANDS.md`)* |
| **`pcb-verify-sim`** | **Stages 5–6**: Unified fail-closed `verify.sh` (`--mode modify\|new-sealed\|new-audit`, `--tier fast\|milestone\|release` enforcing all mandatory release gates); KiCad 9/10 `sentinel_drc.py` ($O(N)$ unary DRU sentinel, `--schematic-parity`, XML-vs-PCB 1-arg & 2-arg pad cross-check, both-empty rejection, `.kicad_pro` netclass-pattern & read-only oracle guard, `PARSER_SUSPECT`); sanitized mandatory-corner $2^k$ `ngspice` Monte Carlo (separated MC denominator, `--strict` `k>5` incomplete-vertex guard); multi-array synchronized non-waivable quarantine triage; JLCPCB 11-row Economic matrix + `Decimal` fees + release-tier real BOM/CPL CSV & bound rotation-evidence gate; `gerbonara` real-Gerber exact-polygon zone-fill (`UNFILLED_ZONE_GERBER`), `LPC`/`LPD` clear polarity, mask dam, and round + G85 slotted PTH annular ring gate | `scripts/sentinel_drc.py`<br>`scripts/verify.sh`<br>`scripts/spice_mc_gate.py`<br>`scripts/quarantine_review.py`<br>`scripts/jlc_order_gate.py`<br>`scripts/fab_geometry_gate.py` |
| **Portable Helper CLIs** | Self-contained stdlib-only offline JLCPCB Basic/Preferred SQLite catalog (`sync`/`search`/`lookup`/`audit` with shrinkage guard) and KiCad 9/10 `.kicad_symdir`/`.kicad_sym` normalizer (inline & multiline `extends`, collision guard) | `scripts/jlc-catalog`<br>`scripts/kicad-sym-pack` |

---

## Model Role Matrix (Recommended Multi-Stage Workflow)

Different model tiers and reasoning budgets excel at distinct phases of hardware development. Evaluate your own model/harness on a small representative board (measuring time-to-first-reloaded-schematic, ERC/DRC fix iterations, and fabrication-gate completion) and assign stages accordingly:

| Stage / Role | Ideal Model / Execution Profile | Inputs | Expected Outputs |
| :--- | :--- | :--- | :--- |
| **1. Pre-Flight Spec Audit** | Fast, low-latency short-horizon model | Requirements, candidate parts, operating environment, fab constraints | Page-cited datasheet facts, spec/pinout contradictions, preliminary thermal/impedance assumptions, list of ready-to-design independent blocks vs pending blocks |
| **2. Full 0→1 CAD Authoring** | Long-horizon agentic coding model capable of iterative file save → KiCad reload → ERC/DRC repair | Pre-flight spec summary, `parts.lock.json`, target board constraints | Reloadable `.kicad_sch` / `.kicad_pcb` / `.kicad_dru`, filled-and-saved copper zones, Gerber ZIP, BOM/CPL CSVs, 3D renders, and local `verify.sh --mode new-audit` output |
| **3. Multi-Judge Release Review** | Maximum-reasoning read-only audit model(s) + deterministic gates | Shipped Gerber ZIP, BOM/CPL CSVs, CAD files, datasheet extracts, `verify.sh --tier release` output | Independent CAM/electrical/thermal defect report, waiver audit via `quarantine_review.py`, and explicit human fab signoff checklist |

*(You can run Stages 1 and 2 in separate sessions with different models—or with the same model—handing off verified CAD paths, gate exit codes, and pending external confirmations cleanly between stages.)*

---

## Unified Semantic Exit Code Contract (Precedence: `5 > 1 > 4 > 3 > 6 > 0`)

| Exit Code | Status | Meaning |
| :-: | :--- | :--- |
| `0` | `PASS` | All executed stages passed; DRU sentinel fired; parity intact *(only `--tier release` with `oracle_verified=true` and zero missing release gates emits `release_ready=true`)* |
| `1` | `TOOL_MISSING_FAIL_CLOSED` | Required binary/library missing — **never silently skip and claim green** |
| `2` | `CLAUDE_HOOK_BLOCK` | Under `verify.sh --claude-hook`, blocks Claude Code `Stop`/`PostToolUse` hooks *(note: standalone CLI `argparse` and `install.sh` also use exit `2` for CLI usage errors)* |
| `3` | `DESIGN_VIOLATION` | Real ERC/DRC/parity/pin-function/package-span/DFM/VIPPO/unfilled-zone-Gerber/SPICE-corner/orderability defect |
| `4` | `VALIDATION_INCOMPLETE` | Missing release stage, parse/timeout/unknown rc, missing SCH, empty/failed XML, `PARSER_SUSPECT`, KiCad #23339 sentinel miss, `CANNOT_VERIFY`, unknown CPL side, `k>5 --strict` incomplete corners, or unresolved quarantine |
| `5` | `UNSOUND_TAMPER` | `.kicad_pro`/`.kicad_dru`/netclass/netclass-pattern relaxation, writable/in-workspace oracle, exclusion inflation, illegal waiver, or `--generate-oracle` under `PCB_AGENT_MODE=1` |
| `6` | `EXTERNAL_CONFIRMATION` | 4L VIPPO manual quote (`fee_usd=null`), live stock/JLCDFM check, or unapproved / unevidenced CPL 3D rotation signoff |

---

## Quick Start (Clean-Clone Path)

### 1. Clone, Install Skills + Portable Helper CLIs, and Check Toolchain
```bash
# Preview actions without touching disk
./scripts/install.sh --dry-run

# Atomic rollback-safe install of all 4 skills (+ portable jlc-catalog & kicad-sym-pack to ~/.local/bin)
./scripts/install.sh --copy --with-tools

# Inspect available binaries, Python packages (ortools, scipy, shapely, gerbonara, rtree), and per-stage readiness
./scripts/check_toolchain.sh
./scripts/check_toolchain.sh --json

# Optional: initialize offline JLCPCB Basic/Preferred SQLite catalog
jlc-catalog sync
```
*(Global `~/.claude/settings.json` and `~/.codex/config.toml` are never modified. See `skills/pcb-verify-sim/references/HOOKS_AND_CI.md` for project-level `Stop`/`PostToolUse` hooks and Git `pre-commit` recipes.)*

### 2. Run the Self-Contained Automated Evaluation & Anti-Reward-Hacking Suite
```bash
python3 evals/run_skill_eval.py   # or pcb-python evals/run_skill_eval.py
```
Runs 100% self-contained synthetic positive & negative regression tests with strict `PASS / FAIL / NOT_RUN / ERROR` reporting (zero skips counted as PASS).

### 3. Verify a 0→1 New Design (`new-audit` Mode — No Pre-Existing Oracle Needed)
```bash
# After refilling & saving zones and exporting via `kce fab package --preset jlcpcb --require-lcsc --output-dir fab/`
~/.agents/skills/pcb-verify-sim/scripts/verify.sh \
  --project-dir . \
  --mode new-audit \
  --tier release \
  --parts-lock parts.lock.json \
  --fab-gerber fab/board-jlcpcb-gerbers.zip \
  --jlc-order fab/jlc_order_spec.json \
  --copper-oz 1.0 \
  --mask-color green
```
*(Under `--tier release`, real `bom_csv` + `cpl_csv` and all mandatory release stages must run; `new-audit` reports `local_checks_passed: true`, `oracle_verified: false`, `release_ready: false` until human/CAM signoff or sealed oracle verification completes.)*

### 4. Verify an Existing Board / ECO (`modify` Mode with Read-Only External Oracle)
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

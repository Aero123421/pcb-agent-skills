# PCB Agent Skills v4 (`pcb-agent-skills`)

**Cross-harness (Antigravity / Claude Code / Codex) 0→1 and ECO PCB design, DFM/Gerber geometry, and anti-reward-hacking verification skills for KiCad 9 & 10.**

自律 PCB 設計エージェント（Antigravity / Claude Code / Codex）向けの 4 分割スキルセット＋**12 本の決定論的ゲート（Python 11 本 + 統合 Bash 1 本）**＋**自己完結型回帰・反チート評価スイート**を提供する OSS リポジトリです。特定基板や特定 IC への過学習を完全に排し、普遍的な PCB 物理・EDA 契約・工場 DFM・フェイルクローズ検証規約のみで構成されています。

---

## Architecture & Included Scripts (4 Skills, 12 Executable Gates)

| Skill | Stages & Responsibility | Executable Scripts |
| :--- | :--- | :--- |
| **`pcb-schematic-datasheet`** | **Stages 1–2**: Quantitative `pdftotext` datasheet grounding (multi-column pin tables, `PARTIAL` / `CANNOT_VERIFY` gate); `parts.lock.json` validation (`jlc-catalog`, `kicad-sym-pack`, symbol-vs-footprint pin/pad & optional `pin_functions` alignment, MLCC `1.5–2×` derating & dielectric gate); deterministic `kce sch apply` / `SKiDL`; ERC + `kicad-happy` + KLC + firmware pinout cross-check | `scripts/extract_datasheet_facts.py`<br>`scripts/parts_lock.py` |
| **`pcb-floorplan`** | **Stage 3**: Neuro-symbolic constraint placement (`intent.json`/`groups.json`); OR-Tools CP-SAT pure feasibility (`sufficient_conflict_core`, intra-`rigid_block` non-overlap, courtyard utilization pre-gate); 2D Neumann Green's function thermal surrogate (strict finite/bounds checks, $T_{\text{board}}$ vs $T_j$); physical DFM/package-pair spacing/MLCC edge/0402 tombstone/THT annular ring/real-disk VIPPO gate; Zero Silkscreen-on-Pad/Body/Keepout placer | `scripts/unsat_check.py`<br>`scripts/thermal_green2d.py`<br>`scripts/placement_dfm_gate.py`<br>`scripts/silk_placer.py` |
| **`pcb-route`** | **Stage 4**: Universal EMC/SI routing rules (SW node, hot loop, low-ESL bypass, Kelvin sense, 3W & zero broadside crosstalk, `Terminal→TVS→R→IC`, CPWG via fence); `krt-route --escalation off`; `tracemaker route` primary / `kce pcb dsn` + `freerouting-cli` v2.6.0 fallback; `tracemaker return-paths` + `check_weird.py`; refill-and-SAVE zone discipline + atomic rollback | *(workflow & verified CLI recipes in `references/COMMANDS.md`)* |
| **`pcb-verify-sim`** | **Stages 5–6**: Unified fail-closed `verify.sh` (`--mode modify\|new-sealed\|new-audit`, `--tier fast\|milestone\|release`); KiCad 9/10 `sentinel_drc.py` ($O(N)$ unary DRU sentinel, `--schematic-parity`, XML-vs-PCB 1-arg & 2-arg pad cross-check, `PARSER_SUSPECT` guard, out-of-workspace oracle); mandatory-corner $2^k$ `ngspice` Monte Carlo + joint yield; synchronized non-waivable quarantine triage; JLCPCB 11-row Economic matrix + `Decimal` fees + strict BOM/CPL check; `gerbonara` real-Gerber zone-fill (`UNFILLED_ZONE_GERBER`), `LPC`/`LPD` clear polarity, mask dam, and PTH annular ring gate | `scripts/sentinel_drc.py`<br>`scripts/verify.sh`<br>`scripts/spice_mc_gate.py`<br>`scripts/quarantine_review.py`<br>`scripts/jlc_order_gate.py`<br>`scripts/fab_geometry_gate.py` |

---

## Unified Semantic Exit Code Contract (Precedence: `5 > 1 > 4 > 3 > 6 > 0`)

| Exit Code | Status | Meaning |
| :-: | :--- | :--- |
| `0` | `PASS` | All executed stages passed; DRU sentinel fired; parity intact *(check `release_ready` vs `local_checks_passed`)* |
| `1` | `TOOL_MISSING_FAIL_CLOSED` | Required binary/library missing — **never silently skip and claim green** |
| `2` | `CLAUDE_HOOK_BLOCK` | Under `verify.sh --claude-hook`, blocks Claude Code `Stop`/`PostToolUse` hooks |
| `3` | `DESIGN_VIOLATION` | Real ERC/DRC/parity/pin-function/DFM/VIPPO/unfilled-zone-Gerber/SPICE-corner/orderability defect |
| `4` | `VALIDATION_INCOMPLETE` | Parse/timeout/unknown rc, missing SCH, empty/failed XML, `PARSER_SUSPECT`, KiCad #23339 sentinel miss, `CANNOT_VERIFY`, or unresolved quarantine |
| `5` | `UNSOUND_TAMPER` | `.kicad_pro`/`.kicad_dru`/netclass rule relaxation, exclusion inflation, illegal waiver, or `--generate-oracle` under `PCB_AGENT_MODE=1` |
| `6` | `EXTERNAL_CONFIRMATION` | 4L VIPPO manual quote (`fee_usd=null`), live stock/JLCDFM check, or unapproved CPL 3D rotation signoff |

---

## Quick Start

### 1. Install Cross-Harness Skills & Inspect Per-Stage Capabilities
```bash
# Preview first (optional), then install safely (backs up any unmanaged existing directories)
./scripts/install.sh --dry-run
./scripts/install.sh --copy

# Inspect available binaries, Python packages, and per-stage readiness
./scripts/check_toolchain.sh
./scripts/check_toolchain.sh --json
```
*(Global `~/.claude/settings.json` and `~/.codex/config.toml` are never modified. See `skills/pcb-verify-sim/references/HOOKS_AND_CI.md` for project-level `Stop`/`PostToolUse` hooks and Git `pre-commit` recipes.)*

### 2. Verify a 0→1 New Design (`new-audit` Mode — No Pre-Existing Oracle Needed)
```bash
~/.agents/skills/pcb-verify-sim/scripts/verify.sh \
  --project-dir . \
  --mode new-audit \
  --tier release \
  --fab-gerber fab/gerbers.zip \
  --jlc-order fab/jlc_order_spec.json \
  --copper-oz 1.0 \
  --mask-color green
```
*(Reports `local_checks_passed: true`, `oracle_verified: false`, `release_ready: false` until human/CAM signoff or sealed oracle verification completes.)*

### 3. Verify an Existing Board / ECO (`modify` Mode with Read-Only External Oracle)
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
  --base-ref main
```

### 4. Run the Self-Contained Automated Evaluation & Anti-Reward-Hacking Suite
```bash
python3 evals/run_skill_eval.py   # or pcb-python evals/run_skill_eval.py
```
Runs 100% self-contained synthetic regression and negative anti-reward-hacking tests with strict `PASS / FAIL / NOT_RUN / ERROR` reporting (zero skips counted as PASS).

---

## Changelog & License

- Release history: [CHANGELOG.md](CHANGELOG.md)
- License: MIT License — see [LICENSE](LICENSE)

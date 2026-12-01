# PCB Agent Skills v3 (`pcb-agent-skills`)

**Production-grade, cross-harness (Antigravity / Claude Code / Codex) 0→1 PCB design, JLCPCB orderability, and anti-reward-hacking verification skills for KiCad 10.**

自律 PCB 設計エージェント（Antigravity / Claude Code / Codex）向けに、**0→1 新規設計〜JLCPCB 実発注レベル**までを一気通貫で検証する 4 分割スキルセット＋**11 本の決定論的 Python/Bash ゲート**＋**反リワードハッキング回帰評価スイート**をまとめた独立配布リポジトリです。

---

## 0→1 End-to-End 6-Stage Workflow & 4-Split Skill Layout

| Skill | Stages & Responsibility | Executable Scripts |
| :--- | :--- | :--- |
| **`pcb-schematic-datasheet`** | **Stages 1–2**: Quantitative `pdftotext` datasheet grounding (rejects bare headings, `CANNOT_VERIFY` exit 4); `parts.lock.json` validation (`jlc-catalog` 0.02 s offline lookup, `kicad-sym-pack`, mechanical symbol-vs-footprint pin/pad matching, MLCC `1.5–2×` derating & dielectric gate); deterministic `kce sch apply --stable-uuids` / `SKiDL`; ERC + `kicad-happy` + KLC + firmware pinout diff | `scripts/extract_datasheet_facts.py`<br>`scripts/parts_lock.py` |
| **`pcb-floorplan`** | **Stage 3**: Neuro-symbolic constraint placement (`intent.json`/`groups.json`); OR-Tools CP-SAT pure feasibility + intra-`rigid_block` non-overlap + `>70%/85%` utilization pre-gate + minimal UNSAT conflict core; 2D Neumann Green's function thermal surrogate ($T_{\text{board}}$ vs $T_j$ + cooling sanity); physical DFM/JLCPCB package-pair spacing/MLCC edge/0402 tombstone/mounting-hole/VIPPO (`via` + internal `PTH`) gate; deterministic Zero Silkscreen-on-Pad placer (`0.10 mm` grid, `0°/90°`) | `scripts/unsat_check.py`<br>`scripts/thermal_green2d.py`<br>`scripts/placement_dfm_gate.py`<br>`scripts/silk_placer.py` |
| **`pcb-route`** | **Stage 4**: Universal EMC/SI routing rules (SW node, hot loop, low-ESL bypass, Kelvin sense, 3W & zero broadside crosstalk, `Terminal→TVS→R→IC`, 50 Ω CPWG + $\lambda/20$ via fence); `krt-route --escalation none`; `tracemaker route` primary / `kce pcb dsn` + `freerouting-cli` v2.6.0 fallback; return-path + `check_weird.py` hygiene; `--refill-zones` DRC + atomic rollback | *(see `references/COMMANDS.md`)* |
| **`pcb-verify-sim`** | **Stages 5–6**: Fail-closed unified gate (`verify.sh`, strict precedence `5>1>4>3>6>0`, unknown rc → `4`); $O(N)$ unary `.kicad_dru` sentinel (KiCad #23339) + `--schematic-parity` + XML-vs-PCB pad cross-check + out-of-workspace read-only oracle (`min`/`max`/`condition`/`layer`/order/SHA-256); $2^k$ opposite-corner `ngspice` Monte Carlo + joint yield; fail-closed quarantine triage; JLCPCB 11-row Economic matrix + exact `Decimal` fees + `BOM==CPL`; `gerbonara` real-Gerber X2/mask-dam/silkscreen gate; JLCDFM + human signoff | `scripts/sentinel_drc.py`<br>`scripts/verify.sh`<br>`scripts/spice_mc_gate.py`<br>`scripts/quarantine_review.py`<br>`scripts/jlc_order_gate.py`<br>`scripts/fab_geometry_gate.py` |

---

## Unified Semantic Exit Code Contract (Fail-Closed Precedence: `5 > 1 > 4 > 3 > 6 > 0`)

| Exit Code | Status | Meaning |
| :-: | :--- | :--- |
| `0` | `PASS` | All executed gates passed; DRU sentinel fired; parity & oracle intact |
| `1` | `TOOL_MISSING_FAIL_CLOSED` | Required binary/library missing — **never silently skip and claim green** |
| `2` | `CLAUDE_HOOK_BLOCK` | Under `verify.sh --claude-hook`, blocks Claude Code `Stop`/`PostToolUse` hooks |
| `3` | `DESIGN_VIOLATION` | Real ERC/DRC/parity/pin-mismatch/DFM/VIPPO/SPICE/Gerber/Economic-matrix defect |
| `4` | `VALIDATION_INCOMPLETE` | Parse/timeout/unknown rc (`124`/`137` etc.), missing SCH, KiCad #23339 sentinel miss, `CANNOT_VERIFY`, or unresolved quarantine |
| `5` | `UNSOUND_TAMPER` | `.kicad_pro`/`.kicad_dru` rule relaxation (`min`/`max`/condition/layer), exclusion inflation, or illegal/wildcard waiver |
| `6` | `EXTERNAL_CONFIRMATION` | 4L VIPPO manual quote (`fee_usd=null`), live stock/JLCDFM check, or CPL 3D rotation signoff pending |

---

## Quick Start

### 1. Install Cross-Harness Skills & Verify Toolchain
```bash
./scripts/install.sh --copy
./scripts/check_toolchain.sh
```
*(Global `~/.claude/settings.json` and `~/.codex/config.toml` are never modified. See `skills/pcb-verify-sim/references/HOOKS_AND_CI.md` for project-level `Stop`/`PostToolUse` hooks and Git `pre-commit` recipes.)*

### 2. Lock an Out-of-Workspace Read-Only Oracle
```bash
ORACLE_DIR="$HOME/.local/state/my-board-oracle"
mkdir -p "$ORACLE_DIR"
pcb-python ~/.agents/skills/pcb-verify-sim/scripts/sentinel_drc.py \
  --pcb board.kicad_pcb \
  --generate-oracle "$ORACLE_DIR/drc_oracle.json"
chmod 444 "$ORACLE_DIR/drc_oracle.json"
chmod 555 "$ORACLE_DIR"
```

### 3. Run Unified Verification Gate
```bash
PCB_ORACLE_DIR="$ORACLE_DIR" \
  ~/.agents/skills/pcb-verify-sim/scripts/verify.sh \
  --project-dir . \
  --require-oracle \
  --check-weird \
  --placement-dfm \
  --jlc-order fab/jlc_order_spec.json \
  --fab-gerber fab/gerbers.zip \
  --sim-spec sim/startup.sim.json
```

### 4. Run the Self-Contained 14-Case v3 Evaluation & Anti-Reward-Hacking Suite
```bash
pcb-python evals/run_skill_eval.py
```
Reports strict per-case `PASS / FAIL / NOT_RUN / ERROR` verdicts (zero skipped-as-PASS illusions) covering YAML/CLI hygiene, all 11 gate scripts, negative anti-reward-hacking counterexamples (`diff_pair_uncoupled` max relaxation, DRU `(condition "false")`, silent parity skip, unknown rc `124`/`137`, same-coord rigid-block overlap, `sources=[]` thermal, heading-only datasheet, 8-pin→16-pin mismatch, `via` + footprint-internal `PTH` VIPPO, JLCPCB 11-row Cartesian traps & 4L VIPPO `exit 6`, `gerbonara` Gerber X2/dam/silk defects, typo schema & `dru_constraint_relaxed` waiver tamper, and $2^k$ opposite-corner SPICE joint yield).

---

## License

MIT License — see [LICENSE](LICENSE).

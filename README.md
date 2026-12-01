# PCB Agent Skills v2 (`pcb-agent-skills`)

**Production-grade, cross-harness (Antigravity / Claude Code / Codex) PCB design & anti-reward-hacking verification skills for KiCad 10.**

自律 PCB 設計エージェント（Antigravity / Claude Code / Codex）向けの 4 分割スキルセット＋**反リワードハッキング検証ハーネス**・**データシート原文照合ゲート**・**`ngspice` モンテカルロ歩留まりゲート**・**誤検知検疫ゲート**・**自動評価ベンチマーク**をパッケージ化した独立配布リポジトリです。

---

## Architecture / 4-Split Skill Layout

| Skill | Responsibility / 役割 | Executable Scripts |
| :--- | :--- | :--- |
| **`pcb-schematic-datasheet`** | Datasheet PDF grounding with page-numbered verbatim quotes & `CANNOT_VERIFY` gate; circuit-as-code (`atopile`/`SKiDL`/`kce --stable-uuids`); pre-layout ERC/`kicad-happy`/KLC/firmware pinout audit | `scripts/extract_datasheet_facts.py` |
| **`pcb-floorplan`** | Neuro-symbolic constraint placement (`intent.json`/`groups.json`); critical-20% lock + MLCC edge keepout ($\ge 1.5\;\text{mm}$) + rigid subcircuit protection; OR-Tools CP-SAT minimal UNSAT conflict core; 2D Neumann Green's function thermal surrogate | `scripts/unsat_check.py`<br>`scripts/thermal_green2d.py` |
| **`pcb-route`** | Staged autorouting (L2 GND plane & ESD order first → `KiCadRoutingTools` with `--escalation none` → `TraceMaker` primary / `freerouting-cli` v2.6.0 fallback with KiCad 10 DSN guard); return-path & `check_weird.py` copper hygiene; atomic reload rollback | *(see `references/COMMANDS.md`)* |
| **`pcb-verify-sim`** | Fail-closed anti-reward-hacking gate: $O(N)$ unary `.kicad_dru` sentinel (KiCad #23339 guard), out-of-workspace read-only `PCB_ORACLE_DIR` tamper check, seeded `ngspice` Monte Carlo yield gate, false-positive quarantine triage, Gerber X2 `.gbrjob` inner-layer audit, JLCDFM + human fab signoff | `scripts/sentinel_drc.py`<br>`scripts/verify.sh`<br>`scripts/spice_mc_gate.py`<br>`scripts/quarantine_review.py` |

---

## Semantic Exit Code Contract (Fail-Closed / 反リワードハッキング規約)

| Exit Code | Status | Meaning |
| :-: | :--- | :--- |
| `0` | `PASS` | All required checks executed & passed; `.kicad_dru` sentinel fired; oracle intact |
| `1` | `TOOL_MISSING_FAIL_CLOSED` | Required binary/solver missing — **never silently skip and report green** |
| `2` | `CLAUDE_HOOK_BLOCK` | Under `verify.sh --claude-hook`, blocks Claude Code `Stop`/`FileChanged` and forces fix |
| `3` | `DESIGN_VIOLATION` | Real ERC/DRC/unconnected/thermal/SPICE-yield/confirmed-defect failure |
| `4` | `VALIDATION_INCOMPLETE` | Parse/timeout error, `.kicad_dru` sentinel did not fire (KiCad #23339), or `CANNOT_VERIFY` |
| `5` | `UNSOUND_TAMPER` | `.kicad_pro`/`.kicad_dru` rule relaxation, severity downgrade, exclusion inflation, or illegal waiver |

---

## Quick Start / クイックスタート

### 1. Install Cross-Harness Skills
```bash
# Copies canonical skills into ~/.agents/skills/pcb-* and symlinks into ~/.claude/skills & ~/.codex/skills
./scripts/install.sh --copy

# Check installed KiCad 10 / solver / router / simulator toolchain
./scripts/check_toolchain.sh
```
*(Global `~/.claude/settings.json` and `~/.codex/config.toml` are never modified automatically. See `skills/pcb-verify-sim/references/HOOKS_AND_CI.md` for project-level `Stop`/`FileChanged` hooks and Git `pre-commit` recipes.)*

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

### 3. Run Unified Verification Gate (DRC + ERC + Oracle + `kicadiff` + SPICE Monte Carlo)
```bash
PCB_ORACLE_DIR="$ORACLE_DIR" \
  ~/.agents/skills/pcb-verify-sim/scripts/verify.sh \
  --project-dir . \
  --require-oracle \
  --base-ref main \
  --sim-spec sim/startup_latch.sim.json
```

### 4. Run the Automated 10-Case Evaluation Benchmark Suite
```bash
pcb-python evals/run_skill_eval.py
```
Covers:
1. $O(N)$ unary sentinel DRC (<15 s on 238-footprint 4-layer PCB) + KiCad #23339 silent-ignore guard (`exit 4`)
2. Out-of-workspace oracle tamper detection (`.kicad_pro` relaxation & exclusion inflation → `exit 5`)
3. Claude Code `Stop` hook enforcement (`--claude-hook` → `exit 2` on tamper, `0` & zero `.kicad_prl` leak on intact)
4. OR-Tools CP-SAT minimal UNSAT conflict core + tight intra-`rigid_block` exemption (`unsat_check.py`)
5. 2D Neumann Green's function (`scipy.special.k0`) hotspot detection & thermal-spread $\Delta T$ validation (`thermal_green2d.py`)
6. Verbatim page-cited datasheet grounding & strict `CANNOT_VERIFY` blocking (`extract_datasheet_facts.py`)
7. Live `ngspice` seeded Monte Carlo yield gate: failing baseline (`exit 3`) vs passing fix (`exit 0`) (`spice_mc_gate.py`)
8. False-positive quarantine triage (`confirmed[]` / `false_positive[]` / `quarantined[]`) & hard-rule waiver tamper rejection (`exit 5`) (`quarantine_review.py`)
9. Gerber `.gbrjob` vs X2 inner-layer (`L2`/`L3` vs `L5`/`L7`) regression detection
10. Unified `verify.sh --sim-spec` single-command DRC + ERC + Oracle + `ngspice` Monte Carlo gate (`exit 3` on failing sim, `exit 0` on passing sim)

---

## License

MIT License — see [LICENSE](LICENSE).

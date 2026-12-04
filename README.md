# PCB Agent Skills (`pcb-agent-skills`)

[![Version](https://img.shields.io/badge/version-v7.1.0-blue.svg)](CHANGELOG.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![KiCad](https://img.shields.io/badge/KiCad-9%20%26%2010-314CB0.svg)](https://www.kicad.org/)
[![Evals](https://img.shields.io/badge/evals-78%2F78%20PASS-brightgreen.svg)](evals/run_skill_eval.py)
[![P0 Suite](https://img.shields.io/badge/P0%20injection-30%2F30%20TP%20%7C%200%20FP-brightgreen.svg)](evals/run_p0_injection_suite.py)
[![Skill Footprint](https://img.shields.io/badge/SKILL.md-11.4%20KB%20total-informational.svg)](skills/)

**Verification-first, fail-closed KiCad 9 & 10 PCB design, placement, routing, multi-physics verification, and host-sealed release signoff skills for autonomous coding agents (Antigravity, Claude Code, Codex, Cursor).**

自律 AI エージェント向けの **KiCad 9 / 10 フルスタック PCB 設計・検証スキル集**（MIT ライセンス）です。統一 CLI **`pcbx`** と純標準ライブラリ MIT コア **`core/pcbkit`** を中核に、**3 段階部品配置エンジン**、**パワーベタ先行合成＆6 アルゴリズム配線・銅箔修復スイート**、**大域 CP-SAT シルク配置**、**回路図・3D・挿抜方向・銅箔の視覚品質ゲート**、**CAD 直結マルチフィジックス並列検証**、**別 UID ホスト封印監査** を提供します。

---

## Real Autonomous 0→1 PCB Outputs (Designed End-to-End by AI Agents)

Every board below was synthesized autonomously from a plain-text specification + a 3D STEP enclosure file into KiCad 10 schematics, placed & routed 4-layer PCBs, Gerbers, BOM/CPL, and unretouched `kicad-cli` orthographic renders (all counts verified directly against `.kicad_pcb` / `drc.json`; **host signoff (`release_ready=true`) is reserved for external hardware review**):

<table>
  <tr>
    <td align="center" width="50%">
      <img src="docs/images/rtd_frontend_top.png" alt="Precision 4-Wire RTD Instrumentation Front-End Top" width="100%" /><br/>
      <b>1. Precision 4-Wire RTD Front-End (Top) — Fabrication Candidate</b><br/>
      <sub>57 footprints (53 assembled RefDes) · 4L 1 oz · <b>0 ERC / 0 DRC errors / 0 warnings / 0 opens</b> · left-to-right Kelvin RTD → ESD → mux → 24-bit ADC → MCU</sub>
    </td>
    <td align="center" width="50%">
      <img src="docs/images/rtd_frontend_bottom.png" alt="Precision 4-Wire RTD Instrumentation Front-End Bottom" width="100%" /><br/>
      <b>1. Precision 4-Wire RTD Front-End (Bottom)</b><br/>
      <sub>1,093 segments · 213 total vias · 53/53 assembled RefDes visible · return-path gate PASS (known v7.0 caveats: SWD/SPI silk offset &amp; tight mux spacing → enforced in v7.1)</sub>
    </td>
  </tr>
  <tr>
    <td align="center" width="50%">
      <img src="docs/images/canfd_gateway_top.png" alt="4-Channel CAN-FD Gateway (2 Isolated + 2 Common-Ground) Top" width="100%" /><br/>
      <b>2. 4-Ch CAN-FD Gateway — 2 Isolated + 2 Common-Ground (Top)</b><br/>
      <sub>94 footprints (90 assembled RefDes) · 4L 1 oz · <b>0 ERC / 0 DRC errors / 5 silk warnings / 0 opens</b> · SOIC-16W transceivers straddling CAN1/CAN2 isolation barrier</sub>
    </td>
    <td align="center" width="50%">
      <img src="docs/images/canfd_gateway_bottom.png" alt="4-Channel CAN-FD Gateway (2 Isolated + 2 Common-Ground) Bottom" width="100%" /><br/>
      <b>2. 4-Ch CAN-FD Gateway (Bottom)</b><br/>
      <sub>645 segments · 89 vias · two isolated CAN1/CAN2 islands with tucked split-termination passives (release on hold: thermal/EMC &amp; cross-moat R13 silk → locked by v7.1)</sub>
    </td>
  </tr>
  <tr>
    <td align="center" width="50%">
      <img src="docs/images/balanced_dac_top.png" alt="24V Isolated Balanced Stereo DAC Top" width="100%" /><br/>
      <b>3. 24V Isolated Balanced Stereo DAC (Top)</b><br/>
      <sub>100 footprints (93 assembled RefDes) · 4L 1 oz · <b>0 ERC / 0 DRC errors / 0 warnings / 0 opens</b> · 3 fiducials · dual balanced outputs (v7.0 caveats: legacy board title silk &amp; 3D-occluded J3 RefDes → caught by v7.1 silk &amp; visual gates)</sub>
    </td>
    <td align="center" width="50%">
      <img src="docs/images/balanced_dac_bottom.png" alt="24V Isolated Balanced Stereo DAC Bottom" width="100%" /><br/>
      <b>3. 24V Isolated Balanced Stereo DAC (Bottom)</b><br/>
      <sub>1,315 segments · 143 vias · primary-to-secondary DC-DC isolation moat (release on hold: USB pair coupling 63.5% vs 80% target &amp; edge-parked passive RefDes → bounded in v7.1)</sub>
    </td>
  </tr>
</table>

### Caught by `pcbx`: Fail-Closed Release-Hold Case Study

At thumbnail scale, an unverified 3D render can look plausible even when a board has real electrical or mechanical defects. Below is an unretouched v7.0 4-layer 2 oz power-controller run that **`pcbx` explicitly blocked (`exit 5 UNSOUND_TAMPER`, `release_ready=false`)** instead of silently shipping:

<table>
  <tr>
    <td align="center" width="50%">
      <img src="docs/images/power_buck_2oz_top.png" alt="48V 10A 4-Layer 2oz Power Controller Release-Hold Case Study Top" width="100%" /><br/>
      <b>Blocked Run: 48V→12V 2 oz Power Controller (Top — Release Hold)</b><br/>
      <sub>87 footprints · 4L 2 oz · <b>0 ERC / 3 DRC errors / 13 warnings / 1 open (`/VAUX`)</b> · missing 3D model on USB-C `J3` · narrow 1.5 mm power traces instead of 10 A pours</sub>
    </td>
    <td align="center" width="50%">
      <img src="docs/images/power_buck_2oz_bottom.png" alt="48V 10A 4-Layer 2oz Power Controller Release-Hold Case Study Bottom" width="100%" /><br/>
      <b>Blocked Run: 48V→12V 2 oz Power Controller (Bottom — Exit 5)</b><br/>
      <sub>747 segments · 184 vias · <b>Blocked by `pcbx`</b>: post-route drill-rule edit (`UNSOUND_TAMPER`), `9.25 mm³` J4 housing collision, thermal exceedance, and stale MCAD report</sub>
    </td>
  </tr>
</table>

> **Why we show caveats and blocked runs openly:** A multi-model pixel-level audit of 22 autonomous runs exposed the exact gap between *"passes ERC/DRC"* and *"senior-EE build-ready"* (inward-facing screw terminals, long-tether silkscreen, narrow power traces, and stub-heavy schematics). **`v7.1.0`** converts every single one of those findings into deterministic `pcbx` gates + a mandatory Senior-EE visual signoff checklist.

---

## Without Skills vs. With `pcb-agent-skills`

AI エージェントに **スキルなしで PCB 設計を丸投げした場合** と、**`pcb-agent-skills` を導入した場合** の決定的な違いです。

| Stage | Without Skills (Vanilla AI Agent) | With `pcb-agent-skills` (`pcbx` v7) |
| :--- | :--- | :--- |
| **Part Selection & Schematics** | Hallucinates IC pin numbers, downloads HTML pages instead of PDFs, or dumps pin-to-label "label-soup" spreadsheets with colliding text and empty hierarchical boxes. | **`pcbx fetch-datasheet`** + **`pcbx datasheet attest`** (SHA-256 visual pinout) + **`pcbx lock check`** + **`pcbx check sch-visual`** (direct intra-block wire ratio, `power:*` symbols, hierarchical sheet pins, and SVG/text collision DRC). |
| **Mechanical Fit & Placement** | Places tall parts under low lids, flips screw terminals 180° inward, drops 3D models to bare pads, or runs needless double-sided reflow for a few passives. | **Minute-1 STEP height keepouts** + **3-Stage `pcbx place solve`** (Laplacian → CP-SAT/CEGAR → LNS) + **`pcbx check dfm` / `mcad`** (outward connector mating vectors, `>= 4 mm` wire-entry corridors, 3D model completeness, and OCCT counterfactual fit checks). |
| **Routing & Copper Quality** | Routes 10 A through skinny 1.5 mm traces or a single via, runs signals under switching inductors, puts mounting holes inside isolation moats, or leaves hidden opens. | **Isolated `BoardTransaction`** + **`pcbx route power-pour`** (pre-route IPC-2152 copper polygons & inductor keepouts) + **6-Algorithm `pcbx route`** (`fanout`, `run`, `clean`, `stitch`, `via-bank`) + **`pcbx check copper`** (zone unity, barrier/creepage pinch, Kelvin symmetry, zero-opens export gate). |
| **Silkscreen** | Hides RefDes to silence DRC, parks labels 40+ mm away along board edges, jumps labels across isolation moats, or swaps `SPI`/`SWD` port legends. | **Association-bounded CP-SAT `pcbx silk place`** (`<= 2.5 mm` passive / `<= 4.0 mm` IC tether, same-moat domain lock, 3D body overhang avoidance, colinear connector order, and functional legend collision/anchor checks) + Gerber medial-axis checks. |
| **Simulation & Visual Signoff** | Writes detached toy SPICE, skips thermal enclosure rise, or declares victory from JSON without ever looking at separate copper layers or 3D zooms. | **CAD-bound SPICE / DC-IR / PDN / 2D & 3D Thermal / EMC / Eye** + **`pcbx inspect`** (schematic, per-layer copper + magenta ratsnest, orthographic 3D, connector/worst-silk zoom crops) audited against **[Senior-EE Visual Signoff](references/VISUAL_SIGNOFF.md)**. |
| **Verification & Anti-Cheat** | Edits `.kicad_pro` (`rule_severities: ignore`), loosens spec thresholds until green, ships stale reports from an earlier board revision, or gives up early on localized errors. | **12-stage parallel cached `pcbx verify`** (`75–84×` warm speedup), sanitized `.kicad_pro` + `erc.pin_map` audit, universal `pcb_sha256` freshness check, hash-chained threshold ledger, `CONTINUE:` recovery directives, and **separate-UID `host/pcbx-release-audit`** HMAC signoff. |

---

## How an AI Agent Designs a Board Step-by-Step (0→1 Flow)

You give your AI agent a normal hardware brief (e.g., *"Design a 4-layer isolated industrial gateway in `mcad/enclosure.step`"*). Here is the exact closed-loop workflow the 4 skills drive automatically:

```mermaid
flowchart LR
    P0["User Prompt<br/>+ enclosure.step"] --> P1["Phase 1: Ground & Lock<br/>fetch-datasheet / attest<br/>parts.lock + ERC=0<br/>ir build + intent init"]
    P1 --> P2["Phase 2: 3D Keepouts & Place<br/>mcad --export-height-keepouts<br/>pcbx place solve<br/>(Laplacian → CP-SAT/CEGAR → LNS)"]
    P2 --> P3["Phase 3: Route & Repair<br/>route fanout → route run<br/>route clean → route stitch<br/>route via-bank"]
    P3 --> P4["Phase 4: Silk & Physics<br/>silk place (100% RefDes)<br/>SPICE / DC-IR / PDN / EMC<br/>Thermal 2D/3D / MCAD / Fab"]
    P4 --> P5["Phase 5: 12-Stage Verify<br/>pcbx verify --tier milestone<br/>pcbx next / status --write<br/>(fix loop via CONTINUE:)"]
    P5 --> P6["Phase 6: Deliverables & Seal<br/>Gerbers / BOM / CPL / Renders<br/>host/pcbx-release-audit<br/>(External Separate-UID HMAC)"]
```

### Concrete Agent Session Walkthrough

1. **Phase 1 — Datasheet Grounding, Deterministic Schematic & Unified Intent**
   - The agent checks the environment (`pcbx doctor`), fetches real vendor PDFs (`pcbx fetch-datasheet --lcsc ...`), attests IC pinouts against rendered PDF pages (`pcbx datasheet attest`), locks verified parts (`pcbx lock check`), generates a 0-ERC KiCad 10 schematic, and builds the single canonical intermediate representation + design contract:
     ```bash
     pcbx ir build --project-dir .
     pcbx intent init --project-dir .
     pcbx intent check --project-dir . --strict
     ```
2. **Phase 2 — Minute-1 Enclosure Keepouts & 3-Stage Placement**
   - Before moving a single footprint, the agent extracts exact stepped-ceiling & standoff-boss height keepouts from `mcad/enclosure.step` (`pcbx check mcad --export-height-keepouts`) and solves a collision-free, low-HPWL placement:
     ```bash
     pcbx place solve --from-pcb board.kicad_pcb --height-keepouts verify/keepouts.json --mode synthesize --apply-pcb board.kicad_pcb
     pcbx place solve --from-pcb board.kicad_pcb --height-keepouts verify/keepouts.json --mode refine --apply-pcb board.kicad_pcb
     ```
   - If a constraint is infeasible, `unsat_check` returns an exact `sufficient_conflict_core` and quantitative `relaxation_suggestions[]` instead of a blind timeout.
3. **Phase 3 — Isolated Transaction Routing & Pure-MIT Copper Repair**
   - Every routing attempt runs inside an isolated `BoardTransaction` snapshot—never leaving a half-corrupted `.kicad_pcb` on disk:
     ```bash
     pcbx route fanout --pcb board.kicad_pcb
     pcbx route run --pcb board.kicad_pcb --layers auto --lock-coupled-diff-pairs
     pcbx route clean --pcb board.kicad_pcb
     pcbx route stitch --pcb board.kicad_pcb --stitch-nets GND
     pcbx route via-bank --pcb board.kicad_pcb --via-bank-net VBUS --via-bank-target-a 10.0
     ```
4. **Phase 4 — Global CP-SAT Silkscreen & CAD-Bound Physics Checks**
   - `pcbx silk place --pcb board.kicad_pcb --normalize-font --fix-graphic-stroke` places every RefDes cleanly without hiding a single assembled part.
   - All physics gates (`pcbx check spice`, `dc-ir`, `pdn`, `return`, `emc`, `thermal --fidelity fast|fem`, `mcad`, `fab`) validate against the actual `.kicad_sch`, `.kicad_pcb`, and exported Gerbers.
5. **Phase 5 — 12-Stage Parallel Cached Verification & Self-Recovery Loop**
   - The agent runs `pcbx verify --project-dir . --tier milestone`. Unchanged stages hit content-addressed cache (`~0.15 s` vs `~14 s` cold).
   - If anything fails, `pcbx` prints machine-readable `stdout` JSON plus concise `stderr` guidance:
     ```text
     CONTINUE: pcbx check emc --pcb board.kicad_pcb --spec specs/emc_spec.json
     PCBX_RESULT verb=verify status=DESIGN_VIOLATION exit=3 scope=board budget=842s/2400s
     ```
   - The agent follows `CONTINUE:` / `pcbx next` and updates `STATUS.md` (`pcbx status --write`) until every gate is green.
6. **Phase 6 — Manufacturing Package & Separate-UID Host Release Signoff**
   - The agent exports JLCPCB-ready Gerbers, drills, BOM, CPL, and top/bottom 3D PNG renders.
   - Outside the agent's write permissions, a human or CI runner seals the release:
     ```bash
     host/pcbx-release-audit \
       --workspace /path/to/readonly-workspace \
       --isolation uid \
       --hmac-key-file "$HOME/.local/state/pcb-attestations/host_hmac.key" \
       --out "$HOME/.local/state/pcb-attestations/release_attestation.json"
     ```

---

## What Is `pcbx`?

`pcbx` ([bin/pcbx](bin/pcbx)) is this repository's **pure-MIT unified CLI frontend** (like `git` or `cargo` for PCB agent workflows):

- **One entrypoint** for every design stage: `doctor`, `ir build`, `intent init|check`, `fetch-datasheet`, `datasheet facts|attest`, `lock check`, `place solve`, `route power-pour|fanout|run|clean|stitch|via-bank`, `silk place`, `check <gate>` (incl. `sch-visual`, `copper`, `dfm`, `mcad`, `dc-ir`, `pdn`, `emc`, `return`, `thermal`, `spice`, `fab`), `verify`, `inspect`, `next`, `status`, `archive`, `explain <CODE>`.
- **Zero-noise machine contract**: pure JSON on `stdout`, plus `PCBX_RESULT ... budget=<elapsed>s/<total>s` and `CONTINUE:` on `stderr`.
- **Tamper-evident ledger**: automatically logs attempts and numeric thresholds to `.pcbx/ledger.jsonl`.
- **Full backward compatibility**: every underlying script under `skills/*/scripts/*.py` and `verify.sh` remains directly callable.

---

## Quick Install

### Option A: Vercel `skills.sh` CLI + Local `pcbx` Toolchain
```bash
# 1. Install all 4 skills into your agent harness (.agents/skills, .claude/skills, .codex/skills, ...)
npx skills add Aero123421/pcb-agent-skills

# 2. Install pcbx, pure-MIT core/pcbkit, host/pcbx-release-audit, and KiCad/solver helpers
git clone https://github.com/Aero123421/pcb-agent-skills.git
cd pcb-agent-skills
./scripts/install.sh --copy --with-tools --with-kicad-share
```
> **Note:** `npx skills add` installs only `skills/<name>/` directories. Step 2 installs `bin/pcbx`, `core/pcbkit/`, `adapters/`, `host/pcbx-release-audit`, and optional solver helpers.

### Option B: Ask Your AI Coding Agent to Install Everything
Paste this directly into Antigravity, Claude Code, or Codex:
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

## The 4 Skills (`11.4 KB` Combined Token Budget)

All 4 `SKILL.md` files stay strictly under `3.0 KB` each (`11,407 B` combined, `-65%` vs v6.2, `<= 250`-char YAML descriptions), embedding a one-sentence anti-abort rule, linking to `pcbx explain <CODE>` (391 registered codes), and loading the Senior-EE [Visual Signoff Checklist](references/VISUAL_SIGNOFF.md) on demand.

| Skill | Size | Scope & Key Capabilities | Primary `pcbx` Commands |
| :--- | :---: | :--- | :--- |
| **[`pcb-schematic-datasheet`](skills/pcb-schematic-datasheet/SKILL.md)** | 2.7 KB | Bounded 20 s PDF fetch (`--lcsc` + CDN fallback), L1–L6 extraction + multi-page SHA-256 visual `--attest`, `parts.lock.json` checks, schematic visual/wire-ratio DRC (`sch-visual`), Design IR & unified 7-section `design.intent.json` | `pcbx fetch-datasheet`<br>`pcbx datasheet facts\|attest`<br>`pcbx lock check`<br>`pcbx check sch-visual`<br>`pcbx ir build` / `intent init\|check` |
| **[`pcb-floorplan`](skills/pcb-floorplan/SKILL.md)** | 2.9 KB | Minute-1 STEP height-keepout extraction, 3-stage CP-SAT/CEGAR/LNS placement, connector mating-vector & 3D model completeness checks, 2D thermal, DFM, and association-bounded CP-SAT silkscreen (`<= 2.5/4.0 mm` tether, domain lock, 3D overhang avoidance) | `pcbx check mcad\|thermal\|dfm`<br>`pcbx place solve`<br>`pcbx silk place` |
| **[`pcb-route`](skills/pcb-route/SKILL.md)** | 2.9 KB | Isolated `BoardTransaction` routing, pre-route IPC-2152 `power-pour` + inductor keepouts, coupled octilinear diff-pair chains + trombone skew, 2 oz staggered fanout, copper/isolation/Kelvin audit (`check copper`), cleaner, `polylabel` stitcher, via-bank, return-path & EMC/SI | `pcbx route power-pour\|fanout\|run`<br>`pcbx route clean\|stitch\|via-bank`<br>`pcbx check copper\|return\|emc` |
| **[`pcb-verify-sim`](skills/pcb-verify-sim/SKILL.md)** | 2.9 KB | 12-stage parallel content-addressed cached verification (`75–84×` warm speedup), sanitized `.kicad_pro` DRC/ERC + `erc.pin_map` audit, CAD-bound SPICE / DC-IR / PDN / 3D Thermal FEM / Eye / Fab / Stencil / JLC, `pcbx inspect` visual signoff pack, `next`/`status`, and external host release audit | `pcbx verify` / `inspect`<br>`pcbx next` / `status`<br>`pcbx check spice\|dc-ir\|pdn\|fab`<br>`host/pcbx-release-audit` |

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

## Automated Verification Suites

Run both self-contained suites locally (verified 100% PASS on both repo `skills/` and installed `~/.agents/skills/`):

```bash
# 78-case deterministic & live-solver regression suite (78/78 PASS)
pcb-python evals/run_skill_eval.py

# 30-class P0 hardware, visual & anti-cheat defect injection benchmark (30/30 TP, 0/30 FP)
pcb-python evals/run_p0_injection_suite.py
```

---

## Documentation, Contributing & License

- **Senior-EE Final Visual Signoff Checklist (`v7.1.0`)**: [references/VISUAL_SIGNOFF.md](references/VISUAL_SIGNOFF.md)
- **Canonical v7 Schemas & Report Envelope**: [references/SCHEMAS.md](references/SCHEMAS.md)
- **Two-Layer Host Release Signoff, Oracle Modes & CI Hooks**: [references/HOOKS_AND_CI.md](references/HOOKS_AND_CI.md)
- **KiCad 9/10, OCCT 8, SWIG & MIT-Boundary Gotchas**: [references/TOOLCHAIN_GOTCHAS.md](references/TOOLCHAIN_GOTCHAS.md)
- **Contributing Guide & Anti-Overfit Policy**: [CONTRIBUTING.md](CONTRIBUTING.md)
- **Full Release History (`v1.0` – `v7.1.0`)**: [CHANGELOG.md](CHANGELOG.md)
- **License**: MIT License — see [LICENSE](LICENSE)

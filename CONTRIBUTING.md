# Contributing to `pcb-agent-skills`

Thank you for contributing to `pcb-agent-skills`! This repository provides universal, fail-closed KiCad 9/10 PCB design, placement, routing, multi-physics verification, and host-sealed release signoff skills for autonomous agents across Antigravity, Claude Code, Codex, and Cursor.

## Core Design Principles

1. **Zero Overfitting (Universal Physics & EDA Contracts Only)**
   - Never hardcode specific project names, benchmark board titles, specific IC part numbers, or fixed board dimensions into any `SKILL.md`, `README.md`, `references/*.md`, `core/`, `bin/`, `host/`, or gate script.
   - All rules must express general electrical engineering physics, KiCad 9/10 file/CLI contracts, or documented fabrication/assembly constraints.
2. **Pure-MIT Core Boundary (`core/pcbkit/` & `bin/pcbx`)**
   - Every `.py` module under `core/pcbkit/` MUST use Python 3 standard library imports only (zero third-party, GPL, or LGPL imports — enforced by AST scan in Eval Case 72).
   - Keep `pcbnew` SWIG operations isolated inside `adapters/kicad_edit_safe.py` and optional solvers behind subprocess boundaries. Never introduce `FastHenry2`, `KiPI`, or `Triangle`.
3. **Zero Host-Specific Paths**
   - Never commit absolute user paths (e.g. `/home/<user>/...` or `/Users/<user>/...`), hardcoded Docker image names, or fixed shared `/tmp/<name>` filenames.
   - Use `#!/usr/bin/env python3`, `#!/usr/bin/env bash`, `$HOME`, `${XDG_DATA_HOME}`, `${PCB_TOOLS_PYTHON}`, `${PCB_KICAD_CLI}`, and private `tempfile.TemporaryDirectory()` / `mktemp -d` paths.
4. **Fail-Closed Verification & Explain Code Discipline**
   - Preserve the unified semantic exit code precedence:
     `5 (UNSOUND_TAMPER) > 1 (TOOL_MISSING) > 4 (VALIDATION_INCOMPLETE) > 3 (DESIGN_VIOLATION) > 6 (EXTERNAL_CONFIRMATION) > 0 (PASS)`.
   - Never silently default missing inputs, skipped release stages, unknown statuses, unparseable files, or missing tools to `0 (PASS)`.
   - Register every newly emitted finding/error code in `core/pcbkit/defaults.v7.json` under `explain_codes` so `pcbx explain <CODE>` maintains 100% coverage.
5. **Skill Frontmatter & Token Budget Compatibility**
   - Every `skills/pcb-*/SKILL.md` must have valid YAML frontmatter parsed by `yaml.safe_load`, matching its folder `name`, with a double-quoted `description <= 250` characters.
   - Keep each `SKILL.md <= 3,000` bytes and all 4 combined `<= 12,000` bytes (verified by Eval Case 71) and compatible with `npx skills add . --list`.

## Pull Request Checklist

Before opening a pull request, run all checks locally and ensure 100% PASS on both the repo and an installed copy:

```bash
# 1. Syntax checks across all Python and Bash scripts
python3 -m py_compile bin/pcbx host/pcbx-release-audit core/pcbkit/*.py adapters/*.py evals/*.py scripts/jlc-catalog scripts/kicad-sym-pack skills/*/scripts/*.py
bash -n scripts/install.sh scripts/check_toolchain.sh skills/pcb-verify-sim/scripts/verify.sh

# 2. Full 72-case deterministic & live-solver regression suite
pcb-python evals/run_skill_eval.py

# 3. Full 25-class P0 hardware & anti-cheat defect injection suite
pcb-python evals/run_p0_injection_suite.py

# 4. Verify clean install into a temporary HOME (both suites must pass 100%)
TMP_HOME="$(mktemp -d)"
HOME="$TMP_HOME" ./scripts/install.sh --copy --with-tools
pcb-python evals/run_skill_eval.py --skills-root "$TMP_HOME/.agents/skills"
pcb-python evals/run_p0_injection_suite.py --skills-root "$TMP_HOME/.agents/skills"
rm -rf "$TMP_HOME"
```

## Adding New Gate Rules or Tests

- Every new hard violation code emitted by any gate must be registered in `core/pcbkit/defaults.v7.json` (`explain_codes`) and, if non-waivable, added to `NON_WAIVABLE_HARD_RULES` in `skills/pcb-verify-sim/scripts/quarantine_review.py`.
- Add both a **positive** (valid hardware passes) and **negative** (injected defect fails with the exact expected semantic exit code) synthetic test case to `evals/run_skill_eval.py` (and `evals/run_p0_injection_suite.py` for P0 defect classes).
- Keep all fixtures synthetic and self-contained inside `tempfile.TemporaryDirectory()`.

## Reporting Bugs & Security Issues

- Please include the exact `pcbx` or gate command, semantic exit code, JSON stdout, KiCad CLI version, and a minimal synthetic reproduction (`.kicad_pcb`, `.kicad_mod`, Gerber, or JSON spec).
- If you discover a verification bypass (an input that causes a gate to return `0` or `release_ready=true` on defective, incomplete, or tampered inputs), please report it clearly with a minimal reproducer so we can add a permanent regression test to `evals/run_p0_injection_suite.py`.

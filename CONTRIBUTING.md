# Contributing to `pcb-agent-skills`

Thank you for contributing to `pcb-agent-skills`! This repository provides universal, fail-closed KiCad 9/10 PCB design and verification skills for autonomous agents across Antigravity, Claude Code, and Codex.

## Core Design Principles

1. **Zero Overfitting (Universal Physics & EDA Contracts Only)**
   - Never hardcode specific project names, benchmark board titles, specific IC part numbers, or fixed board dimensions into any `SKILL.md`, `references/*.md`, or gate script.
   - All rules must express general electrical engineering physics, KiCad 9/10 file/CLI contracts, or documented fabrication/assembly constraints.
2. **Zero Host-Specific Paths**
   - Never commit absolute user paths (e.g. `/home/<user>/...`), hardcoded Docker image names, or fixed shared `/tmp/<name>` filenames.
   - Use `#!/usr/bin/env python3`, `#!/usr/bin/env bash`, `$HOME`, `${XDG_DATA_HOME}`, `${PCB_TOOLS_PYTHON}`, `${PCB_KICAD_CLI}`, and private `mktemp -d` temporary directories.
3. **Fail-Closed Verification Discipline**
   - Preserve the unified semantic exit code precedence:
     `5 (UNSOUND_TAMPER) > 1 (TOOL_MISSING) > 4 (VALIDATION_INCOMPLETE) > 3 (DESIGN_VIOLATION) > 6 (EXTERNAL_CONFIRMATION) > 0 (PASS)`.
   - Never silently default missing inputs, skipped release stages, unknown statuses, unparseable files, or missing tools to `0 (PASS)`.
4. **Skill Frontmatter Compatibility**
   - Every `skills/pcb-*/SKILL.md` must have valid YAML frontmatter parsed by `yaml.safe_load`, matching its folder `name`, with a double-quoted `description <= 1024` characters.

## Pull Request Checklist

Before opening a pull request, run all checks locally and ensure 100% PASS:

```bash
# 1. Syntax checks across all Python and Bash scripts
python3 -m py_compile evals/run_skill_eval.py scripts/jlc-catalog scripts/kicad-sym-pack skills/*/scripts/*.py
bash -n scripts/install.sh scripts/check_toolchain.sh skills/pcb-verify-sim/scripts/verify.sh

# 2. Full self-contained positive & negative regression eval suite
python3 evals/run_skill_eval.py

# 3. Verify clean install into a temporary skills root
TMP_HOME="$(mktemp -d)"
HOME="$TMP_HOME" ./scripts/install.sh --copy --with-tools
python3 evals/run_skill_eval.py --skills-root "$TMP_HOME/.agents/skills"
rm -rf "$TMP_HOME"
```

## Adding New Gate Rules or Tests

- Every new hard violation code emitted by any gate must be added to `NON_WAIVABLE_HARD_RULES` in `skills/pcb-verify-sim/scripts/quarantine_review.py` if it should not be waivable.
- Add both a **positive** (valid hardware passes) and **negative** (injected defect fails with the exact expected semantic exit code) synthetic test case to `evals/run_skill_eval.py`.
- Keep all fixtures synthetic and self-contained inside `tempfile.TemporaryDirectory()`.

## Reporting Bugs & Security Issues

- Please include the exact gate command, semantic exit code, JSON stdout, KiCad CLI version, and a minimal synthetic reproduction (`.kicad_pcb`, `.kicad_mod`, Gerber, or JSON spec).
- If you discover a verification bypass (an input that causes a gate to return `0` or `release_ready=true` on defective, incomplete, or tampered inputs), please report it clearly with a minimal reproducer so we can add a permanent regression test.

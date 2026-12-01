# Hooks & CI Integration Recipes (Project-Level Only)

> **Safety Rule**: Never blindly overwrite global `~/.claude/settings.json` or `~/.codex/config.toml`. Add these hooks inside your PCB **project** (`.claude/settings.json`, `.git/hooks/pre-commit`, or CI workflow) after reviewing them.

## 1. Out-of-Workspace Read-Only Oracle Setup

Keep the baseline DRC oracle **outside** the repository so neither an autonomous agent nor an accidental commit can weaken rules to cheat DRC:

```bash
ORACLE_DIR="$HOME/.pcb-oracles/$(basename "$PWD")"
mkdir -p "$ORACLE_DIR"

python3 "$HOME/.agents/skills/pcb-verify-sim/scripts/sentinel_drc.py" \
  --pcb board.kicad_pcb \
  --generate-oracle "$ORACLE_DIR/drc_oracle.json"

# Lock read-only (even better: store root-owned in /etc/pcb-oracles/<proj> on CI runners)
chmod 444 "$ORACLE_DIR/drc_oracle.json"
chmod 555 "$ORACLE_DIR"
```

## 2. Claude Code Project `.claude/settings.json` (`Stop` & `FileChanged` Hooks)

Exit code `2` from a Claude Code hook blocks stopping / feeds stderr back to the agent so it MUST fix violations before finishing. Because KiCad files are frequently modified via `Bash` tools (`kce`, routers, Python scripts), hooking both `Stop` and `FileChanged` guarantees nothing slips past.

Save as `<project>/.claude/settings.json`:

```json
{
  "hooks": {
    "FileChanged": [
      {
        "matcher": "**/*.kicad_pcb|**/*.kicad_sch|**/*.kicad_dru|**/*.kicad_pro",
        "hooks": [
          {
            "type": "command",
            "command": "PCB_ORACLE_DIR=\"$HOME/.pcb-oracles/$(basename \"$PWD\")\" \"$HOME/.agents/skills/pcb-verify-sim/scripts/verify.sh\" --project-dir \"$PWD\" --claude-hook --require-oracle",
            "timeout": 90
          }
        ]
      }
    ],
    "Stop": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "if ls \"$PWD\"/*.kicad_pcb >/dev/null 2>&1; then PCB_ORACLE_DIR=\"$HOME/.pcb-oracles/$(basename \"$PWD\")\" \"$HOME/.agents/skills/pcb-verify-sim/scripts/verify.sh\" --project-dir \"$PWD\" --claude-hook --require-oracle; fi",
            "timeout": 120
          }
        ]
      }
    ]
  }
}
```

## 3. Codex & `agy` Harness Invocation

Run the exact same gate in Codex, `agy`, or shell verification loops (native semantic exit codes `0/1/3/4/5` without `--claude-hook`):

```bash
PCB_ORACLE_DIR="$HOME/.pcb-oracles/$(basename "$PWD")" \
  "$HOME/.agents/skills/pcb-verify-sim/scripts/verify.sh" \
  --project-dir "$PWD" \
  --require-oracle
```

## 4. Git `pre-commit` Hook Installer

Install into a PCB repository's `.git/hooks/pre-commit`:

```bash
cat <<'EOF' > .git/hooks/pre-commit
#!/usr/bin/env bash
set -euo pipefail

# Only trigger when KiCad design files are staged
if ! git diff --cached --name-only | grep -qE '\.(kicad_pcb|kicad_sch|kicad_dru|kicad_pro)$'; then
  exit 0
fi

ORACLE_DIR="${PCB_ORACLE_DIR:-$HOME/.pcb-oracles/$(basename "$(git rev-parse --show-toplevel)")}"
export PCB_ORACLE_DIR="$ORACLE_DIR"

"$HOME/.agents/skills/pcb-verify-sim/scripts/verify.sh" \
  --project-dir "$(git rev-parse --show-toplevel)" \
  --require-oracle
EOF
chmod +x .git/hooks/pre-commit
```

## 5. Git Worktree CI Verification Pattern

For clean isolated verification against `main` without polluting working edits:

```bash
WORKTREE="/tmp/pcb-ci-$(date +%s)"
git worktree add --detach "$WORKTREE" HEAD
trap 'git worktree remove --force "$WORKTREE"' EXIT

PCB_ORACLE_DIR="$HOME/.pcb-oracles/$(basename "$PWD")" \
  "$HOME/.agents/skills/pcb-verify-sim/scripts/verify.sh" \
  --project-dir "$WORKTREE" \
  --require-oracle \
  --base-ref main
```

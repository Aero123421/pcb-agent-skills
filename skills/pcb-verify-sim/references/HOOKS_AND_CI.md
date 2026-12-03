# Hooks & CI Integration Recipes (Project-Level Only — v6.1)

> **Safety Rule**: Never overwrite global `~/.claude/settings.json` or `~/.codex/config.toml`. Add these hooks inside your PCB **project** (`.claude/settings.json`, `.git/hooks/pre-commit`, or CI workflow) after reviewing them.

## 1. Out-of-Workspace Read-Only Oracle Setup (Human / CI Only — For `modify` / `new-sealed` Modes)

> **Agents must NEVER run `--generate-oracle`.** Seal the baseline oracle externally from a human shell or CI job before launching an autonomous agent with `PCB_AGENT_MODE=1`.

```bash
ORACLE_DIR="$HOME/.local/state/pcb-oracles/$(basename "$PWD")"
mkdir -p "$ORACLE_DIR"

PY="${PCB_TOOLS_PYTHON:-pcb-python}"
"$PY" "$HOME/.agents/skills/pcb-verify-sim/scripts/sentinel_drc.py" \
  --pcb board.kicad_pcb \
  --generate-oracle "$ORACLE_DIR/drc_oracle.json"

chmod 444 "$ORACLE_DIR/drc_oracle.json"
chmod 555 "$ORACLE_DIR"
```
*(In autonomous agent harnesses, export `PCB_AGENT_MODE=1` so `--generate-oracle` is mechanically refused with `exit 5`.)*

## 2. Claude Code Project `.claude/settings.json` (`Stop` & `PostToolUse` Hooks)

Uses supported **`Stop`** and **`PostToolUse`** hooks only. The `Stop` hook:
1. Reads the hook JSON payload from stdin and exits `0` immediately if `stop_hook_active` is `true` (preventing infinite Stop loops).
2. Runs `--mode new-audit --tier milestone` for 0→1 projects (or `--mode modify --tier milestone` when `PCB_ORACLE_DIR` is set), matching the 0→1 completion contract (`exit 0`, `release_ready=false` until external oracle + release signoff).

```json
{
  "hooks": {
    "PostToolUse": [
      {
        "matcher": "Edit|Write|Bash",
        "hooks": [
          {
            "type": "command",
            "command": "if ls \"$PWD\"/*.kicad_pcb >/dev/null 2>&1 && git status --porcelain 2>/dev/null | grep -qE '\\.(kicad_pcb|kicad_sch|kicad_dru|kicad_pro)$'; then \"$HOME/.agents/skills/pcb-verify-sim/scripts/verify.sh\" --project-dir \"$PWD\" --tier fast --claude-hook; fi",
            "timeout": 90
          }
        ]
      }
    ],
    "Stop": [
      {
        "matcher": "",
        "hooks": [
          {
            "type": "command",
            "command": "HOOK_JSON=\"$(cat)\"; if printf '%s' \"$HOOK_JSON\" | grep -q '\"stop_hook_active\"[[:space:]]*:[[:space:]]*true'; then exit 0; fi; if ls \"$PWD\"/*.kicad_pcb >/dev/null 2>&1; then MODE=\"new-audit\"; [[ -n \"${PCB_ORACLE_DIR:-}\" ]] && MODE=\"modify\"; \"$HOME/.agents/skills/pcb-verify-sim/scripts/verify.sh\" --project-dir \"$PWD\" --mode \"$MODE\" --tier milestone --claude-hook; fi",
            "timeout": 120
          }
        ]
      }
    ]
  }
}
```

## 3. Git `pre-commit` Hook (Checks Staged Index Snapshot via Temp Checkout!)

Checks the **staged Git index** (not unstaged working-tree edits) using `git checkout-index`:

```bash
cat <<'EOF' > .git/hooks/pre-commit
#!/usr/bin/env bash
set -euo pipefail

if ! git diff --cached --name-only | grep -qE '\.(kicad_pcb|kicad_sch|kicad_dru|kicad_pro)$'; then
  exit 0
fi

STAGE_DIR="$(mktemp -d -t pcb_precommit_XXXXXX)"
trap 'rm -rf "$STAGE_DIR"' EXIT
git checkout-index --all --prefix="$STAGE_DIR/"

ORACLE_DIR="${PCB_ORACLE_DIR:-$HOME/.local/state/pcb-oracles/$(basename "$(git rev-parse --show-toplevel)")}"
if [[ -d "$ORACLE_DIR" ]]; then
  export PCB_ORACLE_DIR="$ORACLE_DIR"
  MODE="modify"
else
  MODE="new-audit"
fi

"$HOME/.agents/skills/pcb-verify-sim/scripts/verify.sh" \
  --project-dir "$STAGE_DIR" \
  --mode "$MODE" \
  --tier milestone
EOF
chmod +x .git/hooks/pre-commit
```

## 4. Git Worktree CI Verification Pattern

```bash
WORKTREE="$(mktemp -d -t pcb_ci_XXXXXX)"
git worktree add --detach "$WORKTREE" HEAD
trap 'git worktree remove --force "$WORKTREE"' EXIT

PCB_ORACLE_DIR="$HOME/.local/state/pcb-oracles/$(basename "$PWD")" \
  "$HOME/.agents/skills/pcb-verify-sim/scripts/verify.sh" \
  --project-dir "$WORKTREE" \
  --mode modify \
  --tier release \
  --emc-spec verify/emc_spec.json \
  --jlc-order fab/jlc_order_spec.json \
  --fab-gerber fab/board-jlcpcb-gerbers.zip \
  --base-ref main \
  --out verify/ci_release_report.json
```

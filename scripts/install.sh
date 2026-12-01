#!/usr/bin/env bash
# Cross-harness installer for pcb-agent-skills (Antigravity / Claude Code / Codex).
# Installs canonical skills into ~/.agents/skills/pcb-* and symlinks into
# ~/.claude/skills/ and ~/.codex/skills/ WITHOUT modifying ~/.claude/settings.json
# or ~/.codex/config.toml.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MODE="copy"
AGENTS_DIR="${HOME}/.agents/skills"
CLAUDE_DIR="${HOME}/.claude/skills"
CODEX_DIR="${HOME}/.codex/skills"

usage() {
  cat <<'EOF'
Usage: install.sh [--copy | --symlink] [--agents-dir DIR]

Options:
  --copy              Copy skills/pcb-* into ~/.agents/skills/ (default, standalone safe)
  --symlink           Symlink ~/.agents/skills/pcb-* directly to this repository
  --agents-dir DIR    Override canonical skills directory (default: ~/.agents/skills)
  -h, --help          Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --copy) MODE="copy"; shift ;;
    --symlink) MODE="symlink"; shift ;;
    --agents-dir) AGENTS_DIR="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

SKILLS=(
  pcb-schematic-datasheet
  pcb-floorplan
  pcb-route
  pcb-verify-sim
)

mkdir -p "$AGENTS_DIR" "$CLAUDE_DIR" "$CODEX_DIR"

for skill in "${SKILLS[@]}"; do
  src="$REPO_ROOT/skills/$skill"
  dst="$AGENTS_DIR/$skill"
  if [[ ! -d "$src" ]]; then
    echo "ERROR: missing skill source $src" >&2
    exit 1
  fi

  if [[ "$MODE" == "symlink" ]]; then
    rm -rf "$dst"
    ln -sfn "$src" "$dst"
  else
    rm -rf "$dst"
    cp -a "$src" "$dst"
  fi

  # Ensure script executability
  if [[ -d "$dst/scripts" ]]; then
    chmod +x "$dst/scripts"/*.py "$dst/scripts"/*.sh 2>/dev/null || true
  fi

  ln -sfn "$dst" "$CLAUDE_DIR/$skill"
  ln -sfn "$dst" "$CODEX_DIR/$skill"
done

echo "Installed ${#SKILLS[@]} PCB skills (mode=$MODE):"
ls -la "$CLAUDE_DIR"/pcb-* "$CODEX_DIR"/pcb-*
echo ""
echo "Note: Global ~/.claude/settings.json and ~/.codex/config.toml were NOT modified."
echo "See skills/pcb-verify-sim/references/HOOKS_AND_CI.md for project-level Stop/PostToolUse hooks."

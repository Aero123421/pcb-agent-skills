#!/usr/bin/env bash
# Safe cross-harness installer for pcb-agent-skills v4 (Antigravity / Claude Code / Codex).
# Installs canonical skills into ~/.agents/skills/pcb-* and symlinks into
# ~/.claude/skills/ and ~/.codex/skills/ WITHOUT modifying ~/.claude/settings.json
# or ~/.codex/config.toml.
#
# Safety guarantees (v4):
#   - Supports --dry-run to preview actions before touching disk.
#   - Tracks managed directories with a .pcb-agent-skills-managed manifest marker.
#   - Backs up any pre-existing unmanaged directory before replacing (never blindly rm -rf).
#   - Resolves --agents-dir to an absolute path so symlinks never break across directories.
#   - Never runs chmod on symlink targets (only chmods copied files in --copy mode).

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MODE="copy"
DRY_RUN=0
AGENTS_DIR="${HOME}/.agents/skills"
CLAUDE_DIR="${HOME}/.claude/skills"
CODEX_DIR="${HOME}/.codex/skills"
MANIFEST_FILE=".pcb-agent-skills-managed"

usage() {
  cat <<'EOF'
Usage: install.sh [--copy | --symlink] [--agents-dir DIR] [--dry-run]

Options:
  --copy              Copy skills/pcb-* into ~/.agents/skills/ (default, standalone safe)
  --symlink           Symlink ~/.agents/skills/pcb-* directly to this repository
  --agents-dir DIR    Override canonical skills directory (default: ~/.agents/skills)
  --dry-run           Print planned install actions without modifying files
  -h, --help          Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --copy) MODE="copy"; shift ;;
    --symlink) MODE="symlink"; shift ;;
    --agents-dir) AGENTS_DIR="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

# Resolve AGENTS_DIR to absolute path safely
if [[ "$DRY_RUN" -eq 0 ]]; then
  mkdir -p "$AGENTS_DIR" "$CLAUDE_DIR" "$CODEX_DIR"
  AGENTS_DIR="$(cd "$AGENTS_DIR" && pwd)"
else
  AGENTS_DIR="$(python3 -c 'import os,sys; print(os.path.abspath(sys.argv[1]))' "$AGENTS_DIR")"
fi

SKILLS=(
  pcb-schematic-datasheet
  pcb-floorplan
  pcb-route
  pcb-verify-sim
)

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"

for skill in "${SKILLS[@]}"; do
  src="$REPO_ROOT/skills/$skill"
  dst="$AGENTS_DIR/$skill"
  if [[ ! -d "$src" ]]; then
    echo "ERROR: missing skill source $src" >&2
    exit 1
  fi

  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] $skill: mode=$MODE src=$src -> dst=$dst (symlinks in $CLAUDE_DIR & $CODEX_DIR)"
    if [[ -e "$dst" && ! -L "$dst" && ! -f "$dst/$MANIFEST_FILE" ]]; then
      echo "  [dry-run] unmanaged directory detected at $dst -> would back up to ${dst}.backup-${STAMP}"
    fi
    continue
  fi

  # Preserve any pre-existing unmanaged directory via timestamped backup
  if [[ -d "$dst" && ! -L "$dst" && ! -f "$dst/$MANIFEST_FILE" ]]; then
    backup="${dst}.backup-${STAMP}"
    mv "$dst" "$backup"
    echo "Backed up unmanaged existing skill dir: $dst -> $backup"
  fi

  if [[ "$MODE" == "symlink" ]]; then
    if [[ -d "$dst" && ! -L "$dst" ]]; then
      rm -rf "$dst"
    fi
    ln -sfn "$src" "$dst"
  else
    # Stage into temp dir and atomically swap
    stage="${AGENTS_DIR}/.${skill}.stage.$$"
    rm -rf "$stage"
    cp -a "$src" "$stage"
    if [[ -d "$stage/scripts" ]]; then
      chmod +x "$stage/scripts"/*.py "$stage/scripts"/*.sh 2>/dev/null || true
    fi
    printf "managed_by=pcb-agent-skills\ninstalled_utc=%s\n" "$STAMP" > "$stage/$MANIFEST_FILE"
    rm -rf "$dst"
    mv "$stage" "$dst"
  fi

  ln -sfn "$dst" "$CLAUDE_DIR/$skill"
  ln -sfn "$dst" "$CODEX_DIR/$skill"
done

if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "Dry-run complete (no files modified)."
  exit 0
fi

echo "Installed ${#SKILLS[@]} PCB skills (mode=$MODE, target=$AGENTS_DIR):"
ls -la "$CLAUDE_DIR"/pcb-* "$CODEX_DIR"/pcb-*
echo ""
echo "Note: Global ~/.claude/settings.json and ~/.codex/config.toml were NOT modified."
echo "See skills/pcb-verify-sim/references/HOOKS_AND_CI.md for project-level Stop/PostToolUse hooks."

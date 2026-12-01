#!/usr/bin/env bash
# Safe cross-harness installer for pcb-agent-skills v4.1.0 (Antigravity / Claude Code / Codex).
# Installs canonical skills into ~/.agents/skills/pcb-* and symlinks into
# ~/.claude/skills/ and ~/.codex/skills/ WITHOUT modifying ~/.claude/settings.json
# or ~/.codex/config.toml. Optionally installs portable helper CLIs (jlc-catalog, kicad-sym-pack)
# into ~/.local/bin via --with-tools.
#
# Safety guarantees (v4.1):
#   - Supports --dry-run to preview actions before touching disk.
#   - Tracks managed directories with a .pcb-agent-skills-managed manifest marker.
#   - Backs up any pre-existing unmanaged directory or file (in canonical, Claude, AND Codex dirs)
#     using collision-free timestamped names before replacing.
#   - Atomic rollback-safe swap: stages new copy in private mktemp dir, moves previous managed dir
#     aside to a rollback path, swaps staged dir into place, and restores rollback on failure
#     (NEVER pre-destructively `rm -rf "$dst"` before replacement!).
#   - Rejects overlapping source and destination directories.
#   - Never runs chmod on symlink targets (only chmods copied files in --copy mode).

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MODE="copy"
DRY_RUN=0
WITH_TOOLS=0
AGENTS_DIR="${HOME}/.agents/skills"
CLAUDE_DIR="${HOME}/.claude/skills"
CODEX_DIR="${HOME}/.codex/skills"
BIN_DIR="${HOME}/.local/bin"
MANIFEST_FILE=".pcb-agent-skills-managed"

usage() {
  cat <<'EOF'
Usage: install.sh [--copy | --symlink] [--agents-dir DIR] [--with-tools] [--bin-dir DIR] [--dry-run]

Options:
  --copy              Copy skills/pcb-* into ~/.agents/skills/ (default, standalone safe)
  --symlink           Symlink ~/.agents/skills/pcb-* directly to this repository
  --agents-dir DIR    Override canonical skills directory (default: ~/.agents/skills)
  --with-tools        Also install portable scripts/jlc-catalog and scripts/kicad-sym-pack to --bin-dir
  --bin-dir DIR       Target bin directory for --with-tools (default: ~/.local/bin)
  --dry-run           Print planned install actions without modifying files
  -h, --help          Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --copy) MODE="copy"; shift ;;
    --symlink) MODE="symlink"; shift ;;
    --agents-dir)
      [[ $# -ge 2 ]] || { echo "Missing value for --agents-dir" >&2; exit 2; }
      AGENTS_DIR="$2"; shift 2 ;;
    --with-tools) WITH_TOOLS=1; shift ;;
    --bin-dir)
      [[ $# -ge 2 ]] || { echo "Missing value for --bin-dir" >&2; exit 2; }
      BIN_DIR="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

# Resolve AGENTS_DIR to absolute path safely
if [[ "$DRY_RUN" -eq 0 ]]; then
  mkdir -p "$AGENTS_DIR" "$CLAUDE_DIR" "$CODEX_DIR"
  AGENTS_DIR="$(cd "$AGENTS_DIR" && pwd)"
  CLAUDE_DIR="$(cd "$CLAUDE_DIR" && pwd)"
  CODEX_DIR="$(cd "$CODEX_DIR" && pwd)"
else
  AGENTS_DIR="$(python3 -c 'import os,sys; print(os.path.abspath(sys.argv[1]))' "$AGENTS_DIR")"
fi

if [[ "$AGENTS_DIR" == "$REPO_ROOT/skills" ]]; then
  echo "ERROR: --agents-dir ($AGENTS_DIR) must not equal repository skills directory ($REPO_ROOT/skills)." >&2
  exit 2
fi

SKILLS=(
  pcb-schematic-datasheet
  pcb-floorplan
  pcb-route
  pcb-verify-sim
)

STAMP="$(date -u +%Y%m%dT%H%M%SZ)-$$"

backup_unmanaged_path() {
  local target="$1"
  local label="$2"
  if [[ -L "$target" ]]; then
    return 0
  fi
  if [[ -d "$target" && -f "$target/$MANIFEST_FILE" ]]; then
    return 0
  fi
  if [[ -e "$target" ]]; then
    local backup="${target}.backup-${STAMP}"
    local n=1
    while [[ -e "$backup" ]]; do
      backup="${target}.backup-${STAMP}-${n}"
      n=$((n + 1))
    done
    if [[ "$DRY_RUN" -eq 1 ]]; then
      echo "  [dry-run] unmanaged ${label} detected at $target -> would back up to $backup"
    else
      mv "$target" "$backup"
      echo "Backed up unmanaged existing ${label}: $target -> $backup"
    fi
  fi
}

atomic_link() {
  local link_target="$1"
  local link_path="$2"
  local tmp_link="${link_path}.tmp-link.$$"
  rm -f "$tmp_link"
  ln -s "$link_target" "$tmp_link"
  mv -Tf "$tmp_link" "$link_path"
}

for skill in "${SKILLS[@]}"; do
  src="$REPO_ROOT/skills/$skill"
  dst="$AGENTS_DIR/$skill"
  if [[ ! -d "$src" ]]; then
    echo "ERROR: missing skill source $src" >&2
    exit 1
  fi

  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] $skill: mode=$MODE src=$src -> dst=$dst (symlinks in $CLAUDE_DIR & $CODEX_DIR)"
    backup_unmanaged_path "$dst" "directory/file"
    backup_unmanaged_path "$CLAUDE_DIR/$skill" "Claude skill entry"
    backup_unmanaged_path "$CODEX_DIR/$skill" "Codex skill entry"
    continue
  fi

  # Protect any pre-existing unmanaged directory or regular file across ALL target dirs
  backup_unmanaged_path "$dst" "directory/file"
  backup_unmanaged_path "$CLAUDE_DIR/$skill" "Claude skill entry"
  backup_unmanaged_path "$CODEX_DIR/$skill" "Codex skill entry"

  if [[ "$MODE" == "symlink" ]]; then
    rollback=""
    if [[ -e "$dst" && ! -L "$dst" ]]; then
      rollback="$(mktemp -d "${AGENTS_DIR}/.${skill}.rollback.XXXXXX")"
      rmdir "$rollback"
      mv "$dst" "$rollback"
    fi
    if ! atomic_link "$src" "$dst"; then
      [[ -n "$rollback" && -e "$rollback" ]] && mv "$rollback" "$dst"
      echo "ERROR: failed to install symlink for $skill; rolled back." >&2
      exit 1
    fi
    [[ -n "$rollback" ]] && rm -rf "$rollback"
  else
    # Stage into private mktemp directory and perform rollback-safe swap (no pre-destructive rm -rf!)
    stage_parent="$(mktemp -d "${AGENTS_DIR}/.${skill}.stage.XXXXXX")"
    stage="${stage_parent}/${skill}"
    cp -a "$src" "$stage"
    if [[ -d "$stage/scripts" ]]; then
      chmod +x "$stage/scripts"/*.py "$stage/scripts"/*.sh 2>/dev/null || true
    fi
    printf "managed_by=pcb-agent-skills\ninstalled_utc=%s\n" "$STAMP" > "$stage/$MANIFEST_FILE"

    rollback=""
    if [[ -e "$dst" || -L "$dst" ]]; then
      rollback="${stage_parent}/previous"
      mv "$dst" "$rollback"
    fi
    if ! mv "$stage" "$dst"; then
      [[ -n "$rollback" && ( -e "$rollback" || -L "$rollback" ) ]] && mv "$rollback" "$dst"
      rm -rf "$stage_parent"
      echo "ERROR: atomic swap failed for $skill; restored previous copy." >&2
      exit 1
    fi
    rm -rf "$stage_parent"
  fi

  atomic_link "$dst" "$CLAUDE_DIR/$skill"
  atomic_link "$dst" "$CODEX_DIR/$skill"
done

if [[ "$WITH_TOOLS" -eq 1 ]]; then
  TOOLS=(jlc-catalog kicad-sym-pack)
  for tool in "${TOOLS[@]}"; do
    tsrc="$REPO_ROOT/scripts/$tool"
    tdst="$BIN_DIR/$tool"
    if [[ ! -f "$tsrc" ]]; then
      echo "ERROR: missing helper tool $tsrc" >&2
      exit 1
    fi
    if [[ "$DRY_RUN" -eq 1 ]]; then
      echo "[dry-run] helper CLI $tool: $tsrc -> $tdst"
      continue
    fi
    mkdir -p "$BIN_DIR"
    tmp_tool="$(mktemp "${BIN_DIR}/.${tool}.tmp.XXXXXX")"
    cp "$tsrc" "$tmp_tool"
    chmod +x "$tmp_tool"
    mv -f "$tmp_tool" "$tdst"
    echo "Installed portable helper CLI: $tdst"
  done
fi

if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "Dry-run complete (no files modified)."
  exit 0
fi

echo "Installed ${#SKILLS[@]} PCB skills (mode=$MODE, target=$AGENTS_DIR):"
ls -la "$CLAUDE_DIR"/pcb-* "$CODEX_DIR"/pcb-*
echo ""
echo "Note: Global ~/.claude/settings.json and ~/.codex/config.toml were NOT modified."
echo "Portable helper CLIs (jlc-catalog, kicad-sym-pack) are bundled in scripts/ (pass --with-tools to install to ~/.local/bin)."
echo "See skills/pcb-verify-sim/references/HOOKS_AND_CI.md for project-level Stop/PostToolUse hooks."

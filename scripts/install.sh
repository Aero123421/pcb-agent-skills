#!/usr/bin/env bash
# Safe cross-harness installer for pcb-agent-skills v7.0.0 (Antigravity / Claude Code / Codex).
# Installs canonical skills into ~/.agents/skills/pcb-* and symlinks into
# ~/.claude/skills/ and ~/.codex/skills/ WITHOUT modifying ~/.claude/settings.json
# or ~/.codex/config.toml. Also installs MIT core (`core/pcbkit`) into
# ${XDG_DATA_HOME:-$HOME/.local/share}/pcb-agent-skills/core.
# Optionally installs portable helper CLIs (`pcbx`, `jlc-catalog`, `kicad-sym-pack`)
# into ~/.local/bin via --with-tools, and optionally bootstraps the shared read-only
# KiCad library cache via --with-kicad-share.
#
# Safety guarantees (v4.1+ / v7.0):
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
WITH_KICAD_SHARE=0
AGENTS_DIR="${HOME}/.agents/skills"
CLAUDE_DIR="${HOME}/.claude/skills"
CODEX_DIR="${HOME}/.codex/skills"
BIN_DIR="${HOME}/.local/bin"
DATA_DIR="${XDG_DATA_HOME:-${HOME}/.local/share}/pcb-agent-skills"
CORE_DST="${DATA_DIR}/core"
ADAPTERS_DST="${DATA_DIR}/adapters"
HOST_DST="${DATA_DIR}/host"
REFS_DST="${DATA_DIR}/references"
CONFIG_FILE="${DATA_DIR}/config.json"
MANIFEST_FILE=".pcb-agent-skills-managed"

usage() {
  cat <<'EOF'
Usage: install.sh [--copy | --symlink] [--agents-dir DIR] [--with-tools] [--bin-dir DIR] [--with-kicad-share] [--dry-run]

Options:
  --copy              Copy skills/pcb-* and core/pcbkit into target dirs (default, standalone safe)
  --symlink           Symlink ~/.agents/skills/pcb-* and core/pcbkit directly to this repository
  --agents-dir DIR    Override canonical skills directory (default: ~/.agents/skills)
  --with-tools        Also install bin/pcbx, host/pcbx-release-audit, scripts/jlc-catalog, and scripts/kicad-sym-pack to --bin-dir
  --bin-dir DIR       Target bin directory for --with-tools (default: ~/.local/bin)
  --with-kicad-share  Bootstrap shared read-only KiCad library cache & SQLite symbol index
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
    --with-kicad-share) WITH_KICAD_SHARE=1; shift ;;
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
    if [[ -d "$REPO_ROOT/references" ]]; then
      mkdir -p "$stage/references"
      for ref_doc in "$REPO_ROOT/references"/*.md; do
        [[ -f "$ref_doc" ]] || continue
        ref_base="$(basename "$ref_doc")"
        if [[ ! -e "$stage/references/$ref_base" ]]; then
          cp "$ref_doc" "$stage/references/$ref_base"
        fi
      done
    fi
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

# Install MIT core/pcbkit into ${XDG_DATA_HOME:-$HOME/.local/share}/pcb-agent-skills/core
CORE_SRC="$REPO_ROOT/core/pcbkit"
if [[ -d "$CORE_SRC" ]]; then
  CORE_PKT_DST="${CORE_DST}/pcbkit"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] core/pcbkit: mode=$MODE src=$CORE_SRC -> dst=$CORE_PKT_DST"
    backup_unmanaged_path "$CORE_PKT_DST" "core/pcbkit directory"
  else
    mkdir -p "$CORE_DST"
    backup_unmanaged_path "$CORE_PKT_DST" "core/pcbkit directory"
    if [[ "$MODE" == "symlink" ]]; then
      rollback=""
      if [[ -e "$CORE_PKT_DST" && ! -L "$CORE_PKT_DST" ]]; then
        rollback="$(mktemp -d "${CORE_DST}/.pcbkit.rollback.XXXXXX")"
        rmdir "$rollback"
        mv "$CORE_PKT_DST" "$rollback"
      fi
      if ! atomic_link "$CORE_SRC" "$CORE_PKT_DST"; then
        [[ -n "$rollback" && -e "$rollback" ]] && mv "$rollback" "$CORE_PKT_DST"
        echo "ERROR: failed to symlink core/pcbkit; rolled back." >&2
        exit 1
      fi
      [[ -n "$rollback" ]] && rm -rf "$rollback"
    else
      stage_parent="$(mktemp -d "${CORE_DST}/.pcbkit.stage.XXXXXX")"
      stage="${stage_parent}/pcbkit"
      cp -a "$CORE_SRC" "$stage"
      printf "managed_by=pcb-agent-skills\ninstalled_utc=%s\n" "$STAMP" > "$stage/$MANIFEST_FILE"
      rollback=""
      if [[ -e "$CORE_PKT_DST" || -L "$CORE_PKT_DST" ]]; then
        rollback="${stage_parent}/previous"
        mv "$CORE_PKT_DST" "$rollback"
      fi
      if ! mv "$stage" "$CORE_PKT_DST"; then
        [[ -n "$rollback" && ( -e "$rollback" || -L "$rollback" ) ]] && mv "$rollback" "$CORE_PKT_DST"
        rm -rf "$stage_parent"
        echo "ERROR: atomic swap failed for core/pcbkit; restored previous copy." >&2
        exit 1
      fi
      rm -rf "$stage_parent"
    fi
  fi
fi

# Install isolated KiCad SWIG adapters into ${XDG_DATA_HOME:-$HOME/.local/share}/pcb-agent-skills/adapters
ADAPTERS_SRC="$REPO_ROOT/adapters"
if [[ -d "$ADAPTERS_SRC" ]]; then
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] adapters: mode=$MODE src=$ADAPTERS_SRC -> dst=$ADAPTERS_DST"
    backup_unmanaged_path "$ADAPTERS_DST" "adapters directory"
  else
    mkdir -p "$DATA_DIR"
    backup_unmanaged_path "$ADAPTERS_DST" "adapters directory"
    if [[ "$MODE" == "symlink" ]]; then
      rollback=""
      if [[ -e "$ADAPTERS_DST" && ! -L "$ADAPTERS_DST" ]]; then
        rollback="$(mktemp -d "${DATA_DIR}/.adapters.rollback.XXXXXX")"
        rmdir "$rollback"
        mv "$ADAPTERS_DST" "$rollback"
      fi
      if ! atomic_link "$ADAPTERS_SRC" "$ADAPTERS_DST"; then
        [[ -n "$rollback" && -e "$rollback" ]] && mv "$rollback" "$ADAPTERS_DST"
        echo "ERROR: failed to symlink adapters; rolled back." >&2
        exit 1
      fi
      [[ -n "$rollback" ]] && rm -rf "$rollback"
    else
      stage_parent="$(mktemp -d "${DATA_DIR}/.adapters.stage.XXXXXX")"
      stage="${stage_parent}/adapters"
      cp -a "$ADAPTERS_SRC" "$stage"
      chmod +x "$stage"/*.py 2>/dev/null || true
      printf "managed_by=pcb-agent-skills\ninstalled_utc=%s\n" "$STAMP" > "$stage/$MANIFEST_FILE"
      rollback=""
      if [[ -e "$ADAPTERS_DST" || -L "$ADAPTERS_DST" ]]; then
        rollback="${stage_parent}/previous"
        mv "$ADAPTERS_DST" "$rollback"
      fi
      if ! mv "$stage" "$ADAPTERS_DST"; then
        [[ -n "$rollback" && ( -e "$rollback" || -L "$rollback" ) ]] && mv "$rollback" "$ADAPTERS_DST"
        rm -rf "$stage_parent"
        echo "ERROR: atomic swap failed for adapters; restored previous copy." >&2
        exit 1
      fi
      rm -rf "$stage_parent"
    fi
  fi
fi

# Install host release auditor (`host/pcbx-release-audit`) into ${XDG_DATA_HOME:-$HOME/.local/share}/pcb-agent-skills/host
HOST_SRC="$REPO_ROOT/host"
if [[ -d "$HOST_SRC" ]]; then
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] host: mode=$MODE src=$HOST_SRC -> dst=$HOST_DST"
    backup_unmanaged_path "$HOST_DST" "host directory"
  else
    mkdir -p "$DATA_DIR"
    backup_unmanaged_path "$HOST_DST" "host directory"
    if [[ "$MODE" == "symlink" ]]; then
      rollback=""
      if [[ -e "$HOST_DST" && ! -L "$HOST_DST" ]]; then
        rollback="$(mktemp -d "${DATA_DIR}/.host.rollback.XXXXXX")"
        rmdir "$rollback"
        mv "$HOST_DST" "$rollback"
      fi
      if ! atomic_link "$HOST_SRC" "$HOST_DST"; then
        [[ -n "$rollback" && -e "$rollback" ]] && mv "$rollback" "$HOST_DST"
        echo "ERROR: failed to symlink host; rolled back." >&2
        exit 1
      fi
      [[ -n "$rollback" ]] && rm -rf "$rollback"
    else
      stage_parent="$(mktemp -d "${DATA_DIR}/.host.stage.XXXXXX")"
      stage="${stage_parent}/host"
      cp -a "$HOST_SRC" "$stage"
      chmod +x "$stage"/pcbx-release-audit 2>/dev/null || true
      printf "managed_by=pcb-agent-skills\ninstalled_utc=%s\n" "$STAMP" > "$stage/$MANIFEST_FILE"
      rollback=""
      if [[ -e "$HOST_DST" || -L "$HOST_DST" ]]; then
        rollback="${stage_parent}/previous"
        mv "$HOST_DST" "$rollback"
      fi
      if ! mv "$stage" "$HOST_DST"; then
        [[ -n "$rollback" && ( -e "$rollback" || -L "$rollback" ) ]] && mv "$rollback" "$HOST_DST"
        rm -rf "$stage_parent"
        echo "ERROR: atomic swap failed for host; restored previous copy." >&2
        exit 1
      fi
      rm -rf "$stage_parent"
    fi
  fi
fi

# Install top-level shared references/*.md into ${XDG_DATA_HOME:-$HOME/.local/share}/pcb-agent-skills/references
REFS_SRC="$REPO_ROOT/references"
if [[ -d "$REFS_SRC" ]]; then
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] references: mode=$MODE src=$REFS_SRC -> dst=$REFS_DST"
    backup_unmanaged_path "$REFS_DST" "references directory"
  else
    mkdir -p "$DATA_DIR"
    backup_unmanaged_path "$REFS_DST" "references directory"
    if [[ "$MODE" == "symlink" ]]; then
      rollback=""
      if [[ -e "$REFS_DST" && ! -L "$REFS_DST" ]]; then
        rollback="$(mktemp -d "${DATA_DIR}/.references.rollback.XXXXXX")"
        rmdir "$rollback"
        mv "$REFS_DST" "$rollback"
      fi
      if ! atomic_link "$REFS_SRC" "$REFS_DST"; then
        [[ -n "$rollback" && -e "$rollback" ]] && mv "$rollback" "$REFS_DST"
        echo "ERROR: failed to symlink references; rolled back." >&2
        exit 1
      fi
      [[ -n "$rollback" ]] && rm -rf "$rollback"
    else
      stage_parent="$(mktemp -d "${DATA_DIR}/.references.stage.XXXXXX")"
      stage="${stage_parent}/references"
      cp -a "$REFS_SRC" "$stage"
      printf "managed_by=pcb-agent-skills\ninstalled_utc=%s\n" "$STAMP" > "$stage/$MANIFEST_FILE"
      rollback=""
      if [[ -e "$REFS_DST" || -L "$REFS_DST" ]]; then
        rollback="${stage_parent}/previous"
        mv "$REFS_DST" "$rollback"
      fi
      if ! mv "$stage" "$REFS_DST"; then
        [[ -n "$rollback" && ( -e "$rollback" || -L "$rollback" ) ]] && mv "$rollback" "$REFS_DST"
        rm -rf "$stage_parent"
        echo "ERROR: atomic swap failed for references; restored previous copy." >&2
        exit 1
      fi
      rm -rf "$stage_parent"
    fi
  fi
fi

# Persist installed skills directory so standalone `pcbx` resolves custom `--agents-dir` paths cleanly
if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "[dry-run] config: would write skills_dir=$AGENTS_DIR to $CONFIG_FILE"
else
  mkdir -p "$DATA_DIR"
  tmp_cfg="$(mktemp "${DATA_DIR}/.config.tmp.XXXXXX")"
  python3 -c 'import json,sys; print(json.dumps({"skills_dir": sys.argv[1], "mode": sys.argv[2], "installed_utc": sys.argv[3]}, indent=2))' \
    "$AGENTS_DIR" "$MODE" "$STAMP" > "$tmp_cfg"
  mv -f "$tmp_cfg" "$CONFIG_FILE"
fi

if [[ "$WITH_TOOLS" -eq 1 ]]; then
  TOOL_SPECS=(
    "pcbx:$REPO_ROOT/bin/pcbx"
    "pcbx-release-audit:$REPO_ROOT/host/pcbx-release-audit"
    "jlc-catalog:$REPO_ROOT/scripts/jlc-catalog"
    "kicad-sym-pack:$REPO_ROOT/scripts/kicad-sym-pack"
  )
  for spec in "${TOOL_SPECS[@]}"; do
    tool="${spec%%:*}"
    tsrc="${spec#*:}"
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
    if [[ "$MODE" == "symlink" ]]; then
      atomic_link "$tsrc" "$tdst"
    else
      tmp_tool="$(mktemp "${BIN_DIR}/.${tool}.tmp.XXXXXX")"
      cp "$tsrc" "$tmp_tool"
      chmod +x "$tmp_tool"
      mv -f "$tmp_tool" "$tdst"
    fi
    echo "Installed portable helper CLI: $tdst"
  done
fi

if [[ "$WITH_KICAD_SHARE" -eq 1 ]]; then
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] kicad-share cache: would sync via core/pcbkit/kicad_cache.py sync"
  else
    python3 "$REPO_ROOT/core/pcbkit/kicad_cache.py" sync || echo "WARNING: KiCad share cache sync did not complete (run 'pcbx lib sync-cache' later)." >&2
  fi
fi

if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "Dry-run complete (no files modified)."
  exit 0
fi

echo "Installed ${#SKILLS[@]} PCB skills + core/pcbkit + adapters + host (mode=$MODE, target=$AGENTS_DIR, core=$CORE_DST, adapters=$ADAPTERS_DST, host=$HOST_DST):"
ls -la "$CLAUDE_DIR"/pcb-* "$CODEX_DIR"/pcb-*
echo ""
echo "Note: Global ~/.claude/settings.json and ~/.codex/config.toml were NOT modified."
echo "Portable CLIs (pcbx, jlc-catalog, kicad-sym-pack) are bundled (pass --with-tools to install to ~/.local/bin)."
echo "See references/HOOKS_AND_CI.md (installed at $REFS_DST/HOOKS_AND_CI.md) for project-level Stop/PostToolUse hooks."

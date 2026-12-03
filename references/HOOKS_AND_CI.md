# Hooks, CI Integration & Two-Layer Host Release Signoff (`references/HOOKS_AND_CI.md`)

> **Safety Rule:** Never modify global `~/.claude/settings.json` or `~/.codex/config.toml`. Configure hooks strictly at the **project** or **CI runner** level. Autonomous agents must **never** call `--generate-oracle` or invoke `host/pcbx-release-audit` to self-seal a release.

---

## 1. Two-Layer Audit Architecture (Milestone vs Host Release)

`pcb-agent-skills v7.0.0` strictly separates fast in-workspace design assistance from tamper-resistant host release signoff:

| Layer | Runner / Privilege | Entrypoint | Purpose & Output |
|---|---|---|---|
| **Layer 1: Milestone (Cooperative)** | Agent inside writable workspace | `pcbx verify --project-dir . --tier milestone` | 12-stage parallel hash-cached engineering checks, actionable `repair` commands, `CONTINUE:` directives, `release_ready: false`. |
| **Layer 2: Release (Sealed Host)** | Separate UID / `ST_RDONLY` container mount / CI runner | `host/pcbx-release-audit --workspace <ro-dir> --isolation uid\|container [--policy <json>] [--hmac-key-file <key>] [--out <path>] [--json]` | Snapshot + TOCTOU-checked full release-tier replay, `.kicad_pro` tamper + sanitized DRC/ERC & `sentinel_drc.py`, normalized Gerber/Excellon parity (with silkscreen `--subtract-soldermask` fallback), BOM/CPL RefDes & MPN parity, ledger provenance, and sealed `release_attestation.json` (`release_ready: true`). |

### Implemented Host Isolation & Verification Guarantees

Running `host/pcbx-release-audit` under a separate OS UID, read-only container bind-mount (`-v "$BOARD_DIR:/work:ro"`), or isolated CI job enforces:

1. **Separate-UID & `ST_RDONLY` tree-walk isolation**:
   - `--isolation uid`: walks the entire `--workspace` tree and requires that the auditor effective UID owns no workspace entry (`not owned_by_auditor`), `os.access(..., W_OK)` is false everywhere, and no symlink escapes `--workspace`; otherwise fails closed with `ISOLATION_NOT_ENFORCED` (`exit 5`). For single-UID local/CI unit tests only, `--allow-same-uid-readonly` explicitly relaxes the owner check and records `"same_uid_readonly_override": true` in the attestation.
   - `--isolation container`: enforces the non-writable, symlink-confined tree walk **and** requires `statvfs` `ST_RDONLY` on the workspace mount (`ISOLATION_NOT_ENFORCED`, `exit 5` if writable or not `ST_RDONLY`).
   - `--isolation none`: diagnostic unsealed mode only — always emits `ATTESTATION_UNSEALED`, `sealed: false`, `release_ready: false` (`exit 6` when clean).
2. **Workspace snapshot + TOCTOU re-hash**: Copies `--workspace` into a private temporary directory, never writes to `--workspace`, runs every replay against the snapshot, and re-hashes the live source files at the end to detect mid-audit mutation.
3. **Optional external HMAC-SHA256 signing & mandatory-signature verification**: Passing `--hmac-key-file <key>` (a secret file outside the agent's filesystem reach) signs the canonical attestation as `attestation_hmac_sha256`. Downstream CI/release gates verify the signature via:
   ```bash
   host/pcbx-release-audit --verify-attestation release_attestation.json --hmac-key-file /etc/pcbx/release.hmac.key
   ```
   `--verify-attestation` fails closed (`valid: false`, `exit 5`) on any unsigned attestation lacking `attestation_hmac_sha256`.
4. **`.kicad_pro` tamper detection, sanitized DRC/ERC & `sentinel_drc.py` replay**: Rejects downgraded critical DRC/ERC `rule_severities` (`ignore` or `warning` on critical rules such as `shorting_items`, `tracks_crossing`, `clearance`, `unconnected_items`, `solder_mask_bridge`, `copper_edge_clearance`, `pin_not_connected`, `power_pin_not_driven`) or unwaived `drc_exclusions`/`erc_exclusions` (`UNSOUND_TAMPER`, `exit 5`), strips `rule_severities` and exclusions from the temp `.kicad_pro` copy before running KiCad DRC/ERC, and replays `sentinel_drc.py`.
5. **Independent Design IR, full release-tier replay & provenance**: Rebuilds `design.ir.json` with a path-independent digest (`IR_TAMPER_OR_STALE`, `exit 5`), requires a fresh release-tier `verify/verify_report.json` (`tier == "release"`, `pcb_sha256` match, `exit 0`), independently replays full release-tier verification (`verify_runner.run_verify(..., tier="release", no_cache=True)`), flags any failing or unreproduced workspace PASS claim (`CLAIM_NOT_REPRODUCED`, `exit 5`), audits `.pcbx/ledger.jsonl` hash-chain and numeric threshold-loosening history (`PROVENANCE_GAP`, `THRESHOLD_FIT_ACROSS_ATTEMPTS`), confines and re-hashes datasheet attestations, and runs `design.intent.json` strict validation.
6. **Gerber/Excellon normalized parity**: Re-exports board-present Gerbers and Excellon drills via `kicad-cli` in the isolated temp dir, strips Gerber X2 attribute lines (`%T[FAOD]...*%`), `G04` comment lines, and Excellon creation-date/generator headers, retries silkscreen layers with `--subtract-soldermask` (accepting either match), compares normalized SHA-256 digests against workspace loose CAM files (or extracted `.zip` archive members when no loose CAM files exist), and fails closed on missing, mismatched, or extra CAM layers (`FAB_EXPORT_MISMATCH`, `exit 5`). Release policy defaults to `require_fab: true` (overridable via `--policy` only for schematic-only/unit-test fixtures).
7. **BOM/CPL RefDes & MPN parity**: Regenerates BOM from the schematic via `kicad-cli sch export bom` to supplement IR MPNs and compares workspace assembly CSVs (UTF-8 BOM / `,`/`;` delimiter sniffing, grouped RefDes range expansion like `Q1-Q8`, DNP exclusion) for phantom/unpopulated refs, bidirectional BOM omissions, and MPN mismatches against schematic/`parts.lock.json`.

---

## 2. Oracle Modes, Policy Modes & Host Signoff Commands

Oracle sealing and policy modes are host/CI controls — intentionally kept out of agent-facing `SKILL.md` prompts.

### Verification Modes
- **`modify`**: Existing board ECO. Requires a pre-sealed read-only `PCB_ORACLE_DIR` (`sentinel_drc.py` / `verify.sh`). Blocks `.kicad_pro`, `.kicad_dru`, netclass, or ERC/DRC exclusion relaxations (`exit 5`).
- **`new-sealed`**: New 0→1 board whose baseline oracle has been sealed by a human/CI reviewer before final signoff.
- **`new-audit`**: In-workspace 0→1 development without a pre-sealed oracle (`local_checks_passed: true`, `release_ready: false`). Blocked from downgrading when `PCB_AGENT_MODE=1` and `PCB_ORACLE_DIR` is present (`exit 5`).

### Policy Modes (`strict` vs `advisory`)
- **`strict` (default for `milestone` / `release`)**: Real design defects exit `3`; missing scope, unresolved `"_todo"`/null boundary conditions, or skipped mandatory stages in `release` exit `4`; relaxation flags in `release` (`RELAXATION_FLAG_FORBIDDEN_IN_RELEASE`) or tamper exit `5`.
- **`advisory`**: Non-blocking reporting for exploratory early-stage sweeps or allowlisted heuristic warnings via `quarantine_review.py` (hard safety, physics, and tamper codes are **never** waivable in either mode).

### Sealing an External DRC Oracle (Human / CI Only)
```bash
ORACLE_DIR="$HOME/.local/state/pcb-oracles/$(basename "$PWD")"
mkdir -p "$ORACLE_DIR"

pcb-python "$HOME/.agents/skills/pcb-verify-sim/scripts/sentinel_drc.py" \
  --pcb board.kicad_pcb \
  --generate-oracle "$ORACLE_DIR/drc_oracle.json"

chmod 444 "$ORACLE_DIR/drc_oracle.json"
chmod 555 "$ORACLE_DIR"
```

### Running Host Release Signoff (`host/pcbx-release-audit`)
```bash
# Separate-UID host run (auditor UID != workspace owner, workspace read-only)
host/pcbx-release-audit \
  --workspace /srv/pcb-submissions/board_ro \
  --isolation uid \
  --hmac-key-file /etc/pcbx/release.hmac.key \
  --out /var/lib/pcbx-attestations/board/release_attestation.json \
  --json

# Read-only container bind-mount run (enforces ST_RDONLY mount + tree walk;
# supply your own container image containing KiCad + pcb-agent-skills)
docker run --rm \
  -v "$BOARD_DIR:/work:ro" \
  -v "/etc/pcbx/release.hmac.key:/run/secrets/pcbx.key:ro" \
  -v "/var/lib/pcbx-attestations/board:/out:rw" \
  <your-pcb-auditor-image> \
  host/pcbx-release-audit \
    --workspace /work \
    --isolation container \
    --hmac-key-file /run/secrets/pcbx.key \
    --out /out/release_attestation.json \
    --json

# Verify signed attestation before release promotion
host/pcbx-release-audit \
  --verify-attestation /var/lib/pcbx-attestations/board/release_attestation.json \
  --hmac-key-file /etc/pcbx/release.hmac.key
```

---

## 3. Wall-Clock Budgets & Runtime Environment Variables

| Variable | Role |
|---|---|
| `PCB_AGENT_MODE=1` | Enforces anti-tamper guards in workspace tools: blocks `--generate-oracle`, writable/in-workspace oracles, and `new-audit` downgrade when `PCB_ORACLE_DIR` is set (`exit 5`). |
| `PCB_ORACLE_DIR` | External read-only (`555`/`444`) directory containing the sealed baseline oracle used by `sentinel_drc.py` / `verify.sh`. |
| `PCB_RUN_BUDGET_S` | Total wall-clock budget in seconds for autonomous runs (appends `budget=<elapsed>s/<total>s` to every `PCBX_RESULT` sentinel via `.pcbx/run_start_epoch` or first ledger entry, and feeds `pcbx status`/`next`). |
| `PCBX_CORE_DIR` | Override path to pure-MIT `core/` (`core/pcbkit`) for workspace `pcbx` invocations. |
| `PCBX_SKILLS_DIR` | Override path to installed `skills/` directory for workspace `pcbx` invocations *(ignored by `host/pcbx-release-audit` for tamper resistance)*. |
| `PCBX_ADAPTERS_DIR` | Override path to isolated `adapters/` (`kicad_edit_safe.py`) for workspace `pcbx` invocations. |

---

## 4. Claude Code Project `.claude/settings.json` (`PostToolUse` & `Stop`)

Passing `--claude-hook` makes `pcbx verify` (and the direct `verify.sh --v7 --claude-hook` fallback) exit `2` on any non-zero verification failure so Claude Code actually blocks stop/completion and feeds actionable stderr remediation back to the agent.

```json
{
  "hooks": {
    "PostToolUse": [
      {
        "matcher": "Edit|Write|Bash",
        "hooks": [
          {
            "type": "command",
            "command": "if ls \"$PWD\"/*.kicad_pcb >/dev/null 2>&1 && git status --porcelain 2>/dev/null | grep -qE '\\.(kicad_pcb|kicad_sch|kicad_dru|kicad_pro)$'; then pcbx verify --project-dir \"$PWD\" --tier fast --claude-hook; fi",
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
            "command": "HOOK_JSON=\"$(cat)\"; if printf '%s' \"$HOOK_JSON\" | grep -q '\"stop_hook_active\"[[:space:]]*:[[:space:]]*true'; then exit 0; fi; if ls \"$PWD\"/*.kicad_pcb >/dev/null 2>&1; then pcbx verify --project-dir \"$PWD\" --tier release --claude-hook; fi",
            "timeout": 180
          }
        ]
      }
    ]
  }
}
```

### Direct `verify.sh` Fallback for Claude Code `Stop` Hook
When invoking the shell entrypoint directly without `pcbx` on `PATH`:
```bash
"$HOME/.agents/skills/pcb-verify-sim/scripts/verify.sh" --project-dir "$PWD" --v7 --claude-hook
```
*(Both `pcbx verify ... --tier release --claude-hook` and `verify.sh --v7 --claude-hook` map non-zero failures to exit `2` so Claude Code blocks, while exiting `0` when `stop_hook_active` is `true` to avoid infinite loops.)*

---

## 5. Codex, Antigravity & Git `pre-commit` Integration

### Codex / Antigravity Workspace Execution
- Export `PCB_AGENT_MODE=1` and `PCB_RUN_BUDGET_S=1800` (or task-appropriate seconds) in the task harness environment.
- Ensure `$HOME/.local/bin` is on `PATH` so `pcbx`, `pcb-python`, `mcad-python`, `jlc-catalog`, and `kicad-sym-pack` resolve cleanly with zero host-specific paths.
- After the agent finishes, run `host/pcbx-release-audit --workspace <ro-dir> --isolation uid|container` outside the agent sandbox to issue `release_attestation.json`.

### Git `pre-commit` Hook (Staged Index Snapshot)
```bash
cat <<'EOF' > .git/hooks/pre-commit
#!/usr/bin/env bash
set -euo pipefail

if ! git diff --cached --name-only | grep -qE '\.(kicad_pcb|kicad_sch|kicad_dru|kicad_pro|intent\.json)$'; then
  exit 0
fi

STAGE_DIR="$(mktemp -d -t pcb_precommit_XXXXXX)"
trap 'rm -rf "$STAGE_DIR"' EXIT
git checkout-index --all --prefix="$STAGE_DIR/"

pcbx verify --project-dir "$STAGE_DIR" --tier milestone
EOF
chmod +x .git/hooks/pre-commit
```

### GitHub Actions Release Workflow
```yaml
name: pcb-release-audit
on:
  pull_request:
    paths: ['**.kicad_pcb', '**.kicad_sch', '**.kicad_dru', '**.kicad_pro', 'design.intent.json', 'parts.lock.json']
jobs:
  release-audit:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Stage read-only workspace and run host release audit
        env:
          PCBX_HMAC_KEY: ${{ secrets.PCBX_RELEASE_HMAC_KEY }}
        run: |
          install -m 600 /dev/null "$RUNNER_TEMP/release.hmac.key"
          printf '%s' "$PCBX_HMAC_KEY" > "$RUNNER_TEMP/release.hmac.key"
          mkdir -p "$RUNNER_TEMP/out"
          docker run --rm \
            -v "$GITHUB_WORKSPACE:/work:ro" \
            -v "$RUNNER_TEMP/release.hmac.key:/run/secrets/pcbx.key:ro" \
            -v "$RUNNER_TEMP/out:/out:rw" \
            <your-pcb-auditor-image> \
            host/pcbx-release-audit \
              --workspace /work \
              --isolation container \
              --hmac-key-file /run/secrets/pcbx.key \
              --out /out/release_attestation.json \
              --json
          rm -f "$RUNNER_TEMP/release.hmac.key"
      - uses: actions/upload-artifact@v4
        with:
          name: release-attestation
          path: ${{ runner.temp }}/out/release_attestation.json
```

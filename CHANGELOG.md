# Changelog

All notable changes to `pcb-agent-skills` are documented in this file.

## [4.0.0] — 2026-12-01 (OSS Release Edition)

### Fixed (P0 Real-World Bugs Uncovered in 13-Run Cross-Model Benchmark)
- **`sentinel_drc.py`**:
  - Added full support for KiCad 10 single-argument pad net syntax `(net "<name>")` alongside KiCad 8/9 two-argument `(net <id> "<name>")`.
  - Fixed isolated snapshot copy to resolve `${KIPRJMOD}`-relative paths inside `sym-lib-table` and `fp-lib-table` plus nested schematic sub-sheets, eliminating spurious `lib_footprint_issues` warnings.
  - Hardened XML-vs-PCB cross-check: XML export failures and empty XML/PCB mismatches now fail closed (`exit 4`) instead of silently reporting 0 mismatches; added `PARSER_SUSPECT` self-consistency guard.
  - Added explicit 3-mode verification contract (`--mode auto|modify|new-sealed|new-audit`) so 0→1 designs run cleanly under `PCB_AGENT_MODE=1` without deadlocking while strictly separating `local_checks_passed` from `oracle_verified` and `release_ready`.
- **`placement_dfm_gate.py`**:
  - Fixed `UnboundLocalError` where placeholder 3D model warnings appended before `warnings = []` initialization.
  - Upgraded VIPPO detection from center-point shrink to exact oriented-rectangle vs real drill-disk + tolerance intersection (catching pad-edge drill encroachment) and excluded true `np_thru_hole` mechanical drills from PTH VIPPO.
  - Added 0402 one-sided via thermal-asymmetry warning, THT finished-hole `-0.08 mm` tolerance & minimum annular ring audit (`2L >= 0.18 mm`, `4L+ >= 0.13 mm`), `--sides single|double`, `--allow-vippo-pads`, and `--allowed-overhang-refs`.
- **`fab_geometry_gate.py`**:
  - Added **Unfilled-Zone / Missing-Plane Gerber Detection (`UNFILLED_ZONE_GERBER`, `exit 3`)** verifying real poured `Region` copper exists on declared zone layers / 4L+ inner planes before release.
  - Added exact Gerber clear-polarity (`LPC`/`LPD`) compositing and Excellon PTH annular-ring verification.
- **`silk_placer.py`**:
  - Added component body (`*.Fab`/`*.CrtYd`) and board keepout-zone obstacle avoidance, minimum `0.30 mm` label-to-label gap enforcement, and atomic temp-file swap on `--apply`.
- **`jlc_order_gate.py`**:
  - Eliminated silent physical defaults: empty `{}` or missing required order fields now fail closed (`exit 4`).
  - Fixed 501–1000 X-ray tier price to official `$0.25/component`.
  - Changed omitted `cpl_rotation_approved` default to `false` (`exit 6: EXTERNAL_CONFIRMATION`).
  - Added duplicate Ref detection in BOM/CPL plus CPL numeric coordinate/rotation and assembly-side checks.
- **`thermal_green2d.py`**: Enforced strict finite-number & in-board coordinate validation across all board and source fields (`NaN`/`Inf` / out-of-bounds → `exit 4`).
- **`quarantine_review.py`**: Synchronized `NON_WAIVABLE_HARD_RULES` with every real finding ID emitted by `sentinel_drc.py` and all v4 gates (including `dru_*`/`pro_*`/`oracle_*` prefix guard; removed dead IDs).
- **`extract_datasheet_facts.py` & `parts_lock.py`**: Added multi-column pin-table matching, `PARTIAL` state for single-line pin matches, fail-closed unverifiable lock entries (`exit 4`), optional `pin_functions` symbol-name cross-checking (blocks package-column shifts), and single-JSON output when combining `--pack-symbols` & `--lock`.
- **`spice_mc_gate.py`**: Changed `include_corners` default to `true` and made any failing extreme corner a hard `exit 3 (DESIGN_VIOLATION)` regardless of Monte Carlo average yield.
- **`verify.sh`**: Unknown or missing stage `status` now always escalates to `4` (never `0`); preserved `check_weird.py` real exit codes; added `--mode`, `--tier fast|milestone|release`, `--copper-oz`, `--mask-color`, `--sides`, `--allow-vippo`, and `--allowed-overhang-refs` pass-through.

### Changed (Workflow, CLI Parity & OSS Ergonomics)
- Integrated concise **RUN CONTRACT v4** across all 4 `SKILL.md` files (3 modes, scoped blocking `part|block|board|release`, refill-and-SAVE before Gerber export, never mutate PCB syntax to appease a suspected checker bug, 15–20 min time-boxing).
- Aligned all documented CLI flags with verified host binaries (`krt-route --escalation off`, `kce sch apply`, `kce pcb legalize --max-dist 5 --strict`, `kce pcb dsn`, `tracemaker return-paths --nets '*'`, PID-scoped `${TMPDIR:-/tmp}` temp paths).
- Hardened `scripts/install.sh` (managed manifest, unmanaged-dir backup, `--dry-run`, atomic copy, no `chmod` on symlink targets) and `scripts/check_toolchain.sh` (KiCad 10/9 auto-detection, `--json` per-stage capability matrix, `--strict-python`).

## [3.0.1] — 2026-12-01
- Sealed `.kicad_pro` `net_settings.classes` relaxation, `PCB_AGENT_MODE=1` oracle lock, `warnings_by_type` breakdown, zero-silk cheat guard, and placeholder 3D model screening.

## [3.0.0] — 2026-12-01
- Added 5 new generic 0→1 gates (`parts_lock.py`, `placement_dfm_gate.py`, `silk_placer.py`, `jlc_order_gate.py`, `fab_geometry_gate.py`), hardened all 7 existing gates, scrubbed non-existent CLIs, and introduced the 14-case self-contained eval suite.

## [2.0.0] — 2026-12-01
- Initial standalone repository with 4-split skills, $O(N)$ unary DRU sentinel, out-of-workspace read-only oracle, SPICE Monte Carlo gate, and false-positive quarantine triage.

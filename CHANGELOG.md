# Changelog

All notable changes to `pcb-agent-skills` are documented in this file.

## [4.1.0] — 2026-12-01 (OSS Release Ready)

### Fixed (10 Pre-Release P0 Blockers + P1 Quality Hardening)
- **P0-1 (`verify.sh` + `evals/run_skill_eval.py`)**:
  - Under `--tier release`, omitting or skipping any mandatory release gate (`sentinel_drc`, `schematic_erc` unless `--board-only`, `check_weird`, `placement_dfm`, `--jlc-order`, `--fab-gerber`) now fails closed with `exit 4 (VALIDATION_INCOMPLETE)` and records `missing_release_stages`.
  - `release_ready=true` is now emitted ONLY when `--tier release`, `final_rc == 0`, `oracle_verified == true`, and `missing_release_stages == []`.
  - Preserved upstream blocking `check_weird.py` exit code (`native_rc == 1` → `DESIGN_VIOLATION` exit `3`).
  - Added strict CLI argument validation, relative-path resolution against `--project-dir`, explicit multi-PCB disambiguation (`exit 4`), and ERC `excluded_errors`/`excluded_warnings` reporting.
- **P0-2 (`sentinel_drc.py`)**:
  - Writable oracle files now trigger `oracle_writable` (`exit 5 UNSOUND_TAMPER`) under `--strict-oracle-path` (unless `--allow-writable-oracle` is explicitly passed).
  - Refuses vacuous parity PASS when BOTH XML netlist and PCB pad sets are empty (`exit 4`, `EMPTY_XML_AND_PCB_PAD_SET`, unless `--allow-empty-board` or `--board-only`).
  - Snapshots and verifies `.kicad_pro` `net_settings.netclass_patterns` & `netclass_assignments` (`pro_netclass_pattern_tampered`, `exit 5`) and verifies oracle `schema_version` & `board_stem` (`oracle_board_mismatch`, `exit 5`).
  - Hardened `_copy_project_snapshot` against escaping symlinks and recursive temp directories.
- **P0-3 (`fab_geometry_gate.py`)**:
  - Replaced coarse `bounding_box()` fallback on `gerbonara` `Region` and `Arc` objects with exact polygon/arc contour reconstruction (`Region.outline` + `arc_centers`) and inch-to-mm unit scaling, eliminating inflated copper areas (`> board area`) and false 2 oz soldermask-dam reports.
  - Composited copper `Region` dark/clear polarity (`LPD`/`LPC`), added duplicate-layer detection (`DUPLICATE_GERBER_LAYER`, `exit 4`), fail-closed explicit `--pcb` check, ZIP member size cap, and directory symlink guard.
  - Removed naive `dia <= 0.45 mm` skip in Excellon PTH audit, added `G85` plated routed-slot (`Line`) exact capsule annular-ring checking on L1 & bottom copper layers, and failed closed (`exit 4`) on corrupt Excellon files.
- **P0-4 (`placement_dfm_gate.py`)**:
  - Implemented exact 2-axis capsule/stadium geometry and local-axis annular-ring calculation (`min((w - dx)/2 - |ox|, (h - dy)/2 - |oy|)`) for rotated oval/slotted PTH pads and nested `(drill ... (offset ...))`, eliminating false negative annular rings and false VIPPO hits on slotted connector shell pads.
  - Fixed MLCC classification to exclude electrolytic/tantalum/film/radial/axial capacitors and added `--parts-lock parts.lock.json` cross-check.
- **P0-5 (`jlc_order_gate.py`)**:
  - Added `--tier estimate|release`: under `--tier release`, forbids inline `bom_refs`/`cpl_refs` substitution (requires real non-empty `bom_csv` + `cpl_csv` files) and requires bound `cpl_rotation_evidence` (`reviewer`/`source` + `cpl_sha256` matching actual `cpl_csv`) instead of a bare self-declared boolean.
  - Unrecognized CPL `Layer`/`Side` values now fail closed (`exit 4`, `CPL_UNKNOWN_SIDE`) instead of being silently dropped.
  - Added strict exact-integer & finite-Decimal validation and BOM missing-LCSC detection.
- **P0-6 (`extract_datasheet_facts.py` + `parts_lock.py`)**:
  - `extract_datasheet_facts.py`: Added page-footer noise filter (`"1 of 18"`, `"Page N"`, copyright/month-year footers) and required `>= 2` distinct pin numbers for `pin_configuration: VERIFIED`.
  - `parts_lock.py`: Upgraded `pin_functions` matching to preserve polarity (`+`/`-`/`#`/`~`/`_N`) and numeric token boundaries (`IN-` vs `IN+` and `PB10` vs `PB1` strictly rejected with `exit 3`); added optional `package_span_mm` / `body_width_mm` mechanical span verification (`FOOTPRINT_PACKAGE_SPAN_MISMATCH`, `exit 3`) to catch same-pin-count narrow-vs-wide footprint errors; locked relative paths strictly to `--project-dir`.
- **P0-7 (`quarantine_review.py`)**:
  - Synchronized `NON_WAIVABLE_HARD_RULES` with every hard violation code emitted across all gates and updated `_normalize_findings` to traverse ALL recognized finding arrays (including `tamper_findings`, `unconnected_items`, `schematic_parity`) and `kind` keys.
- **P0-8 (`spice_mc_gate.py`)**:
  - Added ngspice netlist/measurement/parameter directive sanitization (`UNSAFE_SPICE_DIRECTIVE`, `exit 4`).
  - Separated deterministic extreme corners (`corner_*`) from stochastic Monte Carlo yield denominator (`mc_*`).
  - Exposed explicit `missing_vertices` when `k > 5` prevents full $2^k$ vertex enumeration and added `--strict` (`exit 4`, `INCOMPLETE_CORNER_ENUMERATION`).
- **P0-9 (`install.sh` + `silk_placer.py` + `unsat_check.py` + `thermal_green2d.py`)**:
  - `install.sh`: Upgraded to mktemp staging + rollback-safe atomic swap (eliminated pre-destructive `rm -rf "$dst"`), protected unmanaged files/dirs in Claude & Codex dirs too, and added `--with-tools` to install portable `scripts/jlc-catalog` and `scripts/kicad-sym-pack`.
  - `silk_placer.py`: Fixed text-to-text gap half-threshold bug (`TEXT_GAP_MM / 2.0` → `TEXT_GAP_MM` for true `0.30 mm` spacing) and rolled back without overwriting original PCB when post-placement audit fails.
  - `unsat_check.py`: Clipped and union-merged overlapping keepouts per layer (`shapely.ops.unary_union` + exact sweep-line fallback), enforced `board.edge_keepout_mm` in CP-SAT bounds, and rejected duplicate refs/negative clearances/unknown edges (`exit 4`).
  - `thermal_green2d.py`: Added `--layers 2|4|6` (and `board.layers`) realistic default copper stackups with explicit `stackup_source` reporting and strict coverage/thickness validation.
- **P0-10 (Clean-Clone OSS Distribution & Docs)**:
  - Bundled portable stdlib-only `scripts/jlc-catalog` (with built-in atomic `sync`) and `scripts/kicad-sym-pack` (inline & multiline `extends`, collision guard, format version preservation) with zero host-specific paths.
  - Aligned all remaining CLI examples across `references/COMMANDS.md` (`krt-route`, `py_router/route.py --escalation off`, `kce pcb ses`, `lineforge solve`, `kicad-happy bom analyze`, `kicad-happy thermal --schematic --pcb`, `kce project new`).
  - Added neutral Model Role Matrix and clean-clone Quick Start to `README.md`, and added `CONTRIBUTING.md`.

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

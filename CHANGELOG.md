# Changelog

All notable changes to `pcb-agent-skills` are documented in this file.

## [5.0.0] — 2026-12-02 (Full-Stack Multi-Physics & Automated Routing Edition)

### Added (Full-Stack Routing, Mechanical EMC/SI, Cutline Capacity & 3 Multi-Physics Sim Gates)
- **`pcb-route/scripts/staged_route.py` (Automated Staged Autorouting Orchestrator)**:
  - Atomic backup + `.kicad_pro` SHA-256 anti-tamper lock (`exit 5 UNSOUND_TAMPER` + rollback if any router mutates design rules).
  - Staged critical-net/diff-pair routing (`--critical-nets`, `--diff-pairs`) followed by bulk routing (`tracemaker` / `freerouting` / `auto`) with **2-strike anti-churn cutoff** (`exit 3` if unconnected nets stop decreasing across consecutive passes).
  - Mandatory zone **refill-and-SAVE** into `.kicad_pcb` plus `kicad-cli` reload verification with automatic rollback on corrupt output (`exit 4`).
- **`pcb-route/scripts/emc_si_gate.py` (Mechanical 5-Pillar EMC/SI Verification Gate)**:
  - Mechanically audits `.kicad_pcb` (with optional `emc_spec.json` & `parts.lock.json`) across 5 physical pillars: (1) ESD `Terminal -> TVS -> Series R/IC` graph topology (`ESD_TVS_BYPASSED`) & TVS capacitance (`ESD_CAPACITANCE_EXCEEDED`), (2) Shapely Kelvin-over-SW projection (`KELVIN_SW_PROJECTION_OVERLAP`) & adjacent-layer broadside parallel overlap (`BROADSIDE_CROSSTALK_OVERLAP`), (3) differential-pair layer splits (`DIFF_PAIR_SPLIT_LAYER`), coupling (`DIFF_PAIR_LOW_COUPLING`), and skew (`DIFF_PAIR_SKEW`), (4) switching-node length (`SW_NODE_TOO_LONG`) & high-speed layer-transition GND stitch vias (`MISSING_STITCH_VIA`), and (5) analog rail digital load leakage (`AVDD_DIGITAL_LEAKAGE`).
- **`pcb-floorplan/scripts/unsat_check.py` v5 (Pose Export, Atomic PCB Apply & Cutline Channel Capacity Gate)**:
  - Preserves pure-feasibility Stage-1 CP-SAT (`num_search_workers=1`, exact `sufficient_conflict_core` on UNSAT) and adds Stage-2 deterministic pose polish on SAT, structured `poses` JSON output, atomic `--export-poses <poses.json>`, and lossless `--apply-pcb <board.kicad_pcb>` with isolated `kicad-cli` reload verification and automatic rollback (`exit 4`).
  - Added pre-routing **Cutline Routing Channel Capacity Gate (`routing_budget`)** evaluating net passable channel width across X/Y cutlines (subtracting keepouts, moats, and fixed/THT bodies per layer), warning at `>85%` and failing closed at `>100%` (`exit 3 CONGESTION_CUTLINE_OVERFLOW`) with actionable layer/width recommendations.
- **`pcb-verify-sim/scripts/pdn_sim_gate.py` (ngspice PDN AC Impedance & Load-Step Transient Gate)**:
  - Live `ngspice` multi-capacitor ESL/ESR AC impedance sweep ($Z_{\text{PDN}}(f) \le Z_{\text{target}}$) + transient load-step droop/overshoot verification (`PDN_Z_TARGET_EXCEEDED`, `PDN_LOAD_STEP_DROOP_EXCEEDED`, `PDN_LOAD_STEP_OVERSHOOT_EXCEEDED`) with optional PNG plots.
- **`pcb-verify-sim/scripts/thermal_3d_fem.py` (3D Orthotropic PCB Thermal FEM Runner)**:
  - Live **Gmsh** 3D meshing + **ElmerSolver** orthotropic ($k_{xy}/k_z$) steady-state heat transfer with thermal-via array effective conductivity, schema-compatible with `thermal_green2d.py` (`THERMAL_3D_SOURCE_OVER_TEMP`, `THERMAL_3D_BOARD_OVER_TEMP`) and optional top/bottom slice PNG plots.
- **`pcb-verify-sim/scripts/em_eye_gate.py` (High-Speed EM + PyBERT Eye Diagram Gate)**:
  - Live `lineforge` RLGC/S-parameter synthesis (or Touchstone `.s4p`/`.s2p`) $\to$ **PyBERT** eye diagram & mask verification (`EYE_HEIGHT_MASK_VIOLATION`, `EYE_WIDTH_MASK_VIOLATION`, `BER_ERROR_VIOLATION`, `NYQUIST_IL_VIOLATION`, `ZDIFF_TOLERANCE_VIOLATION`) with optional eye-diagram PNG plots.

### Changed (Unified 13-Stage Harness, Quarantine Sync, Toolchain Diagnostics & 23-Case Eval Suite)
- **`verify.sh`**: Integrated 4 new stages (`--run-emc` / `--emc-spec`, `--pdn-spec`, `--eye-spec`, `--thermal-3d-spec`) into the unified 13-stage fail-closed harness (`5 > 1 > 4 > 3 > 6 > 0`); auto-enabled `emc_si` under `--tier release`; mapped both `TOOL_MISSING` and `TOOL_MISSING_FAIL_CLOSED` cleanly to `exit 1`.
- **`quarantine_review.py`**: Synchronized all 21 new v5 hard violation IDs into `NON_WAIVABLE_HARD_RULES` and added `rule` key support in `_normalize_findings`.
- **`scripts/check_toolchain.sh`**: Added heavy-simulation diagnostics (`gmsh`, `ElmerSolver`, `PyBERT`/`skrf`) and per-stage capability flags (`route_emc_si_gate`, `verify_pdn_sim`, `verify_thermal_3d_fem`, `verify_em_eye`).
- **Docs & Evals**: Updated all 4 `SKILL.md` files (frontmatter `description <= 1024`), `references/COMMANDS.md`, `README.md` (17 scripts + 2 portable CLIs), and expanded `evals/run_skill_eval.py` to 23 self-contained live-solver & anti-reward-hacking cases.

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

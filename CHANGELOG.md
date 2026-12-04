# Changelog

All notable changes to `pcb-agent-skills` are documented in this file.

## [7.2.0] — 2026-12-04 (Log-Audit Closure: Board Edit SDK, Silk v3, Diff-Pair Closure, DC-IR 5.65x Speedup, PSpice Compat & Anti-Loophole Hardening)

### Added & Hardened (Driven Directly by 2-Model Forensic Log Audit of 4 Parallel `v7.1.0` Runs)
- **Board Editing SDK & Compact Cheat Cards (`bin/pcbx`, `adapters/kicad_edit_safe.py`, `core/pcbkit/report.py`, `core/pcbkit/ledger.py`)**:
  - Added 6 pure-S-expression `pcbx edit` ops (`set_refdes`, `upsert_gr_text`, `set_zone_props`, `set_3d_model`, `merge_copper_from_pcb`, `sync_from_sch`) + `pcbx board sync` inside `BoardTransaction`, eliminating KiCad 10 SWIG `BOARD.Remove()` `SIGSEGV` crashes.
  - Added `pcbx help <verb> --card` (`<= 25`-line cheat cards across all 18 verbs) to cut help/doc context bloat (previously 39–44% of tool output).
  - Fixed `pcbx py` exit classification (`rc=1` -> `exit=4 SCRIPT_ERROR`, never `TOOL_MISSING`; `rc > 128` -> `NATIVE_CRASH_SIGNAL`), added content-hashed STREAK fingerprinting, live `.pcb-route.lock` PID guards, protected `pcbx archive` denylist (`ARCHIVE_PROTECTED_PATH`, `--force-cad`), `PCB_HASH_DISCONTINUITY` tracking, `PCB_NEW_SESSION=1` / `PCB_RUN_START_EPOCH` budget reset, and global `--project-dir` normalization.
  - Registered all 11 new/missing finding codes in `core/pcbkit/defaults.v7.json` (`402` total `pcbx explain` codes, 0 non-stdlib imports).
- **Silk v3 — Same-Side Mount Enforcement & Legend Placer (`skills/pcb-floorplan/scripts/silk_placer.py`)**:
  - Closed the `F.Cu -> B.SilkS` RefDes escape hatch with `SILK_OPPOSITE_MOUNT_SIDE` (`exit=3`, optional `--allow-reverse-silk-refs` capped at `<= 5%`), raised default same-side visible coverage floor to `95%`, extended `--normalize-font` to board-level `gr_text`, and added `--nudge-board-legends` + `pcbx silk legend --anchor <REF> --text <TXT>`.
- **3D Model Fail-Closed & MCAD Missing-Baseline Separation (`placement_dfm_gate.py`, `mcad_fit_gate.py`)**:
  - Fixed `--require-3d-models` so unresolved/missing `${KICAD*_3DMODEL_DIR}` paths fail closed (`MISSING_3D_MODEL`) instead of treating unknown paths as present; added `--example-spec`.
  - Separated missing host stock KiCad 3D baselines (`exit=4 MODEL_BASELINE_UNAVAILABLE`) from genuine model offset/rotate/scale/hide tampers (`exit=5 UNSOUND_TAMPER`).
- **Diff-Pair Closure, Power-Pour v2, `SIGTERM` Process-Group Cleanup & DC-IR PTH Fix (`route_algorithms.py`, `staged_route.py`, `dc_ir_gate.py`)**:
  - Added `pcbx route diffpair --rip-existing` (handling dual-pad reversible connectors + inline ESD chains) and `--rip-diff-pairs` in `staged_route.py`.
  - Upgraded `pcbx route power-pour` with solid pad connections on `>= 3 A` nets, deterministic net priority (`4`/`3`), `--replace` idempotency, and `pcbx check copper --example-spec`.
  - Added `start_new_session=True` process-group `SIGTERM`/`SIGINT` cleanup in `staged_route.py` (kills child/grandchild routers and releases `.pcb-route.lock` immediately).
  - Separated soldered component PTH pins (`PTH:*`, `max_pth_pin_current_a`) from inter-layer board vias (`VIA_*`, `0.8 A`) in `dc_ir_gate.py` and vectorized mesh/matrix assembly for a **5.65x speedup** (`84.2s -> 14.9s` on a 4L 2 oz power board, `< 0.01%` delta).
- **Verify Engine Self-Containment, SPICE PSpice Compat & Clean `--check-svg` (`verify_runner.py`, `spice_mc_gate.py`, `extract_datasheet_facts.py`, `sch_visual_gate.py`)**:
  - Fixed `_stage_erc_sch` to copy `sym-lib-table`, `library/`, and all `${KIPRJMOD}` local symbol dirs (eliminating phantom ERC warnings); exempted `verify/scratch/` & `*_preview/_draft.json` from staleness churn; raised `parts_lock` timeout to `180s`; added real `script_sha256`, optional `.install_manifest.sha256` integrity audit (`TOOLCHAIN_MODIFIED`, exit 5), and `verify/VISUAL_SIGNOFF.md` check (`VISUAL_SIGNOFF_MISSING`).
  - Added `--compat psa` (`ngbehavior=psa` auto/explicit PSpice compat), project-confined `.include` allowlist with `model_file_hashes`, `--keep-deck`, and ELF binary validation (`SPICE_UNTRUSTED_BINARY`, exit 5) in `spice_mc_gate.py`.
  - Made `extract_datasheet_facts.py --render-unresolved-pages` accept an optional directory argument (`nargs="?"`), and fixed `sch_visual_gate.py --check-svg` KiCad 10 stroked-text double-emission noise (`329 -> 0` false overlaps on clean schematics).
- **Updated All 4 `SKILL.md` Files (`11.9 KB` Combined) & Expanded Verification Suites (`86/86` Evals, `36/36` P0)**:
  - Updated all 4 `SKILL.md` files (each `< 3.0 KB`), `references/VISUAL_SIGNOFF.md`, and `references/TOOLCHAIN_GOTCHAS.md` with `--card` usage, `pcbx edit`/`board sync` SWIG safety, same-side silkscreen discipline, native full-res PNG inspection -> `verify/VISUAL_SIGNOFF.md`, `verify/scratch/`, OCP `CornerMin().Coord()`, and drawing-cited USB-C `.kicad_dru` guidance.
  - Expanded suites to **86/86 eval cases** and **36/36 P0 defect injection classes (0/36 FP)**.

## [7.1.0] — 2026-12-04 (Senior-EE Visual Craftsmanship, Power-Pour Pre-Routing, Mating-Vector/3D Gates & Schematic Visual DRC)

### Added — Visual, Mechanical, Copper & Schematic Quality Gates (From 4-Model Pixel Audit of 22 Boards)
- **Pre-Route IPC-2152 Power-Pour Synthesizer & Copper Craftsmanship Gate (`pcbx route power-pour`, `pcbx check copper`, `skills/pcb-route/scripts/route_algorithms.py`, `staged_route.py`)**:
  - Added atomic `BoardTransaction` `run_power_pour()` to synthesize single-piece IPC-2152 copper polygon zones for high-current nets (`>= 3 A`) and inject outer-layer signal keepout zones beneath power inductors (`L*`) *before* signal routing.
  - Added `audit_copper_craftsmanship()` checking `POWER_NET_MISSING_POUR`, `POWER_ZONE_FRAGMENTED` (multi-island high-current/switch-node zones), `TRACE_UNDER_POWER_INDUCTOR`, `MOUNTING_HOLE_IN_ISOLATION_BARRIER` (M3 washer radius + creepage clearance), `ISOLATION_CREEPAGE_PINCH`, `KELVIN_PAIR_LENGTH_MISMATCH`, `ANALOG_GROUND_VOID_EXCESSIVE`, and `OPENS_BLOCK_EXPORT` (`opens > 0` export gate).
- **Silkscreen Association v2 (`skills/pcb-floorplan/scripts/silk_placer.py`)**:
  - Enforced hard RefDes tether limits (`--max-passive-tether-mm 2.5`, `--max-ic-tether-mm 4.0`) with `refdes_distance_summary` (`median_mm`, `p95_mm`, `max_mm`, top-5 `worst_offenders`) and `SILK_TETHER_EXCEEDED`.
  - Added galvanic/isolation domain locking (`SILK_CROSS_MOAT_VIOLATION`), 3D body overhang keepouts (`--body-overhang-margin-mm 0.4`, `SILK_OCCLUDED_BY_3D_BODY`), colinear edge-connector order constraints (`SILK_NEIGHBOR_ORDER_SWAPPED`), and board-level functional legend collision/anchor checks (`SILK_FUNCTIONAL_LEGEND_COLLISION`, `SILK_FUNCTIONAL_LEGEND_MISPLACED`).
- **Connector Mating-Vector, Wire-Entry Corridor, 3D Model & Single-Side Discipline Gates (`skills/pcb-floorplan/scripts/placement_dfm_gate.py`)**:
  - Added edge-connector mating-vector orientation checks (`CONNECTOR_FACING_INWARD`), `4 mm` interior wire-entry clearance corridor checks (`CONNECTOR_ENTRY_BLOCKED`), un-declared header edge protrusion checks (`CONNECTOR_EDGE_PROTRUSION`), assembled 3D model coverage (`MISSING_3D_MODEL`, `3D_MODEL_PLACEHOLDER`), and single-side discipline warnings (`UNNECESSARY_DOUBLE_SIDED_ASSEMBLY`).
- **Schematic Visual & Wire-Connectivity DRC (`pcbx check sch-visual`, `skills/pcb-schematic-datasheet/scripts/sch_visual_gate.py`)**:
  - Added deterministic recursive schematic analysis detecting pure pin-to-label stub grids (`SCH_LABEL_SOUP_RATIO`), supply rails drawn solely as text labels instead of `power:*` symbols (`SCH_POWER_RAIL_TEXT_ONLY`), empty pinless hierarchical sheet boxes (`SCH_EMPTY_HIERARCHICAL_SHEET`), visible RefDes/Value/label/note/SVG glyph collisions (`SCH_TEXT_COLLISION`), incomplete title blocks (`SCH_TITLE_BLOCK_INCOMPLETE`), and underutilized `A0`/`A1` canvases (`SCH_CANVAS_UNDERUTILIZED`).
- **Senior-EE Visual Inspection Pack & Signoff Checklist (`pcbx inspect`, `skills/pcb-verify-sim/scripts/visual_inspect_pack.py`, `references/VISUAL_SIGNOFF.md`)**:
  - One-command visual pack generator emitting `schematic.png`, separate per-layer copper plots (`layer_{F,In1,In2,B}_Cu.png`), bright magenta `ratsnest_overlay.png`, standardized orthographic `render_{top,bottom}.png`, and PIL zoom grids (`crops/connectors_grid.png`, `crops/worst_silk_grid.png`) + `visual_pack_manifest.json`.
  - Embedded mandatory Senior-EE visual signoff instructions across all 4 `SKILL.md` files (`11.4 KB` combined, all `< 3.0 KB`) backed by progressive-disclosure `references/VISUAL_SIGNOFF.md`, and registered all **26** new finding codes in `core/pcbkit/defaults.v7.json` (`391` total `pcbx explain` codes).
- **Honest `README.md` Showcase & Expanded Verification Suites (`evals/run_skill_eval.py`, `evals/run_p0_injection_suite.py`)**:
  - Reframed `README.md` around full pixel-vs-report honesty (promoting the cleanest 0-ERC/0-DRC/0-warning board to #1, stating exact isolated vs common-ground channels & caveats, and moving the blocked 2 oz power controller into a dedicated **Caught by `pcbx`: Fail-Closed Release-Hold Case Study**).
  - Expanded automated regression coverage to **78/78 eval cases** and **30/30 P0 defect injection classes (0/30 FP)**.

## [7.0.2] — 2026-12-04 (Astra #4 Final Micro-Closure: All Remaining P0/P1/P2 Edge Cases)

### Fixed & Hardened
- **B2 Sign-Preserving Rail Qualifier & Digest/Fidelity Claim Verification (`host/pcbx-release-audit`, `core/pcbkit/verify_runner.py`)**:
  - Preserved rail polarity explicitly in `_extract_multi_claim_qualifier()` (`+5V` → `pos_5v`, `-5V` → `neg_5v`, never collapsing opposite rails to `5v`).
  - Required exact `spec_sha256` / `input_sha256` and `fidelity` (`fast` vs `fem`) parity in `_compare_claim()` so a workspace PASS claim with mismatched input digest or fidelity always fails closed as `CLAIM_NOT_REPRODUCED` (`exit 5`), and recorded `spec_sha256` across all spec-driven stages in `verify_runner.py`.
- **B3 `G04 #@!` Gerber X2 Attribute Preservation & Empty Shipping ZIP Rejection (`host/pcbx-release-audit`)**:
  - Narrowed `_CAM_VOLATILE_RE` to strip only volatile `TF.(CreationDate|GenerationSoftware|MD5|Part|ProjectId|SameCoordinates)` headers and non-`#@!` comments while preserving and canonicalizing `G04 #@! TF.FilePolarity`, `TF.FileFunction`, and `TA.AperFunction` attributes per Gerber X2 §5.1.1 so polarity flips always trigger `FAB_EXPORT_MISMATCH`.
  - Rejected empty or non-CAM shipping `.zip` archives in `fab/`/`gerbers/` with `FAB_EXPORT_MISMATCH` (`exit 5`) and recorded their archive digest.
- **MCAD Multi-Model Restored Solid Count Check (`skills/pcb-floorplan/scripts/mcad_fit_gate.py`)**:
  - Verified counterfactual STEP re-exports for footprints with removed/hidden models contain at least all expected visible library model solids (`>= max(lib_visible_models, tampered_solids + missing_models)`), failing closed with `MCAD_COUNTERFACTUAL_ERROR` (`exit 4`) if a re-export returns only surviving solids.
- **Thermal High-Aspect-Ratio Image Grid + Exact Rectangular Tail & Explicit `h` Intent Audit (`skills/pcb-floorplan/scripts/thermal_green2d.py`, `core/pcbkit/verify_runner.py`)**:
  - Expanded per-axis image reflection orders independently (`N_axis = min(max(base, ceil(6 / (m * L_axis))), 28)`) and replaced the equal-area disk tail with the exact 2D polar rectangular-complement continuum integral so high-aspect-ratio boards (e.g., `5 × 40 mm, 0.1378 W, h=6/6`) converge accurately (`>= 85.981 °C`, `exit 3`).
  - Extended `_stage_thermal_spice()` post-run intent auditing to compare explicit 2D/FEM spec `h_top_W_m2K` / `h_bot_W_m2K` against `design.intent.json`, rejecting looser convection coefficients without forced-air evidence (`THERMAL_INTENT_MISMATCH`, `exit 3`).
- **PDN Exact Nodal Shared-Via Branch Topology (`skills/pcb-verify-sim/scripts/pdn_sim_gate.py`)**:
  - Replaced Union-Find merging of overlapping shared-via groups with true physical via-node modeling in ngspice (separate rail-side and return-side shared via inductors, per-capacitor private via retention, and `1 mΩ` copper ties for multi-via same-side pads), eliminating artificial resonance collapse (`~26.69 mΩ` vs `6.72 mΩ` at `8 MHz`).
- **EMC/SI Shunt ESD/TVS & Intermediate-Tap Exclusion (`skills/pcb-route/scripts/emc_si_gate.py`)**:
  - Excluded shunt ESD/TVS protection devices (including `U*` parts like `USBLC6`/`TPD2E`/etc. and topologically intermediate pass-through taps) from diff-pair terminal endpoint selection so longest driver-to-receiver paths always expose true skew regardless of ESD RefDes (`U2` or `D2`).
- **Placement Non-Connector `fixed=true` Edge Clearance & Router Stagnation (`skills/pcb-floorplan/scripts/unsat_check.py`, `skills/pcb-route/scripts/staged_route.py`)**:
  - Enforced `copper_edge_clearance_mm` on `fixed=true` non-connector SMD components (exempting only edge connectors, explicit overhang declarations, mounting holes, or explicit `edge_clearance_mm: 0`).
  - Reclassified `searches`/`expansions` as work counters once `opens` is being reported so stuck opens with rising search counts terminate cleanly on stagnation.

## [7.0.1] — 2026-12-04 (Astra #3 Mathematical, Physics, Geometry, Routing & Host-Audit P0/P1 Closure)

### Fixed & Hardened
- **KiCad ERC `pin_map` Matrix Audit, Multi-PDN Keying & Thermal Intent Enforcement (`core/pcbkit/verify_runner.py`, `core/pcbkit/defaults.v7.json`)**:
  - Audited `erc.pin_map` in `.kicad_pro` against KiCad's default pin-conflict matrix (blocking downgraded `output`-vs-`output` / `power_out` / `no_connect` rules as `UNSOUND_TAMPER`, `exit 5`) and restored canonical `erc.pin_map` in sanitized temporary `.kicad_pro` execution.
  - Keyed multi-rail PDN stage results distinctly by rail/spec stem so multiple PDN specs in a project all run and report without overwriting each other.
  - Enforced `design.intent.json` thermal consistency (`THERMAL_INTENT_MISMATCH`) and synced all emitted finding codes into `core/pcbkit/defaults.v7.json` (`365` registered codes, `0` unregistered).
- **Host Release Auditor Polarity/Zip CAM Parity & Downstream Authorization (`host/pcbx-release-audit`)**:
  - Preserved manufacturing-significant Gerber X2 attributes (`%TF.FilePolarity,...*%`, `%TF.FileFunction,...*%`, `%TA.*`, `%TO.*`, `%TD.*`) during normalized CAM parity checking and audited every shipping `.zip` CAM archive alongside loose Gerbers (`FAB_EXPORT_MISMATCH`, `exit 5`).
  - Hardened `--verify-attestation` to enforce release authorization (`authorized = sealed and release_ready and exit_code == 0`), rejecting validly HMAC-signed FAILED attestations (`authorized=False`, non-zero exit).
- **SPICE Union-Find `testbench_refs` Subcircuit Closure (`skills/pcb-verify-sim/scripts/spice_mc_gate.py`)**:
  - Replaced single-element `testbench_refs` boundary checks with Union-Find connected-component analysis so multi-element series/bridged testbench chains (e.g., 2×`5 kΩ` via an off-board midpoint) cannot bridge internal non-connector schematic nodes (`SPICE_SCHEMATIC_TOPOLOGY_MISMATCH`, `exit 3`).
- **Placement Sub-Grid Fixed Residual CEGAR & Verify CAD Preservation (`skills/pcb-floorplan/scripts/unsat_check.py`)**:
  - Added sub-grid fixed-component residual tracking inside CEGAR exact-polygon overlap detection so fixed parts displaced by `< grid_mm` cannot hide collisions, preserved exact CAD pad/outline geometry during `--verify` / intent merges, and tightened edge-pad clearance checks.
- **MCAD KiCad Euler Rotation Order, Model Identity & Fail-Closed Counterfactuals (`skills/pcb-floorplan/scripts/mcad_fit_gate.py`)**:
  - Aligned 3D footprint rotation reconstruction with KiCad's exact intrinsic XYZ Euler order, verified footprint-to-library model path identity, and failed closed with `MCAD_COUNTERFACTUAL_ERROR` whenever counterfactual geometry evaluation errors occur.
- **EMC/SI True Driver-to-Receiver Path Skew (`skills/pcb-route/scripts/emc_si_gate.py`)**:
  - Replaced naive sum-of-segments length matching with exact per-layer copper + via connectivity graph splitting and Dijkstra shortest driver-to-receiver path measurement, exposing testpoint/dangling-stub skew masking (e.g., `10 mm` P + `2 mm` TP stub vs `12 mm` N → `2.0 mm` `DIFF_PAIR_SKEW`, `exit 3`).
- **2D Thermal Mean Floor & 3D Thermal FEM Intent/Bottom-Side/Refinement (`skills/pcb-floorplan/scripts/thermal_green2d.py`, `skills/pcb-verify-sim/scripts/thermal_3d_fem.py`)**:
  - Upgraded `thermal_green2d.py` with adaptive image-order expansion, exact continuum tail correction, and exact insulated-edge steady-state mean temperature floor ($T_{\text{amb}} + P / (h_{\text{total}} A)$), preventing small-board under-prediction (e.g., `10×10 mm, 0.1 W, h=6/6` → `>= 108.33 °C`, `exit 3`).
  - Hardened `thermal_3d_fem.py` for intent schema parity (`THERMAL_SPEC_PCB_MISMATCH`), bottom-side heat-source placement (`B.Cu`), and mandatory fine-mesh convergence refinement.
- **Anonymous PDN 1-to-1 Bipartite Matching (`skills/pcb-verify-sim/scripts/pdn_sim_gate.py`)**:
  - Matched every anonymous/refless PDN capacitor unit 1-to-1 via maximum bipartite matching against distinct remaining populated PCB capacitors on `{rail, return}` within `±25%` parsed value tolerance (`PDN_CAP_VALUE_MISMATCH`, `exit 3`) and bound matched refs for shared-via ESL auditing.
- **VIPPO Arc Connectivity & Stagnation Runner (`skills/pcb-route/scripts/route_algorithms.py`, `skills/pcb-route/scripts/staged_route.py`)**:
  - Added `(arc ...)` trace connectivity handling inside `nudge_vippos_off_pads` and `fanout_unconnected_zone_pads`, and tightened stagnation-aware subprocess handling in `staged_route.py`.
- **DRC Error-Capable Saturation Fail-Closed (`skills/pcb-verify-sim/scripts/kicad_drc_adapter.py`)**:
  - Restricted errors-only per-code saturation exemptions strictly to purely cosmetic warning-only silkscreen types so error-capable DRC codes (including excluded `clearance`/`shorting_items` sharing KiCad's per-code budget) always fail closed.
- **25-Class P0 Defect Injection Suite (`evals/run_p0_injection_suite.py`)**:
  - Expanded `evals/run_p0_injection_suite.py` from 22 to **25 Clean-vs-Poisoned pairs** (`P0_23` series `testbench_refs` + anonymous PDN cap, `P0_24` USB HS TP stub skew + 2D thermal mean floor, `P0_25` validly signed FAILED attestation rejection + flipped `%TF.FilePolarity` Gerber), verified at **72/72 evals** and **25/25 TP, 0/25 FP** across both repo and installed `~/.agents/skills`.

## [7.0.0] — 2026-12-03 (Unified `pcbx` & Pure-MIT Core, Verified Placement/Routing/Silk Synthesis, CAD-Bound Physics & Two-Layer Host Release Signoff)

### Added — Phase 7A: Pure-MIT Core, Zero-Friction Runtime & P0 Hardware/Power Closure
- **Pure-Stdlib MIT `core/pcbkit` & Unified `bin/pcbx` CLI**:
  - Added pure-stdlib MIT core modules (`core/pcbkit/sexpr.py`, `design_ir.py`, `report.py`, `ledger.py`, `kicad_cache.py`, `defaults.v7.json`) with zero GPL/LGPL imports and 3-tier portable discovery (`$PCBX_CORE_DIR` → `<repo>/core` → `$XDG_DATA_HOME/pcb-agent-skills/core`).
  - Launched unified `bin/pcbx` dispatcher (`doctor`, `ir build`, `lib variants|show-symbol|diff-symbol|sync-cache`, `fetch-datasheet`, `datasheet facts|attest`, `lock check`, `place solve`, `route run|fanout|clean|stitch|via-bank`, `silk place`, `check <gate>`, `edit`, `py`, `archive`, `explain <CODE>`) with `PCBX_RESULT` and `CONTINUE:` sentinels, append-only SHA-256 hash-chained `.pcbx/ledger.jsonl`, content-addressed `.pcbx/scripts/<sha256>.py` backups, `STREAK` (3x loop guard), `THRESHOLD_FIT_ACROSS_ATTEMPTS`, and `PROVENANCE_GAP`.
  - Isolated KiCad SWIG `pcbnew` mutations inside `adapters/kicad_edit_safe.py` (`pcbx edit`) to eliminate in-process `SIGSEGV` crashes and accidental `.kicad_pro` mutations; added SQLite KiCad library index (`pcbx lib sync-cache`) eliminating ad-hoc Docker container launches.
- **Bounded Datasheet Fetch & L1–L6 Extraction/Attestation (`fetch_datasheet.py`, `extract_datasheet_facts.py`)**:
  - Added `fetch_datasheet.py` with 5 s connect / 20 s request / 60 s total timeouts, HTTP/2→HTTP/1.1 fallback, `%PDF-`/`%%EOF` validation (`NOT_A_VALID_PDF`), and 3-retry part-scoped budget (`FETCH_BUDGET_EXHAUSTED`, `continue: true`).
  - Upgraded `extract_datasheet_facts.py` to an L1–L6 ladder (`pdftotext`, `-layout`, `-bbox-layout` XML table clustering, geometric pinout pairing, `symbol_text_concordance`, `pdftoppm` visual evidence packets) plus deterministic SHA-256-bound `--attest` (`VERIFIED_BY_TRANSCRIPTION` / `PARTIAL_SINGLE_SOURCE` / `exit 5` tamper).
- **P0 Hardware & Manufacturing Closure (`parts_lock.py`, `dc_ir_gate.py`, `fab_geometry_gate.py`)**:
  - `parts_lock.py`: Added MPN variant matching (`MPN_SYMBOL_VARIANT_MISMATCH`), official-library local symbol diff (`LOCAL_SYMBOL_DIVERGES_FROM_LIBRARY`), peripheral AF & `--firmware-pinout` verification (`PIN_FUNCTION_NOT_AVAILABLE`), connector PCB thickness protrusion (`CONNECTOR_PCB_THICKNESS_MISMATCH`), netlist-derived output capacitance cross-check (`DECLARED_CAP_MISMATCH`), and galvanic isolation withstand rating checks.
  - `dc_ir_gate.py`: Added coupled multi-net `series_bridges` + `commutation_paths` global sparse sheet FEM, zero-config `scipy.sparse.csgraph.maximum_flow` static audit (`SINGLE_VIA_SERIES_BOTTLENECK`, `UNAUDITED_POWER_PATH_NET`), and `--plan` inspection mode.
  - `fab_geometry_gate.py`: Added real baseline-orthogonal glyph height measurement and representation-independent filled-Region morphological opening + medial-axis neck-width checks (`SILK_POLYGON_THIN_FEATURE`) closing polygon-silk bypasses.

### Added — Phase 7B: Atomic `BoardTransaction`, 3-Stage Placement, 6-Algo Routing & Global CP-SAT Silkscreen
- **Atomic Project Mirror (`core/pcbkit/transaction.py`)**: Added pure-stdlib `BoardTransaction` mirroring `.kicad_pcb`/`.kicad_pro`/`.kicad_dru`/hierarchical `.kicad_sch`/local libs, freezing candidate bytes before reload verification, and holding a persistent `.pcbx-tx.lock` across final hash checks and atomic `os.replace` (`CONCURRENT_EDIT_CONFLICT` exit 4, `UNSOUND_TAMPER` exit 5).
- **3-Stage Placement Engine (`unsat_check.py` / `pcbx place solve`)**:
  - Added `--from-pcb` asymmetric 4-rotation courtyard, exact non-rectangular polygon, pad/net, and `edge_overhang` extraction (`EDGE_OVERHANG_INFERRED`).
  - Implemented Stage 1 (`synthesize` Dirichlet Laplacian + thermal-repulsion seed), Stage 2 (`legalize`/`synthesize` deterministic pin-center HPWL CP-SAT with sound exact-polygon & analytic-circle CEGAR lazy cuts), Stage 3 (`refine` deterministic LNS over worst-HPWL clusters), and quantitative `relaxation_suggestions[]` on UNSAT.
- **6-Algorithm Routing & Copper Repair Suite (`staged_route.py`, `route_algorithms.py` / `pcbx route`)**:
  - Enforced single-instance `.pcb-route.lock` (`ROUTE_ALREADY_RUNNING`) and unified `--layers auto|F.Cu,B.Cu` plane protection across all backends (`FORBIDDEN_LAYER_TRACKS`, `VIPPO_INCREASE`).
  - Added octilinear multi-pad diff-pair chain routing (`Connector -> TVS -> Series -> IC`), inline TVS order conflict detection (`DIFF_CHAIN_ORDER_PLACEMENT_CONFLICT`), chamfered trombone skew compensation, verified auto-locking (`--lock-coupled-diff-pairs`, `lock_ledger[]`), stagnation-aware multi-backend escalation (`--stagnation-timeout-s`), 2 oz staggered dogbone fanout (`pcbx route fanout`), pure-MIT graph copper cleaner (`pcbx route clean`), `polylabel` isolated GND island stitcher (`pcbx route stitch`), and off-pad parallel via-bank + dual-layer strap reinforcer (`pcbx route via-bank`).
- **Global CP-SAT Silkscreen Placer (`silk_placer.py` / `pcbx silk place`)**:
  - Upgraded to multi-ring 8-direction `{0°, 90°}` CP-SAT independent-set placement with neighbor-ambiguity penalty, KiCad 10 `(at x y unlocked)` support, top-level via/graphic avoidance, `--commit-feasible` partial commit, and proven-unplaceable partial certificates (`<= 10%` non-IC/non-polarized).

### Added — Phase 7C: CAD-Bound Physics, Single Intent, 12-Stage Parallel `pcbx verify`, Host Release Signoff & Slim Docs
- **CAD-Bound Multi-Physics & Anti-Cheat Upgrades**:
  - `spice_mc_gate.py`: Schematic-derived DUT generation + topology isomorphism verification, `diff_amp_cmrr`, `fullscale_saturation`, `logic_threshold_margin`, and top-5 sensitivity corners.
  - `mcad_fit_gate.py`: Counterfactual 3D offset tamper verification against original footprint offsets and connector top-mating datum derivation.
  - `thermal_green2d.py` / `thermal_3d_fem.py`: PCB auto-extracted heat sources and multi-wall parallel enclosure resistance $\Delta T_{\text{enclosure}}$ modeling.
  - `pdn_sim_gate.py`: IR-derived BOM capacitor table with shared-via parasitic deduplication.
- **Unified `design.intent.json`, 12-Stage Parallel `pcbx verify`, Triage & Separate-UID Host Audit**:
  - Consolidated 14 boundary specs into 7-section `design.intent.json` (`pcbx intent init/check` with `"_todo"` fail-closed markers), added 12-stage parallel hash-cached `pcbx verify`, `pcbx next`, `pcbx status --write`, and separate-UID / read-only `host/pcbx-release-audit` emitting sealed `release_attestation.json` (`ATTESTATION_UNSEALED`, `CLAIM_NOT_REPRODUCED`).
- **Slim `<= 12 KB` Skill Docs & Unified Reference Suite**:
  - Slimmed all 4 `SKILL.md` files to `<= 3.0 KB` each (`<= 12.0 KB` total, `<= 250`-char descriptions) with the one-sentence anti-abort rule, unified `pcbx` workflows, and zero host/oracle clutter.
  - Added consolidated `references/SCHEMAS.md`, `references/HOOKS_AND_CI.md`, and `references/TOOLCHAIN_GOTCHAS.md`, updated `README.md` with the MIT License Boundary Table, and expanded automated regression coverage to 72 deterministic cases + 22-class P0 defect injection suite.

### Hardened — `v7.0.0` Final Release Signoff Polish (`B1`–`B6` & `P1`)
- **KiCad `.kicad_pro` Sanitized Execution & Severity Audit (`B1`, `core/pcbkit/verify_runner.py`)**: Expanded critical DRC/ERC anti-tamper auditing to block `warning` downgrades and `tracks_crossing` / `annular_width` / `creepage` / `invalid_outline` / `zones_intersect` / `pin_to_pin` tampering, and executes DRC/ERC against a sanitized temporary `.kicad_pro` copy stripping `rule_severities` and exclusions.
- **Separate-UID Release Auditor, Full Release Replay & HMAC Verification (`B2`–`B4`, `host/pcbx-release-audit`)**:
  - Refuses sealing `milestone`/`fast` runs or workspaces with archived required artifacts (`parts.lock.json`, `design.intent.json`, `fab/`), running full release-tier replay on an isolated snapshot.
  - Hardened Gerber/Excellon CAM parity against KiCad 10 X2 attributes and `--subtract-soldermask` while catching copper/drill/BOM tampering (`FAB_EXPORT_MISMATCH`, `exit 5`).
  - Default `--isolation uid` strictly requires separate OS UID ownership (`not owned_by_auditor`) with explicit `--allow-same-uid-readonly` opt-in for single-UID CI fixtures; `--verify-attestation` requires valid HMAC-SHA256 signatures and rejects unsigned attestations (`exit 5`).
- **SPICE `testbench_refs` Boundary Enforcement (`B5`, `spice_mc_gate.py`)**: Blocks `testbench_refs` passives from bridging internal non-connector schematic nodes (`SPICE_SCHEMATIC_TOPOLOGY_MISMATCH`, `exit 3`) while accepting legitimate off-board/connector/stimulus boundary loads with explicit `SPICE_TESTBENCH_ELEMENTS_USED` reporting.
- **Conservative Snug-Box MCAD Keepouts & Placement/Routing/Fab Polish (`B6` & `P1`, `mcad_fit_gate.py`, `unsat_check.py`, `route_algorithms.py`, `staged_route.py`, `fab_geometry_gate.py`, `bin/pcbx`)**:
  - Guaranteed zero uncovered keepout area and zero full-board over-cover on snug thin-wall enclosures (`0.45 mm` clearance strips), refined VIPPO nudger & 3-router escalation ladder, hardened Excellon/mixed-layer fab CAM parsing, and registered `SPICE_TESTBENCH_ELEMENTS_USED` in `defaults.v7.json`.

## [6.2.1] — 2026-12-03 (Fail-Closed Thermal Convergence, MCAD Slab/Recess & Harness Sync Patch)

### Fixed
- **Fail-Closed Thermal 3D FEM Mesh Convergence (`thermal_3d_fem.py`)**:
  - When coarse thermal margin `< 5.0 °C` triggers the mandatory finer-mesh convergence check and the fine pass fails, errors, or times out (`fine_nodes is None` or non-zero exit without valid fine temperatures), the gate now fails closed with `status: "VALIDATION_INCOMPLETE"`, `exit_code: 4`, and finding `THERMAL_CONVERGENCE_INCOMPLETE` instead of returning coarse `PASS / exit 0`. Passing fine meshes within margin still exit `0`; fine limit violations or discretization delta exceeding margin exit `3` (`THERMAL_MARGIN_BELOW_MESH_UNCERTAINTY`).
- **3D MCAD Degenerate Slab & Receptacle Recess Precision (`mcad_fit_gate.py`)**:
  - Guards `_export_height_keepouts` against degenerate zero-thickness slabs (`abs(z_hi - z_lo) <= 1e-3`) so slabs touching enclosure faces with floating-point tolerance noise never raise `Standard_DomainError`, and wraps OCCT slab cuts with explicit `(z_lo, z_hi)` diagnostics.
  - Computes `MCAD_RECEPTACLE_RECESS` from the envelope's actual `origin_mm` (mating face center) projected along its insertion axis rather than full connector bounding-box center (avoiding false positives from through-hole pins/legs on elevated/edge connectors).
- **Return-Path Launch Exclusion Audit & Hard Ceiling (`return_path_gate.py`)**:
  - Audits `launch_pad_exclusion_mm` (top-level and per-signal): `> 0.75 mm` records `SPEC_RELAXED` in `spec_relaxations[]`, and `> 2.5 mm` fails closed with exit `3` (`DESIGN_VIOLATION`, `LAUNCH_EXCLUSION_EXCESSIVE`) so large exclusion radii cannot bypass return-path checking.
- **Heavy-Copper Fine-Pitch Escape Threshold (`unsat_check.py`)**:
  - Tightens `FINE_PITCH_HEAVY_COPPER_ESCAPE_RISK` to require true heavy-copper outer rules (`outer_copper_oz >= 2.0` OR both `track_width_mm >= 0.19` and `clearance_mm >= 0.19`), eliminating false triggers on 1 oz `0.18/0.15 mm` boards.
- **Unified Harness Alignment & Scoped Audits (`verify.sh`)**:
  - Aligns `check_complete` with `check_weird`: when `check_complete` fails solely on `weird_copper` and `check_weird` verifies `fatal_count == 0` (only non-fatal redundant loops/removable segments), downgrades `check_complete` to `PASS` with warning `CHECK_COMPLETE_WEIRD_NON_FATAL` while keeping all real connectivity/DRC/fatal defects fail-closed.
  - Broadens `datasheet_cannot_verify_files` scanning to `verify/datasheet*/*.json`, `evidence/datasheet*/*.json`, and `evidence/*.facts.json`.
  - Scopes `stale_reports` to project `verify/` and `evidence/` subdirs (excluding shared `/tmp` parent directories) and ignores JSON reports explicitly belonging to a different PCB filename.
- **Silkscreen Pin-1 Marker Exclusion & ESD Spec Warning (`fab_geometry_gate.py`, `emc_si_gate.py`)**:
  - Excludes small standalone geometric Pin-1 markers (`<= 4` primitives, `bbox <= 0.9 mm` closed triangle/dot) from `SILK_HEIGHT_BELOW_MIN` tiny-glyph clustering.
  - Emits warning `ESD_SPEC_MISSING_IC_REF` in `emc_si_gate.py` when an `esd_nets[]` entry omits `ic_ref` (and `downstream_ref`) instead of silently skipping it.
- **Docs & 43-Case Evaluation Suite (`evals/run_skill_eval.py`)**:
  - Synced all 4 `SKILL.md` headers, `SCHEMAS.md` examples (`usb_c_overmold` `origin_mm`, `em_eye_gate` `t_mm`/`er`/`tan_delta`, `check_complete`/`check_weird` sync, `stale_reports` scope), `README.md`, and added Case 43 (`43_v621_thermal_failclosed_mcad_slab_launch_cap_and_check_complete_sync`).

## [6.2.0] — 2026-12-03 (Anti-Cheat Hardening, Spec-Relaxation Audits & Multi-Physics Fidelity)

### Added & Fixed (Cross-Skill Anti-Cheat, Physics Accuracy & Orchestration Hardening)
- **Silkscreen Anti-Cheat v2 & Actionable Coordinates (`fab_geometry_gate.py`, `silk_placer.py`)**:
  - Fails closed (`exit 3 SILK_REFDES_STRIPPED` + `SILK_PIN1_MARKER_MISSING`) when boards strip Reference Designators off SilkS layers (e.g., moving them to `F.Fab`), with explicit `--assembly-drawing-only` opt-in emitting a `SILK_ASSEMBLY_DRAWING_ONLY` warning.
  - Emits exact `(x_mm, y_mm)`, `layer`, and `location_hint` coordinates on `SILK_STROKE_TOO_THIN` and `SILK_HEIGHT_BELOW_MIN` violations.
- **Spec-Relaxation, Threshold-Fit & Crystal/Launch-Pad Audits (`return_path_gate.py`, `emc_si_gate.py`, `staged_route.py`)**:
  - `return_path_gate.py`: Adds `launch_pad_exclusion_mm` (default `0.75 mm`) for THT launch antipad voids and records `SPEC_RELAXED` + `THRESHOLD_FIT_TO_MEASUREMENT` warnings when relaxed limits hug measured worst-case values.
  - `emc_si_gate.py`: Cross-checks diff-pair `target_gap_mm` against sibling `.kicad_pro` `diff_pair_gap` (`DIFF_PAIR_TARGET_GAP_INFLATED`, warning at `>1.5×` and `exit 3` at `>2.0×`, plus `coupling_at_pro_gap`), audits `crystal_nets` (`CRYSTAL_NET_HAS_VIAS`, `CRYSTAL_NET_TOO_LONG`), and logs `SPEC_RELAXED` / `THRESHOLD_FIT_TO_MEASUREMENT`.
  - `staged_route.py`: Adds `--emc-spec` to unify Stage-1 diff-pair `target_gap_mm`/`min_coupling` diagnostics with `emc_si_gate.py`, expands `Zone [GND]` DRC anchors to actual isolated GND pads (`is_isolated_gnd_pad`), and prints a compact blocker summary to stderr on failure.
- **Real-Copper IR, DC-IR, Thermal FEM, PDN, Eye & Datasheet Fidelity (`em_geometry_ir.py`, `dc_ir_gate.py`, `thermal_3d_fem.py`, `thermal_green2d.py`, `pdn_sim_gate.py`, `em_eye_gate.py`, `extract_datasheet_facts.py`, `parts_lock.py`)**:
  - `em_geometry_ir.py`: Fixes KiCad rotated-footprint pads omitting the 4th `(at x y)` angle token to default to board-absolute `0.0°` (not `frot`).
  - `dc_ir_gate.py`: Enforces a single-reference Dirichlet GND clamp on shared return planes (warning `MULTIPLE_GND_DIRICHLET_CLAMPS` when multiple VRMs declare separate GND pads), reports `summary.top_via_currents`, and records `spec_relaxations`.
  - `thermal_3d_fem.py` & `thermal_green2d.py`: Flag optimistic unbacked natural-convection assumptions (`THERMAL_H_OPTIMISTIC` in `spec_relaxations`); `thermal_3d_fem.py` automatically runs a finer-mesh convergence pass (`mesh_convergence`, `THERMAL_MARGIN_BELOW_MESH_UNCERTAINTY`) whenever thermal margin `< 5 °C` (opt-out via `--no-mesh-convergence-check`).
  - `pdn_sim_gate.py`: Supports `rise_ns`/`fall_ns` (and `*_time_ns`) aliases, reports explicit `VRM_DEFAULTS_USED` when `source`/`vrm` is omitted, and warns `Z_MAX_AT_BAND_EDGE` when peak `|Z_PDN|` hits the sweep edge.
  - `em_eye_gate.py`: Adds standard interface presets (`preset: "usb2_fs"|"usb2_hs"|"can_fd"|"rs485"`) and emits `TX_DEFAULTS_USED` when `tx` is omitted without a preset.
  - `extract_datasheet_facts.py` & `parts_lock.py`: Adds Unicode NFKC normalization (recovering `℃/W` `U+2103` and micro-signs) and `output_cap_uf_range` vs `net_total_cap_uf` validation (`exit 3 OUTPUT_CAP_OUT_OF_RANGE`).
- **3D MCAD Overmold/Anchoring & 2 oz Fine-Pitch Escape Warnings (`mcad_fit_gate.py`, `unsat_check.py`, `placement_dfm_gate.py`)**:
  - `mcad_fit_gate.py`: Emits structured `envelope_details`, connector-anchor verification (`MCAD_ENVELOPE_UNANCHORED`), `preset: "usb_c_overmold"` + wall-recess warning (`MCAD_RECEPTACLE_RECESS`), and `spec_relaxations` (`SPEC_RELAXED`, `MCAD_ZERO_TOLERANCE_ASSUMED`).
  - `unsat_check.py` & `placement_dfm_gate.py`: Allow `pin_count: 0` mechanical holes, emit `SOLVER_VERIFY_ONLY_ALL_FIXED` notice when all components are fixed, and warn `FINE_PITCH_HEAVY_COPPER_ESCAPE_RISK` when `>= 0.20/0.20 mm` (2 oz) trace/clearance rules meet fine-pitch (`<= 0.50 mm`) ICs.
- **Unified Harness Hardening (`verify.sh`) & 42-Case Eval Suite**:
  - Closes `--skip-check-complete` under `--tier milestone` and `--tier release` (`exit 4 SKIP_FLAG_DISALLOWED_IN_TIER`), splits `check_weird.py` into non-fatal hygiene warnings (`CHECK_WEIRD_NON_FATAL` → `PASS`) vs fatal copper defects (`exit 3`), adds `--jlc-spec` alias, and audits sibling `verify/*.json` & `verify/datasheet/*.json` for `STALE_REPORT`, `spec_relaxations_total`, and `datasheet_cannot_verify_files`.
  - Expanded `evals/run_skill_eval.py` to **42 self-contained regression cases** (Cases 39–42 covering all `v6.2.0` upgrades; fixed Case 14 to run real `check_complete.py` stubs without `--skip-check-complete`).

## [6.1.1] — 2026-12-03 (Fail-Closed Negative Hardening & Universal `--out` Contract)

### Fixed (P0 Audit Hardening Across All 4 Skills)
- **Unmodified `--example-spec` Rejection (`exit 4 EXAMPLE_SPEC_UNMODIFIED`)**: All 13 JSON-spec gates now tag `--example-spec` output with `"_example_template": true` and refuse to run if an agent feeds the unmodified template back into the gate.
- **Universal `--out` Report Export**: Standardized `--out <path>` support across all 20 gate Python scripts (retaining `--report-out` on `silk_placer.py`) and `verify.sh` (including early-exit paths).
- **MCAD Enclosure-Only & XY Keepout Safety (`mcad_fit_gate.py`)**: Enclosure-only keepout export now emits `status: "EXPORTED_NOT_A_FIT_CHECK"` (never `PASS`), rejects fit-only arguments (`--pcb`, `expected_critical_refs`, `access_envelopes`) and missing or zero-overlap `--board-bounds-mm` with `exit 4`, and inflates exported XY height-keepouts (`xy_inflation_mm`) so rib-touching placements fail closed (`UNSAT exit 3`).
- **Floorplan Precision & Schema Guards (`unsat_check.py`)**: Detects sub-grid fixed-component overlaps on the default `0.1 mm` grid (`UNSAT exit 3`) and fails closed (`exit 4 AMBIGUOUS_LEGACY_HEIGHT_MM`) when legacy `height_mm` is supplied without `depth_mm` under `--height-keepouts`.
- **Datasheet Extraction False-Positive Rejection (`extract_datasheet_facts.py`)**: Rejects prose/table noise (`Channel 1/2 ...`, `Bank 0/1 ...`, `Recommended operating junction temperature`, and footer-joined lines) as `exit 4 (CANNOT_VERIFY)` under `--strict`.
- **EMC/SI & Release-Tier Fail-Closed (`emc_si_gate.py`, `verify.sh`, `quarantine_review.py`)**: `emc_si_gate.py` rejects negative `min_coupling`, `p == n` differential pairs, and missing `--spec` with `exit 4`; `verify.sh --tier release` requires `--emc-spec` (or explicit `--allow-no-emc-spec`, else `exit 4 MISSING_EMC_SPEC_FOR_RELEASE`); `jlc_order_gate.py (exit 6)` → `quarantine_review.py` preserves `exit 6 (EXTERNAL_CONFIRMATION)`.
- **Eval Suite & Docs**: Expanded `evals/run_skill_eval.py` to **38 cases** (Cases 37–38 covering all negative P0 regressions) and synced `SKILL.md`, `COMMANDS.md`, `SCHEMAS.md`, and `HOOKS_AND_CI.md`.

## [6.1.0] — 2026-12-03 (Agent UX, Shift-Left Minute-1 Workflow & Deterministic Schema Contracts)

### Added (Agent UX, Self-Describing Schemas & Shift-Left Floorplanning)
- **Self-Describing CLI Contracts (`--example-spec`, `--out`, and Uniform 64-Char `tool_sha256`)**:
  - Added `--example-spec` (printing canonical valid JSON input templates and exiting `0`) across all 14 spec-taking gates (`dc_ir_gate`, `pdn_sim_gate`, `thermal_3d_fem`, `em_eye_gate`, `stencil_gate`, `jlc_order_gate`, `spice_mc_gate`, `parts_lock`, `mcad_fit_gate`, `unsat_check`, `thermal_green2d`, `staged_route`, `emc_si_gate`, `return_path_gate`) so agents never guess JSON schema keys by reading Python source.
  - Standardized all 20 gate CLI reports to emit a consistent full 64-character lowercase `tool_sha256` script digest, `findings`, `status`, and `--out <path>` file export alongside stdout JSON.
- **Dedicated Reference Documentation (`SCHEMAS.md` × 4 + `TOOLCHAIN_GOTCHAS.md`)**:
  - Added validated JSON schema references in `skills/pcb-{schematic-datasheet,floorplan,route,verify-sim}/references/SCHEMAS.md` and KiCad 10 / OCCT 8 / `kce` pitfalls in `skills/pcb-floorplan/references/TOOLCHAIN_GOTCHAS.md`, paired with streamlined, Shift-Left `SKILL.md` instructions (all frontmatter descriptions `<= 250` chars).
- **Minute-1 Enclosure-Only Height-Keepout → Placement Pipeline & Auto-Grid Refinement**:
  - `mcad_fit_gate.py` now supports enclosure-only pre-placement extraction (`--enclosure-step <enc.step> --export-height-keepouts <hk.json>` without `--board-step`, reporting `mode: "enclosure_height_keepouts_only"`), feeding directly into `unsat_check.py --height-keepouts <hk.json>` so low parts fit under lid ribs while tall parts are blocked or placed clear before routing starts.
  - `unsat_check.py` adds automatic CP-SAT grid refinement (`0.10 → 0.05 → 0.02 mm`, reported via `grid_mm_used` and `grid_refinement_attempts`) when coarse rounding causes spurious UNSAT on tight mechanical pitches.
- **Actionable Routing, Copper-IR & Datasheet Recovery Improvements**:
  - `staged_route.py` emits Stage-1 differential-pair coupling diagnostics (`DIFF_PAIR_PRELOCKED_LOW_COUPLING`) and ranked `unrouted_blockers` witnesses (including rotated pads, via spans, and copper obstructions) on two-strike or budget stalls.
  - `em_geometry_ir.py` exposes public `.x_mm` / `.y_mm` coordinate accessors on `FootprintRecord` and `PadRecord`.
  - `extract_datasheet_facts.py` adds automatic `pdftotext -layout` fallback and expanded `RθJA` / `θJC` (`°C/W`, `K/W`) thermal-table recovery for multi-column datasheets.
- **36-Case Evaluation Suite (`evals/run_skill_eval.py`)**:
  - Expanded from 33 to **36 cases** covering `--example-spec` + 64-char `tool_sha256` parity + `SCHEMAS.md`/`TOOLCHAIN_GOTCHAS.md` JSON validation (Case 34), end-to-end Minute-1 enclosure-only height-keepout → `unsat_check` + auto-grid refinement (Case 35), and Stage-1 diff-pair/blocker diagnostics + `FootprintRecord.x_mm` + live `pdftotext -layout` / `RθJA` PDF recovery (Case 36).

## [6.0.1] — 2026-12-03

Fixes from the Astra 6.2 Max audit and four live-board benchmarks.

- **DC IR.** The solver connects cut cells through shared copper faces, fits electrodes to their contact areas, and uses the physical component and barrel graph to distinguish mesh disconnections (exit 4) from open circuits (exit 3). Simultaneous rails share a return solve, and repeated load references retain each pin’s current.
- **Copper and Gerber geometry.** Extraction models plated bores, slotted barrels, custom and rounded pads, and every land of a repeated pin. Pad and via lands honor KiCad’s unused-layer and end-layer settings. The Gerber comparison reconstructs pre-drill artwork, composes holed flashes with their polarity, bounds arc chord error, and requires a unique film for every copper layer.
- **Routing and return paths.** Plane-void measurements span track junctions. The return-path gate accepts `max_stitch_mm` and reports routed-net findings when missing or unrouted signals require exit 4. TraceMaker receives one time limit, and the route summary records starvation in any pass.
- **DRC and waivers.** Routing and sentinel checks request full track-error enumeration where supported. DRC comparison validates required arrays, accepts a clean candidate after a saturated baseline, and requires a conclusive comparison before promotion. Waivers match exact allowlisted IDs and structured targets. Triage preserves sentinel findings and rejects malformed summaries.
- **Stencil CAM.** Curved apertures use local width for aspect ratio. Web reporting uses the nearest aperture. Step checks merge equal-thickness regions and respect explicit regional clearances when a CLI override changes the default.
- **Mechanical fit and reporting.** XCAF preserves nested occurrence names. Collision checks use common volume, and access checks sweep the full insertion path against components and enclosure solids, with a per-envelope `check_enclosure` opt-out. Height keepouts preserve holes and use the board datum, KiCad coordinates, and physical clearance for placement. Explicit MCAD requests require an enclosure. The MCAD, placement DFM, and parts-lock gates support `--out` alongside JSON stdout.

## [6.0.0] — 2026-12-03 (Real-Copper IR, DC IR FEM, Return-Path, Paste Stencil CAM & 3D ECAD-MCAD XCAF Edition)

### Added (6 New Deterministic Physics, CAM & 3D MCAD Gates — 23 Scripts Total)
- **`pcb-verify-sim/scripts/kicad_drc_adapter.py`**:
  - Shared KiCad 9/10 DRC capability probe, **199/499 per-category violation truncation saturation detector** (`DRC_ENUMERATION_POSSIBLY_TRUNCATED`), UUID-invariant violation diffing, and critical violation-type swap rejection (e.g. rejects replacing `track_width` with `shorting_items`), integrated into both `staged_route.py` and `sentinel_drc.py`.
- **`pcb-verify-sim/scripts/em_geometry_ir.py`**:
  - Canonical KiCad 9/10 real-copper geometry & port IR extractor: per-layer polygon & connected-component builder (correct multi-layer zone layer scoping), blind/buried/through via span contact graphs, stackup provenance & Z-coordinates, and exact Gerber flash-hole / obround / arc primitive conversion.
- **`pcb-route/scripts/return_path_gate.py`**:
  - Real-copper connected-component return-path continuity gate verifying high-speed/clock/diff traces against exact split reference planes (`RETURN_PLANE_SPLIT_CROSSING`), adjacent reference-plane presence (`MISSING_ADJACENT_REFERENCE`), dual-component layer-spanning stitch vias (`RETURN_STITCH_VIA_DISCONNECTED`, rejecting blind/floating stitch vias), and explicit cross-net decoupling-capacitor return bridges.
- **`pcb-verify-sim/scripts/dc_ir_gate.py`**:
  - Real-copper multi-layer 2D FEM sheet-resistance + hollow via-barrel DC IR-drop & current-density gate (`DC_IR_DROP_EXCEEDED`, `DC_IR_VIA_OVERCURRENT`, `DC_IR_OPEN_PATH`) with KCL and power-balance verification (`< 2%` sheet R and `< 3%` hollow via barrel R vs analytical solutions).
- **`pcb-verify-sim/scripts/stencil_gate.py` + `fab_geometry_gate.py` v6.0**:
  - Exact paste-Gerber stencil CAM gate checking Area Ratio (`>= 0.66`), Aspect Ratio (`>= 1.5`), aperture-to-aperture web (`>= 0.12 mm`), QFN windowpane arrays, and step-stencil thickness regions & keepout clearances (`STENCIL_AREA_RATIO_LOW`, `STENCIL_ASPECT_RATIO_LOW`, `STENCIL_WEB_TOO_NARROW`, `STENCIL_STEP_KEEPOUT_VIOLATION`), plus exact Gerber primitive expansion with fail-closed `UNCONVERTED_GERBER_PRIMITIVES` and `--check-stencil` delegation in `fab_geometry_gate.py`.
- **`pcb-floorplan/scripts/mcad_fit_gate.py`**:
  - Headless OpenCASCADE (`OCP`) XCAF 3D ECAD-MCAD enclosure fit gate with transparent `pcb-python` → `mcad-python` auto-re-exec: preserves per-occurrence RefDes on shared STEP prototypes, detects exact 3D collision (`MCAD_COLLISION`), full containment (`MCAD_CONTAINMENT`), minimum clearance breaches (`MCAD_CLEARANCE_VIOLATION`), swept connector/plug access clashes (`MCAD_ACCESS_ENVELOPE_VIOLATION`), missing critical 3D models (`exit 4`), and exports lid/rib XY height-keepouts (`--export-height-keepouts`) for `unsat_check.py`.

### Changed (17-Stage Unified Harness, Quarantine Sync, Toolchain Matrix & 33-Case Eval Suite)
- **`verify.sh` (17 stages)**: Wired `--return-path-spec`, `--dc-ir-spec`, `--stencil-thickness-mm` / `--stencil-spec`, and `--mcad-enclosure` / `--mcad-board-step` / `--mcad-spec` (with optional KiCad STEP auto-export via `--subst-models --user-origin 0x0mm --no-extra-pad-thickness`) into the unified fail-closed aggregator (`5 > 1 > 4 > 3 > 6 > 0`).
- **`staged_route.py`, `sentinel_drc.py`, `emc_si_gate.py`, `em_eye_gate.py`**: Upgraded to `kicad_drc_adapter` saturation/swap guards, per-layer filled-zone scoping fix in `emc_si_gate.py`, and hardened multi-engine checks in `em_eye_gate.py`.
- **`quarantine_review.py`**: Added all v6.0 hard violation IDs (`RETURN_*`, `MISSING_ADJACENT_REFERENCE`, `DC_IR_*`, `STENCIL_*`, `MCAD_*`, `DRC_ENUMERATION_POSSIBLY_TRUNCATED`, `UNCONVERTED_GERBER_PRIMITIVES`) to `NON_WAIVABLE_HARD_RULES` alongside the strict heuristic-only allowlist.
- **`scripts/check_toolchain.sh` & `requirements.txt`**: Added `scikit-fem` (`skfem`) and `mcad-python` (`OCP` XCAF) probing plus 5 new v6.0 `stage_capabilities` (`verify_em_geometry_ir`, `route_return_path_gate`, `verify_dc_ir_gate`, `verify_stencil_gate`, `floorplan_mcad_fit_gate`).
- **Docs & Evals**: Updated `SKILL.md` files (all frontmatter descriptions `<= 1024` chars), `README.md`, and expanded `evals/run_skill_eval.py` to **33 self-contained live-solver & anti-reward-hacking regression cases**.

## [5.1.0] — 2026-12-02 (7-Auditor Hardening, Physical Accuracy & Anti-Tamper Release)

### Fixed (Cross-Cutting Reliability & Anti-Reward-Hacking Hardening)
- **Universal Exception Safety (All 16 Python CLI Gates)**: Wrapped `main()` entrypoints so uncaught exceptions always emit structured JSON (`{"status": "ERROR", "exit_code": 4, ...}`) and exit `4 (VALIDATION_INCOMPLETE)` instead of colliding with `exit 1 (TOOL_MISSING_FAIL_CLOSED)`.
- **`pcb-route/scripts/staged_route.py` (Live Autorouting & Rollback Reliability)**:
  - Replaced `pcbnew.BOARD.Save()` zone refill (which mutated `.kicad_pro` and triggered self-tamper rollback) with non-mutating `kicad-cli pcb drc --refill-zones --save-board`, plus isolated project mirroring (`.kicad_pro` + `.kicad_dru`) for all router candidates and explicit `--project` for `kce` DSN/SES conversion.
  - Added structural candidate invariant checking (footprints, pads, nets, zones, outline), strict DRC exit-code/schema validation, differential-pair routing support (`--diff-pairs`), default `--keep-vias-off-pads` with `--allow-vippo` override and `--router-arg` passthrough, true work-aware 2-strike anti-churn (`BUDGET_STARVED` vs `CONGESTION_STALL`), `.kicad_dru` creation detection, and atomic `os.replace` rollback with `try/finally` cleanup.
- **`pcb-route/scripts/emc_si_gate.py` (6-Pillar Mechanical EMC/SI Accuracy)**:
  - Eliminated vacuous PASS on empty/unrouted boards or missing declared spec nets/refs (`exit 4`), fixed KiCad 9/10 `B.Cu` footprint pad Y-coordinate double-flip, union-deduplicated split-segment broadside overlap areas, made differential-pair coupling symmetric across P/N swap, and added **Pillar 6: Return-Path Detour (`RETURN_PATH_DETOUR`)** checking high-speed traces over reference-plane voids.
- **`pcb-floorplan/scripts/unsat_check.py` (KiCad 9/10 Child Angles, Escape-Ring & Fail-Closed)**:
  - Fixed `--apply-pcb` rotation rewriting to update KiCad 9/10 board-absolute child `(pad)`/`(property)`/`(fp_text)` angles by `(new_rot - old_rot) % 360`, added rotated bounding boxes in CP-SAT and cutline checks, added fine-pitch IC local escape-ring capacity gate (`ESCAPE_RING_OVERFLOW`, `exit 3`), failed closed (`exit 4`) on `NaN`/`Inf`, side mismatch, missing refs, or empty `routing_budget`, and fixed non-`ortools` `--self-test` to exit `1 (TOOL_MISSING)` with clean JSON instead of crashing.
- **`pcb-verify-sim/scripts/pdn_sim_gate.py`, `thermal_3d_fem.py`, `em_eye_gate.py` (Multi-Physics Fail-Open Fixes)**:
  - `pdn_sim_gate.py`: Enforced load-step timing window inside `sim_duration`, rejected uncovered frequency-band gaps and negative overshoot limits (`exit 4`), added dense local linear re-sweep around anti-resonance peaks (`points_per_decade >= 50`), started transient from DC operating point, and passed `stdin=DEVNULL` + `-n` to `ngspice`.
  - `thermal_3d_fem.py`: Fixed Gmsh `BooleanFragments` volume classification for centered thermal-via blocks, gated package/hotspot temperatures (`t_pkg_max_c` and `t_global_max`) in addition to board surface, enforced energy-balance error threshold (`> 5%` → `exit 4`), rejected out-of-board thermal vias, and read all VTU pieces/scalar arrays safely.
  - `em_eye_gate.py`: Replaced self-classified fallback BER with transmitted-bit cross-correlation alignment, enforced Touchstone `f_max >= 2 * f_Nyquist` (`exit 4`), fixed passive skew cascade (unitary/passive S-matrix, singular value `<= 1`), and added automatic sub-100 Mbps causal LTI fallback engine (`--engine auto|pybert|lti`).
- **`pcb-verify-sim/scripts/sentinel_drc.py` & `verify.sh`**:
  - Separated user `.kicad_dru` syntax/expression errors (`USER_DRU_PARSE_ERROR`, `exit 4`, with stderr line & remediation hint) from KiCad #23339 sentinel failures.
  - Extended oracle anti-tamper to `.kicad_pro` ERC severities (`pro_erc_severity_downgraded`) and ERC exclusions (`erc_exclusions_exceeded`); fixed backup-directory filtering to inspect project-relative paths.
  - Enforced `PCB_AGENT_MODE=1` (blocks `--mode new-audit` downgrade with `PCB_ORACLE_DIR` and oracle relaxation flags with `exit 5`) and `--tier release` invariants (blocks `--board-only`/`--skip-erc`/oracle relaxation with `exit 5`; guarantees `exit 0 <=> release_ready=true`); rejected empty ERC `{"sheets": []}` (`exit 4`).
- **`pcb-verify-sim/scripts/quarantine_review.py`**:
  - Inverted denylist to a **strict heuristic-only allowlist** (`WAIVABLE_HEURISTIC_ALLOWLIST`); prioritized semantic `kind`/`code`/`rule_id`/`type` over user DRU `rule` names; blocked catchall regexes (`^`, `.`, `.*`) via canary probing (`exit 5`); propagated upstream `4`/`5`/`6` statuses and `confirmations_required` without laundering.
- **`pcb-verify-sim/scripts/fab_geometry_gate.py`**:
  - Rejected copper-less (`Edge.Cuts`-only) Gerber ZIPs (`FAB_PACKAGE_NO_COPPER_LAYERS`, `exit 4`) and added Gerber + drill **floating outer-layer copper pour island detection (`FLOATING_COPPER_POUR_ISLAND`, `exit 3`)**.
- **Other Gates, Clean-Clone Setup & Docs**:
  - `placement_dfm_gate.py`: Rejected 0-component empty PCBs (`EMPTY_BOARD_NO_ASSEMBLED_FOOTPRINTS`, `exit 4`).
  - `silk_placer.py`: Added `F&B.Cu` keepout-zone support.
  - `extract_datasheet_facts.py` & `parts_lock.py`: Added multi-line `R_thetaJA`/`R_thetaJC` `°C/W` table extraction, fixed `rev` footer false-exclusion, added `pdftotext` timeout, and caught non-numeric lock fields as `exit 4`.
  - `scripts/check_toolchain.sh`: Removed repo `scripts/` `PATH` injection, separated `bundled_in_repo` diagnostics, and reported `kicad_version` + `supported_kicad_versions: ["9.x", "10.x"]`.
  - Added `requirements.txt`, updated `README.md` (clean-clone venv setup, environment variables, threat model, Mode × Tier table), replaced fixed minute targets in `pcb-schematic-datasheet/SKILL.md` with budget-percentage guidance, and expanded `evals/run_skill_eval.py` to **27 regression cases**.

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

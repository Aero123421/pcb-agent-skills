---
name: pcb-route
description: "Execute automated staged KiCad PCB autorouting, real-copper return-path verification, and fail-closed mechanical EMC/SI auditing (v6.0): staged_route.py (isolated project mirror, kicad_drc_adapter 199/499 saturation & shorting-swap guard, coupled diff-pairs, default --keep-vias-off-pads, terminal-pair 2-strike cutoff, .kicad_pro/.kicad_dru tamper guard, atomic refill-and-save), return_path_gate.py (real-copper connected-component plane-split & dual-component stitch-via gate), emc_si_gate.py (per-layer zone scoping, 7 EMC/SI pillars), and check_weird copper hygiene."
---

# PCB Staged Autorouting, Return-Path Continuity & Mechanical EMC/SI Gate (v6.0 — Stage 4)

## RUN CONTRACT v6.0
- **Use `scripts/staged_route.py` as Standard Routing Orchestrator**: Mirrors `.kicad_pcb`, `.kicad_pro`, and `.kicad_dru` into an isolated workspace, guards `.kicad_pro`/`.kicad_dru` (`exit 5 UNSOUND_TAMPER`), uses shared `kicad_drc_adapter` to detect KiCad 199/499 per-category DRC saturation (`DRC_ENUMERATION_POSSIBLY_TRUNCATED`) and reject violation-type swaps (`track_width` → `shorting_items`), routes `--diff-pairs` in coupled mode, enables `--keep-vias-off-pads` by default, tracks terminal-pair progress (`BUDGET_STARVED` `exit 4` vs `CONGESTION_STALL` `exit 3`), refills & saves zones via `kicad-cli pcb drc --refill-zones --save-board` (KiCad 9 fallback via isolated `pcbnew`), and promotes via signal-safe atomic `os.replace()`.
- **Real-Copper Return-Path Continuity (`scripts/return_path_gate.py`)**: Extracts exact multi-layer copper polygons and connected components via `em_geometry_ir.py` and verifies that high-speed/clock/diff traces never cross split reference planes (`RETURN_PLANE_SPLIT_CROSSING`), always have an adjacent reference plane (`MISSING_ADJACENT_REFERENCE`), and use layer-spanning stitch vias contacting BOTH source and destination reference components (`RETURN_STITCH_VIA_DISCONNECTED`, rejecting blind/floating stitch vias; supporting explicit cross-net decoupling-capacitor bridges).
- **Fail-Closed Mechanical EMC/SI Gate (`scripts/emc_si_gate.py`)**: Fixed per-layer filled-zone scoping (prevents multi-layer zone leakage across copper layers), rejects empty/unrouted/corrupt PCBs, unknown `--spec` keys, and nonexistent declared nets (`exit 4`, zero vacuous PASS). Auto-enabled inside `verify.sh --tier release`.
- **Refill-and-SAVE Discipline (CRITICAL)**: Running `kicad-cli pcb drc --refill-zones` without `--save-board` only refills zones in memory! Always refill and **save** filled copper zone polygons into `.kicad_pcb` before exporting Gerbers (enforced by `staged_route.py` and `fab_geometry_gate.py` `UNFILLED_ZONE_GERBER`).

## Executable Routing & EMC/SI Scripts

1. **Staged Autorouting Orchestrator (`scripts/staged_route.py`)**:
   - **Stage 0 (Isolated Mirror & Strict Baseline)**: Mirrors `<stem>.kicad_{pcb,pro,dru}` into a private temp project directory, verifies structural signature (footprints/pads/copper zones/VIPPOs), and enforces strict DRC exit codes (`rc in {0, 5}` + required JSON arrays; `rc=2` or `{}` fails closed with `exit 4`).
   - **Stage 1 (Coupled Diff-Pairs & Critical Nets)**: Routes `--diff-pairs` via coupled differential mode (`route_diff.py` or `--diff-pairs`) and `--critical-nets` via `--escalation off` (rejecting option-injection net names starting with `-`). Rejects any candidate that increases DRC errors or VIPPOs; aborts with **`exit 5 (UNSOUND_TAMPER)`** if `.kicad_pro`/`.kicad_dru` changes or appears unexpectedly.
   - **Stage 2 (Bulk Routing + Budget-Aware 2-Strike Cutoff)**: Runs `--router tracemaker|freerouting|auto` (`tracemaker` defaults to `--keep-vias-off-pads --si-rules --split-cost 4` + `--diff-pairs`; `freerouting` runs `kce -p <mirror>.kicad_pro pcb dsn/ses`). Supports `--router-arg` passthrough (blocking `--escalation fab`). Rescues valid improved timeout candidates, reports `0`-expansion runs as `BUDGET_STARVED` (`exit 4`), and halts after 2 consecutive non-starved passes with identical unconnected terminal-pair sets (`exit 3`).
   - **Stage 3 (Safe Refill-and-SAVE + Audit + Signal-Safe Promotion)**: Refills & saves copper zones via `kicad-cli pcb drc --refill-zones --save-board` (fallback `pcbnew.SaveBoard(..., True)`), verifies `check_weird.py` + `tracemaker return-paths --nets '*'`, confirms live `.kicad_pcb` was not modified externally, and promotes atomically.
2. **Fail-Closed Mechanical EMC/SI Gate (`scripts/emc_si_gate.py`)**:
   - **Pillar 1 — ESD/TVS Topology & Capacitance**: Copper+zone+via topology subtraction verifies `Connector -> TVS Pad -> Series R/IC` (`ESD_TVS_BYPASSED`) and `parts.lock.json` ESD capacitance ceiling (`ESD_CAPACITANCE_EXCEEDED`).
   - **Pillar 2 — Kelvin/SW & Broadside Crosstalk**: Union-deduplicated parallel overlap across unshielded adjacent signal layers (`BROADSIDE_CROSSTALK_OVERLAP`) and full XY copper projection including pads + traces + vias + filled zones (`KELVIN_SW_PROJECTION_OVERLAP`).
   - **Pillar 3 — Differential Pair Integrity**: Matched layers & zero reference-plane intrusion (`DIFF_PAIR_SPLIT_LAYER`), P/N-symmetric 1-to-1 clamped parallel coupling ratio (`DIFF_PAIR_LOW_COUPLING`), and length skew (`DIFF_PAIR_SKEW`).
   - **Pillar 4 — SW Copper Area/Length & Layer-Span Stitch Vias**: Checks SW length + full radiating copper area including pads & zones (`SW_NODE_TOO_LONG`) and layer-span-compatible GND stitch via proximity (`MISSING_STITCH_VIA`).
   - **Pillar 5 — Analog Rail Isolation**: Detects noisy digital/clock/switching loads sharing dedicated analog rails (`AVDD_DIGITAL_LEAKAGE`).
   - **Pillar 6 — Same-Layer 3W Clock/Aggressor Spacing**: Enforces copper edge-to-edge clearance $\ge \max(3W, \text{min\_spacing})$ between `clock_nets`/`aggressor_nets` and `sensitive_nets`/`analog_nets` (`CLOCK_3W_SPACING_VIOLATION`).
   - **Pillar 7 — Return-Path Detour & Plane-Split Crossing**: Flags high-speed/clock/diff traces crossing filled reference-plane voids or transitioning reference layers without a bridging stitch via within $\max(2.0\;\text{mm}, \lambda_{\text{knee}}/20)$ (`RETURN_PATH_DETOUR`).

## Universal EMC, SI & Physical Routing Rules

1. **Switching Power & Analog Precision**: Minimize SW copper area while meeting IPC-2152 ampacity; keep high-$di/dt$ hot loop tight on one layer; route current-sense/feedback as Kelvin pairs away from SW & power return; avoid 4L VIPPO with off-pad dog-bone vias.
2. **Reference Planes, Transitions & Crosstalk**: Keep solid L2 GND beneath high-speed/clock/SW nets (protect planes with DRU `(layer In1.Cu)(constraint disallow track via)`, not pad-blocking keepouts); place layer-spanning GND stitch vias within `1–2 mm` of high-speed transitions (never across galvanic isolation moats); keep `>= 3W` spacing and zero broadside parallel overlap without an intervening ground plane.
3. **Protection, RF & THT Solderability**: Wire `Terminal -> TVS Pad -> Series R -> IC` with a short local TVS GND via; match 50 Ω CPWG via `lineforge` with $\le \lambda/20$ GND via fences; apply thermal reliefs on poured THT pads.

## Reference
See [COMMANDS.md](references/COMMANDS.md) for `staged_route.py`, `emc_si_gate.py`, `krt-route` / `py_router/route.py --escalation off`, `tracemaker`, `kce -p ... pcb dsn` + `freerouting-cli` + `kce -p ... pcb ses`, and `kicad-cli pcb drc --refill-zones --save-board` recipes.

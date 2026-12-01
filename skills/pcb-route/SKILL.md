---
name: pcb-route
description: "Execute staged KiCad PCB autorouting and return-path auditing: solid reference planes and critical diff pairs/length matching with KiCadRoutingTools (Rust 45° A*, Dubins, trombone), bulk routing via TraceMaker or Freerouting v2.6.0 (-mt 1 with KiCad 10 DSN multi-netclass guard), L2 GND return-path audit, zone-refill DRC, and atomic edit rollback."
---

# PCB Staged Autorouting & Return-Path Audit

Route boards in strict electrical-priority stages, verify continuous return paths, and enforce atomic reload-checks on every `.kicad_pcb` edit.

## Staged Routing Pipeline

| Stage | Scope | Tools & Key Flags | Gate Before Next Stage |
|---|---|---|---|
| 0. Prep | Planes, stackup, rules, DSN check | `kicad-cli`, netclass preflight | Clean stackup, L2 solid GND defined, valid `.kicad_dru` |
| 1. Critical | Power pours, diff pairs, clocks, RF, length/delay matching | `KiCadRoutingTools` (Rust 45° A*, Dubins diff pairs, trombone tuning, `finer_grid_rung.py`) | Zero skew/length violations; diff pairs unbroken over solid reference |
| 2. Bulk | Remaining general/low-speed nets | `TraceMaker --relax --si-rules --split-cost 4` OR `Freerouting v2.6.0` (`-mt 1`) | 100% routed (0 unrouted nets); no critical traces disturbed |
| 3. Return-Path & DRC | Reference plane continuity & zone-refill DRC | `TraceMaker return-paths`, `kicad-cli pcb drc --refill-zones` | 0 unbridged L2 GND splits; 0 DRC errors after zone refill |

## Critical Rules & Known Pitfalls

1. **Solid Reference Plane, ESD Topology & Crosstalk Rules**:
   - Lock L2 GND (4+ layer boards) before routing signals. Route high-speed/clock/diff-pair nets adjacent to an uninterrupted reference plane; place GND stitching vias within 1–2 mm of every signal layer transition.
   - **ESD Routing Order**: Route strictly `Connector → TVS Pad → Downstream IC/Cap` (never branch to protected ICs upstream of the TVS clamp!), with a dedicated local GND via ($\le 1.5\;\text{mm}$ or VIPPO) at the TVS cathode.
   - **Broadside Adjacent-Layer Crosstalk**: When two signal layers lack a ground plane between them (e.g., `In2.Cu` / `B.Cu` separated by 0.21 mm prepreg), never run sensitive nets (SPI/LoRa/control) parallel over each other — cross orthogonally or separate laterally by $\ge 1.0\text{–}2.0\;\text{mm}$.
2. **Stage 1 (`KiCadRoutingTools` — Critical / Plane-Aware Nets)**:
   - Use Rust 45° A* (`krt-route`), Dubins diff pairs, trombone meanders, and `finer_grid_rung.py` for plane-aware return-path-critical routing and dense fanout.
   - **CRITICAL Anti-Reward-Hacking Guard (`--escalation fab` hazard)**: `KRT py_router/route.py` defaults to `--escalation fab` and **silently rewrites `.kicad_pro`** (`min_clearance`, `min_via_diameter`, `min_through_hole_diameter`, `min_via_annular_width`) so its escalated micro-vias pass DRC! Always pass **`--escalation none`**, lock/snapshot `.kicad_pro` before invoking KRT, and run `sentinel_drc.py` against `PCB_ORACLE_DIR` immediately after.
3. **Stage 2 (Router Selection Policy: `TraceMaker` Primary vs `Freerouting v2.6.0` Fallback)**:
   - **Primary (`TraceMaker v0.12.1`)**: Preferred for fast bulk and partial rerouting (`tracemaker route --relax --si-rules --split-cost 4` — ~12 s, fewest vias, zero `.kicad_pro` tampering, 0 DRC errors).
   - **Fallback (`freerouting-cli` v2.6.0)**: Use the new non-deprecated flags `--router.max_threads=1 --router.autorouter.max_passes=5` (deprecated `-mt`/`-mp` flags are obsolete in v2.6.0). On **partially-routed boards**, **ALWAYS pass `--router.fanout.enabled=false --router.optimizer.enabled=false`** — otherwise fanout stalls 50+ s on poured planes and the optimizer hangs >72 s, timing out with zero `.ses` output!
   - **KiCad 10 Multi-Netclass DSN Token-Split Bug**: KiCad 10 can export multi-netclass assignments into Specctra `.dsn` with unquoted/split tokens that corrupt Freerouting class parsing. Verify each routed net resolves to a single sanitized netclass and inspect `(class ...)` blocks before invoking `freerouting-cli`.
4. **Stage 3 (Return-Path Audit, Copper Hygiene & Mandatory Zone Refill)**:
   - Run `TraceMaker return-paths` and inspect all high-speed/clock/switching nets for L2 GND reference continuity (flag any trace crossing a plane void/split or switching layers without a nearby return via).
   - Run `KRT py_router/check_weird.py` to eliminate fatal copper artifacts (`stacked-copper: 0`, `dangling-end: 0`, `dangling-via: 0`, zero-length segments) and `TraceMaker drc` (`items_not_allowed: 0`).
   - **Always pass `--refill-zones`** to `kicad-cli pcb drc`. Stale zone fills mask shorts, acute copper islands, and disconnected GND islands.
5. **Atomic Edit Contract (Mandatory Rollback)**:
   - Never overwrite `.kicad_pcb` in place without a `.bak` copy (or Git clean checkpoint).
   - After every routing import or script edit, immediately reload-check with `kicad-cli pcb drc --refill-zones --format json`.
   - If `kicad-cli` fails to parse/load the board (non-zero parse error or corrupted S-expression), **immediately roll back** to the backup and halt.

## Reference

See [COMMANDS.md](references/COMMANDS.md) for exact `KiCadRoutingTools`, `TraceMaker`, `Freerouting v2.6.0`, KiCad 10 DSN preflight, return-path audit, and atomic rollback commands.

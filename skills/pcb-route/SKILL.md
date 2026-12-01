---
name: pcb-route
description: "Execute staged KiCad PCB autorouting and universal EMC/SI return-path auditing: solid reference planes, switching hot-loop and Kelvin separation, 3W and broadside crosstalk avoidance, Terminal->TVS->R->IC ESD topology, 50-ohm CPWG via fences, KiCadRoutingTools (--escalation none), TraceMaker or Freerouting v2.6.0 (via kce pcb dsn), return-path and check_weird copper hygiene audits, zone-refill DRC, and atomic rollback."
---

# PCB Staged Autorouting & EMC/Return-Path Audit (0->1 Stage 4)

Route boards in strict electrical-priority stages, enforce universal EMC/SI physics, verify uninterrupted return paths and clean copper geometry, and maintain atomic rollback on every `.kicad_pcb` mutation.

## Staged Routing Pipeline

| Stage | Scope | Tools & Key Flags | Gate Before Next Stage |
|---|---|---|---|
| 0. Prep | Stackup, planes, rules, netclasses | `kicad10-cli`, `.kicad_dru` & `.kicad_pro` locked | L2 solid GND defined (4L+); clean single-token netclasses |
| 1. Critical | Power hot loops, Kelvin sense, diff pairs, clocks, RF | Manual / `krt-route --escalation none` (Rust 45° A*, Dubins, trombone) | Zero skew/impedance errors; unbroken reference beneath critical nets |
| 2. Bulk | Remaining general/low-speed nets | `tracemaker route --relax --si-rules --split-cost 4` OR `kce pcb dsn` + `freerouting-cli` | 100% routed (0 unrouted); zero disturbance to critical nets |
| 3. Audit & Refill | Return paths, copper hygiene, zone-refill DRC | `tracemaker return-paths`, `check_weird.py`, `kicad10-cli pcb drc --refill-zones` | 0 unbridged plane splits; 0 fatal copper artifacts; 0 DRC errors |

## Universal EMC, SI & Physical Routing Rules

1. **Switching Power & Analog Precision**:
   - Minimize switching-node (SW) copper area to limit $dV/dt$ electric-field radiation while keeping current density within thermal limits.
   - Close the high-$di/dt$ hot loop (input bypass cap $\to$ high-side/low-side switch $\to$ GND return) tightly on the same layer before fanning out.
   - Place low-ESL bypass capacitors directly at IC supply/return pins with short, wide traces and dedicated GND vias.
   - Route current-sense and feedback/reference nets as **Kelvin pairs** directly from the sense resistor/reference point, never sharing high-current power return copper.
2. **Reference Planes, Layer Transitions & Crosstalk**:
   - Maintain a continuous, unsplit reference plane (e.g., L2 GND on 4-layer boards) under all high-speed, clock, and switching signals.
   - Place a GND stitching via within `1–2 mm` of every high-speed signal layer transition so return current never detours around plane voids.
   - Apply the **3W spacing rule** (center-to-center $\ge 3\times$ trace width, edge gap $\ge 2W$) on clocks, switching nodes, and sensitive analog nets.
   - **Zero Broadside Crosstalk**: On adjacent signal layers without an intervening ground plane, never route sensitive traces parallel over each other — cross orthogonally ($90^\circ$) or separate laterally by $\ge 1.0\text{–}2.0\;\text{mm}$.
3. **Protection & RF Structures**:
   - **ESD/Surge Order**: Route strictly `Connector/Terminal -> TVS Pad -> Series R/Filter -> Downstream IC` (never tap off upstream of the TVS!), with a short local GND via ($\le 1.5\;\text{mm}$) directly at the TVS return pad.
   - **RF Transmission Lines**: Route 50 $\Omega$ coplanar waveguide with ground (CPWG) matched to the target stackup via `lineforge`, bordered by a $\le \lambda/20$ GND stitching via fence and cleared of copper pours/silkscreen under antenna keepouts.
4. **THT Solderability**:
   - Use thermal reliefs on through-hole pads connected to internal/external copper pours (unless high-current direct connections are explicitly justified for wave/selective solder).

## Tool-Specific Safety Guards

1. **`KiCadRoutingTools` (`--escalation none` Mandatory)**:
   - `KRT py_router/route.py` defaults to `--escalation fab` and silently relaxes `.kicad_pro` clearance/via/drill/annular floors! Always pass **`--escalation none`** and re-run `sentinel_drc.py` against `PCB_ORACLE_DIR` immediately after.
2. **Router Selection (`TraceMaker` Primary vs `Freerouting v2.6.0` Fallback)**:
   - Prefer **`tracemaker route --relax --si-rules --split-cost 4`** (fast, low via count, zero `.kicad_pro` mutation).
   - When using `freerouting-cli` v2.6.0: export Specctra DSN with **`kce pcb dsn`** (KiCad CLI does not support Specctra DSN export), verify single-token `(class ...)` entries (KiCad 10 multi-netclass token-split guard), and pass `--router.max_threads=1 --router.autorouter.max_passes=5`. On partially-routed boards, **ALWAYS add `--router.fanout.enabled=false --router.optimizer.enabled=false`** to prevent hangs.
3. **Copper Hygiene, Mandatory `--refill-zones`, and Atomic Rollback**:
   - Run `KRT py_router/check_weird.py` (`stacked-copper: 0`, `dangling-end: 0`, `dangling-via: 0`, `soft-joint: 0`) and `tracemaker return-paths`.
   - Always pass `--refill-zones` to `kicad10-cli pcb drc`.
   - Back up `.kicad_pcb` before every automated edit; reload-check immediately and roll back on any parse error.

## Reference

See [COMMANDS.md](references/COMMANDS.md) for exact `krt-route`, `tracemaker`, `kce pcb dsn` + `freerouting-cli`, return-path audit, `check_weird.py`, and atomic rollback recipes.

---
name: pcb-route
description: "Execute staged KiCad PCB autorouting and universal EMC/SI return-path auditing (v4): solid reference planes, switching hot-loop and Kelvin separation, 3W and broadside crosstalk avoidance, Terminal->TVS->R->IC ESD topology, CPWG via fences, KiCadRoutingTools (--escalation off), TraceMaker or kce pcb dsn + Freerouting v2.6.0, return-path and check_weird copper hygiene, mandatory zone refill-and-SAVE before Gerber export, and atomic rollback."
---

# PCB Staged Autorouting & EMC/Return-Path Audit (v4 — Stage 4)

## RUN CONTRACT v4
- **Refill-and-SAVE Discipline (CRITICAL)**: Running `kicad-cli pcb drc --refill-zones` only refills zones in memory! Before exporting Gerbers or finalizing, you MUST refill zones AND **save** the filled polygons into `.kicad_pcb` (verified by `fab_geometry_gate.py` `UNFILLED_ZONE_GERBER`).
- **Anti-Churn Routing Cutoff**: If the set of unconnected nets remains unchanged across 2 consecutive autorouter seed/pass retries, **STOP re-seeding** and fix placement congestion or fanout/via sizing instead. Reserve the final 15–20% of wall-clock budget for verification and fab export.
- **Atomic Rollback**: Always back up `.kicad_pcb` before any router import or script edit; reload-check immediately and roll back on parse failure.

## Staged Routing Pipeline

| Stage | Scope | Tools & Verified Flags | Gate Before Next Stage |
|---|---|---|---|
| 0. Prep | Stackup, planes, rules, netclasses | `kicad10-cli`, `.kicad_dru` & `.kicad_pro` | Solid reference plane defined; single-token netclasses |
| 1. Critical | Power hot loops, Kelvin sense, diff pairs, clocks, RF | Manual / `krt-route --escalation off` | Zero skew/impedance errors; unbroken reference plane |
| 2. Bulk | Remaining general/low-speed nets | `tracemaker route --relax --si-rules --split-cost 4` OR `kce pcb dsn` + `freerouting-cli` | 0 unconnected nets; critical nets undisturbed |
| 3. Refill & Audit | Save filled zones, return paths, copper hygiene, DRC | Zone refill+save, `tracemaker return-paths --nets '*'`, `check_weird.py`, `kicad10-cli pcb drc` | 0 unbridged splits; 0 fatal copper artifacts; 0 DRC errors |

## Universal EMC, SI & Physical Routing Rules

1. **Switching Power & Analog Precision**:
   - Minimize switching-node (SW) copper area while maintaining IPC-2152 thermal ampacity; tighten the high-$di/dt$ hot loop (`C_in -> switches -> return`) on one layer.
   - Place low-ESL bypass capacitors directly at IC supply pins; route current-sense and feedback nets as **Kelvin pairs** isolated from high-current power returns.
   - Avoid 4L VIPPO by routing short dog-bones to off-pad vias cleared by `drill/2 + tolerance` from exposed SMD pad edges (unless POFV is explicitly ordered).
2. **Reference Planes, Layer Transitions & Crosstalk**:
   - Keep a continuous reference plane (e.g., L2 GND on 4L+) beneath high-speed, clock, and switching traces; add a GND stitching via within `1–2 mm` of every high-speed layer transition (NEVER stitch across declared galvanic isolation moats!).
   - Apply `>= 3W` spacing on clocks/switching/sensitive analog nets; avoid broadside parallel overlap on adjacent signal layers without an intervening ground plane (cross at $90^\circ$ or separate laterally).
3. **Protection, RF & THT Solderability**:
   - Wire ESD/surge strictly `Terminal -> TVS Pad -> Series R/Filter -> IC` with a short local GND via at the TVS return pad.
   - Match RF transmission lines (e.g., 50 Ω CPWG via `lineforge`) with $\le \lambda/20$ GND via fences and full multi-layer antenna keepouts.
   - Use thermal reliefs on poured THT pads for clean wave/hand soldering.

## Tool-Specific Guards (Verified CLIs Only)
- **`KiCadRoutingTools`**: Always pass **`--escalation off`** (defaults to `--escalation fab`, which silently weakens `.kicad_pro` rules!).
- **`TraceMaker` vs `Freerouting v2.6.0`**: Prefer `tracemaker route --relax --si-rules --split-cost 4`. For Freerouting fallback, export Specctra DSN with **`kce pcb dsn -o "${TMPDIR:-/tmp}/${BOARD_NAME}_$$.dsn"`**, check `(class ...)` tokens, and pass `--router.max_threads=1 --router.autorouter.max_passes=5 --router.fanout.enabled=false --router.optimizer.enabled=false`.
- **Copper Hygiene & Return Paths**: Run `KRT py_router/check_weird.py` (`stacked-copper=0`, `dangling-end=0`, `dangling-via=0`, `soft-joint=0`) and `tracemaker return-paths --nets '*' board.kicad_pcb`.

## Reference
See [COMMANDS.md](references/COMMANDS.md) for verified PID-scoped CLI recipes, zone refill+save helper, return-path audit, and atomic rollback wrapper.

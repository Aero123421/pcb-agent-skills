---
name: pcb-route
description: "Execute automated staged KiCad PCB autorouting and 5-pillar mechanical EMC/SI auditing (v5): staged_route.py orchestrator (critical nets, TraceMaker/Freerouting bulk routing, anti-churn 2-strike cutoff, .kicad_pro anti-tamper guard, mandatory zone refill-and-SAVE, atomic rollback), emc_si_gate.py mechanical 5-pillar checker (ESD TVS order & Cj, Kelvin/SW & broadside overlap, diff-pair split/coupling/skew, SW length & stitch vias, AVDD digital leakage), and check_weird copper hygiene."
---

# PCB Staged Autorouting & Mechanical EMC/SI Gate (v5 — Stage 4)

## RUN CONTRACT v5
- **Use `scripts/staged_route.py` as Standard Routing Orchestrator**: Automates atomic backup, `.kicad_pro` SHA-256 anti-tamper lock (`exit 5` on rule mutation!), critical-net Stage 1, TraceMaker / Freerouting bulk Stage 2 with **2-strike anti-churn cutoff**, mandatory **zone refill-and-SAVE** into `.kicad_pcb`, `tracemaker return-paths` + `check_weird.py` hygiene, and `kicad-cli` reload verification with automatic rollback.
- **Mechanical 5-Pillar EMC/SI Verification (`scripts/emc_si_gate.py`)**: Never rely on eyeballing EMC rules — run `emc_si_gate.py --pcb board.kicad_pcb` (auto-enabled inside `verify.sh --tier release`) to mechanically verify ESD topology, broadside/Kelvin crosstalk, diff-pair symmetry, switching length & stitch vias, and analog-rail digital leakage.
- **Refill-and-SAVE Discipline (CRITICAL)**: Running `kicad-cli pcb drc --refill-zones` only refills zones in memory! Always refill and **save** filled zone polygons into `.kicad_pcb` before exporting Gerbers (enforced by `staged_route.py` and `fab_geometry_gate.py` `UNFILLED_ZONE_GERBER`).

## Executable Routing & EMC/SI Scripts

1. **Staged Autorouting Orchestrator (`scripts/staged_route.py`)**:
   - **Stage 0 (Lock & Backup)**: Snapshots `.kicad_pcb` and `.kicad_pro` SHA-256 before any router runs.
   - **Stage 1 (Critical Nets & Diff Pairs)**: Routes `--critical-nets` / `--diff-pairs` with rule escalation disabled (`--escalation off`), aborting with **`exit 5 (UNSOUND_TAMPER)`** + rollback if `.kicad_pro` is mutated.
   - **Stage 2 (Bulk Routing + 2-Strike Anti-Churn)**: Runs `--router tracemaker|freerouting|auto`; if the unconnected-net set fails to improve across 2 consecutive passes (`--max-passes`), halts immediately (`exit 3`) instead of burning budget re-seeding.
   - **Stage 3 (Mandatory Refill-and-SAVE + Reload + Hygiene)**: Refills & saves copper zones into `.kicad_pcb`, verifies `kicad-cli` reload (atomic rollback on corrupt output, `exit 4`), and reports `return-paths` / `check_weird` status.
2. **Mechanical 5-Pillar EMC/SI Gate (`scripts/emc_si_gate.py`)**:
   - **Pillar 1 — ESD/TVS Topology**: Graph shortest-path verifies `Connector -> TVS -> Series R/IC` (`ESD_TVS_BYPASSED`) and optional `parts.lock.json` ESD capacitance ceiling (`ESD_CAPACITANCE_EXCEEDED`).
   - **Pillar 2 — Kelvin & Broadside Crosstalk**: Shapely geometry projection flags Kelvin/sense traces crossing SW copper (`KELVIN_SW_PROJECTION_OVERLAP`) and adjacent-layer parallel broadside overlap (`BROADSIDE_CROSSTALK_OVERLAP`).
   - **Pillar 3 — Differential Pair Integrity**: Enforces matched layers (`DIFF_PAIR_SPLIT_LAYER`), parallel coupling ratio (`DIFF_PAIR_LOW_COUPLING`), and length skew (`DIFF_PAIR_SKEW`).
   - **Pillar 4 — SW Length & Reference-Plane Stitch Vias**: Checks switching-node routed length (`SW_NODE_TOO_LONG`) and high-speed layer-transition GND stitch via proximity (`MISSING_STITCH_VIA`).
   - **Pillar 5 — Analog Rail Isolation**: Detects noisy digital loads sharing dedicated analog rails (`AVDD_DIGITAL_LEAKAGE`).

## Universal EMC, SI & Physical Routing Rules

1. **Switching Power & Analog Precision**: Minimize SW copper area while meeting IPC-2152 ampacity; keep high-$di/dt$ hot loop tight on one layer; route current-sense/feedback as Kelvin pairs away from SW & power return; avoid 4L VIPPO with off-pad dog-bone vias.
2. **Reference Planes, Transitions & Crosstalk**: Keep solid L2 GND beneath high-speed/clock/SW nets; place GND stitch vias within `1–2 mm` of high-speed transitions (never across galvanic isolation moats); keep `>= 3W` spacing and zero broadside parallel overlap without an intervening ground plane.
3. **Protection, RF & THT Solderability**: Wire `Terminal -> TVS Pad -> Series R -> IC` with a short local TVS GND via; match 50 Ω CPWG via `lineforge` with $\le \lambda/20$ GND via fences; apply thermal reliefs on poured THT pads.

## Reference
See [COMMANDS.md](references/COMMANDS.md) for `staged_route.py`, `emc_si_gate.py`, `krt-route` / `py_router/route.py --escalation off`, `tracemaker`, `kce pcb dsn` + `freerouting-cli` + `kce pcb ses`, and zone refill+save recipes.

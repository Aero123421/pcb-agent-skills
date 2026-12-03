---
name: pcb-route
description: "Route KiCad PCBs in an isolated project mirror with staged_route.py. Diagnose pre-locked differential pairs, low coupling and remaining DRC endpoints. Verify saved copper, return-plane continuity, via current and mechanical EMC/SI before fabrication."
---

# PCB routing and copper checks · v6.1.0

**Before routing**, size each power-rail layer transition for its load. Use `N_vias >= ceil(I_rail / 0.8 A)` as the initial via count for each parallel bank. Place off-pad vias and confirm the actual stackup, barrel geometry, current sharing and drop with the DC gate. Complete the placement thermal check before bulk routing.

For JSON keys, run `<script> --example-spec` or read [SCHEMAS.md](references/SCHEMAS.md). Never read Python source to guess a spec. Check [TOOLCHAIN_GOTCHAS.md](../pcb-floorplan/references/TOOLCHAIN_GOTCHAS.md) for KiCad 10, OCCT 8 and `kce` pitfalls.

1. **Declare the pair before Stage 1.** Never hand-route and `SetLocked(True)` uncoupled P/N traces before `staged_route.py --diff-pairs`. Supply exact board net names. Route the declared pair together and put only the other critical nets in `--critical-nets`.
2. **Read the Stage 1 result immediately.** The router streams `diff_pair_diagnostics` to stderr before bulk routing and retains it in the JSON report. Below 0.50 coupling, inspect `DIFF_PAIR_PRELOCKED_LOW_COUPLING` for locked copper or `DIFF_PAIR_LOW_COUPLING_POST_STAGE1` for unlocked or missing traces. Check both segment counts and skew. Correct the pair geometry or release the offending locks on the input board before retrying.
3. **Use the stalled endpoints.** On remaining opens, inspect `unrouted_blockers` for ref, pin, XY, nearby foreign nets and isolated ground pads. A two-strike cutoff includes witnesses for the stalled candidate in `congestion_report`. Clear the specific escape or add a ground connection. A zero-expansion budget stall exits 4. Identical terminal pairs on two evaluated passes trigger the congestion cutoff.
4. **Preserve the routing contract.** The orchestrator mirrors the PCB, PRO and DRU, guards rule hashes, rejects regressive candidates and DRC type swaps, and detects capped DRC enumeration. It keeps vias off pads by default and can rescue improved timeout candidates. Inspect the final DRC and copper-hygiene reports. Refill and save zone polygons before promotion or export.
5. **Immediately after routing**, run both commands below, before silkscreen or Gerbers. Typical small-board checks take about 3 s for DC IR and 0.1 s for return paths. Use the actual rail loads and routed signals. Repair excessive drop, overcurrent, plane splits and missing return transitions.

```sh
pcb-python ../pcb-verify-sim/scripts/dc_ir_gate.py --pcb board.kicad_pcb --spec dc.json --out dc-report.json
pcb-python scripts/return_path_gate.py --pcb board.kicad_pcb --spec return.json --out return-report.json
```

Run `emc_si_gate.py` for TVS pass-through, Kelvin/SW overlap, differential coupling and skew, switching copper, return stitches, analog isolation, clock spacing and broadside coupling. Keep reference planes continuous and return vias connected to both reference components. Preserve galvanic isolation clearances. The reports include `tool_sha256` and `findings`.

See the backend commands and geometry checks in [COMMANDS.md](references/COMMANDS.md).

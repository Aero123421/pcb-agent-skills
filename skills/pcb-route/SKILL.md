---
name: pcb-route
description: "Route KiCad PCBs in an isolated project mirror with staged_route.py. Diagnose pre-locked differential pairs, low coupling and remaining DRC endpoints. Verify saved copper, return-plane continuity, via current and mechanical EMC/SI before fabrication."
---

# PCB routing and copper checks · v6.1.0

**Before routing**, size each power-rail layer transition for its load. Use `N_vias >= ceil(I_rail / 0.8 A)` as the initial via count for each parallel bank. Place off-pad vias and confirm the actual stackup, barrel geometry, current sharing and drop with the DC gate. Complete the placement thermal check before bulk routing.

For JSON keys, run `<script> --example-spec` or read [SCHEMAS.md](references/SCHEMAS.md). Never read Python source to guess a spec. Remove `"_example_template": true` after customizing any `--example-spec` output (unmodified templates exit 4 with `EXAMPLE_SPEC_UNMODIFIED`). Check [TOOLCHAIN_GOTCHAS.md](../pcb-floorplan/references/TOOLCHAIN_GOTCHAS.md) for KiCad 10, OCCT 8 and `kce` pitfalls.

1. **Declare the pair before Stage 1.** Never hand-route and `SetLocked(True)` uncoupled P/N traces before `staged_route.py --diff-pairs`. Supply exact, distinct board net names (missing nets or `P == N` exit 4). Route the declared pair together and put only the other critical nets in `--critical-nets`.
2. **Read the Stage 1 and final pair diagnostics.** The router streams Stage 1 `diff_pair_diagnostics` to stderr before bulk routing and recomputes them on the final promoted board. If Stage 1 defers pairs to Stage 2, unlocked pairs report `DEFERRED` instead of a false warning. Below `0.50` coupling, inspect `DIFF_PAIR_PRELOCKED_LOW_COUPLING` (locked before Stage 1), `DIFF_PAIR_LOCKED_POST_STAGE1_LOW_COUPLING` (locked only after Stage 1), or `DIFF_PAIR_LOW_COUPLING_POST_STAGE1` / `DIFF_PAIR_LOW_COUPLING` (unlocked). Check segment counts and `skew_mm` (which includes multi-layer via Z-barrel span). Correct pair geometry or release offending locks before retrying.
3. **Use the stalled endpoints.** On remaining opens, inspect `unrouted_blockers` for ref, pin, XY, nearby foreign nets and isolated ground pads (bus names such as `BUS[0]` are preserved intact). A two-strike cutoff includes witnesses for the stalled candidate in `congestion_report`. Clear the specific escape or add a ground connection. A zero-expansion budget stall exits 4. Identical terminal pairs on two evaluated passes trigger the congestion cutoff.
4. **Preserve the routing contract.** The orchestrator mirrors the PCB, PRO and DRU, guards rule hashes, rejects regressive candidates and DRC type swaps, and detects capped DRC enumeration. It keeps vias off pads by default and can rescue improved timeout candidates. Inspect the final DRC and copper-hygiene reports. Refill and save zone polygons before promotion or export.
5. **Immediately after routing**, run both commands below, before silkscreen or Gerbers. Typical small-board checks take about 3 s for DC IR and 0.1 s for return paths. Use the actual rail loads and routed signals. Repair excessive drop, overcurrent, plane splits and missing return transitions.

```sh
pcb-python ../pcb-verify-sim/scripts/dc_ir_gate.py --pcb board.kicad_pcb --spec dc.json --out dc-report.json
pcb-python scripts/return_path_gate.py --pcb board.kicad_pcb --spec return.json --out return-report.json
```

Run `emc_si_gate.py --pcb board.kicad_pcb --spec emc.json --parts-lock parts.lock.json --out emc-report.json` (`--spec` is required by default; omitting it exits 4 `MISSING_EMC_SPEC` unless `--allow-empty-spec` is passed) for TVS pass-through, Kelvin/SW overlap, differential coupling and skew, switching copper, return stitches, analog isolation, clock spacing and broadside coupling. Keep reference planes continuous and return vias connected to both reference components. Preserve galvanic isolation clearances. Reports include `tool_sha256`, `spec_sha256` (for spec gates), `summary`, and `findings`.

See the backend commands, extended EMC spec example, and geometry checks in [COMMANDS.md](references/COMMANDS.md).

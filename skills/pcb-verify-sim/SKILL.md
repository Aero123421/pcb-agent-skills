---
name: pcb-verify-sim
description: "Verify KiCad 9/10 projects with sentinel DRC, schematic parity, release oracles, electrical and thermal simulation, real-copper return paths and DC IR, Gerber and stencil geometry, BOM/CPL checks and fabrication signoff."
---

# PCB verification, simulation and release · v6.1.0

Run `<script> --example-spec` or read [SCHEMAS.md](references/SCHEMAS.md) for JSON inputs. Never read Python source to guess keys. Every `--example-spec` template carries `"_example_template": true`; replace placeholder values with your actual design data and remove `"_example_template"` before running (unmodified templates exit 4 `EXAMPLE_SPEC_UNMODIFIED`). Consult [TOOLCHAIN_GOTCHAS.md](../pcb-floorplan/references/TOOLCHAIN_GOTCHAS.md) for KiCad 10, OCCT 8 and `kce` pitfalls. Use `--out <path>` on any gate script or `verify.sh` for machine-readable reports and retain `tool_sha256`, `spec_sha256`, `findings`, status and exit code alongside the input artifacts.

1. **Run the cheap checks at the point of change.** Complete the floorplan thermal check before bulk routing. Immediately after routing, run `dc_ir_gate.py` on rail pads and loads and the sibling `pcb-route/scripts/return_path_gate.py` on critical signals. Inspect voltage drop, via currents, open paths, plane splits and stitch transitions before silkscreen or Gerber export.
2. **Select the harness mode and tier (0→1 completion contract).** Use `scripts/verify.sh --help` for invocation across all 17 stages. For a 0→1 design without an external oracle, the completion target is `verify.sh --mode new-audit --tier milestone` (`exit 0`, `local_checks_passed=true`, `release_ready=false` until an external read-only oracle is sealed by a human or CI), plus post-route physics gates and manufacturing export. Inspect `local_checks_passed`, `oracle_verified` and `release_ready` separately. For `modify` or `new-sealed`, supply the external read-only `PCB_ORACLE_DIR`. **Never call `--generate-oracle` from an autonomous agent** — oracles must be pre-sealed externally by a human or CI (`PCB_AGENT_MODE=1` enforces this with exit 5).
3. **Verify rules and connectivity.** Run sentinel DRC, schematic parity, XML pad cross-check, ERC, copper hygiene and placement DFM. Inspect capped DRC categories, violation-type swaps and changes to exclusions, netclasses or rules. For `PARSER_SUSPECT`, compare with native KiCad, time-box diagnosis to three minutes and record `TOOL_DEFECT_SUSPECTED`.
4. **Verify physical limits with the matching evidence.** Use `em_geometry_ir.py` for copper components and layer spans, `spice_mc_gate.py` for extreme corners and yield, `pdn_sim_gate.py` for impedance and transient droop, `thermal_3d_fem.py` for component temperatures and energy balance, and `em_eye_gate.py` for impedance, loss and eye masks. Inspect expected and executed scope.
5. **Gate the manufacturing package.** `--tier release` requires the mandatory stages, a human/CI-sealed verified oracle, `--emc-spec` (or explicit `--allow-no-emc-spec`, otherwise exit 4 `MISSING_EMC_SPEC_FOR_RELEASE`), and resolved confirmations. Check mechanical EMC/SI, filled Gerber copper, mask dams, stencil aperture ratios and web, BOM/CPL hashes, component side and rotation evidence. Review the CAM package, live stock and CPL rotations before ordering. Quarantine only explicitly allowlisted advisory findings.

| Exit | Interpretation |
|---|---|
| 0 | Executed checks passed. For release, confirm `release_ready=true`. |
| 1 | A required tool is missing. |
| 3 | Design violation. Inspect the finding and its witness. |
| 4 | Validation incomplete, including missing scope or parser failure. |
| 5 | Rule, oracle or waiver integrity failure. |
| 6 | External confirmation required. |

The harness applies precedence `5 > 1 > 4 > 3 > 6 > 0`. Unknown child exits and missing stage status escalate to 4. See the gate recipes and CI setup in [COMMANDS.md](references/COMMANDS.md) and [HOOKS_AND_CI.md](references/HOOKS_AND_CI.md).

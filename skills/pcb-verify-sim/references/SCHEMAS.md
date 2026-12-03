# Verification CLI schemas · v6.2.1

Run these commands from the repository root (or replace `V` with `$HOME/.agents/skills/pcb-verify-sim/scripts`). Every gate script and `verify.sh` accepts `--out REPORT` (writes JSON report to `REPORT` while keeping stdout JSON), `--help`, and `--self-test`. All spec-driven scripts (including `fab_geometry_gate` and `quarantine_review`) accept `--example-spec`.

> **Template poison guard:** `--example-spec` emits a template marked `"_example_template": true`. Do **not** run an unmodified template directly — replace placeholder values with your actual board/circuit parameters and delete `"_example_template"`, otherwise the gate fails closed with `exit 4` (`EXAMPLE_SPEC_UNMODIFIED`).

```sh
V=skills/pcb-verify-sim/scripts
pcb-python "$V/pdn_sim_gate.py" --example-spec > pdn.template.json
# Edit pdn.template.json with your real rail/capacitor/load-step values and remove "_example_template" -> pdn.json
pcb-python "$V/pdn_sim_gate.py" --spec pdn.json --out pdn-report.json
```

## Spec inputs

Use the following arguments after `pcb-python "$V/<script>.py"`. Brackets indicate optional arguments. Values in the examples use the units in their field names.

| Script | Run arguments | Fields used by the example |
| --- | --- | --- |
| `dc_ir_gate` | `(--pcb BOARD \| --ir IR) --spec JSON [--out REPORT]` | Single-rail (`v_nom`, `vrm_pos`, `vrm_gnd`, `loads[]`) or multi-rail `rails[]`, plus optional `stackup_override`. Each load has `ref`, `vdd_pad`, `gnd_pad`, `current_a`, `max_drop_mv`. Simultaneous mode clamps only the first rail's `vrm_gnd` per shared `gnd_net` (emitting `MULTIPLE_GND_DIRICHLET_CLAMPS` if others differ). |
| `pdn_sim_gate` | `--spec JSON [--plot PNG] [--ngspice BIN] [--timeout SEC] [--out REPORT]` | `rail_name`, `v_nom_v`, `f_max_hz`, `z_target_ohm`, optional `source`/`vrm` (`r_ohm`/`r_mohm`, `l_nh`; omitting emits `VRM_DEFAULTS_USED`), `capacitors[]`, and `load_step` (`i_high_a`, `max_droop_v`, `rise_us` or `rise_ns`/`rise_time_ns`, `fall_us` or `fall_ns`/`fall_time_ns`). Emits `Z_MAX_AT_BAND_EDGE` if `f_at_z_max_hz` sits at sweep edge. |
| `thermal_3d_fem` | `--spec JSON [--plot PNG] [--timeout SEC] [--strict-cooling] [--no-mesh-convergence-check] [--max-energy-error-pct PCT] [--out REPORT]` | `board` (`width_mm`, `height_mm`, `thickness_mm`, `layers`, `max_board_temp_c`, `h_top_W_m2K`, `h_bot_W_m2K`, optional `forced_airflow`, `heatsink_attached`, `cooling`), `sources[]` (`ref`, `power_w`/`pkg_power_w`, `x_mm`, `y_mm`, `width_mm`, `height_mm`, optional `pkg_height_mm`, `pkg_k_W_mK`, `pkg_theta_jc`, `max_temp_c`/`t_j_max_c`), optional `packages[]`, `thermal_vias[]`, `mesh` (`lc_mm`, `lc_src_mm`, `convergence_check`). |
| `em_eye_gate` | `--spec JSON [--touchstone FILE] [--stackup JSON] [--plot PNG] [--engine auto\|pybert\|lti] [--pybert-python BIN] [--lineforge BIN] [--timeout SEC] [--out REPORT]` | Optional `preset` (`usb2_fs`, `usb2_hs`, `can_fd`, `rs485`) supplies standard `link`/`tx`/`rx`/`mask` defaults (user fields override). Otherwise `link` (`name`, `bit_rate_mbps`), `tx` (omitting without preset emits `TX_DEFAULTS_USED`), `channel.lineforge` (`type`, `w_mm`, `s_mm`, `h_mm`, `length_mm`), and `mask` (`min_eye_height_mv`, `min_eye_width_ui`). |
| `stencil_gate` | `(--gerber ZIP_OR_DIR \| --paste FILE [--paste FILE …]) [--spec JSON] [--thickness-mm MM] [--min-area-ratio R] [--min-aspect-ratio R] [--min-web-mm MM] [--step-keepout-mm MM] [--out REPORT]` | `default_thickness_mm` sets foil thickness. Optional `thickness_regions[]` entries use `name`, `side`, `bbox` in [xmin, ymin, xmax, ymax] order, and `thickness_mm` |
| `jlc_order_gate` | `--input JSON [--tier estimate\|release] [--out REPORT]` | `layers`, `thickness_mm`, `copper_oz`, `solder_mask_color`, `surface_finish`, `board_width_mm`, `board_height_mm`, `qty`, `assembly_sides`, `unique_basic_skus`, `bom_refs[]`, `cpl_refs[]`, optional `bom_csv`/`cpl_csv`/`gerber_zip` (relative file paths resolve relative to the spec JSON file's directory). |
| `spice_mc_gate` | `--input JSON [--ngspice BIN] [--timeout SEC] [--strict] [--out REPORT]` | `name`, `netlist` string, `analysis` with `type`, `step`, `stop`. `monte_carlo` with `runs`, `seed`, `include_corners`, `params` keyed by netlist parameter. `measurements[]` with `name`, `spice_meas`, and `assertions[]` with `metric`, `min`, `max` |
| `quarantine_review` | `--input JSON [--waivers JSON] [--netlist FILE] [--datasheet-facts JSON] [--allow-quarantined] [--out REPORT]` | Analyzer findings JSON (`findings[]`, `violations[]`, etc.). Optional waivers array entries require `rule_id` (allowlisted heuristic only), non-wildcard `target_pattern`, `reason` (>=8 chars), and `evidence` (>=8 chars). |

### DC IR multi-rail (`rails[]`) and `stackup_override`

DC pad IDs use `reference.pad_number` (a string or array of strings for parallel pads). New boards created without explicit copper thickness in the KiCad stackup block must supply `stackup_override` so `dc_ir_gate.py` never fakes 1 oz copper (`copper_thickness_mm` accepts either a uniform float in mm or a per-layer dict; optional `z_mm` dict and `board_thickness_mm` set layer centers for via barrel length). Multi-rail boards use `rails[]` (with optional `operating_mode`: `"simultaneous"` default or `"independent"`):

```json
{
  "operating_mode": "simultaneous",
  "ambient_temp_c": 45,
  "max_via_current_a": 1.0,
  "stackup_override": {
    "copper_thickness_mm": {"F.Cu": 0.035, "In1.Cu": 0.0175, "In2.Cu": 0.0175, "B.Cu": 0.035},
    "board_thickness_mm": 1.6
  },
  "rails": [
    {
      "name": "VDD_3V3",
      "v_nom": 3.3,
      "vrm_pos": "U1.5",
      "vrm_gnd": "U1.2",
      "loads": [
        {"ref": "U2", "vdd_pad": "U2.1", "gnd_pad": "U2.2", "current_a": 0.35, "max_drop_mv": 30}
      ]
    }
  ]
}
```

Single-rail specs may omit `rails[]` and put `v_nom`, `vrm_pos`, `vrm_gnd`, `loads[]` at top level. Setting `max_via_current_a > 1.2` or `max_drop_mv > 100.0` records a `spec_relaxations[]` entry; `summary.top_via_currents` lists the top 5 highest-current vias with exact `(x_mm, y_mm)` locations.

### Thermal 3D FEM convergence, `em_eye_gate` presets & `pdn_sim_gate` `rise_ns` (v6.2.1)

`thermal_3d_fem.py` supports package thermal properties on each `sources[]` item (`pkg_height_mm`, `pkg_k_W_mK`, `pkg_theta_jc`, `pkg_power_w`) and board cooling flags (`forced_airflow`, `heatsink_attached`). When `h_top_W_m2K > 10.0` or `h_bot_W_m2K > 8.0` without active cooling/heatsink, it emits `THERMAL_H_OPTIMISTIC` in `findings` and `spec_relaxations[]` with a conservative-`h` (`9.5 / 7.0 W/m²K`) delta estimate. When a coarse solve passes with `< 5.0 °C` margin (and `mesh_convergence_check` is not `false`), it runs a mandatory finer mesh pass (`0.65x`, capped at 15 s): passing cleanly returns exit `0`, exceeding limits or mesh-uncertainty delta returns exit `3` (`THERMAL_MARGIN_BELOW_MESH_UNCERTAINTY`), and any fine-mesh error/timeout fails closed with exit `4` (`VALIDATION_INCOMPLETE`, `THERMAL_CONVERGENCE_INCOMPLETE` — never passing on coarse mesh alone).

`em_eye_gate.py` accepts `"preset": "usb2_fs" | "usb2_hs" | "can_fd" | "rs485"` to populate standard swing, impedance, edge-rate, and mask defaults (any explicit fields override the preset), and `channel.lineforge` accepts copper thickness `t_mm`, dielectric constant `er`, and loss tangent `tan_delta`:

```json
{
  "preset": "usb2_fs",
  "channel": {
    "lineforge": {
      "type": "edge_coupled_diff_microstrip",
      "w_mm": 0.275,
      "s_mm": 0.18,
      "h_mm": 0.2104,
      "t_mm": 0.035,
      "er": 4.4,
      "tan_delta": 0.02,
      "length_mm": 60.0
    }
  }
}
```

The order example runs in estimate mode (after removing `"_example_template"`). It returns exit 6 for pending CPL rotation review (`confirmations_required` is NOT mirrored into blocking `findings`, so `quarantine_review.py` preserves exit 6). Release mode requires BOM/CPL CSV files (paths resolve relative to the order spec JSON file) and rotation evidence bound to the CPL file’s SHA-256.

## Geometry, DRC and unified harness inputs

```sh
pcb-python "$V/em_geometry_ir.py" --pcb board.kicad_pcb --out board.ir.json
pcb-python "$V/fab_geometry_gate.py" --gerber fab.zip --pcb board.kicad_pcb --out fab-report.json
pcb-python "$V/sentinel_drc.py" --pcb board.kicad_pcb --mode new-audit --out drc-report.json
bash "$V/verify.sh" --project-dir . --mode new-audit --tier milestone --out verify-report.json
```

| Script | Additional run arguments |
| --- | --- |
| `em_geometry_ir` | `[--gerber ZIP_OR_DIR] [--via-plating-mm MM] [--xor-tol-mm2 AREA] [--out IR_JSON]` |
| `fab_geometry_gate` | `[--pcb BOARD] [--copper-oz OZ] [--mask-color COLOR] [--check-stencil] [--stencil-thickness-mm MM] [--stencil-spec JSON] [--min-area-ratio R] [--min-aspect-ratio R] [--min-web-mm MM] [--out REPORT]`. Generate a stencil template with `fab_geometry_gate.py --example-spec` or `stencil_gate.py --example-spec`. |
| `sentinel_drc` | `[--mode auto\|modify\|new-sealed\|new-audit] [--kicad-cli BIN] [--oracle JSON] [--require-oracle] [--strict-oracle-path] [--allow-in-workspace-oracle] [--allow-writable-oracle] [--board-only] [--allow-empty-board] [--strict-parity-warnings] [--fail-on-warning] [--temp-dir DIR] [--timeout SEC] [--out REPORT]`. `--generate-oracle FILE` is **human/CI only** (forbidden for agents; blocked with exit 5 under `PCB_AGENT_MODE=1`). |
| `verify.sh` | 17-stage harness: `--project-dir DIR`, `--mode auto\|modify\|new-sealed\|new-audit`, `--tier fast\|milestone\|release`, `--pcb`, `--sch`, `--oracle`, `--parts-lock`, `--emc-spec` (required in `--tier release` unless `--allow-no-emc-spec`), `--dc-ir-spec`, `--return-path-spec`, `--stencil-thickness-mm`, `--stencil-spec`, `--mcad-enclosure`, `--mcad-board-step`, `--mcad-spec`, `--pdn-spec`, `--eye-spec`, `--thermal-3d-spec`, `--sim-spec`, `--jlc-order` (alias `--jlc-spec`), `--fab-gerber` (automatically forwards `--pcb`), `--skip-check-complete` (**only** allowed under `--tier fast`; exits 4 `SKIP_FLAG_DISALLOWED_IN_TIER` in `milestone`/`release`), `--out REPORT`, `--claude-hook`. Aligns `check_complete` with `check_weird` (when `check_complete` fails solely on non-fatal `weird_copper` and `check_weird` reports `fatal_count == 0`, downgrades to `PASS` + warning `CHECK_COMPLETE_WEIRD_NON_FATAL`; any real connectivity/DRC/fatal defect stays fail-closed). Summary JSON includes `stale_reports[]` (`STALE_REPORT` warning scoped to project `verify/` and `evidence/` dirs and ignoring reports for a different PCB filename or shared `/tmp` parent dirs), `spec_relaxations_total`, `relaxed_gates[]`, and `datasheet_cannot_verify_files[]` (scanning `verify/datasheet*/*.json`, `evidence/datasheet*/*.json`, and `evidence/*.facts.json`). |

In Python, `extract_board_ir(Path("board.kicad_pcb"))` returns a board with `footprints` keyed by reference and a `pads` list. Both record types expose `x_mm`, `y_mm`, `rot_deg`, `ref`, `value`, and `layer`. Coordinates use the board frame. A pad’s `value` comes from its footprint. A multilayer pad has `layer is None` and lists its copper layers in `layers`. The same accessors work after `load_board_ir()`.

## Reading report JSON

Every CLI report includes `status` (string), `exit_code` (integer), `tool_sha256` (full 64-character lowercase SHA-256 hex digest of the script bytes), `spec_sha256` (64-character SHA-256 hex digest of the input spec JSON whenever a spec/input file is read), `findings` (list), and `summary` (object). A default summary gives `finding_count`. `--out` writes the exact same JSON report as stdout. Self-tests also expose their native checks. The `--example-spec` flag emits only the template JSON.

| Script | Additional result keys for completed analyses |
| --- | --- |
| DC IR | `rails`, `operating_mode`, `summary.top_via_currents`, `spec_relaxations`, `warnings`, `input_hashes`, `spec_sha256`, `solver_version`, `expected_scope`, `executed_scope`, `validity_band_hz`, `convergence`, `artifacts`, `wall_s`, `peak_rss_bytes` |
| PDN | `rail_name`, `solver`, `spec_sha256`, `vrm`, `vrm_defaults_used`, `capacitors_effective`, `ac_impedance`, `transient_load_step`, `warnings`, `plot` |
| Thermal | `solver`, `spec_sha256`, `board`, `sources`, `mesh`, `mesh_convergence`, `thermal_vias_count`, `spec_relaxations`, `warnings`, `plot`. Temperature and energy-balance metrics are in `summary`. |
| Eye | `engine`, `preset`, `tx`, `tx_defaults_used`, `spec_sha256`, `link`, `channel_mode`, `eye_metrics`, `channel_sparam`, `mask`, `warnings` |
| Stencil | `default_thickness_mm`, `spec_sha256` (when `--spec` used), `side_stats`, `total_apertures_audited`, `violation_count`, `violations` |
| Order | `gate_tier`, `spec_sha256`, `fees`, `economic_eligible`, `recommended_tier`, `bom_cpl_sync`, `violations`, `confirmations_required`, `warnings` |
| SPICE | `spec_sha256`, `total_runs`, `valid_runs`, `metrics`, `assertions`, `corners`, `joint_yield` |
| Quarantine | `spec_sha256`, `waivers_sha256` (when `--waivers` used), `counts`, `confirmed`, `false_positive`, `quarantined`, `tamper_findings`, `incomplete`, `confirmations_required` |
| Geometry IR | Stdout includes `board_meta`, `geometry_audit`, `executed_scope`, `artifacts`. The `--out` file contains the full IR, including `conductors`, `pads`, `vias`, `footprints`, `ports`, and `tool_sha256`. |
| Fab | `zone_layer_stats`, `mask_stats`, `silk_stats`, `drills_audited`, `stencil_audit`, `violations`, `warnings` |
| Sentinel | `mode`, `sentinel_fired`, `parity_checked`, `oracle_verified`, `local_checks_passed`, `release_ready`, `drc_truncation`, `sample_errors` |

Gate process codes are 0 for pass, 1 for missing tooling, 3 for design violations, 4 for incomplete validation (including `EXAMPLE_SPEC_UNMODIFIED` and `MISSING_EMC_SPEC_FOR_RELEASE`), 5 for tampering, and 6 for external confirmation. Failure reports can end before analysis-specific fields are available.

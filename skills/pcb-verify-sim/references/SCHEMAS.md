# Verification CLI schemas · v6.1.0

Run these commands from the repository root. The seven commands in the first table accept `--example-spec`. It writes a complete input document to stdout and exits 0. Every command accepts `--help` and `--self-test`.

```sh
V=skills/pcb-verify-sim/scripts
pcb-python "$V/pdn_sim_gate.py" --example-spec > pdn.json
pcb-python "$V/pdn_sim_gate.py" --spec pdn.json
```

## Spec inputs

Use the following arguments after `pcb-python "$V/<script>.py"`. Brackets indicate optional arguments. Values in the examples use the units in their field names.

| Script | Run arguments | Fields used by the example |
| --- | --- | --- |
| `dc_ir_gate` | `(--pcb BOARD \| --ir IR) --spec JSON [--out REPORT]` | `v_nom`, `vrm_pos`, `vrm_gnd`, `loads[]` containing `ref`, `vdd_pad`, `gnd_pad`, `current_a`, `max_drop_mv` |
| `pdn_sim_gate` | `--spec JSON [--plot PNG] [--ngspice BIN] [--timeout SEC]` | `rail_name`, `v_nom_v`, `f_max_hz`, `z_target_ohm`, `capacitors[]` with `ref`, `c_uf`, `esr_ohm`, `esl_nh`, and `load_step` with `i_high_a`, `max_droop_v` |
| `thermal_3d_fem` | `--spec JSON [--plot PNG] [--timeout SEC] [--strict-cooling] [--max-energy-error-pct PCT]` | `board` with `width_mm`, `height_mm`, `thickness_mm`, `layers`, `max_board_temp_c`. Each entry in `sources[]` gives `ref`, `power_w`, `x_mm`, `y_mm`, `width_mm`, `height_mm` |
| `em_eye_gate` | `--spec JSON [--touchstone FILE] [--stackup JSON] [--plot PNG] [--engine auto\|pybert\|lti] [--pybert-python BIN] [--lineforge BIN] [--timeout SEC]` | `link` with `name`, `bit_rate_mbps`. `channel.lineforge` with `type`, `w_mm`, `s_mm`, `h_mm`, `length_mm`. `mask` with `min_eye_height_mv`, `min_eye_width_ui` |
| `stencil_gate` | `(--gerber ZIP_OR_DIR \| --paste FILE [--paste FILE …]) [--spec JSON] [--thickness-mm MM] [--min-area-ratio R] [--min-aspect-ratio R] [--min-web-mm MM] [--step-keepout-mm MM]` | `default_thickness_mm` sets foil thickness. Optional `thickness_regions[]` entries use `name`, `side`, `bbox` in [xmin, ymin, xmax, ymax] order, and `thickness_mm` |
| `jlc_order_gate` | `--input JSON [--tier estimate\|release]` | `layers`, `thickness_mm`, `copper_oz`, `solder_mask_color`, `surface_finish`, `board_width_mm`, `board_height_mm`, `qty`, `assembly_sides`, `unique_basic_skus`, `bom_refs[]`, `cpl_refs[]` |
| `spice_mc_gate` | `--input JSON [--ngspice BIN] [--timeout SEC] [--strict]` | `name`, `netlist` string, `analysis` with `type`, `step`, `stop`. `monte_carlo` with `runs`, `seed`, `include_corners`, `params` keyed by netlist parameter. `measurements[]` with `name`, `spice_meas`, and `assertions[]` with `metric`, `min`, `max` |

DC pad IDs use `reference.pad_number`. The example expects J1.1 and U1.1 on the supply net and J1.2 and U1.2 on its return. Supply the board’s copper thicknesses through its stackup or `stackup_override`.

```json
{
  "v_nom": 3.3,
  "vrm_pos": "J1.1",
  "vrm_gnd": "J1.2",
  "loads": [
    {"ref": "U1", "vdd_pad": "U1.1", "gnd_pad": "U1.2", "current_a": 0.4, "max_drop_mv": 30}
  ]
}
```

The order example runs in estimate mode. It returns exit 6 for pending CPL rotation review. Release mode requires BOM/CPL CSV files and rotation evidence bound to the CPL file’s SHA-256.

## Geometry and DRC inputs

```sh
pcb-python "$V/em_geometry_ir.py" --pcb board.kicad_pcb --out board.ir.json
pcb-python "$V/fab_geometry_gate.py" --gerber fab.zip --pcb board.kicad_pcb
pcb-python "$V/sentinel_drc.py" --pcb board.kicad_pcb --mode new-audit
```

| Script | Additional run arguments |
| --- | --- |
| `em_geometry_ir` | `[--gerber ZIP_OR_DIR] [--via-plating-mm MM] [--xor-tol-mm2 AREA]` |
| `fab_geometry_gate` | `[--pcb BOARD] [--copper-oz OZ] [--mask-color COLOR] [--check-stencil] [--stencil-thickness-mm MM] [--stencil-spec JSON] [--min-area-ratio R] [--min-aspect-ratio R] [--min-web-mm MM]`. Generate the stencil input with `stencil_gate.py --example-spec`. |
| `sentinel_drc` | `[--mode auto\|modify\|new-sealed\|new-audit] [--kicad-cli BIN] [--oracle JSON] [--require-oracle] [--strict-oracle-path] [--allow-in-workspace-oracle] [--allow-writable-oracle] [--board-only] [--allow-empty-board] [--strict-parity-warnings] [--fail-on-warning] [--temp-dir DIR] [--timeout SEC]`. `--generate-oracle FILE` writes a baseline and exits. |

In Python, `extract_board_ir(Path("board.kicad_pcb"))` returns a board with `footprints` keyed by reference and a `pads` list. Both record types expose `x_mm`, `y_mm`, `rot_deg`, `ref`, `value`, and `layer`. Coordinates use the board frame. A pad’s `value` comes from its footprint. A multilayer pad has `layer is None` and lists its copper layers in `layers`. The same accessors work after `load_board_ir()`.

## Reading report JSON

Every CLI report includes `status` (string), `exit_code` (integer), `tool_sha256` (full 64-character lowercase SHA-256 hex digest of the script bytes), `findings` (list), and `summary` (object). A default summary gives `finding_count`. Self-tests also expose their native checks. The example flag emits only the input spec.

| Script | Additional result keys for completed analyses |
| --- | --- |
| DC IR | `rails`, `operating_mode`, `input_hashes`, `solver_version`, `expected_scope`, `executed_scope`, `validity_band_hz`, `convergence`, `artifacts`, `wall_s`, `peak_rss_bytes` |
| PDN | `rail_name`, `solver`, `capacitors_effective`, `ac_impedance`, `transient_load_step`, `plot` |
| Thermal | `solver`, `board`, `sources`, `mesh`, `thermal_vias_count`, `warnings`, `plot`. Temperature and energy-balance metrics are in `summary`. |
| Eye | `engine`, `link`, `channel_mode`, `eye_metrics`, `channel_sparam`, `mask`, `warnings` |
| Stencil | `default_thickness_mm`, `side_stats`, `total_apertures_audited`, `violation_count`, `violations` |
| Order | `gate_tier`, `fees`, `economic_eligible`, `recommended_tier`, `bom_cpl_sync`, `violations`, `confirmations_required`, `warnings` |
| SPICE | `total_runs`, `valid_runs`, `metrics`, `assertions`, `corners`, `joint_yield` |
| Geometry IR | Stdout includes `board_meta`, `geometry_audit`, `executed_scope`, `artifacts`. The `--out` file contains the full IR, including `conductors`, `pads`, `vias`, `footprints`, `ports`, and `tool_sha256`. |
| Fab | `zone_layer_stats`, `mask_stats`, `silk_stats`, `drills_audited`, `stencil_audit`, `violations`, `warnings` |
| Sentinel | `mode`, `sentinel_fired`, `parity_checked`, `oracle_verified`, `local_checks_passed`, `release_ready`, `drc_truncation`, `sample_errors` |

Gate process codes are 0 for pass, 1 for missing tooling, 3 for design violations, 4 for incomplete validation, 5 for tampering, and 6 for external confirmation. Failure reports can end before analysis-specific fields are available.

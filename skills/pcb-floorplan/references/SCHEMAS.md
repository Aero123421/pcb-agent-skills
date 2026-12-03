# Floorplan gate inputs and reports

## Minute-1 pre-placement workflow

Run with an enclosure registered to the board datum and an intent in the same KiCad XY frame. Coordinates and lengths are in millimetres.

```sh
mcad-python skills/pcb-floorplan/scripts/mcad_fit_gate.py \
  --enclosure-step enc.step --board-bounds-mm 0,0,65,45 \
  --export-height-keepouts keepouts.json --out mcad-report.json
pcb-python skills/pcb-floorplan/scripts/unsat_check.py \
  --input intent.json --height-keepouts keepouts.json --out placement-report.json
```

Each CLI prints one JSON report with `tool_sha256` (the SHA-256 of the script bytes), `exit_code`, `findings` (array of `{code, severity, message}` objects, empty `[]` on clean pass), and `spec_sha256` (when a JSON spec is supplied).

The three spec-reading gates (`mcad_fit_gate.py`, `unsat_check.py`, `thermal_green2d.py`) support `--example-spec` to print a starter template marked `"_example_template": true`. **Never pipe `--example-spec` directly into `--spec` or `--input`:** all gates fail closed with exit 4 (`EXAMPLE_SPEC_UNMODIFIED`) until you customize the file for your board and remove `"_example_template"`.

Exit `0` means the requested operation succeeded (or fit passed), `3` means a design constraint failed, and `4` means validation was incomplete. Missing OCCT or OR-Tools returns `1`.

## mcad_fit_gate.py

`--spec mcad_spec.json` is optional. All supported keys are shown below (edit values for your project and omit unused optional blocks):

```json
{
  "board_thickness_mm": 1.6,
  "top_z_mm": 1.6,
  "bottom_z_mm": 0.0,
  "min_clearance_mm": 0.5,
  "board_bounds_mm": [0.0, 0.0, 65.0, 45.0],
  "tolerances": {
    "dim_tol_mm": 0.1,
    "place_tol_mm": 0.05,
    "reg_tol_mm": 0.05
  },
  "registration": {
    "translation_mm": [0.0, 0.0, 0.0],
    "rotation_deg": [0.0, 0.0, 0.0],
    "direction": "enclosure_to_board"
  },
  "height_keepout_slabs_mm": [2.0, 4.0, 6.0, 8.0, 10.0, 15.0],
  "bottom_height_keepout_slabs_mm": [2.0, 5.0],
  "expected_critical_refs": ["J1", "U1"],
  "expected_refs": ["C1"],
  "allowed_contact_refs": [],
  "exclude_pcb_substrate_from_clearance": false,
  "ref_clearance_overrides_mm": {
    "J1": 0.2
  },
  "access_envelopes": [
    {
      "name": "usb_plug_corridor",
      "connector_ref": "J1",
      "preset": "usb_c_overmold",
      "shape": "box",
      "origin_mm": [0.0, -25.0, 1.6],
      "size_mm": [8.0, 10.0, 4.0],
      "sweep_vec_mm": [-12.0, 0.0, 0.0],
      "overmold_width_mm": 12.35,
      "overmold_height_mm": 6.5,
      "overmold_length_mm": 15.0,
      "max_recess_mm": 2.5,
      "exclude_refs": ["J1"],
      "min_clearance_mm": 0.2,
      "check_enclosure": true
    },
    {
      "name": "screw_driver_access",
      "connector_ref": "J2",
      "shape": "cylinder",
      "origin_mm": [5.0, -5.0, 1.6],
      "axis": [0.0, 0.0, 1.0],
      "radius_mm": 2.5,
      "length_mm": 10.0,
      "sweep_vec_mm": [0.0, 0.0, 20.0],
      "exclude_refs": [],
      "min_clearance_mm": 0.2,
      "check_enclosure": true
    }
  ]
}
```

### Coordinate frame & registration

KiCad PCB coordinates have `+Y` pointing downward, whereas STEP 3D models exported by KiCad use `Y_step = -Y_kicad` (`+Z` upward, top copper at `top_z_mm = board_thickness_mm`, bottom copper at `bottom_z_mm = 0.0`).
- `--board-bounds-mm xmin,ymin,xmax,ymax` and `board_bounds_mm` are in **KiCad XY (`kicad_board_mm`)**. For example, an enclosure whose STEP cavity spans `X=[0, 40], Y_step=[0, 40]` maps to KiCad `X=[0, 40], Y_kicad=[-40, 0]`, so pass `--board-bounds-mm 0,-40,40,0` (or shift the enclosure with `registration.translation_mm` in STEP coordinates).
- `registration` maps the enclosure STEP into the board STEP frame (`direction: "enclosure_to_board"`, default) or inverts a board-to-enclosure transform (`direction: "board_to_enclosure"`). Rotation can be specified via `rotation_deg: [rx, ry, rz]` (intrinsic ZYX Euler degrees), `axis_angle: {"axis": [ax, ay, az], "angle_deg": deg}`, or an explicit orthonormal `matrix_4x4` with `det(R) = +1` (mirror/scale matrices fail with exit 4).
- `access_envelopes[]` coordinates (`origin_mm` or `center_mm`, `axis`, `sweep_vec_mm`) are in the **board STEP 3D frame**.
  - Optional `connector_ref`: when provided, verifies that the envelope start geometry lies within `1.5 mm` of the named connector's actual 3D bounding box (emits `MCAD_ENVELOPE_UNANCHORED` warning if floating or missing in `--board-step`) and auto-excludes `connector_ref` from self-collision. Omitting `connector_ref` emits an informational `MCAD_ENVELOPE_NO_CONNECTOR_REF` warning.
  - Optional `preset`: `"usb_c_overmold"` (default `12.35 × 6.5 mm` USB-IF overmold cross-section, `max_recess_mm: 2.5`) or `"terminal_block_plug"` (default `15.0 × 12.0 mm`), or explicit `overmold_width_mm`/`overmold_height_mm`. Checks the overmold cross-section along the insertion axis outside the receptacle; recess is computed from the envelope's `origin_mm` (mating face center) projected along `insertion_axis`/`sweep_vec_mm` relative to the enclosure outer wall (falling back to the connector 3D bbox front face only when `origin_mm` is omitted). Supplying `origin_mm` at the actual mating face prevents through-hole shield legs/pins from shifting the recess check downward into the lower wall and false-triggering `MCAD_RECEPTACLE_RECESS`:
    ```json
    {
      "name": "usb_c_mating_corridor",
      "connector_ref": "J1",
      "preset": "usb_c_overmold",
      "origin_mm": [0.0, -25.0, 3.2],
      "sweep_vec_mm": [-15.0, 0.0, 0.0],
      "max_recess_mm": 2.5,
      "min_clearance_mm": 0.2
    }
    ```
- `tolerances` (`dim_tol_mm`, `place_tol_mm`, `reg_tol_mm`, plus optional `pcb_xy_tol_mm`, `enclosure_tol_mm`, `z_tol_mm`) sum to `total_tolerance_mm`, which reduces available Z headroom and increases XY inflation.
- `spec_relaxations`:
  - `min_clearance_mm < 0.30` (below the `0.50 mm` engineering default) records an entry in `spec_relaxations[]` and emits a `SPEC_RELAXED` warning.
  - All tolerance keys `0.0` or omitted records an entry in `spec_relaxations[]` and emits `MCAD_ZERO_TOLERANCE_ASSUMED` so nominal-only checks are transparently flagged.

### Enclosure-only height keepout mode (no `--board-step`)

- Returns `status: "EXPORTED_NOT_A_FIT_CHECK"` with exit `0` — **never `"PASS"`** — to prevent mistaking a keepout export for a 3D fit check.
- **Requires** `--board-bounds-mm` (or `board_bounds_mm` in `--spec`); missing bounds fail closed with exit `4` (`MCAD_BOARD_BOUNDS_REQUIRED`).
- Fails closed with exit `4` (`MCAD_ENCLOSURE_ONLY_UNSUPPORTED_ARGS`) if `--pcb` or fit-only spec keys (`expected_critical_refs`, `expected_refs`, `access_envelopes`) are passed without `--board-step`.
- Fails closed with exit `4` if the enclosure XY footprint has 0 overlap with `board_bounds_mm` (`MCAD_ENCLOSURE_BOARD_BOUNDS_DISJOINT`) or if `regions_count == 0` (`MCAD_EMPTY_HEIGHT_KEEPOUTS`).
- Report keys: `status`, `exit_code`, `mode` (`enclosure_height_keepouts_only`), `enclosure_step`, `enclosure_sha256`, `spec_sha256`, `enclosure_parts_count`, `board_bounds_mm`, `height_keepouts` (`exported_path`, `regions_count`, `unsat_rects_count`, `xy_inflation_mm`, `board_bounds_mm`, `enclosure_xy_overlap_ratio`, `enclosure_sha256`), `findings`, and `tool_sha256`.

### Exported `keepouts.json` (`mcad_height_keepouts.v1`)

Both enclosure-only and full modes conservatively inflate XY keepout polygons outward by `xy_inflation_mm = clearance_mm + total_tolerance_mm + curve_deflection_mm` using mitre joins (`join_style=2`) to preserve crisp orthogonal edges while guaranteeing clearance to enclosure ribs, walls, and bosses.

Keys in `keepouts.json`: `schema` (`mcad_height_keepouts.v1`), `xy_frame` (`kicad_board_mm`), `enclosure_sha256`, `tool_sha256`, `spec_sha256`, `board_bounds_mm`, `enclosure_xy_overlap_area_mm2`, `enclosure_xy_overlap_ratio`, `top_z_mm`, `bottom_z_mm`, `clearance_mm`, `total_tolerance_mm`, `curve_deflection_mm`, `xy_inflation_mm`, `height_keepout_regions`, `keepouts`, and `unsat_keepout_rects`. Each region has `id`, `side` (`Top` or `Bot`), `max_height_mm`, `forbids_height_gt_mm`, `z_slab_mm`, `xy_inflation_mm`, `bbox_mm`, `area_mm2`, `polygon_mm`, and `holes_mm`.

### Full 3D fit mode (`--board-step` + `--enclosure-step`)

Report keys: `status`, `exit_code`, `tool_sha256`, `spec_sha256`, `enclosure_sha256`, `board_step`, `enclosure_step`, `min_clearance_mm`, `tolerances_mm`, `registration_det_r`, `board_occurrences_count`, `board_unique_refs_count`, `board_refs`, `enclosure_parts_count`, `model_coverage`, `pairs_tested_exact`, `envelopes_audited`, `envelope_details`, `min_distance_mm`, `min_margin_mm`, `closest_pair`, `height_keepouts`, `spec_relaxations`, `warning_count`, `warnings`, `incomplete_reasons_count`, `incomplete_reasons`, `violation_count`, `violations`, and `findings`.

Each entry in `envelope_details[]` always reports:
- `name`, `connector_ref`, `min_distance_mm`, `closest_obstacle`, `required_clearance_mm`, `passed`, and `anchored_to_connector` (`true` if within `1.5 mm` of connector 3D bbox, `false` if unanchored/missing, `null` if `connector_ref` omitted).

## unsat_check.py

`--input intent.json` requires a board and at least one component:

```json
{
  "board": {
    "width_mm": 65.0,
    "height_mm": 45.0,
    "origin_x_mm": 0.0,
    "origin_y_mm": 0.0,
    "edge_keepout_mm": 0.5
  },
  "default_clearance_mm": 0.5,
  "components": [
    {
      "ref": "U1",
      "width_mm": 6.0,
      "depth_mm": 6.0,
      "mount_height_mm": 1.2,
      "layer": "F.Cu",
      "pin_count": 48,
      "signal_pin_count": 36,
      "pitch_mm": 0.4
    }
  ]
}
```

### Component geometry & mounted Z height (`mount_height_mm`)

- `width_mm` and `depth_mm` define the unrotated XY footprint rectangle in mm.
- `mount_height_mm` defines the vertical Z height above the PCB mounting surface in mm.
- When `--height-keepouts` is provided:
  - `mount_height_mm` is used whenever present.
  - If a component provides legacy `height_mm` **without** `depth_mm`, the gate fails closed with exit `4` (`AMBIGUOUS_LEGACY_HEIGHT_MM`) so footprint Y dimensions are never confused with Z height. Specify explicit `mount_height_mm` (or both `depth_mm` and `mount_height_mm`).
  - If a component specifies `depth_mm` and omits `mount_height_mm` (and `height_mm`), its ref is listed in `height_unchecked_refs` with a `HEIGHT_UNCHECKED_COMPONENT` warning finding.
  - `keepouts.json` must contain a non-empty `keepouts` array (`exit 4` on empty) and, if `board_bounds_mm` is present, it must match `intent.json`'s `[origin_x_mm, origin_y_mm, origin_x_mm + width_mm, origin_y_mm + height_mm]` within `0.01 mm` (`exit 4 HEIGHT_KEEPOUTS_BOUNDS_MISMATCH`).
- `layer` defaults to `F.Cu` (`side` alias accepts `F.Cu`, `B.Cu`, `top`, `bottom`).
- Fixed parts (`fixed: true`, `x_mm`, `y_mm`) are checked in **exact unrounded floating point** before CP-SAT (sub-grid overlaps fail `UNSAT` even on a `0.1 mm` grid), conservatively expanded outward (`floor`/`ceil`) inside CP-SAT, preserved at exact unrounded coordinates in output poses, and **never moved** during `--apply-pcb`. When `len(components) >= 5` and 100% of components have `fixed: true`, the report emits an informational `SOLVER_VERIFY_ONLY_ALL_FIXED` notice (`solver_mode: "verify_only_all_fixed"`) while keeping exit `0` SAT so verification-only runs are transparent.
- Optional fine-pitch metadata (`pin_count`, `signal_pin_count`, `pitch_mm`, `pad_width_mm`, `escape_ring_mm`) enables the escape-ring routing capacity gate; `pin_count: 0` is cleanly skipped for mechanical parts (mounting holes, standoffs, shields) instead of failing validation. When no components declare active pin counts, `escape_ring_capacity.status` reports `"NOT_RUN"`.
- Heavy-copper outer + fine-pitch escape risk: when `routing_budget` (or `design_rules` / `board`) specifies true heavy-copper outer rules (`outer_copper_oz >= 2.0`, OR both `track_width_mm >= 0.19` and `clearance_mm >= 0.19`) alongside fine-pitch (`pitch_mm <= 0.55`) multi-pin packages where `pad_gap_mm = pitch_mm - pad_width_mm < track_w + 2 * clearance`, `heavy_copper_escape_warnings[]` and `findings[]` emit a `FINE_PITCH_HEAVY_COPPER_ESCAPE_RISK` warning with exact `pad_gap_mm`, `pass_through_need_mm`, and `via_row_pitch_mm`. Standard 1 oz boards (e.g., `0.18/0.15 mm`) do not trigger this warning.

A standalone top-side height keepout rectangle has these fields:

```json
{
  "schema": "mcad_height_keepouts.v1",
  "xy_frame": "kicad_board_mm",
  "keepouts": [
    {
      "id": "rib",
      "layers": ["F.Cu"],
      "x_min_mm": 10.0,
      "y_min_mm": 5.0,
      "width_mm": 4.0,
      "height_mm": 20.0,
      "max_height_mm": 2.5
    }
  ]
}
```

Solver reports include `status`, `exit_code`, `solver`, `solver_mode`, `tool_sha256`, `spec_sha256`, `keepouts_sha256`, `findings`, `notices`, `height_unchecked_refs`, `escape_ring_capacity`, `heavy_copper_escape_warnings`, `grid_mm_used`, and `grid_refinement_attempts`. Solved models add `grid_mm`, `wall_time_s`, `density`, and on SAT `placements` and `poses` (or on UNSAT `sufficient_conflict_core` and `conflict_core`). Geometric UNSAT on movable parts retries at `0.05` and `0.02 mm` after the default `0.1 mm` grid unless `--grid-mm` locks the grid or `--no-auto-refine-grid` is passed.

## thermal_green2d.py

`--input thermal_spec.json` requires positive board dimensions and at least one source with positive total power. Set `board.origin_x_mm` and `board.origin_y_mm` (default `0.0`) when passing KiCad absolute board coordinates (for example `(100, 100)`):

```json
{
  "board": {
    "width_mm": 65.0,
    "height_mm": 45.0,
    "origin_x_mm": 100.0,
    "origin_y_mm": 100.0,
    "thickness_mm": 1.6,
    "layers": 4,
    "h_top_W_m2K": 10.0,
    "h_bot_W_m2K": 8.0,
    "t_ambient_c": 25.0,
    "max_board_temp_c": 85.0,
    "cooling": {
      "mode": "natural",
      "justification": "sealed enclosure natural convection"
    }
  },
  "sources": [
    {
      "ref": "U1",
      "x_mm": 115.0,
      "y_mm": 120.0,
      "width_mm": 4.0,
      "height_mm": 4.0,
      "power_w": 0.5,
      "max_temp_c": 85.0
    }
  ]
}
```

Optional board stackup overrides: `board.copper_layers` (`[{"thickness_um": 35.0, "coverage": 0.85}, ...]`) or `board.k_eff_W_mK`. `--strict-cooling` rejects `h_top_W_m2K > 25` or `h_bot_W_m2K > 25` with exit `4` unless `board.cooling` declares `mode` in `forced_air | heatsink | conduction_chassis` with a non-empty `justification`. Additionally, if `h_top_W_m2K > 10.0` or `h_bot_W_m2K > 8.0` without `forced_airflow: true`, `heatsink_attached: true`, or an explicit cooling declaration, `spec_relaxations[]` and `findings[]` emit a `THERMAL_H_OPTIMISTIC` warning (exit code unchanged).

The report estimates **2D board-surface temperatures** (`model_scope: "2d_board_surface_estimate_not_tj"`, NOT semiconductor junction temperature $T_j$). Output keys: `status`, `exit_code`, `tool_sha256`, `spec_sha256`, `findings`, `spec_relaxations`, `model_scope`, `k0_backend`, `warnings`, `board_model` (including `origin_x_mm`, `origin_y_mm`), `peak_temp_c`, `components`, and `top_hotspots`.

## placement_dfm_gate.py

`--pcb board.kicad_pcb` reads the board directly (and inspects sibling `board.kicad_pro` design rules and `.kicad_pcb` stackup copper thickness). Optional `--parts-lock parts.lock.json` classifies parts by reference (distinguishing ceramic MLCCs from electrolytic, tantalum, polymer, and film capacitors).

```json
{"parts":[{"ref":"C1","dielectric":"X7R"}]}
```

Key placement/DFM rules checked:
- **MLCC edge flex-crack**: ceramic SMD capacitors within `< 1.5 mm` of `Edge.Cuts` fail with `MLCC_EDGE_FLEX_CRACK_RISK`; `< 5.0 mm` emits `MLCC_EDGE_REVIEW`. Non-ceramic capacitors (electrolytic/tantalum/film, or marked in `--parts-lock`) are excluded from MLCC flex-crack rules.
- **Exposed thermal pad solder paste**: exposed pads `> 4.0 mm²` with estimated paste coverage `> 75%` emit `EP_WINDOW_PANE_PASTE_WARNING` (use 50–70% window-pane apertures).
- **Heavy-copper outer + fine-pitch escape**: when sibling `.kicad_pro` rules (`min_track_width >= 0.18 mm` or `min_clearance >= 0.18 mm`) or `.kicad_pcb` outer copper stackup (`>= 0.065 mm` / 2oz) combine with fine-pitch (`<= 0.55 mm` pitch) multi-pin QFN/LQFP/TSSOP footprints where `pad_gap_mm < min_track_width + 2 * min_clearance`, emits `FINE_PITCH_HEAVY_COPPER_ESCAPE_RISK` warning naming the RefDes, pitch, pad gap, required pass-through width, and via row pitch (`via_dia + clearance`).

The result contains `status`, `tool_sha256`, `findings`, `pcb`, `copper_layers`, `board_mm`, `populated_counts`, `design_rules_detected`, `vippo_center_hits_count`, `vippo_edge_encroachment_count`, `vippo_hits_count`, `violation_count`, `warning_count`, `violations` and `warnings`. `--out report.json` mirrors stdout.

## silk_placer.py

`--pcb board.kicad_pcb` reads the board directly. Audit output contains `status`, `tool_sha256`, `findings`, `pcb`, `silk_items_checked`, `violation_count`, `warning_count`, `violations` and `warnings`. Use `--out audit.json` to save it.

With `--apply`, `--out placed.kicad_pcb` selects the destination board and `--report-out report.json` saves the JSON. Apply output contains `status`, `tool_sha256`, `findings`, `output_pcb`, `committed`, `rolled_back`, `moved_count`, `unplaceable` and `post_place_audit`.

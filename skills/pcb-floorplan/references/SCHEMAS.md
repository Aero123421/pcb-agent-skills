# Floorplan gate inputs and reports

## Minute-1 pre-placement workflow

Run from the repository root with an enclosure registered to the board datum and an intent in the same KiCad XY frame. Coordinates and lengths are in millimetres.

```sh
mcad-python skills/pcb-floorplan/scripts/mcad_fit_gate.py --enclosure-step enc.step --board-bounds-mm 0,0,65,45 --export-height-keepouts keepouts.json --out mcad-report.json
pcb-python skills/pcb-floorplan/scripts/unsat_check.py --input intent.json --height-keepouts keepouts.json --out placement-report.json
```

Each CLI prints one JSON report with `tool_sha256` (the SHA-256 of the script bytes). The three spec readers also accept `--example-spec` to print an input document. Exit 0 means the requested check passed, 3 means a design constraint failed, and 4 means validation was incomplete. Missing OCCT or OR-Tools returns 1.

## mcad_fit_gate.py

`--spec mcad_spec.json` is optional. The empty object uses the same defaults as this example.

```json
{"board_thickness_mm":1.6,"min_clearance_mm":0.5}
```

The enclosure-only report contains `status`, `exit_code`, `mode` (`enclosure_height_keepouts_only`), `enclosure_step`, `enclosure_parts_count`, `height_keepouts` and `tool_sha256`. The summary under `height_keepouts` contains `exported_path`, `regions_count` and `unsat_rects_count`.

The separate export uses `schema: mcad_height_keepouts.v1` and `xy_frame: kicad_board_mm`. Its keys include `top_z_mm`, `bottom_z_mm`, `clearance_mm`, `total_tolerance_mm`, `xy_inflation_mm`, `height_keepout_regions`, `keepouts` and `unsat_keepout_rects` (the same rectangles). Enclosure-only export also records `board_bounds_mm` (null or [xmin, ymin, xmax, ymax]) and `curve_deflection_mm`. Each region has `id`, `side` (`Top` or `Bot`), `max_height_mm`, `forbids_height_gt_mm`, `z_slab_mm`, `xy_inflation_mm`, `bbox_mm`, `area_mm2`, `polygon_mm` (open exterior ring) and `holes_mm` (open interior rings). Each point is [X, Y].

Top headroom is the lowest obstacle Z minus the top datum. Bottom headroom is the bottom datum minus the highest obstacle Z. Both subtract clearance and the tolerance stack. Straight-edged planar footprints retain their boundaries, including holes. Curves use a 0.05 mm deflection guard. A slope uses its closest Z in each slab. Axis-aligned rectangles exactly cover orthogonal regions and conservatively cover oblique boundaries.

Full fit takes `--board-step` and `--enclosure-step`. Its report includes `status`, `exit_code`, `tool_sha256`, `board_step`, `enclosure_step`, `min_clearance_mm`, `tolerances_mm`, `registration_det_r`, `board_occurrences_count`, `board_unique_refs_count`, `board_refs`, `enclosure_parts_count`, `model_coverage`, `pairs_tested_exact`, `envelopes_audited`, `min_distance_mm`, `min_margin_mm`, `closest_pair`, `height_keepouts`, `incomplete_reasons_count`, `incomplete_reasons`, `violation_count` and `violations`. An incomplete audit may include `code` or `error`.

## unsat_check.py

`--input intent.json` takes a board and at least one component.

```json
{"board":{"width_mm":65,"height_mm":45},"components":[{"ref":"U1","width_mm":4,"depth_mm":3,"height_mm":1.2,"layer":"F.Cu"}]}
```

`width_mm` and `depth_mm` describe the footprint in its unrotated XY frame. Legacy components without `depth_mm` use `height_mm` as footprint Y. With `--height-keepouts`, a supplied `height_mm` also gives mounted Z height. Supply `depth_mm` when Y and Z differ. Omitting mounted height skips that component's height check. `layer` defaults to `F.Cu`. The `side` alias accepts `F.Cu`, `B.Cu`, `top` or `bottom`. Fixed centres use `fixed: true`, `x_mm` and `y_mm`. A board with a translated origin uses `origin_x_mm` and `origin_y_mm`.

A top-side rib needs the following rectangle fields.

```json
{"keepouts":[{"id":"rib","layers":["F.Cu"],"x_min_mm":10,"y_min_mm":5,"width_mm":4,"height_mm":20,"max_height_mm":2.5}]}
```

The export also supplies `region_id`, `side`, `x`, `y`, `w`, `h`, `x0`, `y0`, `x1` and `y1`. Only a component strictly taller than the limit on its mounting side must clear the rectangle. Ordinary intent `keepouts` remain unconditional.

Solver reports include `status`, `solver`, `tool_sha256`, `grid_mm_used` and `grid_refinement_attempts` (ordered objects containing `grid_mm` and `status`). Solved models include `grid_mm`, `wall_time_s` and `density`. SAT supplies `placements` and `poses`. Geometric UNSAT supplies `sufficient_conflict_core` and `conflict_core`. Optional gates add `cutline_capacity` or `escape_ring_capacity`. Pose export and PCB apply add `exported_poses_path` and `pcb_apply`. Input failures can return just a status, error and hash.

Geometric UNSAT retries at 0.05 and 0.02 mm after the default 0.1 mm grid. An explicit `--grid-mm` locks the grid unless `--auto-refine-grid` or `--min-grid-mm` enables retries. `--no-auto-refine-grid` disables retries. `--timeout` is the feasibility time budget per attempt.

## thermal_green2d.py

`--input thermal_spec.json` requires positive board dimensions and at least one source. Total source power must be positive.

```json
{"board":{"width_mm":65,"height_mm":45},"sources":[{"x_mm":10,"y_mm":10,"power_w":0.1}]}
```

The result contains `status`, `tool_sha256`, `findings`, `model_scope`, `k0_backend`, `warnings`, `board_model`, `peak_temp_c`, `components` and `top_hotspots`. `--out report.json` mirrors stdout. Findings in thermal, DFM and silk reports are objects with `code`, `severity` (`error` or `warning`) and `message`. Validation errors also carry `error`.

## placement_dfm_gate.py

`--pcb board.kicad_pcb` reads the board directly. Optional `--parts-lock parts.lock.json` classifies parts by reference.

```json
{"parts":[{"ref":"C1","dielectric":"X7R"}]}
```

The result contains `status`, `tool_sha256`, `findings`, `pcb`, `copper_layers`, `board_mm`, `populated_counts`, `vippo_center_hits_count`, `vippo_edge_encroachment_count`, `vippo_hits_count`, `violation_count`, `warning_count`, `violations` and `warnings`. `--out report.json` mirrors stdout.

## silk_placer.py

`--pcb board.kicad_pcb` reads the board directly. Audit output contains `status`, `tool_sha256`, `findings`, `pcb`, `silk_items_checked`, `violation_count`, `warning_count`, `violations` and `warnings`. Use `--out audit.json` to save it.

With `--apply`, `--out placed.kicad_pcb` selects the destination board and `--report-out report.json` saves the JSON. Apply output contains `status`, `tool_sha256`, `findings`, `output_pcb`, `committed`, `rolled_back`, `moved_count`, `unplaceable` and `post_place_audit`.

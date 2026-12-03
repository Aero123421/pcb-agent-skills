# Canonical v7.0.0 Schemas & Report Contracts (`references/SCHEMAS.md`)

All `pcbx` gates share one unified Design IR, one boundary-condition intent file, one single-source-of-truth defaults table, one report envelope, and one append-only provenance ledger. Run `<script> --example-spec` for any standalone legacy gate template and always remove `"_example_template": true` before execution (unmodified templates exit `4` with `EXAMPLE_SPEC_UNMODIFIED`).

---

## 1. Unified Design IR (`verify/design.ir.json`)

Generated deterministically by `pcbx ir build --project-dir .` (`core/pcbkit/design_ir.py`, pure stdlib MIT). Eliminates duplicate self-declarations by deriving power paths, series bridges, differential chains, analog blocks, isolation straddlers, and total per-rail capacitance directly from `.kicad_sch`, `.kicad_pcb`, `.kicad_pro`, `.kicad_dru`, and `parts.lock.json`.

- **Path-independent digest:** `project_dir` is excluded from the canonical `hashes.ir` digest so copying or bind-mounting a workspace read-only at a different host path never triggers false-positive `IR_TAMPER_OR_STALE`.
- **Defaults & netlist binding:** `hashes` records `defaults_sha256` (`core/pcbkit/defaults.v7.json`) and `netlist_xml_sha256` (exported KiCad XML netlist, when present) alongside CAD source hashes.

```json
{
  "schema": "pcb.design_ir.v1",
  "schema_version": "7.0",
  "hashes": {
    "ir": "0000000000000000000000000000000000000000000000000000000000000000",
    "pcb": "1111111111111111111111111111111111111111111111111111111111111111",
    "sch": "2222222222222222222222222222222222222222222222222222222222222222",
    "pro": "3333333333333333333333333333333333333333333333333333333333333333",
    "dru": "4444444444444444444444444444444444444444444444444444444444444444",
    "lock": "5555555555555555555555555555555555555555555555555555555555555555",
    "enclosure_step": null,
    "defaults_sha256": "6666666666666666666666666666666666666666666666666666666666666666",
    "netlist_xml_sha256": "7777777777777777777777777777777777777777777777777777777777777777",
    "tool": "8888888888888888888888888888888888888888888888888888888888888888"
  },
  "board": {
    "outline_bbox_mm": {"min_x": 0.0, "min_y": 0.0, "max_x": 65.0, "max_y": 45.0, "width_mm": 65.0, "height_mm": 45.0},
    "thickness_mm": 1.6,
    "copper_layers": ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"],
    "stackup": [
      {"name": "F.Cu", "type": "copper", "thickness_mm": 0.035},
      {"name": "In1.Cu", "type": "copper", "thickness_mm": 0.035}
    ]
  },
  "components": [
    {
      "ref": "U1",
      "value": "LDO_3V3",
      "footprint": "Package_TO_SOT_SMD:SOT-23-5",
      "mpn": "GEN-LDO-3V3",
      "lib_id": "Regulator_Linear:Generic_LDO",
      "dnp": false,
      "category": "regulator",
      "pose": {"x_mm": 22.0, "y_mm": 18.0, "rot_deg": 0.0, "side": "F.Cu", "locked": false},
      "courtyard_asym_mm": {"0": [-1.8, -1.6, 1.8, 1.6]},
      "pads": [{"num": "1", "net": "VIN", "x_mm": 20.7, "y_mm": 17.05}],
      "model3d": []
    }
  ],
  "nets": [
    {
      "id": 1,
      "name": "3V3",
      "role": "power",
      "pins": [{"ref": "U1", "pin": "5"}, {"ref": "C1", "pin": "1"}],
      "total_cap_uf": 10.1
    }
  ],
  "derived": {
    "power_path_nets": ["VIN", "3V3", "GND"],
    "series_bridges": [{"ref": "R_SHUNT1", "category": "shunt", "value": "20mR", "resistance_ohm": 0.02, "nets": ["VIN", "VIN_SENSE"]}],
    "diff_chains": [{"prefix": "USB", "net_p": "USB_DP", "net_n": "USB_DN", "order": [{"ref": "J1"}, {"ref": "D1"}, {"ref": "R1"}, {"ref": "U2"}]}],
    "analog_blocks": [{"refs": ["U3"], "categories": ["opamp"], "nets": ["AIN_P", "AIN_N"]}],
    "barrier_straddlers": [{"ref": "U_ISO1", "domains": ["primary", "secondary"]}],
    "plane_layers": ["In1.Cu"]
  }
}
```

---

## 2. Single Design Intent (`design.intent.json`)

Created by `pcbx intent init --project-dir .` (refuses overwriting an existing file unless `--force` is passed) and validated by `pcbx intent check --project-dir . --strict` (`core/pcbkit/intent.py`). Consolidates all non-CAD-derivable engineering boundary conditions into **7 required sections** (`power`, `interfaces`, `analog`, `thermal`, `mechanical`, `fab`, `safety`).

### Strict Validation Rules (`--strict` and Release Audit)
- **`INTENT_TODO_REMAINING` (`exit 4`)**: Flags any remaining `"_todo"` keys.
- **Strict non-null & finite boundary checks (`exit 4`)**: Deleting `"_todo"` keys without filling values cannot bypass `--strict`. All required boundary conditions must be finite non-null numbers (booleans, strings, `NaN`, `Inf`, and `null` are rejected):
  - `power.rails[*].nominal_v` and `power.rails[*].peak_current_a`
  - `thermal.ambient_max_c` and `thermal.heat_sources[*].power_w`
  - `safety.max_working_voltage_v` and `safety.isolation_barriers[*].required_withstand_vrms`
- **Interface presets (`analog_balanced`)**: Balanced low-frequency analog, audio, and Kelvin differential pairs use `"preset": "analog_balanced"` (relaxed skew/coupling vs high-speed `usb2_hs`, `usb2_fs`, `can_fd`, `rs485`, `ethernet_100`, `pcie_gen1`, `default_hs`) so low-frequency balanced nets are never forced into `0.50 mm` high-speed skew budgets.
- **IR & anti-tamper checks**: Flags IR net/ref/layer drift (`INTENT_IR_MISMATCH`, `exit 3`) and out-of-bounds threshold relaxations against `defaults.v7.json` (`SPEC_THRESHOLD_RELAXED`, `exit 5`).

```json
{
  "schema": "pcb.design_intent.v7",
  "schema_version": "7.0",
  "source_ir_sha256": "0000000000000000000000000000000000000000000000000000000000000000",
  "source_pcb_sha256": "1111111111111111111111111111111111111111111111111111111111111111",
  "source_sch_sha256": "2222222222222222222222222222222222222222222222222222222222222222",
  "power": {
    "rails": [
      {
        "net": "3V3",
        "nominal_v": 3.3,
        "peak_current_a": 0.8,
        "max_drop_mv": 50.0,
        "max_via_current_a": 1.0,
        "total_cap_uf": 10.1,
        "connected_refs": ["C1", "U1"],
        "is_power_path": true
      }
    ],
    "series_bridges": [
      {"ref": "R_SHUNT1", "category": "shunt", "value": "20mR", "resistance_ohm": 0.02, "nets": ["VIN", "VIN_SENSE"]}
    ],
    "isolation_boundaries": [
      {"name": "primary_isolation_barrier", "domains": ["primary", "secondary"], "refs": ["U_ISO1"], "required_vrms": 2500.0}
    ],
    "dc_ir": {"max_drop_mv": 50.0, "max_via_current_a": 1.0, "series_bridge_min_vias": 2},
    "pdn": {"f_start_hz": 100.0, "f_stop_hz": 100000000.0, "default_ripple_pct": 5.0, "default_step_load_fraction": 0.5}
  },
  "interfaces": {
    "diff_pairs": [
      {
        "prefix": "USB",
        "net_p": "USB_DP",
        "net_n": "USB_DN",
        "preset": "usb2_fs",
        "max_skew_mm": 1.5,
        "min_coupled_fraction": 0.8,
        "chain_refs": ["J1", "D1", "R1", "U2"]
      },
      {
        "prefix": "AIN",
        "net_p": "AIN_P",
        "net_n": "AIN_N",
        "preset": "analog_balanced",
        "max_skew_mm": 5.0,
        "min_coupled_fraction": 0.5,
        "chain_refs": ["J2", "R2", "U3"]
      }
    ],
    "clocks": ["CLK_25M"],
    "crystals": ["XTAL_IN", "XTAL_OUT"],
    "switch_nodes": ["SW1"],
    "emc_si": {
      "max_skew_mm_by_preset": {
        "usb2_hs": 0.25,
        "default_hs": 0.5,
        "usb2_fs": 1.5,
        "can_fd": 1.5,
        "rs485": 1.5,
        "analog_balanced": 5.0
      },
      "min_coupled_fraction": 0.8,
      "max_gap_inflation_ratio": 1.5,
      "max_void_mm": 0.5,
      "launch_pad_exclusion_mm": 0.75,
      "max_detour_ratio": 1.5,
      "stitch_via_max_dist_mm": 2.5,
      "max_sw_len_mm": 15.0,
      "max_xtal_len_mm": 15.0,
      "clock_min_spacing_w": 3.0
    }
  },
  "analog": {
    "blocks": [{"refs": ["U3"], "categories": ["opamp"], "nets": ["AIN_P", "AIN_N"]}],
    "analog_nets": ["AIN_P", "AIN_N"],
    "spice_specs": ["sim/amp_stage.sim.json"]
  },
  "thermal": {
    "ambient_max_c": 40.0,
    "enclosure_model": "sealed_enclosure",
    "h_top": 9.5,
    "h_bot": 7.0,
    "max_board_temp_c": 85.0,
    "t_j_max_c": 105.0,
    "forced_air_evidence": null,
    "heat_sources": [
      {"ref": "U1", "value": "LDO_3V3", "category": "regulator", "x_mm": 22.0, "y_mm": 18.0, "power_w": 0.65}
    ]
  },
  "mechanical": {
    "board_bbox_mm": {"min_x": 0.0, "min_y": 0.0, "max_x": 65.0, "max_y": 45.0, "width_mm": 65.0, "height_mm": 45.0},
    "board_thickness_mm": 1.6,
    "enclosure_step": "mcad/enclosure.step",
    "connectors": [
      {"ref": "J1", "value": "USB_C", "footprint": "Connector_USB:USB_C_Receptacle", "x_mm": 0.0, "y_mm": 22.5, "rot_deg": 0.0, "side": "F", "has_3d_model": true}
    ],
    "clearances": {"min_clearance_mm": 0.5, "anchor_axial_tol_mm": 0.25, "anchor_lateral_tol_mm": 0.5}
  },
  "fab": {
    "layers": 4,
    "copper_layers": ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"],
    "copper_oz": 1.0,
    "thickness_mm": 1.6,
    "min_trace_mm": 0.127,
    "min_space_mm": 0.127,
    "min_drill_mm": 0.3,
    "min_annular_ring_mm": 0.13,
    "silk": {"min_height_mm": 1.0, "min_stroke_mm": 0.15, "min_edge_clearance_mm": 0.25, "min_pad_clearance_mm": 0.15, "min_mask_clearance_mm": 0.12},
    "stencil": {"min_area_ratio": 0.66, "min_aspect_ratio": 1.5, "min_web_mm": 0.15, "default_thickness_mm": 0.12}
  },
  "safety": {
    "pollution_degree": 2,
    "material_group": "IIIa",
    "max_working_voltage_v": 48.0,
    "voltage_classes": [],
    "isolation_barriers": [
      {
        "name": "barrier_1",
        "domains": ["primary", "secondary"],
        "refs": ["U_ISO1"],
        "working_voltage_vrms": 250.0,
        "required_withstand_vrms": 2500.0,
        "min_creepage_mm": 4.0,
        "min_clearance_mm": 4.0
      }
    ]
  }
}
```

---

## 3. Unified `pcbx` Report Envelope (`pcb.report.v7`) & Sentinels

Every `pcbx` verb emits a canonical JSON envelope (`core/pcbkit/report.py`) and a single-line `PCBX_RESULT` sentinel to stderr (when stdout is JSON) so `| tail` piping never masks exit state. Recoverable (`exit 3` / `exit 4`) failures emit a `CONTINUE:` directive to stderr only when `continue: true`.

```json
{
  "schema": "pcb.report.v7",
  "schema_version": "7.0",
  "verb": "check-dc-ir",
  "tool": "dc_ir_gate.py",
  "status": "DESIGN_VIOLATION",
  "exit_code": 3,
  "blocking_scope": "block",
  "continue": true,
  "pcb_sha256": "1111111111111111111111111111111111111111111111111111111111111111",
  "sch_sha256": "2222222222222222222222222222222222222222222222222222222222222222",
  "hashes": {
    "ir": "0000000000000000000000000000000000000000000000000000000000000000",
    "pcb": "1111111111111111111111111111111111111111111111111111111111111111",
    "sch": "2222222222222222222222222222222222222222222222222222222222222222",
    "pro": "3333333333333333333333333333333333333333333333333333333333333333",
    "dru": "4444444444444444444444444444444444444444444444444444444444444444",
    "lock": "5555555555555555555555555555555555555555555555555555555555555555",
    "defaults_sha256": "6666666666666666666666666666666666666666666666666666666666666666",
    "netlist_xml_sha256": "7777777777777777777777777777777777777777777777777777777777777777",
    "tool": "8888888888888888888888888888888888888888888888888888888888888888",
    "spec": "9999999999999999999999999999999999999999999999999999999999999999"
  },
  "findings": [
    {
      "code": "SINGLE_VIA_SERIES_BOTTLENECK",
      "severity": "error",
      "scope": "block",
      "refs": ["U2"],
      "nets": ["VBUS"],
      "witness": {"x_mm": 18.4, "y_mm": 12.2, "via_count": 1, "min_required": 2},
      "repair": "Run `pcbx route via-bank --pcb board.kicad_pcb --net VBUS --target-a 4.0 --near U2`."
    }
  ],
  "next_actions": [
    {"priority": 1, "code": "SINGLE_VIA_SERIES_BOTTLENECK", "cmd": "pcbx route via-bank --pcb board.kicad_pcb --net VBUS --target-a 4.0 --near U2"}
  ],
  "relaxations": [],
  "summary": {"total_findings": 1}
}
```

Stderr sentinels:
```text
CONTINUE: pcbx route via-bank --pcb board.kicad_pcb --net VBUS --target-a 4.0 --near U2
PCBX_RESULT verb=check-dc-ir status=DESIGN_VIOLATION exit=3 scope=block report=verify/dc_ir.json
```

---

## 4. Append-Only Provenance & Trial Ledger (`.pcbx/ledger.jsonl` / `verify/trial_ledger.jsonl`)

Every `pcbx` mutation and gate execution appends a SHA-256 hash-chained JSONL entry (`core/pcbkit/ledger.py`), records active spec hashes and thresholds, and archives executed helper scripts into `.pcbx/scripts/<sha256>.py`.

- **`STREAK`**: Raised when 3 consecutive identical `failure_fingerprint` events occur on the same verb (anti-loop guard).
- **`THRESHOLD_FIT_ACROSS_ATTEMPTS`**: Raised when a spec threshold is loosened after a failure while `pcb_sha256` remains unchanged.
- **`PROVENANCE_GAP`**: Raised when the ledger is missing at release or the live `.kicad_pcb` SHA-256 is not accounted for in the verified hash chain.

```json
{
  "seq": 4,
  "prev": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "ts": "2026-12-03T12:00:00Z",
  "verb": "check-dc-ir",
  "script_sha256": "8888888888888888888888888888888888888888888888888888888888888888",
  "args": ["--pcb", "board.kicad_pcb", "--spec", "verify/dc_ir_spec.json"],
  "pre": {"pcb": "1111111111111111111111111111111111111111111111111111111111111111"},
  "post": {"pcb": "1111111111111111111111111111111111111111111111111111111111111111"},
  "exit": 3,
  "failure_fingerprint": "check-dc-ir:rc3",
  "intent_hash": "9999999999999999999999999999999999999999999999999999999999999999",
  "thresholds": {"max_drop_mv": 50.0, "max_via_current_a": 1.0},
  "entry_hash": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
}
```

---

## 5. Single-Source-of-Truth Defaults (`core/pcbkit/defaults.v7.json`) & Hardening Codes

Every gate imports its default engineering thresholds, anti-tamper relaxation bounds, exit-code precedence (`[5, 1, 4, 3, 6, 0]`), and `explain_codes` catalog from `core/pcbkit/defaults.v7.json` (tracked via `defaults_sha256`). Query any finding code interactively with `pcbx explain <CODE> [--json]`.

Key default bounds:
- `dc_ir`: `default_max_drop_mv: 50.0` (cap `150.0`), `default_max_via_current_a: 1.0` (cap `2.0`), `series_bridge_min_vias: 2`
- `interfaces`: `max_skew_mm_by_preset`: `pcie_gen1: 0.15`, `usb2_hs: 0.25`, `default_hs: 0.50`, `ethernet_100: 0.50`, `spi_hs: 1.00`, `usb2_fs: 1.50`, `can_fd: 1.50`, `rs485: 1.50`, `analog_balanced: 5.0` (low-frequency balanced analog/Kelvin pairs)
- `return_path`: `max_void_mm: 0.50` (cap `1.00`), `launch_pad_exclusion_mm: 0.75` (hard cap `2.50`), `stitch_via_max_dist_mm: 2.50`
- `thermal`: `h_top: 9.5` (natural cap `12.0`), `h_bot: 7.0` (natural cap `9.5`), `max_board_temp_c: 85.0`, `max_junction_temp_c: 105.0`
- `silk`: `min_height_mm: 1.0`, `min_stroke_mm: 0.15`, `min_edge_clearance_mm: 0.25`, `min_mask_clearance_mm: 0.12`
- `mcad`: `anchor_axial_tol_mm: 0.25`, `anchor_lateral_tol_mm: 0.50`, `min_clearance_mm: 0.50` (floor `0.20`)
- `stencil`: `min_area_ratio: 0.66`, `min_aspect_ratio: 1.50`, `min_web_mm: 0.15`
- `capacitor_derating`: `error_ratio: 1.50`, `warn_ratio: 2.00`, `lossy_dielectrics: ["Y5V", "Z5U", "Y5U"]`
- `anti_cheat`: `streak_limit: 3`, `threshold_fit_margin_pct: 5.0`

### Key Hardening & Anti-Tamper Finding Codes

| Code | Exit | Trigger |
|---|---:|---|
| `INTENT_TODO_REMAINING` | `4` | Unresolved `"_todo"` marker or `null`/non-finite required boundary field in `design.intent.json` under `--strict`. |
| `CAD_BINDING_MISSING` | `4` / `5` | A CAD-bound physics gate (`dc-ir`, `pdn`, `thermal`, `mcad`, `spice`) or release check ran without required CAD source binding (`--pcb`, `--sch`, `pcb_sha256`, or `netlist_xml_sha256`). |
| `RELAXATION_FLAG_FORBIDDEN_IN_RELEASE` | `5` | Relaxation flags (`--board-only`, `--skip-erc`, `--skip-drc`, etc.) were passed under `--tier release` in `pcbx verify` or `verify.sh`. |
| `ISOLATION_NOT_ENFORCED` | `5` | `host/pcbx-release-audit --isolation uid\|container` detected a writable or auditor-owned workspace entry (or missing `ST_RDONLY` mount in `container` mode). |
| `ATTESTATION_UNSEALED` | `6` | `host/pcbx-release-audit` ran with `--isolation none` (diagnostic only; `sealed: false`, `release_ready: false`). |
| `IR_TAMPER_OR_STALE` | `5` | Rebuilt path-independent Design IR digest disagrees with `verify/design.ir.json`. |
| `CLAIM_NOT_REPRODUCED` | `5` | Workspace PASS claim in `verify/` failed independent host replay or had no matching host replay (`unverified_claims > 0`). |
| `FAB_EXPORT_MISMATCH` | `5` | Timestamp-stripped Gerber/Excellon rebuild or bidirectional KiCad BOM/CPL comparison diverged from workspace CAM outputs. |

---

## 6. Host Release Attestation (`release_attestation.json`)

Emitted exclusively by the external read-only host auditor `host/pcbx-release-audit` (separate UID or `ST_RDONLY` container mount). Workspace agents can never self-seal `release_ready: true`.

- `sealed: false` under `--isolation none` emits `ATTESTATION_UNSEALED` (`exit 6`).
- Writable/owned workspaces under `--isolation uid|container` emit `ISOLATION_NOT_ENFORCED` (`exit 5`).
- Any divergence between workspace-claimed PASS results and independent host replay/CAM regeneration emits `CLAIM_NOT_REPRODUCED` / `FAB_EXPORT_MISMATCH` (`exit 5`).
- Passing `--hmac-key-file <key>` adds `attestation_hmac_sha256` (keyed HMAC-SHA256 over the canonical attestation payload), verifiable via `host/pcbx-release-audit --verify-attestation <att.json> --hmac-key-file <key>`.

```json
{
  "schema": "pcbx.release_attestation.v7",
  "version": "7.0.0",
  "timestamp_utc": "2026-12-03T12:30:00Z",
  "workspace": "/work",
  "isolation_mode": "container",
  "isolation_verified": true,
  "auditor_uid": 1001,
  "workspace_uid": 1000,
  "workspace_writable": false,
  "sealed": true,
  "release_ready": true,
  "status": "PASS",
  "exit_code": 0,
  "blockers": 0,
  "unverified_claims": 0,
  "hashes": {
    "ir": "0000000000000000000000000000000000000000000000000000000000000000",
    "pcb": "1111111111111111111111111111111111111111111111111111111111111111",
    "sch": "2222222222222222222222222222222222222222222222222222222222222222",
    "pro": "3333333333333333333333333333333333333333333333333333333333333333",
    "dru": "4444444444444444444444444444444444444444444444444444444444444444",
    "lock": "5555555555555555555555555555555555555555555555555555555555555555",
    "defaults_sha256": "6666666666666666666666666666666666666666666666666666666666666666",
    "netlist_xml_sha256": "7777777777777777777777777777777777777777777777777777777777777777",
    "tool": "8888888888888888888888888888888888888888888888888888888888888888"
  },
  "replayed_checks": {
    "drc_pcb": {"status": "PASS", "exit_code": 0},
    "erc_sch": {"status": "PASS", "exit_code": 0},
    "parts_lock": {"status": "PASS", "exit_code": 0},
    "intent_check": {"status": "PASS", "exit_code": 0}
  },
  "claims_comparison": [],
  "fab_parity": {"checked": true, "matched": true},
  "provenance": {"ledger": {"status": "OK", "entry_count": 12}, "stale_reports": []},
  "findings": [],
  "attestation_sha256": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
  "attestation_hmac_sha256": "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"
}
```

---

## 7. v7.0 Spec Upgrades (Standalone / Legacy Compatibility Shims)

Standalone per-gate spec files (`specs/` or `sim/`) remain required for CAD-bound physics gates (`dc_ir`, `pdn`, `emc`, `return`, `thermal`, `mcad`, `spice`) and must be bound to live CAD inputs (`--pcb` / `--sch`); unbound invocations emit `CAD_BINDING_MISSING`.

### `parts.lock.json` (v7.0 fields)
```json
{
  "assembly_tier": "economic",
  "board_thickness_mm": 1.6,
  "isolation_barriers": [
    {"name": "HV_BARRIER", "required_withstand_vrms": 2500.0, "straddling_refs": ["U_ISO1"]}
  ],
  "parts": [
    {
      "ref": "U1",
      "mpn": "GEN-LDO-3V3-SOT23",
      "symbol": "Regulator_Linear:Generic_LDO",
      "footprint": "Package_TO_SOT_SMD:SOT-23-5",
      "output_net": "3V3",
      "output_cap_uf_range": [1.0, 22.0],
      "expected_af": {"3": "SPI1_SCK"},
      "isolation_withstand_vrms": null
    },
    {
      "ref": "J1",
      "mpn": "GEN-HDR-2X4",
      "symbol": "Connector_Generic:Conn_02x04_Odd_Even",
      "footprint": "Connector_PinHeader_2.54mm:PinHeader_2x04_P2.54mm_Vertical",
      "pin_length_min_mm": 2.4,
      "standoff_max_mm": 0.2,
      "custom_process_approval": false
    }
  ]
}
```

### `datasheet_facts.json` & Attestation (`--attest`)
```json
{
  "mpn": "GEN-IC-16",
  "pdf_sha256": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
  "png_sha256": "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd",
  "page": 4,
  "extraction_level": "L6_ATTESTED",
  "pin_configuration": [
    {"pin": "1", "name": "VDD", "type": "power_in"},
    {"pin": "2", "name": "GND", "type": "power_in"}
  ]
}
```

### `dc_ir_spec.json` (Multi-Net Commutation & Series Bridges)
```json
{
  "temperature_c": 60.0,
  "default_max_drop_mv": 50.0,
  "default_max_via_current_a": 1.0,
  "series_bridges": [
    {"ref": "R_SHUNT1", "pin_a": "1", "pin_b": "2", "resistance_ohm": 0.010}
  ],
  "commutation_paths": [
    {
      "name": "MAIN_LOAD_LOOP",
      "source": {"ref": "J1", "pin": "1", "net": "VIN"},
      "sink": {"ref": "U2", "pin": "1", "net": "VIN_SENSE"},
      "return_net": "GND",
      "current_a": 3.0,
      "max_drop_mv": 80.0
    }
  ]
}
```

### `spice_spec.json` / `*.sim.json` (CAD-Bound DUT Isomorphism, `--derive-from-sch` & Multi-Unit ICs)
Invoke with `pcbx check spice --input specs/circuit.sim.json --sch Board.kicad_sch --derive-from-sch --strict` (or omit `--derive-from-sch` when providing a schematic-isomorphic `netlist`). When `--derive-from-sch` is run without `dut_refs`, passives are auto-scoped to the connected non-power neighborhood of `ic_models` + `stimulus` + probed measurement nodes.
```json
{
  "name": "balanced_stage_verification",
  "derive_from_sch": true,
  "dut_refs": ["R1", "R2", "R3", "R4", "C1"],
  "testbench_refs": ["Rload_p", "Rload_n"],
  "stimulus": "Vin_p in_p 0 DC 0 AC 1\nRload_p out_p 0 10k\nRload_n out_n 0 10k",
  "ic_models": [
    {
      "type": "opamp",
      "ref": "U10",
      "unit": 1,
      "pins": {"inp": "in_p", "inn": "fb_p", "out": "out_p"},
      "vcc_v": 5.0,
      "vee_v": -5.0,
      "gbw_hz": 53000000
    },
    {
      "type": "opamp",
      "ref": "U10",
      "unit": 2,
      "pins": {"inp": "in_n", "inn": "fb_n", "out": "out_n"},
      "vcc_v": 5.0,
      "vee_v": -5.0,
      "gbw_hz": 53000000
    }
  ],
  "default_tol_pct": 1.0,
  "analysis": {"type": "tran", "step": "2u", "stop": "5m"},
  "monte_carlo": {
    "runs": 24,
    "seed": 42,
    "include_corners": true,
    "params": {}
  },
  "measurements": [
    {"name": "v_diff", "spice_meas": "meas tran v_diff FIND par('v(out_p)-v(out_n)') AT=4m"}
  ],
  "assertions": [
    {"metric": "v_diff", "min": 1.9, "max": 2.1, "yield_min_pct": 100.0}
  ]
}
```
Built-in standalone templates (`"template": {"type": "diff_amp_cmrr" | "fullscale_saturation" | "logic_threshold_margin", ...}`) are also supported.

### `mcad_spec.json` (Counterfactual Offset & Derived Mating Datum)
```json
{
  "min_clearance_mm": 0.50,
  "counterfactual_offset_check": true,
  "access_envelopes": [
    {
      "connector_ref": "J1",
      "preset": "usb_c_overmold",
      "origin_mm": [0.0, 22.5, 3.2],
      "axis": "-X"
    }
  ]
}
```

### `thermal_spec.json` (Multi-Wall Enclosure & PCB Auto-Extract)
```json
{
  "auto_extract_from_pcb": true,
  "ambient_c": 25.0,
  "max_board_temp_c": 85.0,
  "max_source_temp_c": 105.0,
  "h_top_W_m2K": 9.5,
  "h_bot_W_m2K": 7.0,
  "enclosure_walls": [
    {"name": "top", "area_m2": 0.003, "h_ext_w_m2k": 8.0, "wall_thickness_m": 0.002, "wall_k_w_mk": 0.2},
    {"name": "bottom", "area_m2": 0.003, "h_ext_w_m2k": 6.0, "wall_thickness_m": 0.002, "wall_k_w_mk": 0.2}
  ],
  "sources": [
    {"ref": "U1", "power_w": 0.8}
  ]
}
```

### `pdn_spec.json` (IR-Derived BOM Capacitor Table & Shared-Via Dedup)
```json
{
  "auto_extract_caps_from_ir": true,
  "shared_via_dedup": true,
  "f_start_hz": 100.0,
  "f_stop_hz": 100000000.0,
  "rails": [
    {"net": "3V3", "v_nom": 3.3, "i_max_a": 1.0, "ripple_pct": 5.0, "step_load_fraction": 0.5}
  ]
}
```

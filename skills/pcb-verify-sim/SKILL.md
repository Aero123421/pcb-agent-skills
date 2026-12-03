---
name: pcb-verify-sim
description: "Verify KiCad 9/10 boards via pcbx: 12-stage parallel cached verification, CAD-bound SPICE/DC-IR/PDN/thermal/eye/fab/stencil gates, BOM/CPL parity, pcbx next/status triage, and host-side release signoff."
---

# PCB Verification, Simulation & Release · v7.0.0

**Anti-abort rule:** Stop ONLY on exit 1 (no fallback), exit 5 (tamper/unsound), exit 6 (needs external/host signoff), or contradictory requirements; exit 3/4 means localized work remains — follow `CONTINUE:` / `next_actions`.

**Contract:** Use `pcbx verify`, `check`, `next`, `status`, `explain <CODE>` (`scripts/*.py`, `verify.sh` remain callable directly). Never read internal script source unless debugging a tool bug. Never relax thresholds or strip silk/exclusions (`THRESHOLD_FIT_ACROSS_ATTEMPTS`, `STREAK`, `PROVENANCE_GAP`).

```sh
pcbx ir build --project-dir . && pcbx intent check --project-dir . --strict
pcbx verify --project-dir . --tier milestone
pcbx next --project-dir . && pcbx status --project-dir . --write
pcbx explain <FINDING_CODE>
```

1. **Intent & 12-stage verify.** Fill `design.intent.json` (7 sections, zero `"_todo"`/nulls). `pcbx verify` runs 12 hash-cached stages against `verify/design.ir.json` and emits `PCBX_RESULT` + `CONTINUE:`. Triage via `pcbx next` and `pcbx status --write`.
   - **Traps:** `SKIPPED` != `PASS` (`--tier release` blocks on skipped mandatory stages). Standalone specs (`specs/` or `sim/`) are still required for physics gates (`dc_ir`, `pdn`, `emc`, `return`, `thermal`, `mcad`, `spice`). `eye`, `stencil`, and `dfm` (`pcbx check eye|stencil|dfm`) run outside the 12 core `verify` stages.
2. **CAD-bound physics:** `spice` (schematic DUT topology, CMRR/sat/threshold, top-5 corners); `dc-ir` (multi-net FEM + via min-cut); `pdn` (IR caps, via dedup, AC/transient); `thermal`/`thermal-3d` (PCB sources, enclosure $\Delta T$, mesh `<5 C`); `eye` (`usb2_fs|usb2_hs|can_fd|rs485`).
3. **CAM & assembly:** `pcbx check` `fab` (Gerber primitives, zones, islands, mask dams, annular rings, medial-axis silk), `stencil` (Area `>=0.66`, Aspect `>=1.5`, web `>=0.15 mm`), `dfm`, and `jlc` (BOM/CPL hashes, side, stock, rotation).
4. **Host release signoff:** Agents run milestone checks in-workspace ONLY — never self-seal. Sealed `release_attestation.json` (`release_ready=true`) runs externally in host/CI via `host/pcbx-release-audit` (separate UID / RO mount); see [HOOKS_AND_CI.md](references/HOOKS_AND_CI.md).

| Exit | Precedence `5 > 1 > 4 > 3 > 6 > 0` |
|---|---|
| `0` | Pass (`release_ready=true` only after host seal) |
| `1` | Tool/runtime missing (`pcbx doctor`) |
| `3` | Design violation — inspect witness & `repair` |
| `4` | Validation incomplete / malformed / stall |
| `5` | Tamper, integrity failure, or unsound override |
| `6` | External/host confirmation required |

Refs: [COMMANDS.md](references/COMMANDS.md), [SCHEMAS.md](references/SCHEMAS.md), [HOOKS_AND_CI.md](references/HOOKS_AND_CI.md).

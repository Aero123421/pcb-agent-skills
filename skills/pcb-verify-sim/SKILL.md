---
name: pcb-verify-sim
description: "Verify KiCad 9/10 boards via pcbx: 12-stage parallel cached verification, CAD-bound SPICE/DC-IR/PDN/thermal/eye/fab/stencil gates, visual signoff pack, pcbx next/status triage, and host-side release signoff."
---

# PCB Verification, Simulation & Release · v7.2.0

**Anti-abort rule:** Stop ONLY on exit 1 (no fallback), exit 5 (tamper/unsound), exit 6 (needs external/host signoff), or contradictory requirements; exit 3/4 means localized work remains — follow `CONTINUE:` / `next_actions`.

**Contract:** Use `pcbx verify`, `check`, `inspect`, `next`, `status`, `help <verb> --card`, `explain <CODE>`. **NEVER modify installed `pcbx`/skill code (`TOOLCHAIN_MODIFIED`, exit 5), copy `/tmp` JSONs into `verify/`, relax thresholds, or strip silk (`THRESHOLD_FIT_ACROSS_ATTEMPTS`, `STREAK`, `PROVENANCE_GAP`).** Put drafts in `verify/scratch/`.

```sh
pcbx ir build --project-dir . && pcbx intent check --project-dir . --strict
pcbx verify --project-dir . --tier milestone
pcbx inspect --project-dir . --out-dir verify/visual_pack
pcbx next --project-dir . && pcbx status --project-dir . --write
pcbx help check --card && pcbx explain <FINDING_CODE>
```

1. **Intent & 12-stage verify.** Fill `design.intent.json` (7 sections, zero `"_todo"`/nulls). `pcbx verify` runs 12 hash-cached stages vs `verify/design.ir.json`, emitting `PCBX_RESULT` + `CONTINUE:`. Triage via `pcbx next` / `pcbx status --write`.
   - **Traps:** `SKIPPED` != `PASS` (`--tier release` blocks skips). Physics gates need specs in `specs/`/`sim/`. Run `sch-visual`, `copper`, `eye`, `stencil`, `dfm` via `pcbx check`.
2. **Physics & CAM:** `spice` (schematic DUT, corners, `--compat psa` for PSpice models); `dc-ir` (FEM + min-cut); `pdn`; `thermal`/`thermal-3d` ($\Delta T$); `eye`; `fab` (Gerbers, zones, islands, medial-axis silk); `stencil` (`Area>=0.66`, `Aspect>=1.5`, `web>=0.15 mm`); `jlc` (BOM/CPL).
3. **Senior-EE Visual Signoff (Mandatory).** Never finish from JSON alone or shrunken montages! Run `pcbx inspect`, open every individual full-resolution PNG (`schematic`, `layer_*_Cu`, `ratsnest_overlay`, `render_top`/`bottom`, crops), audit [VISUAL_SIGNOFF.md](references/VISUAL_SIGNOFF.md), and **write `verify/VISUAL_SIGNOFF.md`** referencing `pcb_sha256` and per-view findings.
4. **Host signoff:** Run milestone checks in-workspace only — never self-seal. External `host/pcbx-release-audit` (separate UID / RO mount) seals `release_attestation.json` (`release_ready=true`); see [HOOKS_AND_CI.md](references/HOOKS_AND_CI.md).

**Exits (`5 > 1 > 4 > 3 > 6 > 0`):** `0` Pass (`release_ready=true` after host seal) · `1` Tool missing (`pcbx doctor`) · `3` Design violation · `4` Incomplete/stall · `5` Tamper/unsound · `6` External confirmation.

Refs: [COMMANDS.md](references/COMMANDS.md), [SCHEMAS.md](references/SCHEMAS.md), [VISUAL_SIGNOFF.md](references/VISUAL_SIGNOFF.md), [HOOKS_AND_CI.md](references/HOOKS_AND_CI.md).

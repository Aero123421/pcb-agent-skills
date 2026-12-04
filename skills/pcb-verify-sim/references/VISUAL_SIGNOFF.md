# Senior-EE Final Visual Signoff Checklist (`v7.2.0`)

Passing `ERC=0`, `DRC=0`, and `opens=0` is **necessary, never sufficient**. Before declaring a board milestone-ready or handing it to human review, run:

```sh
pcbx inspect --project-dir . --out-dir verify/visual_pack
```

Then **open and visually inspect EVERY individual native full-resolution PNG** (`schematic.png`, `layer_F_Cu.png`, `layer_In1_Cu.png`, `layer_In2_Cu.png`, `layer_B_Cu.png`, `ratsnest_overlay.png`, `render_top.png`, `render_bottom.png`, `crops/connectors_grid.png`, `crops/worst_silk_grid.png`) — **NEVER rely on downscaled/shrunken composite montages as visual signoff** (small silk/trace/pad defects disappear in thumbnail grids). Fix any defect in CAD, re-run `pcbx verify`, regenerate the pack, and **write `verify/VISUAL_SIGNOFF.md`** citing the exact `pcb_sha256` and concrete per-view observations before concluding.

---

## 1. Schematic "Printed-Paper Test" (`schematic.png` + `pcbx check sch-visual`)

- **Trace the main loop with your eyes:** Can a reviewer follow the primary power switching path, gate-drive return, or analog front-end signal chain from input connector to output/ADC using **continuous local wires** — without Ctrl+F searching net labels?
  - Reject "label-soup" grids where every component sits isolated with 1 short stub per pin (`wire_count ≈ label_count`). Keep direct intra-block wiring `>= 65%` and reserve net labels for inter-block buses.
- **Power & ground symbols:** Use standard `power:*` symbols (`GND`, `+3V3`, `+5V`, etc.), never plain text labels alone.
- **Hierarchy integrity:** If multi-sheet, the root sheet must display a meaningful block diagram with real wired hierarchical sheet pins — never empty pinless rectangles.
- **Zero glyph collisions:** Zoom in on dense ICs, horizontal resistors, USB/CAN connectors, and section headings. Confirm zero RefDes/Value overlaps, zero notes crossing wires, and populated `Title` / `Rev` / `Date` on a right-sized sheet (avoid 75%-blank `A0` canvases).

---

## 2. 3D Mechanical & Connector Common Sense (`render_top.png`, `render_bottom.png`, `crops/connectors_grid.png`)

- **Outward mating mouths:** Inspect every screw terminal, JST, Molex, USB, RJ45, and right-angle header in 3D. Verify that the **wire/plug opening faces outward toward the nearest board edge** — never 180° inward toward interior parts!
- **Physical wire & tool access:** Confirm at least `4 mm` of clear space in front of every wire-entry mouth (no diode, capacitor, or tall inductor blocking wire insertion or screwdriver access).
- **Enclosure wall & stepped-ceiling clearance:** Confirm no right-angle header pins or USB shells protrude unexpectedly through enclosure walls, and tall bulk caps/inductors sit strictly inside high-ceiling zones.
- **3D model completeness:** Confirm **zero bare-pad footprints** (missing USB-C, shunt, fuse, or IC 3D models) and replace generic gray placeholder slabs with real vendor STEP/WRL packages whenever available.
- **Assembly-side discipline:** Avoid double-sided reflow for a handful of low-value passives (`<= 15` parts on `B.Cu`), and avoid putting heavy power packages (power MOSFETs, SMC diodes, 2512 shunts) on the underside when top area permits single-sided assembly.

---

## 3. Silkscreen Meaning, Polarity & Association (`render_top.png`, `render_bottom.png`, `crops/worst_silk_grid.png`)

- **Semantic title & legend sanity:** Read every large board title and port label out loud against the actual BOM and schematic!
  - Does the board title accurately match the hardware (e.g., never leave a legacy protocol name printed on a board that lacks that connector/PHY)?
  - Is every functional header legend (`SWD`, `SPI`, `USB`, `CAN1..N`, `RS485`, `U/V/W`) sitting **directly next to its true connector** — never swapped onto a neighbor or marooned in empty space?
  - Are **`+` / `−` polarity marks**, voltage ratings, and field-wiring pinouts (or a clean bottom-side pinout table) clearly legible on every power and external I/O terminal?
- **Same-side silkscreen discipline (`0` flipped `F.Cu` RefDes):** Verify on `render_top.png` and `render_bottom.png` that **0 `F.Cu` component RefDes are flipped onto `B.SilkS`** (`SILK_OPPOSITE_MOUNT_SIDE`, max 5% explicit waiver only when physically unplaceable). A technician probing the top side must never have to flip the board over to read top-side component designators.
- **Tight RefDes association (no "graveyard rows"):** Check `crops/worst_silk_grid.png` and `refdes_distance_summary`:
  - Passives stay within `<= 2.5 mm` of their part; ICs/connectors within `<= 4.0 mm` (plus body margin). Never park orphaned RefDes rows along a distant board edge.
  - **Zero cross-moat jumps:** Every RefDes must sit on the **same galvanic isolation domain** as its parent footprint.
  - **Zero 3D overhang occlusion:** Verify no RefDes (`J1`, `J3`, bulk caps) is half-buried underneath a 3D connector housing or collided with pads/board edges or functional `gr_text` (`Q1` × `USB`).
  - **Monotonic neighbor order:** Adjacent connectors along an edge must keep their RefDes in the exact same spatial order (never swap `J1` and `J2` vertically/horizontally).

---

## 4. Per-Layer Copper, Power & Isolation (`layer_*_Cu.png` + `ratsnest_overlay.png` + `pcbx check copper`)

- **Zero visible opens:** Inspect `ratsnest_overlay.png`. Any bright magenta ratsnest line means routing is incomplete — **never export production Gerbers or treat a render as finished while `opens > 0`**.
- **Real heavy-copper power paths:** On any net carrying `>= 3 A`, verify on `layer_F_Cu.png` / `layer_B_Cu.png` that current flows through **wide, single-piece IPC-2152 copper polygons + parallel off-pad via banks** — never skinny signal-width traces or fragmented multi-island zones.
- **No signal traces under power inductors:** Verify outer-layer non-power traces do not cross directly beneath switching inductors (`L*`).
- **Unbroken isolation barriers & mounting-hole clearance:** Check every corner of an isolation moat across ALL copper layers:
  - No primary diode/pad pinching within `< 2.5 mm` (or required creepage) of isolated-side copper.
  - No mounting hole (`H*`) intruding into the isolation barrier (reserve `creepage + hardware washer radius`, e.g., `>= 3.5 mm` for M3 standoffs).
- **Analog return & pair symmetry:** Verify precision analog front-ends do not sit over heavily voided (`> 30%` empty) ground regions, and Kelvin/differential sense pairs match in path symmetry and via count.

---

## 5. Claim-vs-Pixel Honesty Check (`verify/VISUAL_SIGNOFF.md`, `STATUS.md` & Summaries)

- **Mandatory `verify/VISUAL_SIGNOFF.md` signoff record:** After inspecting every individual full-resolution PNG, write `verify/VISUAL_SIGNOFF.md` containing:
  - The exact audited `pcb_sha256` (matching `verify/verify_summary.json` and the current `.kicad_pcb`),
  - Concrete per-view observations for `schematic.png`, each `layer_*_Cu.png`, `ratsnest_overlay.png`, `render_top.png`, `render_bottom.png`, `crops/connectors_grid.png`, and `crops/worst_silk_grid.png`,
  - Explicit confirmation of `0` flipped `F.Cu` RefDes on `B.SilkS` (or documented <=5% waivers), outward connector mouths, 3D model coverage, and `opens=0`.
- Cross-check every number and descriptive claim in `STATUS.md` or user-facing summaries against BOTH the machine JSON (`drc.json`, `verify_summary.json`, `mcad.json`, `thermal.json`, `emc.json`) AND what is literally visible in the renders:
  - State exact **ERC / DRC errors / DRC warnings / opens** uniformly — never omit warnings or opens on weaker runs.
  - State the exact **isolated vs. common-ground channel breakdown**, real **current/thermal derating**, and actual **MCAD/release status** (`release_ready=false` until externally host-sealed via `host/pcbx-release-audit`).

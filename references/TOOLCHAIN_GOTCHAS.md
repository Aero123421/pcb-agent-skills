# Toolchain & KiCad 9/10 Gotchas (`references/TOOLCHAIN_GOTCHAS.md`)

Lessons distilled from real-board stress tests and multi-model execution forensics for `pcb-agent-skills v7.2.0`.

---

## 1. KiCad 9 & 10 Format and Compatibility

- **KiCad 10 satisfies KiCad 9 prompts (`satisfies_kicad_9_prompts: true`)**: Do not downgrade or fail closed when a prompt asks for KiCad 9 and `pcbx doctor` reports KiCad 10.x.
- **KiCad 10 `(at x y unlocked)` footprint text**: KiCad 10 emits `(at x y angle unlocked)` or `(at x y unlocked)` inside `(property "Reference" ...)` and `(fp_text ...)`. `pcbx silk place` and `core/pcbkit/sexpr.py` preserve the `unlocked` token cleanly; naive regex parsers that assume numeric-only `(at x y [rot])` break on KiCad 10 files.
- **KiCad 10 `net_count` & 1-arg vs 2-arg `(net ...)`**: KiCad 10 pads may write `(net "VDD")` (1-arg) or `(net 1 "VDD")` (2-arg), and footprint pads without a 4th `(at x y)` angle token default to board-absolute `0.0°` (NOT footprint rotation).
- **Root `#`-comments in `.kicad_pcb` S-expressions**: Inserting text at byte 0 or before the `(kicad_pcb ...)` root breaks parsers if `#` comments precede root tokens; always insert/edit via `core/pcbkit/sexpr.py` or `pcbx edit` (`adapters/kicad_edit_safe.py`).
- **`(footprints allowed)` copper keepouts vs component courtyards**: A `(zone (keepout (tracks not_allowed) (vias not_allowed) (copperpour not_allowed) (footprints allowed)))` blocks copper/vias while still allowing component bodies/courtyards above it (e.g., under magnetics or antennas). Do not conflate copper-only keepouts with placement courtyards.
- **Fine-pitch USB-C NPTH hole-to-pad clearance**: Never shift or shrink contact pads on a fine-pitch connector footprint (e.g. USB-C receptacle) to clear `hole_clearance` DRC against its own plastic locator NPTH pins — shifting pads breaks soldering and mechanical mating. Instead, add a narrowly scoped `.kicad_dru` custom rule (scoped to the connector footprint/NPTH pins and citing the connector mechanical drawing) **before routing**.

---

## 2. Transactions, Locks & Provenance Safety

- **Persistent `.pcbx-tx.lock` (NEVER unlink)**: `core/pcbkit/transaction.py` holds `fcntl.flock` on `<project_dir>/.pcbx-tx.lock` across final SHA-256 verification and atomic `os.replace`. Deleting `.pcbx-tx.lock` while another process holds the inode breaks mutual exclusion.
- **Single-instance router lock (`.pcb-route.lock`)**: `pcbx route` acquires a non-blocking `flock` and fails fast (`exit 4 ROUTE_ALREADY_RUNNING`) if a concurrent routing pass is already active. Never spawn parallel routers on the same PCB.
- **Never `rm` superseded project files**: Use `pcbx archive <paths...> --reason "..."` to move obsolete files safely into `tools/archive/<UTC_TS>/` while preserving the `.pcbx/ledger.jsonl` hash chain.
- **Run ad-hoc Python via `pcbx py`**: Automatically archives the script by SHA-256 into `.pcbx/scripts/<sha256>.py`, injects the right venv/env, and logs pre/post PCB hashes to `.pcbx/ledger.jsonl`.

---

## 3. Core Discovery, Shared Library Cache & Zero-Docker Policy

- **3-tier `core/pcbkit` discovery**: `bin/pcbx` resolves `core/pcbkit` in order: (1) `$PCBX_CORE_DIR`, (2) `<repo>/core`, (3) `$XDG_DATA_HOME/pcb-agent-skills/core` (defaults to `$HOME/.local/share/pcb-agent-skills/core`).
- **Shared KiCad library cache (`pcbx lib sync-cache`)**: Install once with `./scripts/install.sh --with-kicad-share` (or `pcbx lib sync-cache`). Query official symbols via `pcbx lib variants <MPN>`, `show-symbol`, and `diff-symbol` in milliseconds from SQLite.
- **Never launch Docker/containers for KiCad or Freerouting**: Live forensics showed repeated ad-hoc `docker run` invocations to inspect `/usr/share/kicad` wasted minutes and risked daemon errors. Use `pcbx lib`, `pcbx doctor`, and native/installed CLI wrappers (`kicad-cli` / `kicad10-cli`, `tracemaker`, `kce`).
- **Never edit global harness config**: Never modify `$HOME/.claude/settings.json` or `$HOME/.codex/config.toml`.

---

## 4. Pure-MIT Boundary & SWIG `SIGSEGV` Isolation

- **Pure-MIT `core/pcbkit` boundary**: Everything under `core/pcbkit/` uses **Python stdlib only** — zero GPL/LGPL imports (`pcbnew`, `shapely`/GEOS, `OCP`/OCCT, `poppler`). All GPL/LGPL toolkits live strictly behind worker CLI process boundaries.
- **KiCad 10 SWIG `SIGSEGV` hazard (`adapters/kicad_edit_safe.py`)**: **Never call `BOARD.Remove()` or load two `BOARD` instances in the same Python process** — KiCad 10 SWIG ownership/destructor bugs trigger immediate C++ `SIGSEGV` crashes and can silently corrupt `.kicad_pro`. Always perform PCB mutations and netlist updates via `pcbx edit` / `pcbx board sync` (which run inside isolated workers with atomic reload verification).
- **KiCad 10 SWIG API notes** (when writing isolated `adapters/` workers):
  - `FP_3DMODEL` and `LT_POWER` replace legacy `EDA_3D_MODEL` and `LT_PLANE`.
  - Materialize `list(board.GetTracks())` before indexing or deleting.
  - `BOARD_STACKUP` is absent in SWIG; use `board.GetDesignSettings().SetBoardThickness(pcbnew.FromMM(1.6))`.
  - Use `fp.SetField("Reference", ref)` / `fp.GetFieldText(name)` for KiCad 10 named fields.
  - Check layer-aware `via.GetWidth(pcbnew.F_Cu)` vs `track.GetWidth()`.
  - Footprint graphics live on `fp.GraphicalItems()`; board graphics live on `board.GetDrawings()`.
  - Internal units are nanometres (`1 mm = 1_000_000 IU`): always use `pcbnew.ToMM()` / `pcbnew.FromMM()`.

---

## 5. Datasheet Fetching & Extraction

- **Bounded timeouts & PDF validation (`pcbx fetch-datasheet`)**: Never use raw unbounded `curl`/`wget` (vendor CDN HTTP/2 stalls caused 60+ s hangs). `fetch_datasheet.py` enforces 5 s connect / 20 s request / 60 s total deadlines, auto-falls back from HTTP/2 errors to HTTP/1.1, checks `%PDF-` magic bytes and `%%EOF` trailer (rejecting HTML 403/CAPTCHA pages as `NOT_A_VALID_PDF`), and stops after 3 failures per MPN with `FETCH_BUDGET_EXHAUSTED` (`blocking_scope: "part"`, `continue: true`).
- **No silent hallucination**: If text/table extraction (L1–L5) yields `CANNOT_VERIFY` on a graphical pinout diagram, render the page with `--render-unresolved-pages` (L6) and run `pcbx datasheet attest --attest pinmap.json --page <N>` for deterministic SHA-256-bound verification.

---

## 6. STEP Export, OCCT 8 & Y-Flip Registration

- **Board-to-STEP registration**: Export with `kicad-cli pcb export step --subst-models --user-origin 0x0mm --no-extra-pad-thickness`. Never pass `--fuse-shapes` (it destroys XCAF RefDes occurrences).
- **Verify Y-flip on an asymmetric feature**: KiCad uses `X_step = X_kicad`, `Y_step = -Y_kicad`. Always verify registration against an asymmetric boss, rib, or off-center cutout (symmetric enclosures hide sign errors).
- **OCCT 8 `Bnd_Box` Python 3.12 binding**: Check `Bnd_Box.IsVoid()`, then use `box.CornerMin().Coord()` / `box.CornerMax().Coord()` instead of `box.Get()` (which raises `TypeError: Unregistered type : Bnd_Box::Limits` under OCP 8 / Python 3.12).
- **Separate Python venvs**: Keep `mcad-python` (`cadquery-ocp-novtk`), `pcb-python` (`ortools`, `scipy`, `shapely`, `scikit-fem`, `gerbonara`), and `pybert-python` (`pybert`, `scikit-rf`) in isolated venvs under `$XDG_DATA_HOME/pcb-tools/venvs/`. `pcbx` routes every tool to its matching venv automatically. `pcb-python` does not bundle `sexpdata` — use `core/pcbkit/sexpr.py`.

---

## 7. `kce`, `tracemaker` & `check_weird.py` CLI Notes

- **`kce`**: Inspect schemas with `kce info schema` / `kce --json info schema plan`; bound legalization with `kce pcb legalize --max-dist 5 --strict` (blocked legalization exits `3` without saving).
- **`tracemaker --json PATH`**: `--json` requires an explicit output file path, **not** a boolean flag.
- **`check_weird.py`**: Takes a positional `.kicad_pcb` path, prints text (no `--json`), and natively exits `1` on blocking defects (`--max-print 0`, `--tolerance 0`, `--thorough`). `pcbx route clean` provides a pure-MIT replacement for collinear/stub/dead-via/redundant-loop cleanup.

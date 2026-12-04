# Floorplan toolchain gotchas

## STEP export, OCCT 8 & Y-flip registration

- Use `--user-origin 0x0mm` to register the KiCad board and enclosure STEP frames.
- The transform uses `X_step = X_kicad` and `Y_step = -Y_kicad`.
- **Verify STEP Y-flip on an asymmetric feature** before trusting fit results: test with an asymmetric mounting boss, corner rib, or off-center connector opening (a symmetric enclosure hides a Y-sign error!). Confirm that a connector or boss near KiCad `+Y_max` maps to `-Y_max` in STEP coordinates.
- The nominal 1.6 mm board datum uses `Z_bot=0, Z_top=1.6`. Set `top_z_mm` and `bottom_z_mm` for measured mounting planes.
- A two-layer 1.6 mm test export had a 1.53 mm substrate and model seating at +1.615 and −0.085 mm. Measure the relevant occurrence.
- Use `--subst-models` for STEP/IGS siblings of VRML models.
- Use `--no-extra-pad-thickness` for normal pad thickness.
- Leave `--fuse-shapes` off to retain RefDes occurrences in assemblies.
- KiCad STEP `--min-distance` controls point merging during export. Check physical clearance against solids.
- **OCCT `Bnd_Box` Python 3.12 binding**: Check `Bnd_Box.IsVoid()`, then use `box.CornerMin().Coord()` / `box.CornerMax().Coord()` instead of `box.Get()` (which raises `TypeError: Unregistered type : Bnd_Box::Limits`).
- Use `STEPCAFControl_Reader` with name mode enabled and traverse `Sequence_TDF_Label` from the free shapes.
- Resolve instance labels before prototype names when several components share a shape.
- Accumulate `TopLoc_Location` through nested assemblies before measuring clearances.
- Apply each face triangulation's location before projecting to KiCad XY. Preserve interior rings when converting to rectangles.

## Python interpreter separation & venv package scope

- Keep `mcad-python` (OCCT/OCP + Shapely + NumPy) strictly separate from `pcb-python` (OR-Tools, SciPy, Shapely, KiCad helpers). Do not install `cadquery-ocp` into `pcb-python` or `ortools` into `mcad-python`; `mcad_fit_gate.py` and `unsat_check.py` auto-re-exec into their target interpreter when needed.
- `pcb-python` does **not** bundle `sexpdata`. Never `import sexpdata` in ad-hoc scripts; use a lightweight built-in Python S-expression tokenizer/parser or KiCad's `pcbnew` module instead.

## Environment variables: Docker-only KiCad vs native `/usr/share/kicad`

- `KICAD10_TEMPLATE_DIR`: points to the KiCad 10 template directory when templates are not at native `/usr/share/kicad/template` (common on hosts running Docker-only KiCad wrappers without a native `/usr/share/kicad` install).
- `KCE_SHARE_DIR`: points `kce` to KiCad shared libraries/templates when `/usr/share/kicad` is absent or relocated; check `kce info doctor` to verify discovery.
- `KCE_PYTHON`: overrides the Python interpreter used by `kce` for `pcbnew` SWIG bindings (for example, pointing to the system or container Python that owns `pcbnew.so`). On Docker-only KiCad hosts, run `pcbnew` scripts inside the KiCad container or via the configured wrapper rather than assuming host `python3` can `import pcbnew`.

## KiCad 10 SWIG `pcbnew` API & Footprint DRC gotchas

- **KiCad 10 SWIG `SIGSEGV` hazard**: **Never call `BOARD.Remove()` or load two `BOARD` instances in one Python process** (triggers C++ `SIGSEGV` crashes). Use `pcbx edit` / `pcbx board sync` instead.
- **Fine-pitch USB-C NPTH hole-to-pad clearance**: Never shift contact pads on a connector footprint to clear NPTH locator hole-to-pad DRC; instead add a narrowly scoped `.kicad_dru` rule citing the connector mechanical drawing **before routing**.
- KiCad 10 `pcbnew` provides `FP_3DMODEL` and `LT_POWER`. The old `EDA_3D_MODEL` and `LT_PLANE` names are absent.
- **`GetTracks()` SWIG iterable**: `board.GetTracks()` returns a SWIG container (`TRACKS` / `SwigPyObject` wrapper) whose slicing and length semantics differ from plain Python lists; materialize with `list(board.GetTracks())` before indexing, filtering, or deleting items during iteration, and distinguish `PCB_VIA` from `PCB_TRACK` via `isinstance` or `GetClass()`.
- **`BOARD_STACKUP` absent in SWIG**: KiCad 10 SWIG does not expose `BOARD_STACKUP` directly. Read/write board thickness on `board.GetDesignSettings()` via `SetBoardThickness(pcbnew.FromMM(1.6))` / `GetBoardThickness()` (and edit layer copper thicknesses in `.kicad_pcb` S-expression `(setup (stackup ...))` if needed).
- **Footprint fields (`SetField(name, value)`)**: KiCad 10 consolidates footprint text into named fields; use `fp.SetField("Reference", ref)` / `fp.SetField("Value", val)` (or `fp.GetFieldText(name)`) rather than deprecated KiCad 7/8 `Reference()` / `Value()` setter patterns where absent.
- **Layer-aware `GetWidth(layer)`**: on KiCad 10 `PCB_VIA` / `PCB_TRACK` / pad objects, check whether `GetWidth()` requires a layer argument (`via.GetWidth(pcbnew.F_Cu)`) vs zero-arg `track.GetWidth()` to avoid SWIG overload `TypeError`.
- **`GraphicalItems()` vs `GetDrawings()`**: footprint-level graphics (`.Fab`, `.CrtYd`, `.SilkS`) live on `fp.GraphicalItems()`, whereas board-level graphics (`Edge.Cuts`, board silkscreen) live on `board.GetDrawings()`.
- **Unit conversions (`ToMM` / `FromMM`)**: KiCad internal units are integer nanometres (`1 mm = 1_000_000 IU`). Always convert with `pcbnew.ToMM(val)` and `pcbnew.FromMM(mm)` (or `ToMM(pt.x)` / `ToMM(pt.y)` on `VECTOR2I`) rather than assuming millimetre floats.

## `kce`, `tracemaker` & `check_weird.py` CLI flags

- List available schemas with `kce info schema`. Fetch one as JSON with `kce --json info schema plan`.
- Use `kce info describe` for command arguments and `kce info doctor` for environment discovery.
- Bound legalization with `kce pcb legalize --max-dist 5 --strict`. A blocked strict legalization exits 3 without saving.
- **`tracemaker --json PATH`**: `--json` takes a required output file path (`tracemaker ... --json report.json`), **not** a boolean switch; omitting the path causes the next positional argument to be consumed as the JSON output filename.
- Run `krt-python "$KRT_REPO/py_router/check_weird.py" board.kicad_pcb` with a positional PCB path.
- `check_weird.py` prints text and has no `--json`. Its native exit code for blocking findings is 1.
- Use `--max-print 0` to print every finding surviving the hygiene filters.
- Use `--tolerance 0` to include small findings. Size-free categories always appear when detected.
- Add `--thorough` to scan removable segments even on nets with more than 500 segments.

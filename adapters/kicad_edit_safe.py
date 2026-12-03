#!/usr/bin/env python3
"""Safe KiCad 9/10 SWIG (`pcbnew`) worker helper (`adapters/kicad_edit_safe.py`).

Isolated KiCad SWIG adapter executed ONLY inside KiCad's Python worker
(`kicad10-python` / `kicad-python`), keeping `core/pcbkit/` 100% pure-stdlib MIT
with zero GPL/LGPL imports even under full AST scan.

When imported in pure Python without `pcbnew`, all imports remain pure-stdlib
and `--self-test` runs against a mock board implementation.

Wraps every KiCad 9/10 SWIG footgun:
  - `tracks(board)` / `footprints(board)` -> Python list snapshots
  - `remove_items(board, pred)` -> snapshot before `board.Remove` (zero SIGSEGV!)
  - `pos_mm(item)` -> bind `VECTOR2I` temporary before `.x`/`.y` (zero SIGSEGV!)
  - `courtyard_bbox_mm(fp)` -> KiCad 9/10 `LSET`-safe courtyard bounding box
  - `width_mm(item, layer=None)` -> KiCad 9/10 `PCB_VIA.GetWidth(layer)` compat
  - `set_field(fp, name, value)` -> KiCad 9/10 field API compat
  - `set_silk_font(board, height_mm, stroke_mm, face=None)` -> safe silk update
  - `save_atomic(board, path)` -> `pcbnew.SaveBoard(tmp, board, True)` + `shutil.copymode`
    + reload verify + atomic replace (never creates ghost `.kicad_pro`/`.kicad_prl` files!)
  - `apply_ops(board, ops_list)` -> 8 declarative atomic edit ops with strict net & layer validation:
    `add_via`, `add_track`, `remove_tracks`, `lock`, `move_fp`, `rotate_fp`, `set_font`, `set_stroke`.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable

MM_PER_IU = 1e-6
IU_PER_MM = 1_000_000

VALID_OPS = (
    "add_via",
    "add_track",
    "remove_tracks",
    "lock",
    "move_fp",
    "rotate_fp",
    "set_font",
    "set_stroke",
)


def _get_pcbnew() -> Any:
    """Lazily import `pcbnew` ONLY when running inside KiCad Python worker."""
    try:
        import pcbnew  # type: ignore[import-not-found]

        return pcbnew
    except ImportError:
        return None


def mm_to_iu(mm: float) -> int:
    return int(round(float(mm) * IU_PER_MM))


def iu_to_mm(iu: int | float) -> float:
    return float(iu) * MM_PER_IU


def _make_vec2i(x_mm: float, y_mm: float, pcbnew_mod: Any = None) -> Any:
    pn = pcbnew_mod if pcbnew_mod is not None else _get_pcbnew()
    if pn is not None and hasattr(pn, "VECTOR2I"):
        return pn.VECTOR2I(mm_to_iu(x_mm), mm_to_iu(y_mm))
    return _MockVec2I(mm_to_iu(x_mm), mm_to_iu(y_mm))


def _resolve_layer_id(board: Any, layer_name: str | int, pcbnew_mod: Any = None) -> int:
    """Resolve a KiCad layer name strictly via `board.GetLayerID()`; raise ValueError on unknown layers."""
    if isinstance(layer_name, int):
        if layer_name < 0:
            raise ValueError(f"Invalid negative layer ID: {layer_name}")
        return layer_name
    lname = str(layer_name).strip()
    if not lname:
        raise ValueError("Layer name cannot be empty")
    if hasattr(board, "GetLayerID"):
        lid = board.GetLayerID(lname)
        if isinstance(lid, int) and lid >= 0:
            return lid
        raise ValueError(f"Unknown board layer: '{lname}' (GetLayerID returned {lid})")
    pn = pcbnew_mod if pcbnew_mod is not None else _get_pcbnew()
    if pn is not None:
        attr_map = {
            "F.Cu": "F_Cu",
            "B.Cu": "B_Cu",
            "In1.Cu": "In1_Cu",
            "In2.Cu": "In2_Cu",
            "In3.Cu": "In3_Cu",
            "In4.Cu": "In4_Cu",
            "F.SilkS": "F_SilkS",
            "B.SilkS": "B_SilkS",
            "F.Silkscreen": "F_SilkS",
            "B.Silkscreen": "B_SilkS",
            "F.CrtYd": "F_CrtYd",
            "B.CrtYd": "B_CrtYd",
        }
        a = attr_map.get(lname)
        if a and hasattr(pn, a):
            lid = int(getattr(pn, a))
            if lid >= 0:
                return lid
    raise ValueError(f"Unknown board layer: '{lname}' (board lacks GetLayerID and layer not recognized)")


def _layer_name(board: Any, layer_id: int) -> str:
    if hasattr(board, "GetLayerName"):
        try:
            name = str(board.GetLayerName(layer_id))
            if name:
                return name
        except Exception:
            pass
    return str(layer_id)


# ---------------------------------------------------------------------------
# Safe SWIG Wrappers
# ---------------------------------------------------------------------------


def tracks(board: Any) -> list[Any]:
    """Return a materialized Python list snapshot of all board tracks & vias."""
    return list(board.GetTracks())


def footprints(board: Any) -> list[Any]:
    """Return a materialized Python list snapshot of all board footprints."""
    return list(board.GetFootprints())


def remove_items(board: Any, pred: Callable[[Any], bool], *, items: list[Any] | None = None) -> int:
    """Snapshot matching board items BEFORE removal to avoid SWIG C++ iterator invalidation SIGSEGV."""
    pool = list(items) if items is not None else tracks(board)
    to_remove = [item for item in pool if pred(item)]
    for item in to_remove:
        board.Remove(item)
    return len(to_remove)


def pos_mm(item: Any) -> tuple[float, float]:
    """Bind temporary `VECTOR2I` to a local variable before accessing `.x`/`.y` (prevents SWIG SIGSEGV)."""
    vec = item.GetPosition()
    x_iu = vec.x
    y_iu = vec.y
    return (round(iu_to_mm(x_iu), 6), round(iu_to_mm(y_iu), 6))


def courtyard_bbox_mm(fp: Any) -> tuple[float, float, float, float]:
    """KiCad 9/10 `LSET`-safe footprint courtyard bounding box `(min_x, min_y, max_x, max_y)` in mm."""
    xs: list[float] = []
    ys: list[float] = []
    if hasattr(fp, "GraphicalItems"):
        for g in list(fp.GraphicalItems()):
            lname = g.GetLayerName() if hasattr(g, "GetLayerName") else ""
            if lname in ("F.CrtYd", "B.CrtYd"):
                bb = g.GetBoundingBox()
                xs.extend([iu_to_mm(bb.GetLeft()), iu_to_mm(bb.GetRight())])
                ys.extend([iu_to_mm(bb.GetTop()), iu_to_mm(bb.GetBottom())])
    if xs and ys:
        return (round(min(xs), 4), round(min(ys), 4), round(max(xs), 4), round(max(ys), 4))
    for call in (
        lambda: fp.GetBoundingBox(False, False),
        lambda: fp.GetBoundingBox(),
    ):
        try:
            bb = call()
            return (
                round(iu_to_mm(bb.GetLeft()), 4),
                round(iu_to_mm(bb.GetTop()), 4),
                round(iu_to_mm(bb.GetRight()), 4),
                round(iu_to_mm(bb.GetBottom()), 4),
            )
        except TypeError:
            continue
    x, y = pos_mm(fp)
    return (x, y, x, y)


def width_mm(item: Any, layer: int | None = None) -> float:
    """KiCad 9/10-safe track/via width query (handles `PCB_VIA.GetWidth(layer)` vs `GetWidth()`)."""
    if layer is not None:
        try:
            return round(iu_to_mm(item.GetWidth(layer)), 6)
        except TypeError:
            pass
    try:
        return round(iu_to_mm(item.GetWidth()), 6)
    except TypeError:
        fallback_layer = layer if layer is not None else (item.TopLayer() if hasattr(item, "TopLayer") else 0)
        return round(iu_to_mm(item.GetWidth(fallback_layer)), 6)


def set_field(fp: Any, name: str, value: str) -> None:
    """KiCad 9/10-compatible footprint field setter."""
    val = str(value)
    lname = name.lower()
    if lname == "reference" and hasattr(fp, "SetReference"):
        fp.SetReference(val)
        return
    if lname == "value" and hasattr(fp, "SetValue"):
        fp.SetValue(val)
        return
    if hasattr(fp, "SetField"):
        fp.SetField(name, val)
        return
    if hasattr(fp, "GetFieldByName"):
        fld = fp.GetFieldByName(name)
        if fld is not None and hasattr(fld, "SetText"):
            fld.SetText(val)
            return
    if hasattr(fp, "SetProperty"):
        fp.SetProperty(name, val)
        return
    raise AttributeError(f"Footprint object does not support setting field '{name}'")


def _text_on_face(item: Any, face: str | None) -> bool:
    lname = item.GetLayerName() if hasattr(item, "GetLayerName") else ""
    if lname not in ("F.SilkS", "B.SilkS", "F.Silkscreen", "B.Silkscreen"):
        return False
    if face is None:
        return True
    f = face.upper()
    if f in ("F", "FRONT", "TOP", "F.SILKS"):
        return lname.startswith("F.")
    if f in ("B", "BACK", "BOTTOM", "B.SILKS"):
        return lname.startswith("B.")
    return True


def _apply_text_style(text_item: Any, height_mm: float | None, stroke_mm: float | None, pcbnew_mod: Any = None) -> None:
    if height_mm is not None and hasattr(text_item, "SetTextSize"):
        text_item.SetTextSize(_make_vec2i(height_mm, height_mm, pcbnew_mod=pcbnew_mod))
    if stroke_mm is not None and hasattr(text_item, "SetTextThickness"):
        text_item.SetTextThickness(mm_to_iu(stroke_mm))


def set_silk_font(
    board: Any,
    height_mm: float | None,
    stroke_mm: float | None,
    *,
    face: str | None = None,
    refs: set[str] | None = None,
) -> int:
    """Safely update silkscreen text height and/or stroke thickness across footprints & board texts."""
    pn = None if isinstance(board, _MockBoard) else _get_pcbnew()
    updated = 0
    for fp in footprints(board):
        ref_str = fp.GetReference() if hasattr(fp, "GetReference") else ""
        if refs is not None and ref_str not in refs:
            continue
        candidates: list[Any] = []
        if hasattr(fp, "Reference"):
            candidates.append(fp.Reference())
        if hasattr(fp, "Value"):
            candidates.append(fp.Value())
        if hasattr(fp, "GraphicalItems"):
            for g in list(fp.GraphicalItems()):
                if hasattr(g, "SetTextSize") or hasattr(g, "SetTextThickness"):
                    candidates.append(g)
        for t in candidates:
            if t is not None and _text_on_face(t, face):
                _apply_text_style(t, height_mm, stroke_mm, pcbnew_mod=pn)
                updated += 1

    if refs is None and hasattr(board, "GetDrawings"):
        for d in list(board.GetDrawings()):
            if (hasattr(d, "SetTextSize") or hasattr(d, "SetTextThickness")) and _text_on_face(d, face):
                _apply_text_style(d, height_mm, stroke_mm, pcbnew_mod=pn)
                updated += 1
    return updated


def save_atomic(board: Any, path: str | Path, *, loader: Callable[[str], Any] | None = None) -> Path:
    """Atomically save a KiCad board with reload verification and rollback.

    Uses `pcbnew.SaveBoard(str(tmp), board, True)` (skipping `.kicad_pro`/`.kicad_prl`
    sidecar generation!) and preserves original file permissions via `shutil.copymode`.
    """
    dest = Path(path).resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)
    pn = _get_pcbnew()
    use_pn = pn is not None and not isinstance(board, _MockBoard)
    load_fn = loader if loader is not None else (pn.LoadBoard if use_pn else None)

    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.stem}_", suffix=".kicad_pcb", dir=str(dest.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        if use_pn and hasattr(pn, "SaveBoard"):
            pn.SaveBoard(str(tmp_path), board, True)
        else:
            board.Save(str(tmp_path))

        if not tmp_path.is_file() or tmp_path.stat().st_size == 0:
            raise IOError(f"Board save produced empty file: {tmp_path}")

        # Preserve destination permissions (avoid mkstemp 0600 regression)
        if dest.is_file():
            shutil.copymode(str(dest), str(tmp_path))
        else:
            os.chmod(tmp_path, 0o644)

        # Reload verification before committing atomic swap
        if load_fn is not None:
            reloaded = load_fn(str(tmp_path))
            if reloaded is None:
                raise IOError(f"Reload verification returned None for {tmp_path}")

        os.replace(tmp_path, dest)
        return dest
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise
    finally:
        # Defensively remove any ghost sidecars if an older KiCad build emitted them
        for ghost_ext in (".kicad_pro", ".kicad_prl"):
            ghost = tmp_path.with_suffix(ghost_ext)
            if ghost.exists():
                try:
                    ghost.unlink()
                except OSError:
                    pass


# ---------------------------------------------------------------------------
# Declarative Atomic Operations (`apply_ops`)
# ---------------------------------------------------------------------------


def _find_net_code(board: Any, net_name: str) -> int:
    """Resolve `net_name` strictly via `board.FindNet()`; raise ValueError if a non-empty net does not exist."""
    if not net_name:
        return 0
    if hasattr(board, "FindNet"):
        ni = board.FindNet(net_name)
        if ni is None:
            raise ValueError(f"Unknown net on board: '{net_name}' (FindNet returned None)")
        if hasattr(ni, "GetNetCode"):
            return int(ni.GetNetCode())
    if hasattr(board, "GetNetcodeFromNetname"):
        try:
            code = int(board.GetNetcodeFromNetname(net_name))
        except Exception as exc:
            raise ValueError(f"Unknown net on board: '{net_name}'") from exc
        if code <= 0:
            raise ValueError(f"Unknown net on board: '{net_name}' (netcode={code})")
        return code
    raise ValueError(f"Board does not support net lookup for '{net_name}'")


def _get_item_net_name(item: Any) -> str:
    if hasattr(item, "GetNetname"):
        return str(item.GetNetname())
    if hasattr(item, "GetNet"):
        n = item.GetNet()
        if n is not None and hasattr(n, "GetNetname"):
            return str(n.GetNetname())
    return ""


def _find_fp_by_ref(board: Any, ref: str) -> Any:
    for fp in footprints(board):
        if fp.GetReference() == ref:
            return fp
    raise KeyError(f"Footprint reference not found: {ref}")


def apply_ops(board: Any, ops_list: list[dict[str, Any]]) -> dict[str, Any]:
    """Execute declarative atomic PCB edit ops on `board`."""
    pn = _get_pcbnew()
    use_pn = pn is not None and not isinstance(board, _MockBoard)
    pn_eff = pn if use_pn else None
    applied: list[dict[str, Any]] = []

    for idx, spec in enumerate(ops_list):
        if not isinstance(spec, dict) or "op" not in spec:
            raise ValueError(f"Operation #{idx} must be a dict with an 'op' field")
        op = str(spec["op"]).strip()
        if op not in VALID_OPS:
            raise ValueError(f"Unsupported op #{idx}: '{op}' (valid: {', '.join(VALID_OPS)})")

        if op == "add_via":
            x_mm = float(spec["x_mm"])
            y_mm = float(spec["y_mm"])
            drill = float(spec["drill_mm"])
            size = float(spec["size_mm"])
            net_name = str(spec.get("net", ""))
            start_l = _resolve_layer_id(board, spec.get("start_layer", "F.Cu"), pcbnew_mod=pn_eff)
            end_l = _resolve_layer_id(board, spec.get("end_layer", "B.Cu"), pcbnew_mod=pn_eff)
            net_code = _find_net_code(board, net_name)
            if use_pn:
                via = pn.PCB_VIA(board)
                via.SetPosition(_make_vec2i(x_mm, y_mm, pcbnew_mod=pn_eff))
                via.SetDrill(mm_to_iu(drill))
                try:
                    via.SetWidth(mm_to_iu(size))
                except TypeError:
                    via.SetWidth(start_l, mm_to_iu(size))
                via.SetLayerPair(start_l, end_l)
                via.SetNetCode(net_code)
                if spec.get("locked") and hasattr(via, "SetLocked"):
                    via.SetLocked(True)
                board.Add(via)
            else:
                via = _MockVia(x_mm, y_mm, drill, size, net_name, start_l, end_l, bool(spec.get("locked", False)))
                board.Add(via)
            applied.append({"index": idx, "op": op, "net": net_name, "x_mm": x_mm, "y_mm": y_mm})

        elif op == "add_track":
            x1, y1 = float(spec["x1_mm"]), float(spec["y1_mm"])
            x2, y2 = float(spec["x2_mm"]), float(spec["y2_mm"])
            w = float(spec["width_mm"])
            layer_name = str(spec.get("layer", "F.Cu"))
            net_name = str(spec.get("net", ""))
            lid = _resolve_layer_id(board, layer_name, pcbnew_mod=pn_eff)
            net_code = _find_net_code(board, net_name)
            if use_pn:
                tr = pn.PCB_TRACK(board)
                tr.SetStart(_make_vec2i(x1, y1, pcbnew_mod=pn_eff))
                tr.SetEnd(_make_vec2i(x2, y2, pcbnew_mod=pn_eff))
                tr.SetWidth(mm_to_iu(w))
                tr.SetLayer(lid)
                tr.SetNetCode(net_code)
                if spec.get("locked") and hasattr(tr, "SetLocked"):
                    tr.SetLocked(True)
                board.Add(tr)
            else:
                tr = _MockTrack(x1, y1, x2, y2, w, lid, layer_name, net_name, bool(spec.get("locked", False)))
                board.Add(tr)
            applied.append({"index": idx, "op": op, "net": net_name, "layer": layer_name})

        elif op == "remove_tracks":
            target_net = spec.get("net")
            target_layer = spec.get("layer")
            unlocked_only = bool(spec.get("unlocked_only", True))
            include_vias = bool(spec.get("include_vias", False))
            bbox = spec.get("bbox_mm")  # optional [min_x, min_y, max_x, max_y]

            if target_layer is not None:
                # Validate target layer exists on board
                _resolve_layer_id(board, target_layer, pcbnew_mod=pn_eff)

            def _is_via(item: Any) -> bool:
                if use_pn and hasattr(pn, "PCB_VIA") and isinstance(item, pn.PCB_VIA):
                    return True
                return isinstance(item, _MockVia) or item.__class__.__name__.endswith("VIA")

            def _pred(item: Any) -> bool:
                if not include_vias and _is_via(item):
                    return False
                if unlocked_only and hasattr(item, "IsLocked") and item.IsLocked():
                    return False
                if target_net is not None and _get_item_net_name(item) != str(target_net):
                    return False
                if target_layer is not None:
                    il = _layer_name(board, item.GetLayer()) if hasattr(item, "GetLayer") else ""
                    if il != str(target_layer):
                        return False
                if bbox is not None and len(bbox) == 4:
                    ix, iy = pos_mm(item)
                    if not (bbox[0] <= ix <= bbox[2] and bbox[1] <= iy <= bbox[3]):
                        return False
                return True

            removed = remove_items(board, _pred)
            applied.append({"index": idx, "op": op, "removed_count": removed})

        elif op == "lock":
            lock_state = bool(spec.get("locked", True))
            refs = set(spec.get("refs") or [])
            nets = set(spec.get("nets") or [])
            locked_count = 0
            if refs:
                for fp in footprints(board):
                    if fp.GetReference() in refs and hasattr(fp, "SetLocked"):
                        fp.SetLocked(lock_state)
                        locked_count += 1
            if nets:
                for tr in tracks(board):
                    if _get_item_net_name(tr) in nets and hasattr(tr, "SetLocked"):
                        tr.SetLocked(lock_state)
                        locked_count += 1
            applied.append({"index": idx, "op": op, "locked": lock_state, "count": locked_count})

        elif op == "move_fp":
            ref = str(spec["ref"])
            x_mm = float(spec["x_mm"])
            y_mm = float(spec["y_mm"])
            fp = _find_fp_by_ref(board, ref)
            fp.SetPosition(_make_vec2i(x_mm, y_mm, pcbnew_mod=pn_eff))
            if "side" in spec and spec["side"]:
                want_back = str(spec["side"]).upper() in ("B", "BACK", "BOTTOM", "B.CU")
                is_back = fp.IsFlipped() if hasattr(fp, "IsFlipped") else False
                if want_back != is_back and hasattr(fp, "Flip"):
                    fp.Flip(_make_vec2i(x_mm, y_mm, pcbnew_mod=pn_eff), False)
            applied.append({"index": idx, "op": op, "ref": ref, "x_mm": x_mm, "y_mm": y_mm})

        elif op == "rotate_fp":
            ref = str(spec["ref"])
            rot_deg = float(spec["rot_deg"])
            fp = _find_fp_by_ref(board, ref)
            if hasattr(fp, "SetOrientationDegrees"):
                fp.SetOrientationDegrees(rot_deg)
            elif hasattr(fp, "SetOrientation"):
                fp.SetOrientation(int(round(rot_deg * 10)))
            applied.append({"index": idx, "op": op, "ref": ref, "rot_deg": rot_deg})

        elif op == "set_font":
            h_mm = float(spec["height_mm"])
            s_mm = float(spec["stroke_mm"]) if "stroke_mm" in spec and spec["stroke_mm"] is not None else None
            face = spec.get("face")
            refs = set(spec["refs"]) if spec.get("refs") else None
            cnt = set_silk_font(board, h_mm, s_mm, face=face, refs=refs)
            applied.append({"index": idx, "op": op, "height_mm": h_mm, "stroke_mm": s_mm, "updated": cnt})

        elif op == "set_stroke":
            s_mm = float(spec["stroke_mm"])
            face = spec.get("face")
            refs = set(spec["refs"]) if spec.get("refs") else None
            cnt = set_silk_font(board, None, s_mm, face=face, refs=refs)
            applied.append({"index": idx, "op": op, "stroke_mm": s_mm, "updated": cnt})

    return {"op_count": len(applied), "applied": applied}


# ---------------------------------------------------------------------------
# Pure-Stdlib Mock Board for Self-Test (When `pcbnew` Is Not Loaded)
# ---------------------------------------------------------------------------


class _MockVec2I:
    def __init__(self, x: int, y: int) -> None:
        self.x = int(x)
        self.y = int(y)


class _MockBox:
    def __init__(self, l: int, t: int, r: int, b: int) -> None:
        self._l, self._t, self._r, self._b = l, t, r, b

    def GetLeft(self) -> int:
        return self._l

    def GetTop(self) -> int:
        return self._t

    def GetRight(self) -> int:
        return self._r

    def GetBottom(self) -> int:
        return self._b


class _MockNetInfo:
    def __init__(self, code: int, name: str) -> None:
        self._code = code
        self._name = name

    def GetNetCode(self) -> int:
        return self._code

    def GetNetname(self) -> str:
        return self._name


class _MockText:
    def __init__(self, text: str, layer: str = "F.SilkS") -> None:
        self.text = text
        self.layer = layer
        self.size = _MockVec2I(mm_to_iu(1.0), mm_to_iu(1.0))
        self.thickness = mm_to_iu(0.15)

    def GetLayerName(self) -> str:
        return self.layer

    def SetText(self, s: str) -> None:
        self.text = s

    def SetTextSize(self, v: Any) -> None:
        self.size = v

    def SetTextThickness(self, t: int) -> None:
        self.thickness = int(t)


class _MockGraphic:
    def __init__(self, layer: str, l_mm: float, t_mm: float, r_mm: float, b_mm: float) -> None:
        self.layer = layer
        self.box = _MockBox(mm_to_iu(l_mm), mm_to_iu(t_mm), mm_to_iu(r_mm), mm_to_iu(b_mm))

    def GetLayerName(self) -> str:
        return self.layer

    def GetBoundingBox(self) -> _MockBox:
        return self.box


class _MockFootprint:
    def __init__(self, ref: str, x_mm: float, y_mm: float) -> None:
        self._ref = ref
        self._val = "VAL"
        self._pos = _MockVec2I(mm_to_iu(x_mm), mm_to_iu(y_mm))
        self._rot = 0.0
        self._locked = False
        self._flipped = False
        self._fields: dict[str, str] = {}
        self._ref_text = _MockText(ref, "F.SilkS")
        self._val_text = _MockText("VAL", "F.Fab")
        self._graphics = [_MockGraphic("F.CrtYd", x_mm - 1.5, y_mm - 1.0, x_mm + 1.5, y_mm + 1.0)]

    def GetReference(self) -> str:
        return self._ref

    def SetReference(self, s: str) -> None:
        self._ref = s
        self._ref_text.SetText(s)

    def SetValue(self, s: str) -> None:
        self._val = s

    def SetField(self, k: str, v: str) -> None:
        self._fields[k] = v

    def GetPosition(self) -> _MockVec2I:
        return self._pos

    def SetPosition(self, v: Any) -> None:
        self._pos = v

    def SetOrientationDegrees(self, d: float) -> None:
        self._rot = float(d)

    def SetLocked(self, flag: bool) -> None:
        self._locked = bool(flag)

    def IsLocked(self) -> bool:
        return self._locked

    def IsFlipped(self) -> bool:
        return self._flipped

    def Flip(self, _pt: Any, _lr: bool) -> None:
        self._flipped = not self._flipped

    def Reference(self) -> _MockText:
        return self._ref_text

    def Value(self) -> _MockText:
        return self._val_text

    def GraphicalItems(self) -> list[Any]:
        return self._graphics


class _MockTrack:
    def __init__(self, x1: float, y1: float, x2: float, y2: float, w: float, lid: int, lname: str, net: str, locked: bool = False) -> None:
        self._start = _MockVec2I(mm_to_iu(x1), mm_to_iu(y1))
        self._end = _MockVec2I(mm_to_iu(x2), mm_to_iu(y2))
        self._w = mm_to_iu(w)
        self._lid = lid
        self._lname = lname
        self._net = net
        self._locked = locked

    def GetPosition(self) -> _MockVec2I:
        return self._start

    def GetWidth(self) -> int:
        return self._w

    def GetLayer(self) -> int:
        return self._lid

    def GetNetname(self) -> str:
        return self._net

    def IsLocked(self) -> bool:
        return self._locked

    def SetLocked(self, flag: bool) -> None:
        self._locked = bool(flag)


class _MockVia:
    def __init__(self, x: float, y: float, drill: float, size: float, net: str, start_l: int, end_l: int, locked: bool = False) -> None:
        self._pos = _MockVec2I(mm_to_iu(x), mm_to_iu(y))
        self._drill = mm_to_iu(drill)
        self._size = mm_to_iu(size)
        self._net = net
        self._start_l = start_l
        self._end_l = end_l
        self._locked = locked

    def GetPosition(self) -> _MockVec2I:
        return self._pos

    def TopLayer(self) -> int:
        return self._start_l

    def GetWidth(self, layer: int) -> int:  # Intentionally requires layer arg like KiCad 10!
        _ = layer
        return self._size

    def GetLayer(self) -> int:
        return self._start_l

    def GetNetname(self) -> str:
        return self._net

    def IsLocked(self) -> bool:
        return self._locked

    def SetLocked(self, flag: bool) -> None:
        self._locked = bool(flag)


class _MockBoard:
    _LAYERS = {
        "F.Cu": 0,
        "In1.Cu": 1,
        "In2.Cu": 2,
        "B.Cu": 31,
        "F.SilkS": 37,
        "B.SilkS": 36,
        "F.Silkscreen": 37,
        "B.Silkscreen": 36,
        "F.CrtYd": 47,
        "B.CrtYd": 46,
    }
    _REV_LAYERS = {
        0: "F.Cu",
        1: "In1.Cu",
        2: "In2.Cu",
        31: "B.Cu",
        36: "B.SilkS",
        37: "F.SilkS",
        46: "B.CrtYd",
        47: "F.CrtYd",
    }

    def __init__(self) -> None:
        self._fps: list[_MockFootprint] = [_MockFootprint("R1", 10.0, 20.0), _MockFootprint("U1", 30.0, 20.0)]
        self._tracks: list[Any] = [
            _MockTrack(10.0, 20.0, 15.0, 20.0, 0.25, 0, "F.Cu", "VCC", locked=False),
            _MockTrack(15.0, 20.0, 20.0, 20.0, 0.25, 0, "F.Cu", "VCC", locked=True),
        ]
        self._drawings: list[Any] = [_MockText("BOARD_REV", "F.SilkS")]
        self._nets: dict[str, _MockNetInfo] = {
            "VCC": _MockNetInfo(1, "VCC"),
            "GND": _MockNetInfo(2, "GND"),
        }

    def GetLayerID(self, name: str) -> int:
        return self._LAYERS.get(name, -1)

    def GetLayerName(self, lid: int) -> str:
        return self._REV_LAYERS.get(int(lid), "")

    def FindNet(self, name: str) -> _MockNetInfo | None:
        return self._nets.get(name)

    def GetFootprints(self) -> list[_MockFootprint]:
        return self._fps

    def GetTracks(self) -> list[Any]:
        return self._tracks

    def GetDrawings(self) -> list[Any]:
        return self._drawings

    def Add(self, item: Any) -> None:
        self._tracks.append(item)

    def Remove(self, item: Any) -> None:
        self._tracks.remove(item)

    def Save(self, path: str) -> None:
        Path(path).write_text(f"(kicad_pcb (tracks {len(self._tracks)}) (fps {len(self._fps)}))\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# Self-Test & CLI Worker Entrypoint
# ---------------------------------------------------------------------------


def self_test() -> dict[str, Any]:
    board = _MockBoard()
    assert len(footprints(board)) == 2
    assert len(tracks(board)) == 2
    assert pos_mm(footprints(board)[0]) == (10.0, 20.0)
    assert courtyard_bbox_mm(footprints(board)[0]) == (8.5, 19.0, 11.5, 21.0)

    set_field(footprints(board)[0], "MPN", "SYNTH-RES-10K")
    assert footprints(board)[0]._fields["MPN"] == "SYNTH-RES-10K"

    # Reject unknown net & unknown layer strictly!
    try:
        apply_ops(board, [{"op": "add_via", "x_mm": 1.0, "y_mm": 1.0, "drill_mm": 0.3, "size_mm": 0.6, "net": "GNDD"}])
        raise AssertionError("Expected ValueError on unknown net 'GNDD'")
    except ValueError:
        pass
    try:
        apply_ops(board, [{"op": "add_track", "x1_mm": 0, "y1_mm": 0, "x2_mm": 1, "y2_mm": 0, "width_mm": 0.2, "layer": "Bottom", "net": "VCC"}])
        raise AssertionError("Expected ValueError on unknown layer 'Bottom'")
    except ValueError:
        pass

    ops = [
        {"op": "add_via", "x_mm": 12.0, "y_mm": 20.0, "drill_mm": 0.3, "size_mm": 0.6, "net": "VCC"},
        {"op": "add_track", "x1_mm": 12.0, "y1_mm": 20.0, "x2_mm": 18.0, "y2_mm": 20.0, "width_mm": 0.4, "layer": "B.Cu", "net": "VCC"},
        {"op": "remove_tracks", "net": "VCC", "layer": "F.Cu", "unlocked_only": True},
        {"op": "lock", "refs": ["U1"], "nets": ["VCC"], "locked": True},
        {"op": "move_fp", "ref": "R1", "x_mm": 14.5, "y_mm": 22.5, "side": "B"},
        {"op": "rotate_fp", "ref": "R1", "rot_deg": 90.0},
        {"op": "set_font", "height_mm": 1.1, "stroke_mm": 0.16, "face": "F"},
        {"op": "set_stroke", "stroke_mm": 0.18, "face": "F", "refs": ["U1"]},
    ]
    res = apply_ops(board, ops)
    assert res["op_count"] == 8
    vias = [t for t in tracks(board) if isinstance(t, _MockVia)]
    assert len(vias) == 1 and width_mm(vias[0]) == 0.6
    assert any(isinstance(t, _MockTrack) and t.GetLayer() == 0 and t.IsLocked() for t in tracks(board))
    r1 = _find_fp_by_ref(board, "R1")
    assert pos_mm(r1) == (14.5, 22.5) and r1._rot == 90.0 and r1.IsFlipped() is True
    u1 = _find_fp_by_ref(board, "U1")
    assert u1.IsLocked() is True and u1.Reference().thickness == mm_to_iu(0.18)

    # Atomic save + permission preservation + reload check without touching .kicad_pro
    with tempfile.TemporaryDirectory(prefix="pcbkit_edit_test_") as td:
        tmp = Path(td)
        pcb_file = tmp / "board.kicad_pcb"
        pcb_file.write_text("(kicad_pcb)\n", encoding="utf-8")
        os.chmod(pcb_file, 0o644)
        pro_file = tmp / "board.kicad_pro"
        pro_file.write_text('{"untouched": true}\n', encoding="utf-8")
        pro_before = pro_file.read_bytes()

        save_atomic(board, pcb_file, loader=lambda p: Path(p).read_text(encoding="utf-8"))
        assert pcb_file.is_file() and "(kicad_pcb" in pcb_file.read_text(encoding="utf-8")
        assert (pcb_file.stat().st_mode & 0o777) == 0o644
        assert pro_file.read_bytes() == pro_before
        assert not list(tmp.glob(".*.kicad_pro")) and not list(tmp.glob(".*.kicad_prl"))

    return {
        "module": "adapters.kicad_edit_safe",
        "self_test": "PASS",
        "mode": "pcbnew" if _get_pcbnew() is not None else "mock_stdlib",
        "checks": [
            "snapshot_tracks_footprints_remove",
            "pos_mm_bound_vector2i",
            "courtyard_bbox_lset_safe",
            "kicad10_via_width_compat",
            "strict_net_and_layer_validation",
            "all_8_declarative_ops",
            "atomic_save_copymode_no_ghost_pro",
        ],
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Safe KiCad 9/10 SWIG atomic PCB editor")
    ap.add_argument("--self-test", action="store_true", help="Run built-in self-test")
    ap.add_argument("--pcb", type=str, help="Input .kicad_pcb file")
    ap.add_argument("--ops", type=str, help="JSON file containing ops list (or {\"ops\": [...]})")
    ap.add_argument("--out", type=str, default=None, help="Output .kicad_pcb path (default: atomic in-place)")
    ap.add_argument("--dry-run", action="store_true", help="Apply ops in memory without saving to disk")
    args = ap.parse_args()

    if args.self_test:
        print(json.dumps(self_test(), indent=2))
        sys.exit(0)

    if not args.pcb or not args.ops:
        print(
            json.dumps(
                {
                    "status": "VALIDATION_INCOMPLETE",
                    "exit_code": 4,
                    "error": "--pcb and --ops are required unless --self-test is given",
                },
                indent=2,
            )
        )
        sys.exit(4)

    pn = _get_pcbnew()
    if pn is None:
        print(
            json.dumps(
                {
                    "status": "TOOL_MISSING",
                    "exit_code": 1,
                    "error": "pcbnew module not available; run via `pcbx edit` or `kicad10-python`.",
                },
                indent=2,
            )
        )
        sys.exit(1)

    try:
        ops_path = Path(args.ops).resolve()
        if not ops_path.is_file():
            raise FileNotFoundError(f"Ops JSON file not found: {ops_path}")
        raw_ops = json.loads(ops_path.read_text(encoding="utf-8"))
        ops_list = raw_ops["ops"] if isinstance(raw_ops, dict) and "ops" in raw_ops else raw_ops
        if not isinstance(ops_list, list):
            raise ValueError('ops JSON must be a list or {"ops": [...]}')

        pcb_path = Path(args.pcb).resolve()
        if not pcb_path.is_file():
            raise FileNotFoundError(f"Input .kicad_pcb file not found: {pcb_path}")
        out_path = Path(args.out).resolve() if args.out else pcb_path
        board = pn.LoadBoard(str(pcb_path))
        if board is None:
            raise IOError(f"pcbnew.LoadBoard returned None for {pcb_path}")
        summary = apply_ops(board, ops_list)
        if not args.dry_run:
            save_atomic(board, out_path)
    except Exception as exc:
        print(
            json.dumps(
                {
                    "status": "VALIDATION_INCOMPLETE",
                    "exit_code": 4,
                    "error": f"{type(exc).__name__}: {exc}",
                },
                indent=2,
            )
        )
        sys.exit(4)

    print(
        json.dumps(
            {
                "status": "PASS",
                "exit_code": 0,
                "pcb": str(pcb_path),
                "output": str(out_path) if not args.dry_run else None,
                "dry_run": bool(args.dry_run),
                **summary,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()

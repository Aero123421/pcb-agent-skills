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
  - `apply_ops(board, ops_list)` -> 8 SWIG declarative atomic edit ops + 6 pure-Python S-expr ops:
    SWIG: `add_via`, `add_track`, `remove_tracks`, `lock`, `move_fp`, `rotate_fp`, `set_font`, `set_stroke`.
    Pure S-expr (zero SWIG SIGSEGV!): `set_refdes`, `upsert_gr_text`, `set_zone_props`,
    `set_3d_model`, `merge_copper_from_pcb`, `sync_from_sch`.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Callable

MM_PER_IU = 1e-6
IU_PER_MM = 1_000_000

SWIG_OPS = (
    "add_via",
    "add_track",
    "remove_tracks",
    "lock",
    "move_fp",
    "rotate_fp",
    "set_font",
    "set_stroke",
)

SEXPR_OPS = (
    "set_refdes",
    "upsert_gr_text",
    "set_zone_props",
    "set_3d_model",
    "merge_copper_from_pcb",
    "sync_from_sch",
)

VALID_OPS = SWIG_OPS + SEXPR_OPS


def _load_pcbkit_sexpr() -> tuple[Any, Any]:
    """Lazily import pure-stdlib `pcbkit.sexpr` and `pcbkit.transaction`."""
    candidates = [
        Path(os.environ["PCBX_CORE_DIR"]).expanduser() if os.environ.get("PCBX_CORE_DIR") else None,
        Path(__file__).resolve().parents[1] / "core",
    ]
    for c in candidates:
        if c and (c / "pcbkit" / "sexpr.py").is_file() and str(c.resolve()) not in sys.path:
            sys.path.insert(0, str(c.resolve()))
    from pcbkit import sexpr as _sexpr, transaction as _tx  # type: ignore[import-not-found]

    return _sexpr, _tx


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
# Pure-Python S-Expression Editing Operations (Zero SWIG SIGSEGV!)
# ---------------------------------------------------------------------------


def _norm_silk_layer(layer: str | None, side: str | None = None, *, default: str = "F.SilkS") -> str:
    if layer is not None and str(layer).strip():
        raw = str(layer).strip()
    elif side is not None and str(side).strip():
        s = str(side).strip().upper()
        if s in ("B", "BACK", "BOTTOM", "B.CU", "B.SILKS"):
            return "B.SilkS"
        return "F.SilkS"
    else:
        return default
    up = raw.upper()
    if up in ("F", "FRONT", "TOP"):
        return "F.SilkS"
    if up in ("B", "BACK", "BOTTOM"):
        return "B.SilkS"
    return raw


def _set_or_insert_child(node: list[Any], tag: str, new_child: list[Any]) -> None:
    for i in range(1, len(node)):
        if isinstance(node[i], list) and node[i] and node[i][0] == tag:
            node[i] = new_child
            return
    node.append(new_child)


def _board_net_maps(tree: list[Any], sx: Any) -> tuple[dict[str, int], dict[int, str]]:
    name_to_id: dict[str, int] = {}
    id_to_name: dict[int, str] = {}
    for ch in sx.find_children(tree, "net"):
        nid, nname = sx.parse_net_node(ch)
        if nid is not None:
            id_to_name[nid] = nname
            name_to_id[nname] = nid
    return name_to_id, id_to_name


def _find_fp_node_by_ref(tree: list[Any], ref: str, sx: Any) -> list[Any]:
    for fp in sx.find_children(tree, "footprint"):
        if sx.find_property(fp, "Reference") == ref:
            return fp
    raise KeyError(f"Footprint reference not found in S-expression board: {ref}")


def _update_effects_font(
    parent_node: list[Any],
    sx: Any,
    *,
    height_mm: float | None = None,
    stroke_mm: float | None = None,
    justify: str | None = None,
) -> None:
    effects = sx.find_child(parent_node, "effects")
    if effects is None:
        effects = ["effects"]
        parent_node.append(effects)
    font = sx.find_child(effects, "font")
    if font is None:
        font = ["font", ["size", 1.0, 1.0], ["thickness", 0.15]]
        effects.append(font)
    if height_mm is not None:
        h = round(float(height_mm), 4)
        _set_or_insert_child(font, "size", ["size", h, h])
    if stroke_mm is not None:
        t = round(float(stroke_mm), 4)
        _set_or_insert_child(font, "thickness", ["thickness", t])
    if justify:
        tokens = [tok for tok in str(justify).split() if tok]
        if tokens:
            _set_or_insert_child(effects, "justify", ["justify", *tokens])


def _resolve_kicad_cli_local(explicit: str | None = None) -> str | None:
    if explicit and os.access(explicit, os.X_OK):
        return explicit
    env_cli = os.environ.get("PCB_KICAD_CLI", "").strip()
    if env_cli and os.access(env_cli, os.X_OK):
        return env_cli
    for name in ("kicad10-cli", "kicad-cli"):
        hit = shutil.which(name)
        if hit:
            return hit
    local_bin = Path.home() / ".local" / "bin" / "kicad10-cli"
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
        return str(local_bin)
    return None


def _extract_sch_netlist_via_cli(sch_path: Path, project_dir: Path, kicad_cli: str, tx: Any) -> dict[str, Any] | None:
    """Export KiCad XML netlist from `.kicad_sch` in an isolated temp dir with full local symbol libs."""
    with tempfile.TemporaryDirectory(prefix="pcbx_sync_sch_") as td:
        tmp_dir = Path(td)
        # Copy all schematics under project_dir preserving relative paths
        for sf in sorted(project_dir.rglob("*.kicad_sch")):
            if not sf.is_file():
                continue
            parts_low = {p.lower() for p in sf.relative_to(project_dir).parts[:-1]}
            if parts_low & {"archive", "archives", "backup", "backups", ".pcbx", ".git"}:
                continue
            rel = sf.relative_to(project_dir)
            dst = tmp_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(sf, dst)
        for ext in ("*.kicad_pro", "*.kicad_sym", "sym-lib-table"):
            for aux in project_dir.glob(ext):
                if aux.is_file():
                    shutil.copy2(aux, tmp_dir / aux.name)
        sym_table = project_dir / "sym-lib-table"
        if sym_table.is_file():
            for src, rel in tx._extract_local_lib_table_paths(sym_table, project_dir):
                dst = tmp_dir / rel
                if src.is_dir():
                    shutil.copytree(src, dst, dirs_exist_ok=True)
                elif src.is_file():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dst)
        for ldir_name in ("library", "libs", "lib"):
            src_ldir = project_dir / ldir_name
            if src_ldir.is_dir():
                shutil.copytree(src_ldir, tmp_dir / ldir_name, dirs_exist_ok=True)
        try:
            sch_rel = sch_path.resolve().relative_to(project_dir.resolve())
        except ValueError:
            sch_rel = Path(sch_path.name)
            shutil.copy2(sch_path, tmp_dir / sch_rel)
        xml_out = tmp_dir / "netlist.xml"
        cmd = [
            kicad_cli,
            "sch",
            "export",
            "netlist",
            "--format",
            "kicadxml",
            "--output",
            str(xml_out),
            str(tmp_dir / sch_rel),
        ]
        try:
            proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False, timeout=90)
        except (subprocess.TimeoutExpired, OSError):
            return None
        if proc.returncode != 0 or not xml_out.is_file():
            return None
        try:
            root = ET.parse(xml_out).getroot()
        except ET.ParseError:
            return None

    comps: dict[str, dict[str, Any]] = {}
    for comp in root.findall("./components/comp"):
        ref = (comp.attrib.get("ref") or "").strip()
        if not ref or ref.startswith("#"):
            continue
        val_el = comp.find("value")
        fp_el = comp.find("footprint")
        dnp = comp.find("dnp") is not None
        for prop in comp.findall("property"):
            if (prop.attrib.get("name") or "").strip().lower() == "dnp" and (prop.attrib.get("value") or "").strip().lower() in ("1", "yes", "true", "dnp"):
                dnp = True
        comps[ref] = {
            "ref": ref,
            "value": (val_el.text or "").strip() if val_el is not None else "",
            "footprint": (fp_el.text or "").strip() if fp_el is not None else "",
            "dnp": dnp,
            "pins": {},
        }

    nets: dict[str, list[tuple[str, str]]] = {}
    for net_el in root.findall("./nets/net"):
        nname = (net_el.attrib.get("name") or "").strip()
        if not nname:
            continue
        nodes: list[tuple[str, str]] = []
        for nd in net_el.findall("node"):
            r = (nd.attrib.get("ref") or "").strip()
            p = (nd.attrib.get("pin") or "").strip()
            if r and p:
                nodes.append((r, p))
                if r in comps:
                    comps[r]["pins"][p] = nname
        nets[nname] = nodes

    return {"source": "kicad_cli_xml", "components": comps, "nets": nets}


def _extract_sch_netlist_pure_sexpr(sch_path: Path, sx: Any) -> dict[str, Any]:
    """Pure-Python S-expression schematic parser fallback when `kicad-cli` is unavailable."""
    tree = sx.parse_sexpr(sch_path.read_text(encoding="utf-8", errors="replace"))
    comps: dict[str, dict[str, Any]] = {}
    nets: dict[str, list[tuple[str, str]]] = {}

    for sym in sx.find_children(tree, "symbol"):
        lib_id = sx.child_str(sym, "lib_id")
        if not lib_id:
            continue
        ref = sx.find_property(sym, "Reference").strip()
        if not ref or ref.startswith("#") or ref.endswith("?"):
            continue
        val = sx.find_property(sym, "Value").strip()
        fp = sx.find_property(sym, "Footprint").strip()
        dnp_node = sx.find_child(sym, "dnp")
        dnp = bool(dnp_node and len(dnp_node) >= 2 and sx.atom_str(dnp_node[1]).lower() == "yes")
        pins: dict[str, str] = {}
        for pnode in sx.find_children(sym, "pin"):
            if len(pnode) >= 2:
                pnum = sx.atom_str(pnode[1]).strip()
                if pnum:
                    pins[pnum] = ""
        comps[ref] = {"ref": ref, "value": val, "footprint": fp, "dnp": dnp, "pins": pins}

    for tag in ("label", "global_label", "hierarchical_label"):
        for lbl in sx.find_children(tree, tag):
            if len(lbl) >= 2:
                nname = sx.atom_str(lbl[1]).strip()
                if nname and nname not in nets:
                    nets[nname] = []

    return {"source": "pure_sexpr", "components": comps, "nets": nets}


def _find_footprint_mod_file(fp_id: str, project_dir: Path, tx: Any) -> Path | None:
    """Resolve `Lib:Footprint` to a `.kicad_mod` file from local project libs or KiCad share cache."""
    if not fp_id or ":" not in fp_id:
        return None
    lib_name, fp_name = fp_id.split(":", 1)
    lib_name = lib_name.strip()
    fp_name = fp_name.strip()
    if not lib_name or not fp_name:
        return None
    mod_fname = f"{fp_name}.kicad_mod"

    # 1. Check project fp-lib-table local ${KIPRJMOD} entries
    fp_table = project_dir / "fp-lib-table"
    if fp_table.is_file():
        for src, _ in tx._extract_local_lib_table_paths(fp_table, project_dir):
            if src.is_dir():
                cand = src / mod_fname
                if cand.is_file():
                    return cand.resolve()

    # 2. Check conventional project .pretty directories
    for base in (project_dir, project_dir / "libs", project_dir / "library", project_dir / "lib"):
        if not base.is_dir():
            continue
        cand = base / f"{lib_name}.pretty" / mod_fname
        if cand.is_file():
            return cand.resolve()

    # 3. Check KiCad shared footprints directories
    share_cands: list[Path] = []
    for env_k in ("KICAD_SHARE_DIR", "KCE_SHARE_DIR", "KICAD10_FOOTPRINT_DIR", "KICAD9_FOOTPRINT_DIR"):
        v = os.environ.get(env_k, "").strip()
        if v:
            p = Path(v).expanduser()
            share_cands.append(p)
            share_cands.append(p / "footprints")
    share_cands.extend([Path("/usr/share/kicad/footprints"), Path("/usr/local/share/kicad/footprints")])
    for sdir in share_cands:
        cand = sdir / f"{lib_name}.pretty" / mod_fname
        if cand.is_file():
            return cand.resolve()
    return None


def _build_footprint_node_for_sync(
    comp: dict[str, Any],
    x_mm: float,
    y_mm: float,
    net_name_to_id: dict[str, int],
    project_dir: Path,
    sx: Any,
    tx: Any,
) -> tuple[list[Any], bool]:
    """Load real `.kicad_mod` (or synthesize valid minimal footprint) ready for `.kicad_pcb` insertion."""
    ref = comp["ref"]
    val = comp.get("value") or ref
    fp_id = comp.get("footprint") or "Package_Generic:Generic_2Pin"
    pin_nets: dict[str, str] = dict(comp.get("pins") or {})

    mod_file = _find_footprint_mod_file(fp_id, project_dir, tx)
    if mod_file is not None:
        try:
            fp_node = sx.parse_sexpr(mod_file.read_text(encoding="utf-8", errors="replace"))
            if sx.is_node(fp_node, "footprint"):
                if len(fp_node) >= 2:
                    fp_node[1] = sx.QuotedStr(fp_id)
                _set_or_insert_child(fp_node, "layer", ["layer", sx.QuotedStr("F.Cu")])
                _set_or_insert_child(fp_node, "uuid", ["uuid", sx.QuotedStr(str(uuid.uuid4()))])
                _set_or_insert_child(fp_node, "at", ["at", round(x_mm, 4), round(y_mm, 4), 0])
                # Update Reference / Value properties
                ref_updated = False
                val_updated = False
                for prop in sx.find_children(fp_node, "property"):
                    if len(prop) >= 3:
                        pname = sx.atom_str(prop[1]).lower()
                        if pname == "reference":
                            prop[2] = sx.QuotedStr(ref)
                            ref_updated = True
                        elif pname == "value":
                            prop[2] = sx.QuotedStr(val)
                            val_updated = True
                if not ref_updated:
                    fp_node.append(
                        [
                            "property",
                            sx.QuotedStr("Reference"),
                            sx.QuotedStr(ref),
                            ["at", 0, -2, 0],
                            ["layer", sx.QuotedStr("F.SilkS")],
                            ["uuid", sx.QuotedStr(str(uuid.uuid4()))],
                            ["effects", ["font", ["size", 1.0, 1.0], ["thickness", 0.15]]],
                        ]
                    )
                if not val_updated:
                    fp_node.append(
                        [
                            "property",
                            sx.QuotedStr("Value"),
                            sx.QuotedStr(val),
                            ["at", 0, 2, 0],
                            ["layer", sx.QuotedStr("F.Fab")],
                            ["uuid", sx.QuotedStr(str(uuid.uuid4()))],
                            ["effects", ["font", ["size", 1.0, 1.0], ["thickness", 0.15]]],
                        ]
                    )
                # Assign pad nets
                for pad in sx.find_children(fp_node, "pad"):
                    if len(pad) >= 2:
                        pnum = sx.atom_str(pad[1])
                        nname = pin_nets.get(pnum, "")
                        if nname and nname in net_name_to_id:
                            _set_or_insert_child(pad, "net", ["net", net_name_to_id[nname], sx.QuotedStr(nname)])
                return fp_node, False
        except Exception:
            pass

    # Fallback valid minimal footprint with exact schematic pin numbers
    pin_keys = sorted(pin_nets.keys(), key=lambda k: (int(k) if k.isdigit() else 999999, k))
    if not pin_keys:
        pin_keys = ["1", "2"]
    fp_node: list[Any] = [
        "footprint",
        sx.QuotedStr(fp_id),
        ["layer", sx.QuotedStr("F.Cu")],
        ["uuid", sx.QuotedStr(str(uuid.uuid4()))],
        ["at", round(x_mm, 4), round(y_mm, 4), 0],
        [
            "property",
            sx.QuotedStr("Reference"),
            sx.QuotedStr(ref),
            ["at", 0, -2.0, 0],
            ["layer", sx.QuotedStr("F.SilkS")],
            ["uuid", sx.QuotedStr(str(uuid.uuid4()))],
            ["effects", ["font", ["size", 1.0, 1.0], ["thickness", 0.15]]],
        ],
        [
            "property",
            sx.QuotedStr("Value"),
            sx.QuotedStr(val),
            ["at", 0, 2.0, 0],
            ["layer", sx.QuotedStr("F.Fab")],
            ["uuid", sx.QuotedStr(str(uuid.uuid4()))],
            ["effects", ["font", ["size", 1.0, 1.0], ["thickness", 0.15]]],
        ],
    ]
    pitch = 1.27
    half = (len(pin_keys) - 1) * pitch / 2.0
    for idx_p, pnum in enumerate(pin_keys):
        px = round(idx_p * pitch - half, 4)
        pad_node: list[Any] = [
            "pad",
            sx.QuotedStr(pnum),
            "smd",
            "rect",
            ["at", px, 0, 0],
            ["size", 0.7, 1.0],
            ["layers", sx.QuotedStr("F.Cu"), sx.QuotedStr("F.Paste"), sx.QuotedStr("F.Mask")],
        ]
        nname = pin_nets.get(pnum, "")
        if nname and nname in net_name_to_id:
            pad_node.append(["net", net_name_to_id[nname], sx.QuotedStr(nname)])
        fp_node.append(pad_node)
    return fp_node, True


def apply_sexpr_ops_on_tree(
    tree: list[Any],
    ops_list: list[dict[str, Any]],
    *,
    pcb_path: Path | None = None,
) -> dict[str, Any]:
    """Execute pure-Python S-expression ops directly on a parsed `.kicad_pcb` tree (ZERO SWIG!)."""
    sx, tx = _load_pcbkit_sexpr()
    if not sx.is_node(tree, "kicad_pcb"):
        raise ValueError("S-expression root node must be (kicad_pcb ...)")

    applied: list[dict[str, Any]] = []
    project_dir = pcb_path.resolve().parent if pcb_path else Path.cwd().resolve()

    for idx, spec in enumerate(ops_list):
        if not isinstance(spec, dict) or "op" not in spec:
            raise ValueError(f"Operation #{idx} must be a dict with an 'op' field")
        op = str(spec["op"]).strip()
        if op not in SEXPR_OPS:
            raise ValueError(f"Operation #{idx} '{op}' is not a pure S-expression op (valid: {', '.join(SEXPR_OPS)})")

        if op == "set_refdes":
            ref = str(spec["ref"]).strip()
            fp = _find_fp_node_by_ref(tree, ref, sx)
            ref_node: list[Any] | None = None
            for prop in sx.find_children(fp, "property"):
                if len(prop) >= 3 and sx.atom_str(prop[1]).lower() == "reference":
                    ref_node = prop
                    break
            if ref_node is None:
                for fpt in sx.find_children(fp, "fp_text"):
                    if len(fpt) >= 3 and sx.atom_str(fpt[1]).lower() == "reference":
                        ref_node = fpt
                        break
            if ref_node is None:
                ref_node = [
                    "property",
                    sx.QuotedStr("Reference"),
                    sx.QuotedStr(ref),
                    ["at", 0, -2, 0],
                    ["layer", sx.QuotedStr("F.SilkS")],
                    ["effects", ["font", ["size", 1.0, 1.0], ["thickness", 0.15]]],
                ]
                fp.append(ref_node)

            cur_x, cur_y, cur_rot = sx.parse_at_node(sx.find_child(ref_node, "at"))
            new_x = round(float(spec["x_mm"]), 4) if spec.get("x_mm") is not None else cur_x
            new_y = round(float(spec["y_mm"]), 4) if spec.get("y_mm") is not None else cur_y
            rot_key = next((k for k in ("rot_deg", "rot", "angle_deg") if spec.get(k) is not None), None)
            new_rot = round(float(spec[rot_key]), 4) if rot_key else cur_rot
            if spec.get("x_mm") is not None or spec.get("y_mm") is not None or rot_key is not None:
                old_at = sx.find_child(ref_node, "at")
                unlocked_tail = ["unlocked"] if (old_at and any(sx.atom_str(t) == "unlocked" for t in old_at[3:])) else []
                _set_or_insert_child(ref_node, "at", ["at", new_x, new_y, new_rot, *unlocked_tail])

            new_layer: str | None = None
            if spec.get("layer") is not None or spec.get("side") is not None:
                new_layer = _norm_silk_layer(spec.get("layer"), spec.get("side"))
                _set_or_insert_child(ref_node, "layer", ["layer", sx.QuotedStr(new_layer)])

            if spec.get("height_mm") is not None or spec.get("stroke_mm") is not None:
                _update_effects_font(
                    ref_node,
                    sx,
                    height_mm=float(spec["height_mm"]) if spec.get("height_mm") is not None else None,
                    stroke_mm=float(spec["stroke_mm"]) if spec.get("stroke_mm") is not None else None,
                )

            if "hide" in spec or "hidden" in spec:
                want_hide = bool(spec.get("hide", spec.get("hidden")))
                _set_or_insert_child(ref_node, "hide", ["hide", "yes" if want_hide else "no"])

            applied.append(
                {
                    "index": idx,
                    "op": op,
                    "ref": ref,
                    "x_mm": new_x,
                    "y_mm": new_y,
                    "rot_deg": new_rot,
                    "layer": new_layer or sx.child_str(ref_node, "layer"),
                }
            )

        elif op == "upsert_gr_text":
            text = str(spec["text"])
            match_text = str(spec.get("match_text", text))
            layer_str = _norm_silk_layer(spec.get("layer"), spec.get("side"), default="F.SilkS")
            rot_key = next((k for k in ("rot_deg", "rot", "angle_deg") if spec.get(k) is not None), None)
            h_val = spec.get("height_mm", spec.get("size_mm"))
            s_val = spec.get("stroke_mm", spec.get("thickness_mm"))

            existing: list[Any] | None = None
            fallback_match: list[Any] | None = None
            for gt in sx.find_children(tree, "gr_text"):
                if len(gt) >= 2 and sx.atom_str(gt[1]) == match_text:
                    if sx.child_str(gt, "layer") == layer_str:
                        existing = gt
                        break
                    if fallback_match is None:
                        fallback_match = gt
            target_gt = existing if existing is not None else fallback_match

            if target_gt is not None:
                target_gt[1] = sx.QuotedStr(text)
                cur_x, cur_y, cur_rot = sx.parse_at_node(sx.find_child(target_gt, "at"))
                nx = round(float(spec["x_mm"]), 4) if spec.get("x_mm") is not None else cur_x
                ny = round(float(spec["y_mm"]), 4) if spec.get("y_mm") is not None else cur_y
                nrot = round(float(spec[rot_key]), 4) if rot_key else cur_rot
                if spec.get("x_mm") is not None or spec.get("y_mm") is not None or rot_key is not None:
                    _set_or_insert_child(target_gt, "at", ["at", nx, ny, nrot])
                if spec.get("layer") is not None or spec.get("side") is not None:
                    _set_or_insert_child(target_gt, "layer", ["layer", sx.QuotedStr(layer_str)])
                if h_val is not None or s_val is not None or spec.get("justify") is not None:
                    _update_effects_font(
                        target_gt,
                        sx,
                        height_mm=float(h_val) if h_val is not None else None,
                        stroke_mm=float(s_val) if s_val is not None else None,
                        justify=spec.get("justify"),
                    )
                action = "updated"
            else:
                if spec.get("x_mm") is None or spec.get("y_mm") is None:
                    raise ValueError(f"upsert_gr_text #{idx}: x_mm and y_mm are required when inserting new gr_text '{text}'")
                nx = round(float(spec["x_mm"]), 4)
                ny = round(float(spec["y_mm"]), 4)
                nrot = round(float(spec[rot_key]), 4) if rot_key else 0.0
                h_mm = round(float(h_val), 4) if h_val is not None else 1.0
                s_mm = round(float(s_val), 4) if s_val is not None else 0.15
                new_gt: list[Any] = [
                    "gr_text",
                    sx.QuotedStr(text),
                    ["at", nx, ny, nrot],
                    ["layer", sx.QuotedStr(layer_str)],
                    ["uuid", sx.QuotedStr(str(uuid.uuid4()))],
                    ["effects", ["font", ["size", h_mm, h_mm], ["thickness", s_mm]]],
                ]
                if spec.get("justify"):
                    _update_effects_font(new_gt, sx, justify=spec.get("justify"))
                tree.append(new_gt)
                action = "inserted"

            applied.append(
                {
                    "index": idx,
                    "op": op,
                    "action": action,
                    "text": text,
                    "layer": layer_str,
                    "x_mm": nx,
                    "y_mm": ny,
                }
            )

        elif op == "set_zone_props":
            net_filter = spec.get("net_name") if "net_name" in spec else spec.get("net")
            layer_filter = spec.get("layer")
            name_filter = spec.get("name")
            _, id_to_name = _board_net_maps(tree, sx)
            matched = 0
            for z in sx.find_children(tree, "zone"):
                z_net_name = sx.child_str(z, "net_name")
                if not z_net_name:
                    z_nid, z_nn = sx.parse_net_node(sx.find_child(z, "net"))
                    z_net_name = z_nn or (id_to_name.get(z_nid, "") if z_nid is not None else "")
                z_layers: set[str] = set()
                l_single = sx.child_str(z, "layer")
                if l_single:
                    z_layers.add(l_single)
                l_multi = sx.find_child(z, "layers")
                if l_multi:
                    for tok in l_multi[1:]:
                        z_layers.add(sx.atom_str(tok))
                z_name = sx.child_str(z, "name")

                if net_filter is not None and z_net_name != str(net_filter):
                    continue
                if layer_filter is not None and str(layer_filter) not in z_layers:
                    continue
                if name_filter is not None and z_name != str(name_filter):
                    continue

                matched += 1
                if spec.get("priority") is not None:
                    _set_or_insert_child(z, "priority", ["priority", int(spec["priority"])])

                if spec.get("connect_pads") is not None or spec.get("clearance_mm") is not None:
                    cp = sx.find_child(z, "connect_pads")
                    sub_children: list[Any] = []
                    existing_mode: str | None = None
                    if cp is not None:
                        for item in cp[1:]:
                            if isinstance(item, list):
                                sub_children.append(item)
                            elif existing_mode is None:
                                existing_mode = sx.atom_str(item)
                    if spec.get("clearance_mm") is not None:
                        cl_val = round(float(spec["clearance_mm"]), 4)
                        replaced_cl = False
                        for ci, ch in enumerate(sub_children):
                            if ch and ch[0] == "clearance":
                                sub_children[ci] = ["clearance", cl_val]
                                replaced_cl = True
                                break
                        if not replaced_cl:
                            sub_children.append(["clearance", cl_val])
                    if spec.get("connect_pads") is not None:
                        raw_cp = spec["connect_pads"]
                        if isinstance(raw_cp, bool):
                            mode_tok: str | None = "yes" if raw_cp else "no"
                        else:
                            s_cp = str(raw_cp).strip().lower()
                            if s_cp in ("yes", "solid", "full"):
                                mode_tok = "yes"
                            elif s_cp == "no":
                                mode_tok = "no"
                            elif s_cp in ("thermal", "thermal_reliefs", "thermal_relief"):
                                mode_tok = None
                            else:
                                mode_tok = str(raw_cp).strip()
                    else:
                        mode_tok = existing_mode
                    new_cp: list[Any] = ["connect_pads"]
                    if mode_tok is not None:
                        new_cp.append(mode_tok)
                    new_cp.extend(sub_children)
                    _set_or_insert_child(z, "connect_pads", new_cp)

                if spec.get("min_thickness_mm") is not None:
                    _set_or_insert_child(z, "min_thickness", ["min_thickness", round(float(spec["min_thickness_mm"]), 4)])
                if spec.get("thermal_bridge_width_mm") is not None:
                    _set_or_insert_child(
                        z, "thermal_bridge_width", ["thermal_bridge_width", round(float(spec["thermal_bridge_width_mm"]), 4)]
                    )
                if spec.get("thermal_gap_mm") is not None:
                    _set_or_insert_child(z, "thermal_gap", ["thermal_gap", round(float(spec["thermal_gap_mm"]), 4)])

            applied.append(
                {
                    "index": idx,
                    "op": op,
                    "net_name": net_filter,
                    "layer": layer_filter,
                    "matched_zones": matched,
                }
            )

        elif op == "set_3d_model":
            raw_refs = [str(spec["ref"])] if spec.get("ref") else [str(r) for r in (spec.get("refs") or [])]
            if not raw_refs:
                raise ValueError(f"set_3d_model #{idx}: 'ref' or 'refs' is required")
            model_path = str(spec.get("path") or spec.get("model") or spec.get("model_path") or "").strip()
            if not model_path:
                raise ValueError(f"set_3d_model #{idx}: 'path' (or 'model') is required")

            def _vec3(raw_v: Any, default_v: tuple[float, float, float]) -> tuple[float | int, float | int, float | int]:
                if isinstance(raw_v, (list, tuple)) and len(raw_v) == 3:
                    vals = [float(x) for x in raw_v]
                    return tuple(int(v) if v == int(v) else round(v, 4) for v in vals)  # type: ignore[return-value]
                return default_v

            off = _vec3(spec.get("offset"), (0, 0, 0))
            scl = _vec3(spec.get("scale"), (1, 1, 1))
            rot = _vec3(spec.get("rotate"), (0, 0, 0))
            replace_existing = bool(spec.get("replace", True))

            updated_refs: list[str] = []
            for ref in raw_refs:
                fp = _find_fp_node_by_ref(tree, ref, sx)
                model_node = [
                    "model",
                    sx.QuotedStr(model_path),
                    ["offset", ["xyz", off[0], off[1], off[2]]],
                    ["scale", ["xyz", scl[0], scl[1], scl[2]]],
                    ["rotate", ["xyz", rot[0], rot[1], rot[2]]],
                ]
                if replace_existing:
                    fp[1:] = [ch for ch in fp[1:] if not (isinstance(ch, list) and ch and ch[0] == "model")]
                    fp.append(model_node)
                else:
                    replaced = False
                    for ci in range(1, len(fp)):
                        ch = fp[ci]
                        if isinstance(ch, list) and len(ch) >= 2 and ch[0] == "model" and sx.atom_str(ch[1]) == model_path:
                            fp[ci] = model_node
                            replaced = True
                            break
                    if not replaced:
                        fp.append(model_node)
                updated_refs.append(ref)

            applied.append({"index": idx, "op": op, "refs": updated_refs, "path": model_path, "offset": list(off)})

        elif op == "merge_copper_from_pcb":
            raw_src = str(spec.get("source_pcb") or spec.get("src_pcb") or spec.get("from_pcb") or "").strip()
            if not raw_src:
                raise ValueError(f"merge_copper_from_pcb #{idx}: 'source_pcb' is required")
            src_p = Path(raw_src)
            if not src_p.is_absolute():
                src_p = (project_dir / src_p).resolve()
            if not src_p.is_file():
                raise FileNotFoundError(f"Source PCB not found for merge_copper_from_pcb: {src_p}")
            src_tree = sx.parse_sexpr(src_p.read_text(encoding="utf-8", errors="replace"))
            if not sx.is_node(src_tree, "kicad_pcb"):
                raise ValueError(f"Source file is not a valid kicad_pcb: {src_p}")

            dst_name_to_id, dst_id_to_name = _board_net_maps(tree, sx)
            _, src_id_to_name = _board_net_maps(src_tree, sx)

            raw_nets = spec.get("nets")
            if raw_nets and raw_nets != ["*"] and raw_nets != "*":
                target_nets: set[str] | None = {str(n) for n in raw_nets}
                missing_nets = sorted(n for n in target_nets if n not in dst_name_to_id)
                if missing_nets:
                    raise ValueError(f"merge_copper_from_pcb #{idx}: unknown net(s) in destination PCB: {missing_nets}")
            else:
                target_nets = None

            merge_tags: set[str] = set()
            if bool(spec.get("include_segments", True)):
                merge_tags.add("segment")
            if bool(spec.get("include_arcs", True)):
                merge_tags.add("arc")
            if bool(spec.get("include_vias", True)):
                merge_tags.add("via")
            if bool(spec.get("include_zones", True)):
                merge_tags.add("zone")
            preserve_locked = bool(spec.get("preserve_locked", False))

            def _item_net_name(node: list[Any], id_map: dict[int, str]) -> str:
                if node[0] == "zone":
                    zn = sx.child_str(node, "net_name")
                    if zn:
                        return zn
                nid, nname = sx.parse_net_node(sx.find_child(node, "net"))
                if nname:
                    return nname
                return id_map.get(nid, "") if nid is not None else ""

            def _item_is_locked(node: list[Any]) -> bool:
                for ch in node[1:]:
                    if ch == "locked" or (isinstance(ch, list) and ch and ch[0] == "locked" and (len(ch) == 1 or sx.atom_str(ch[1]).lower() == "yes")):
                        return True
                return False

            removed_count = 0
            new_children: list[Any] = []
            for ch in tree[1:]:
                if isinstance(ch, list) and ch and ch[0] in merge_tags:
                    if preserve_locked and _item_is_locked(ch):
                        new_children.append(ch)
                        continue
                    nn = _item_net_name(ch, dst_id_to_name)
                    if target_nets is None or nn in target_nets:
                        removed_count += 1
                        continue
                new_children.append(ch)
            tree[1:] = new_children

            inserted_count = 0
            nets_merged: set[str] = set()
            for ch in src_tree[1:]:
                if not (isinstance(ch, list) and ch and ch[0] in merge_tags):
                    continue
                nn = _item_net_name(ch, src_id_to_name)
                if target_nets is not None and nn not in target_nets:
                    continue
                if nn not in dst_name_to_id:
                    continue
                dst_nid = dst_name_to_id[nn]
                cloned = copy.deepcopy(ch)
                _set_or_insert_child(cloned, "net", ["net", dst_nid])
                if cloned[0] == "zone":
                    _set_or_insert_child(cloned, "net_name", ["net_name", sx.QuotedStr(nn)])
                tree.append(cloned)
                inserted_count += 1
                nets_merged.add(nn)

            applied.append(
                {
                    "index": idx,
                    "op": op,
                    "source_pcb": str(src_p),
                    "removed_count": removed_count,
                    "inserted_count": inserted_count,
                    "nets_merged": sorted(nets_merged),
                }
            )

        elif op == "sync_from_sch":
            raw_sch = spec.get("sch") or spec.get("schematic")
            if raw_sch:
                sch_p = Path(str(raw_sch))
                if not sch_p.is_absolute():
                    sch_p = (project_dir / sch_p).resolve()
            elif pcb_path is not None and pcb_path.with_suffix(".kicad_sch").is_file():
                sch_p = pcb_path.with_suffix(".kicad_sch").resolve()
            else:
                sch_cands = sorted(p for p in project_dir.glob("*.kicad_sch") if p.is_file() and not p.name.startswith("."))
                sch_p = sch_cands[0].resolve() if sch_cands else None
            if sch_p is None or not sch_p.is_file():
                raise FileNotFoundError(f"sync_from_sch #{idx}: schematic .kicad_sch not found (tried {raw_sch or project_dir})")

            kicad_cli = _resolve_kicad_cli_local(spec.get("kicad_cli"))
            netlist = _extract_sch_netlist_via_cli(sch_p, project_dir, kicad_cli, tx) if kicad_cli else None
            if netlist is None or not netlist.get("components"):
                fallback = _extract_sch_netlist_pure_sexpr(sch_p, sx)
                if netlist is None:
                    netlist = fallback
                elif fallback.get("components"):
                    merged_comps = dict(fallback["components"])
                    for nname, nodes in (netlist.get("nets") or {}).items():
                        for r, p in nodes:
                            if r in merged_comps:
                                merged_comps[r]["pins"][p] = nname
                    merged_nets = dict(fallback.get("nets") or {})
                    merged_nets.update(netlist.get("nets") or {})
                    netlist = {"source": "kicad_cli_xml+sexpr", "components": merged_comps, "nets": merged_nets}

            dst_name_to_id, _ = _board_net_maps(tree, sx)
            if "" not in dst_name_to_id:
                dst_name_to_id[""] = 0
                tree.append(["net", 0, sx.QuotedStr("")])
            next_nid = max(dst_name_to_id.values(), default=0) + 1
            nets_added: list[str] = []
            # Insert new (net <id> "<name>") nodes right after last existing net node
            last_net_idx = 0
            for ci, ch in enumerate(tree):
                if isinstance(ch, list) and ch and ch[0] == "net":
                    last_net_idx = ci
            for nname in sorted(netlist["nets"].keys()):
                if nname and nname not in dst_name_to_id:
                    dst_name_to_id[nname] = next_nid
                    last_net_idx += 1
                    tree.insert(last_net_idx, ["net", next_nid, sx.QuotedStr(nname)])
                    next_nid += 1
                    nets_added.append(nname)

            existing_fps: dict[str, list[Any]] = {}
            for fp in sx.find_children(tree, "footprint"):
                r = sx.find_property(fp, "Reference")
                if r:
                    existing_fps[r] = fp

            footprints_updated: list[str] = []
            pads_reassigned = 0
            footprints_added: list[str] = []
            fallback_footprints: list[str] = []

            origin = spec.get("place_origin_mm") or [20.0, 20.0]
            ox, oy = float(origin[0]), float(origin[1])
            grid_step = float(spec.get("grid_step_mm", 10.0))
            added_idx = 0

            for ref in sorted(netlist["components"].keys()):
                comp = netlist["components"][ref]
                if comp.get("dnp"):
                    continue
                if ref in existing_fps:
                    fp = existing_fps[ref]
                    fp_changed = False
                    # Sync Value
                    new_val = comp.get("value") or ""
                    if new_val:
                        for prop in sx.find_children(fp, "property"):
                            if len(prop) >= 3 and sx.atom_str(prop[1]).lower() == "value":
                                if sx.atom_str(prop[2]) != new_val:
                                    prop[2] = sx.QuotedStr(new_val)
                                    fp_changed = True
                                break
                    # Sync pad nets (only when authoritative netlist has pin->net info)
                    pin_nets: dict[str, str] = comp.get("pins") or {}
                    if netlist["source"] == "kicad_cli_xml" or any(pin_nets.values()):
                        for pad in sx.find_children(fp, "pad"):
                            if len(pad) < 2:
                                continue
                            pnum = sx.atom_str(pad[1])
                            want_net = pin_nets.get(pnum, "")
                            cur_nid, cur_nname = sx.parse_net_node(sx.find_child(pad, "net"))
                            if want_net and want_net in dst_name_to_id:
                                want_id = dst_name_to_id[want_net]
                                if cur_nid != want_id or cur_nname != want_net:
                                    _set_or_insert_child(pad, "net", ["net", want_id, sx.QuotedStr(want_net)])
                                    pads_reassigned += 1
                                    fp_changed = True
                            elif netlist["source"] == "kicad_cli_xml" and cur_nname:
                                _set_or_insert_child(pad, "net", ["net", 0, sx.QuotedStr("")])
                                pads_reassigned += 1
                                fp_changed = True
                    if fp_changed:
                        footprints_updated.append(ref)
                else:
                    col = added_idx % 8
                    row = added_idx // 8
                    added_idx += 1
                    fx = ox + col * grid_step
                    fy = oy + row * grid_step
                    fp_node, used_fallback = _build_footprint_node_for_sync(
                        comp, fx, fy, dst_name_to_id, project_dir, sx, tx
                    )
                    tree.append(fp_node)
                    footprints_added.append(ref)
                    if used_fallback:
                        fallback_footprints.append(ref)

            applied.append(
                {
                    "index": idx,
                    "op": op,
                    "sch": str(sch_p),
                    "netlist_source": netlist["source"],
                    "nets_added": nets_added,
                    "footprints_added": footprints_added,
                    "footprints_updated": footprints_updated,
                    "pads_reassigned": pads_reassigned,
                    "fallback_footprints": fallback_footprints,
                }
            )

    return {"op_count": len(applied), "applied": applied}


def save_sexpr_atomic(tree: list[Any], path: str | Path) -> Path:
    """Serialize S-expr `.kicad_pcb` tree atomically with reload parse verification & permission preservation."""
    sx, _ = _load_pcbkit_sexpr()
    dest = Path(path).resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)
    text = sx.dumps_sexpr(tree) + "\n"
    # Verify round-trip parse BEFORE touching disk
    reparsed = sx.parse_sexpr(text, strict=True)
    if not sx.is_node(reparsed, "kicad_pcb"):
        raise IOError("Serialized S-expression failed reload verification")

    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.stem}_", suffix=".kicad_pcb", dir=str(dest.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        if dest.is_file():
            shutil.copymode(str(dest), str(tmp_path))
        else:
            os.chmod(tmp_path, 0o644)
        # Re-read and verify strict parse on written temp file
        check_tree = sx.parse_sexpr(tmp_path.read_text(encoding="utf-8"), strict=True)
        if not sx.is_node(check_tree, "kicad_pcb"):
            raise IOError(f"Temp PCB failed S-expression reload verification: {tmp_path}")
        os.replace(tmp_path, dest)
        return dest
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def apply_sexpr_ops(
    pcb_path: str | Path,
    ops_list: list[dict[str, Any]],
    *,
    out_path: str | Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Load `.kicad_pcb` as S-expression, execute `SEXPR_OPS`, and atomically save (unless `dry_run`)."""
    sx, _ = _load_pcbkit_sexpr()
    src = Path(pcb_path).resolve()
    if not src.is_file():
        raise FileNotFoundError(f"Input .kicad_pcb file not found: {src}")
    tree = sx.parse_sexpr(src.read_text(encoding="utf-8", errors="replace"), strict=True)
    summary = apply_sexpr_ops_on_tree(tree, ops_list, pcb_path=src)
    dest = Path(out_path).resolve() if out_path else src
    if not dry_run:
        save_sexpr_atomic(tree, dest)
    return summary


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

        # v7.2.0 Pure-Python S-expression ops self-test (all 6 new ops, zero SWIG!)
        sx, _ = _load_pcbkit_sexpr()
        dst_pcb = tmp / "sexpr_dst.kicad_pcb"
        src_pcb = tmp / "sexpr_src.kicad_pcb"
        sch_file = tmp / "sexpr_dst.kicad_sch"
        dst_pcb.write_text(
            '(kicad_pcb (version 20241229) (generator "synthetic")\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (37 "F.SilkS" user) (36 "B.SilkS" user))\n'
            '  (net 0 "") (net 1 "VCC") (net 2 "GND")\n'
            '  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 10 10 0)\n'
            '    (property "Reference" "R1" (at 0 -2 0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))\n'
            '    (property "Value" "10k" (at 0 2 0) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))\n'
            '    (pad "1" smd rect (at -0.8 0 0) (size 0.8 0.9) (layers "F.Cu") (net 1 "VCC"))\n'
            '    (pad "2" smd rect (at 0.8 0 0) (size 0.8 0.9) (layers "F.Cu") (net 2 "GND"))\n'
            '  )\n'
            '  (segment (start 10 10) (end 12 10) (width 0.2) (layer "F.Cu") (net 1))\n'
            '  (zone (net 2) (net_name "GND") (layer "B.Cu") (priority 0) (connect_pads (clearance 0.2)) (polygon (pts (xy 0 0) (xy 20 0) (xy 20 20) (xy 0 20))))\n'
            ')\n',
            encoding="utf-8",
        )
        src_pcb.write_text(
            '(kicad_pcb (version 20241229) (generator "synthetic")\n'
            '  (net 0 "") (net 5 "VCC") (net 6 "GND")\n'
            '  (segment (start 10 10) (end 18 10) (width 0.35) (layer "F.Cu") (net 5))\n'
            '  (via (at 18 10) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 5))\n'
            ')\n',
            encoding="utf-8",
        )
        sch_file.write_text(
            '(kicad_sch (version 20231120)\n'
            '  (symbol (lib_id "Device:R") (at 10 10 0)\n'
            '    (property "Reference" "R1" (at 0 0 0))\n'
            '    (property "Value" "4.7k" (at 0 1 0))\n'
            '    (property "Footprint" "Resistor_SMD:R_0603" (at 0 2 0))\n'
            '    (pin "1" (uuid "1")) (pin "2" (uuid "2"))\n'
            '  )\n'
            '  (symbol (lib_id "Device:C") (at 20 10 0)\n'
            '    (property "Reference" "C1" (at 0 0 0))\n'
            '    (property "Value" "100nF" (at 0 1 0))\n'
            '    (property "Footprint" "Capacitor_SMD:C_0603" (at 0 2 0))\n'
            '    (pin "1" (uuid "3")) (pin "2" (uuid "4"))\n'
            '  )\n'
            '  (label "SIG_NEW" (at 15 10 0))\n'
            ')\n',
            encoding="utf-8",
        )
        sx_ops = [
            {"op": "set_refdes", "ref": "R1", "x_mm": 0.5, "y_mm": -1.8, "rot_deg": 90, "layer": "F.SilkS"},
            {"op": "upsert_gr_text", "text": "REV 1.0", "x_mm": 5.0, "y_mm": 5.0, "layer": "F.SilkS", "height_mm": 1.2, "stroke_mm": 0.18},
            {"op": "set_zone_props", "net_name": "GND", "layer": "B.Cu", "priority": 2, "connect_pads": "yes"},
            {"op": "set_3d_model", "ref": "R1", "path": "${KICAD10_3DMODEL_DIR}/Resistor_SMD.3dshapes/R_0603.step"},
            {"op": "merge_copper_from_pcb", "source_pcb": str(src_pcb), "nets": ["VCC"], "include_zones": False},
            {"op": "sync_from_sch", "sch": str(sch_file)},
        ]
        sx_res = apply_sexpr_ops(dst_pcb, sx_ops)
        assert sx_res["op_count"] == 6
        rt_tree = sx.parse_sexpr(dst_pcb.read_text(encoding="utf-8"), strict=True)
        r1_node = _find_fp_node_by_ref(rt_tree, "R1", sx)
        assert sx.find_child(r1_node, "model") is not None
        assert any(sx.atom_str(g[1]) == "REV 1.0" for g in sx.find_children(rt_tree, "gr_text"))
        z_node = sx.find_child(rt_tree, "zone")
        assert sx.child_str(z_node, "priority") == "2"
        assert sx.child_str(z_node, "connect_pads") == "yes"
        assert len(sx.find_children(rt_tree, "via")) == 1
        assert _find_fp_node_by_ref(rt_tree, "C1", sx) is not None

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
            "all_6_pure_sexpr_ops",
            "atomic_save_copymode_no_ghost_pro",
        ],
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Safe KiCad 9/10 SWIG & pure S-expr atomic PCB editor")
    ap.add_argument("--self-test", action="store_true", help="Run built-in self-test")
    ap.add_argument("--pcb", type=str, help="Input .kicad_pcb file")
    ap.add_argument("--ops", type=str, help="JSON file containing ops list (or {\"ops\": [...]})")
    ap.add_argument("--sync-sch", type=str, default=None, help="Shortcut: run sync_from_sch op against this .kicad_sch")
    ap.add_argument("--out", type=str, default=None, help="Output .kicad_pcb path (default: atomic in-place)")
    ap.add_argument("--dry-run", action="store_true", help="Apply ops in memory without saving to disk")
    args = ap.parse_args()

    if args.self_test:
        print(json.dumps(self_test(), indent=2))
        sys.exit(0)

    if not args.pcb or (not args.ops and not args.sync_sch):
        print(
            json.dumps(
                {
                    "status": "VALIDATION_INCOMPLETE",
                    "exit_code": 4,
                    "error": "--pcb and (--ops or --sync-sch) are required unless --self-test is given",
                },
                indent=2,
            )
        )
        sys.exit(4)

    try:
        if args.sync_sch:
            ops_list: list[dict[str, Any]] = [{"op": "sync_from_sch", "sch": str(Path(args.sync_sch).resolve())}]
        else:
            ops_path = Path(args.ops).resolve()
            if not ops_path.is_file():
                raise FileNotFoundError(f"Ops JSON file not found: {ops_path}")
            raw_ops = json.loads(ops_path.read_text(encoding="utf-8"))
            ops_list = raw_ops["ops"] if isinstance(raw_ops, dict) and "ops" in raw_ops else raw_ops
            if not isinstance(ops_list, list):
                raise ValueError('ops JSON must be a list or {"ops": [...]}')

        for idx, spec in enumerate(ops_list):
            if not isinstance(spec, dict) or "op" not in spec:
                raise ValueError(f"Operation #{idx} must be a dict with an 'op' field")
            if str(spec["op"]).strip() not in VALID_OPS:
                raise ValueError(f"Unsupported op #{idx}: '{spec['op']}' (valid: {', '.join(VALID_OPS)})")

        needs_swig = any(str(spec["op"]).strip() in SWIG_OPS for spec in ops_list)
        needs_sexpr = any(str(spec["op"]).strip() in SEXPR_OPS for spec in ops_list)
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

    pn = _get_pcbnew() if needs_swig else None
    if needs_swig and pn is None:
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
        pcb_path = Path(args.pcb).resolve()
        if not pcb_path.is_file():
            raise FileNotFoundError(f"Input .kicad_pcb file not found: {pcb_path}")
        out_path = Path(args.out).resolve() if args.out else pcb_path

        if not needs_swig:
            # Pure-Python S-expression execution (zero SWIG, zero segfaults!)
            summary = apply_sexpr_ops(pcb_path, ops_list, out_path=out_path, dry_run=bool(args.dry_run))
        elif not needs_sexpr:
            board = pn.LoadBoard(str(pcb_path))
            if board is None:
                raise IOError(f"pcbnew.LoadBoard returned None for {pcb_path}")
            summary = apply_ops(board, ops_list)
            if not args.dry_run:
                save_atomic(board, out_path)
        else:
            # Mixed SWIG + S-expression ops executed in exact declared order
            with tempfile.TemporaryDirectory(prefix="pcbx_mixed_edit_") as td:
                cur_file = Path(td) / pcb_path.name
                shutil.copy2(pcb_path, cur_file)
                all_applied: list[dict[str, Any]] = []
                i = 0
                while i < len(ops_list):
                    is_sx = str(ops_list[i]["op"]).strip() in SEXPR_OPS
                    batch: list[dict[str, Any]] = []
                    while i < len(ops_list) and (str(ops_list[i]["op"]).strip() in SEXPR_OPS) == is_sx:
                        batch.append(ops_list[i])
                        i += 1
                    if is_sx:
                        sub_s = apply_sexpr_ops(cur_file, batch, out_path=cur_file, dry_run=False)
                    else:
                        board = pn.LoadBoard(str(cur_file))
                        if board is None:
                            raise IOError(f"pcbnew.LoadBoard returned None for {cur_file}")
                        sub_s = apply_ops(board, batch)
                        save_atomic(board, cur_file)
                    all_applied.extend(sub_s.get("applied") or [])
                summary = {"op_count": len(all_applied), "applied": all_applied}
                if not args.dry_run:
                    # Verify reload via pcbnew before atomic replace
                    reloaded = pn.LoadBoard(str(cur_file))
                    if reloaded is None:
                        raise IOError("Mixed edit output failed pcbnew.LoadBoard reload check")
                    save_atomic(reloaded, out_path)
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

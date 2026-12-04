#!/usr/bin/env python3
"""Senior-EE Visual Signoff Pack Generator (`visual_inspect_pack.py`).

Invoked via `pcbx inspect --project-dir . [--out-dir verify/visual_pack] [--pcb FILE] [--sch FILE]`.

Generates a self-contained visual inspection pack:
  - `schematic.png` (high-res rendered schematic, stitched if multi-page)
  - Separate per-layer copper PNGs: `layer_F_Cu.png`, `layer_B_Cu.png`, plus
    `layer_In1_Cu.png`, `layer_In2_Cu.png`, ... for 4+ layer boards
  - `ratsnest_overlay.png`: `F.Cu,B.Cu,Edge.Cuts` with bright magenta lines
    and markers for EVERY `unconnected_items` open from DRC
  - Standardized orthographic `render_top.png` and `render_bottom.png`
  - Auto zoom crops under `crops/`:
      - `crops/connectors_grid.png`: zoomed tiles of every edge connector (`J*`)
      - `crops/worst_silk_grid.png`: zoomed tiles of top-5 farthest RefDes placements
  - `visual_pack_manifest.json` with artifact paths, counts (`opens`,
    `missing_3d_models`, `refdes_max_dist_mm`), and `next_actions` pointing to
    `references/VISUAL_SIGNOFF.md`.

Gracefully records missing optional render tools (`kicad-cli`, `pdftoppm`, `PIL`)
without crashing. Blocks with `OPENS_BLOCK_EXPORT` (exit 3) when `--fail-on-opens`
is passed and `opens > 0`.

Semantic Exit Codes (pcb.report.v7):
  0 = PASS
  1 = TOOL_MISSING
  3 = DESIGN_VIOLATION
  4 = VALIDATION_INCOMPLETE
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


# ---------------------------------------------------------------------------
# Bootstrap pure-stdlib pcbkit import
# ---------------------------------------------------------------------------


def _bootstrap_pcbkit() -> None:
    candidates: list[Path] = []
    env_core = os.environ.get("PCBX_CORE_DIR", "").strip()
    if env_core:
        candidates.append(Path(env_core).expanduser())
    here = Path(__file__).resolve()
    if len(here.parents) >= 4:
        candidates.append(here.parents[3] / "core")
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    data_home = Path(xdg).expanduser() if xdg else (Path.home() / ".local" / "share")
    candidates.append(data_home / "pcb-agent-skills" / "core")
    for c in candidates:
        if (c / "pcbkit" / "__init__.py").is_file():
            s = str(c.resolve())
            if s not in sys.path:
                sys.path.insert(0, s)
            return


_bootstrap_pcbkit()

from pcbkit import report, sexpr  # noqa: E402

try:
    from PIL import Image, ImageDraw, ImageFont  # type: ignore
    HAS_PIL = True
except Exception:
    Image = None  # type: ignore
    ImageDraw = None  # type: ignore
    ImageFont = None  # type: ignore
    HAS_PIL = False


SCHEMA_VERSION = "pcb.visual_pack.v1"
TOOL_NAME = "visual_inspect_pack.py"

NON_ELECTRICAL_REF_RE = re.compile(r"^(?:H|MH|FID|TP|MP|G|LOGO|NT|REF|MECH)\d*$", re.IGNORECASE)
CONNECTOR_REF_RE = re.compile(r"^J\d+[A-Z]?$", re.IGNORECASE)


def _resolve_kicad_cli() -> str | None:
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


def _discover_pcb(project_dir: Path, explicit_pcb: Path | None) -> Path | None:
    if explicit_pcb is not None:
        return explicit_pcb.resolve() if explicit_pcb.is_file() else None
    p = report.discover_pcb(project_dir, strict=False)
    if p is not None:
        return p
    pcbs = sorted(
        x for x in project_dir.glob("*.kicad_pcb")
        if x.is_file() and not report.is_ignored_kicad_filename(x.name)
    )
    return pcbs[0].resolve() if pcbs else None


def _discover_root_sch(project_dir: Path, explicit_sch: Path | None, pcb_path: Path | None) -> Path | None:
    if explicit_sch is not None:
        return explicit_sch.resolve() if explicit_sch.is_file() else None
    schs = sorted(
        x for x in project_dir.glob("*.kicad_sch")
        if x.is_file() and not report.is_ignored_kicad_filename(x.name)
    )
    if not schs:
        return None
    if len(schs) == 1:
        return schs[0].resolve()
    pros = sorted(
        x for x in project_dir.glob("*.kicad_pro")
        if x.is_file() and not report.is_ignored_kicad_filename(x.name)
    )
    if len(pros) == 1:
        cand = project_dir / f"{pros[0].stem}.kicad_sch"
        if cand in schs:
            return cand.resolve()
    if pcb_path is not None:
        cand = project_dir / f"{pcb_path.stem}.kicad_sch"
        if cand in schs:
            return cand.resolve()
    referenced: set[Path] = set()
    for s in schs:
        try:
            tree = sexpr.parse_sexpr(s.read_text(encoding="utf-8", errors="replace"), strict=False)
            for sh in sexpr.find_children(tree, "sheet"):
                sf = sexpr.find_property(sh, "Sheetfile")
                if sf:
                    referenced.add((s.parent / sf).resolve())
        except Exception:
            continue
    roots = [s for s in schs if s.resolve() not in referenced]
    return (roots[0] if roots else schs[0]).resolve()


def _is_hidden_prop(prop_node: list[Any]) -> bool:
    hide_node = sexpr.find_child(prop_node, "hide")
    if hide_node is not None:
        if len(hide_node) == 1 or sexpr.atom_str(hide_node[1]).lower() in ("yes", "true", "1"):
            return True
    eff = sexpr.find_child(prop_node, "effects")
    if eff is not None:
        for tok in eff[1:]:
            if isinstance(tok, str) and tok.lower() == "hide":
                return True
            if isinstance(tok, list) and tok and tok[0] == "hide":
                if len(tok) == 1 or sexpr.atom_str(tok[1]).lower() in ("yes", "true", "1"):
                    return True
    return False


def _local_to_board(fx: float, fy: float, frot_deg: float, dx: float, dy: float) -> tuple[float, float]:
    rad = math.radians(frot_deg)
    c, s = math.cos(rad), math.sin(rad)
    return (fx + dx * c + dy * s, fy - dx * s + dy * c)


def _parse_pcb_geometry(pcb_path: Path) -> dict[str, Any]:
    """Parse copper layers, Edge.Cuts bbox, footprints, 3D model stats, connectors, and RefDes distances."""
    text = pcb_path.read_text(encoding="utf-8", errors="replace")
    tree = sexpr.parse_sexpr(text, strict=False)

    # 1. Copper layers
    copper_layers: list[str] = []
    layers_node = sexpr.find_child(tree, "layers")
    if layers_node is not None:
        for item in layers_node[1:]:
            if isinstance(item, list) and len(item) >= 2:
                lname = sexpr.atom_str(item[1])
                if lname.endswith(".Cu"):
                    copper_layers.append(lname)
    if not copper_layers:
        copper_layers = ["F.Cu", "B.Cu"]

    # Order: F.Cu, In1.Cu, In2.Cu, ..., B.Cu
    def _layer_sort_key(name: str) -> tuple[int, int, str]:
        if name == "F.Cu":
            return (0, 0, name)
        if name == "B.Cu":
            return (2, 0, name)
        m = re.match(r"In(\d+)\.Cu", name)
        return (1, int(m.group(1)) if m else 99, name)

    copper_layers = sorted(set(copper_layers), key=_layer_sort_key)

    # 2. Board Edge.Cuts bounding box
    edge_xs: list[float] = []
    edge_ys: list[float] = []

    def _collect_edge_node(node: list[Any], ox: float = 0.0, oy: float = 0.0, orot: float = 0.0) -> None:
        tag = sexpr.atom_str(node[0])
        if sexpr.child_str(node, "layer") != "Edge.Cuts":
            return
        if tag in ("gr_line", "gr_rect", "fp_line", "fp_rect"):
            for k in ("start", "end"):
                ch = sexpr.find_child(node, k)
                if ch is not None and len(ch) >= 3:
                    lx, ly = sexpr.atom_float(ch[1]), sexpr.atom_float(ch[2])
                    wx, wy = _local_to_board(ox, oy, orot, lx, ly) if (ox or oy or orot) else (lx, ly)
                    edge_xs.append(wx)
                    edge_ys.append(wy)
        elif tag in ("gr_arc", "fp_arc"):
            for k in ("start", "mid", "end"):
                ch = sexpr.find_child(node, k)
                if ch is not None and len(ch) >= 3:
                    lx, ly = sexpr.atom_float(ch[1]), sexpr.atom_float(ch[2])
                    wx, wy = _local_to_board(ox, oy, orot, lx, ly) if (ox or oy or orot) else (lx, ly)
                    edge_xs.append(wx)
                    edge_ys.append(wy)
        elif tag in ("gr_circle", "fp_circle"):
            c_ch = sexpr.find_child(node, "center")
            e_ch = sexpr.find_child(node, "end")
            if c_ch is not None and e_ch is not None and len(c_ch) >= 3 and len(e_ch) >= 3:
                cx, cy = sexpr.atom_float(c_ch[1]), sexpr.atom_float(c_ch[2])
                ex, ey = sexpr.atom_float(e_ch[1]), sexpr.atom_float(e_ch[2])
                r = math.hypot(ex - cx, ey - cy)
                wx, wy = _local_to_board(ox, oy, orot, cx, cy) if (ox or oy or orot) else (cx, cy)
                edge_xs.extend([wx - r, wx + r])
                edge_ys.extend([wy - r, wy + r])
        elif tag in ("gr_poly", "fp_poly"):
            pts = sexpr.find_child(node, "pts")
            if pts is not None:
                for xy in sexpr.find_children(pts, "xy"):
                    if len(xy) >= 3:
                        lx, ly = sexpr.atom_float(xy[1]), sexpr.atom_float(xy[2])
                        wx, wy = _local_to_board(ox, oy, orot, lx, ly) if (ox or oy or orot) else (lx, ly)
                        edge_xs.append(wx)
                        edge_ys.append(wy)

    for ch in tree[1:]:
        if isinstance(ch, list) and ch:
            _collect_edge_node(ch)

    # 3. Footprints: RefDes tether distance, connectors, 3D models
    footprints: list[dict[str, Any]] = []
    connectors: list[dict[str, Any]] = []
    missing_3d_refs: list[str] = []

    for fp in sexpr.find_children(tree, "footprint"):
        fx, fy, frot = sexpr.parse_at_node(sexpr.find_child(fp, "at"))
        layer = sexpr.child_str(fp, "layer") or "F.Cu"
        side = "bottom" if layer.startswith("B.") else "top"
        ref = sexpr.find_property(fp, "Reference") or ""
        val = sexpr.find_property(fp, "Value") or ""

        # Check Edge.Cuts primitives inside footprints
        for ch in fp[1:]:
            if isinstance(ch, list) and ch:
                _collect_edge_node(ch, fx, fy, frot)

        # Pad bbox in board coordinates
        pad_xs: list[float] = [fx]
        pad_ys: list[float] = [fy]
        for pad in sexpr.find_children(fp, "pad"):
            px, py, _ = sexpr.parse_at_node(sexpr.find_child(pad, "at"))
            sz = sexpr.find_child(pad, "size")
            pw = sexpr.atom_float(sz[1], 0.5) if (sz is not None and len(sz) >= 3) else 0.5
            ph = sexpr.atom_float(sz[2], 0.5) if (sz is not None and len(sz) >= 3) else 0.5
            r_pad = 0.5 * max(pw, ph)
            wx, wy = _local_to_board(fx, fy, frot, px, py)
            pad_xs.extend([wx - r_pad, wx + r_pad])
            pad_ys.extend([wy - r_pad, wy + r_pad])
        pad_bbox = [min(pad_xs), min(pad_ys), max(pad_xs), max(pad_ys)]

        # 3D models (count active visible models)
        models = sexpr.find_children(fp, "model")
        active_models = [m for m in models if not _is_hidden_prop(m) and len(m) >= 2 and sexpr.atom_str(m[1]).strip()]
        attr_node = sexpr.find_child(fp, "attr")
        attr_tokens = {sexpr.atom_str(t).lower() for t in (attr_node[1:] if attr_node else [])}
        is_dnp = "dnp" in attr_tokens or "exclude_from_bom" in attr_tokens
        is_mechanical = bool(NON_ELECTRICAL_REF_RE.match(ref)) or not ref or "board_only" in attr_tokens
        if not is_mechanical and not is_dnp and len(active_models) == 0:
            missing_3d_refs.append(ref)

        # Reference property position & distance
        ref_dist_mm: float | None = None
        ref_abs: list[float] | None = None
        ref_visible = False
        ref_prop: list[Any] | None = None
        for pr in sexpr.find_children(fp, "property"):
            if len(pr) >= 3 and sexpr.atom_str(pr[1]).lower() == "reference":
                ref_prop = pr
                break
        if ref_prop is None:
            for pr in sexpr.find_children(fp, "fp_text"):
                if len(pr) >= 3 and sexpr.atom_str(pr[1]).lower() == "reference":
                    ref_prop = pr
                    break
        if ref_prop is not None and not _is_hidden_prop(ref_prop):
            rx, ry, _ = sexpr.parse_at_node(sexpr.find_child(ref_prop, "at"))
            ref_layer = sexpr.child_str(ref_prop, "layer")
            if "Silk" in ref_layer or not ref_layer:
                ref_visible = True
                ref_dist_mm = math.hypot(rx, ry)
                rax, ray = _local_to_board(fx, fy, frot, rx, ry)
                ref_abs = [round(rax, 3), round(ray, 3)]

        fp_info = {
            "ref": ref,
            "value": val,
            "side": side,
            "layer": layer,
            "at_mm": [round(fx, 3), round(fy, 3)],
            "rot_deg": frot,
            "pad_bbox_mm": [round(v, 3) for v in pad_bbox],
            "model_count": len(active_models),
            "ref_visible": ref_visible,
            "ref_dist_mm": round(ref_dist_mm, 3) if ref_dist_mm is not None else None,
            "ref_abs_mm": ref_abs,
        }
        footprints.append(fp_info)
        if CONNECTOR_REF_RE.match(ref):
            connectors.append(fp_info)

    if edge_xs and edge_ys:
        board_bbox = [min(edge_xs), min(edge_ys), max(edge_xs), max(edge_ys)]
    elif footprints:
        xs = [f["at_mm"][0] for f in footprints]
        ys = [f["at_mm"][1] for f in footprints]
        board_bbox = [min(xs) - 5.0, min(ys) - 5.0, max(xs) + 5.0, max(ys) + 5.0]
    else:
        board_bbox = [0.0, 0.0, 100.0, 100.0]

    visible_ref_fps = [
        f for f in footprints
        if f["ref_visible"] and f["ref_dist_mm"] is not None and not NON_ELECTRICAL_REF_RE.match(f["ref"])
    ]
    visible_ref_fps.sort(key=lambda f: float(f["ref_dist_mm"]), reverse=True)
    refdes_max_dist = float(visible_ref_fps[0]["ref_dist_mm"]) if visible_ref_fps else 0.0

    connectors.sort(key=lambda c: (int(re.sub(r"\D", "", c["ref"]) or "0"), c["ref"]))

    return {
        "copper_layers": copper_layers,
        "board_bbox_mm": [round(v, 3) for v in board_bbox],
        "footprint_count": len(footprints),
        "connectors": connectors,
        "missing_3d_model_refs": sorted(set(missing_3d_refs)),
        "refdes_max_dist_mm": round(refdes_max_dist, 3),
        "worst_refdes": visible_ref_fps[:5],
    }


def _load_or_run_drc_opens(
    project_dir: Path,
    pcb_path: Path,
    kicad_cli: str | None,
    warnings: list[str],
) -> tuple[list[dict[str, Any]], str]:
    """Load unconnected_items from verify/drc.json or run quick kicad-cli pcb drc."""
    drc_data: dict[str, Any] | None = None
    source = "none"

    existing_drc = project_dir / "verify" / "drc.json"
    if existing_drc.is_file():
        try:
            # Prefer existing verify/drc.json when up-to-date vs PCB mtime
            if existing_drc.stat().st_mtime >= pcb_path.stat().st_mtime - 1.0 or not kicad_cli:
                drc_data = json.loads(existing_drc.read_text(encoding="utf-8"))
                source = str(existing_drc)
        except Exception:
            drc_data = None

    if drc_data is None and kicad_cli:
        with tempfile.TemporaryDirectory(prefix="visual_pack_drc_") as td:
            tmp_drc = Path(td) / "drc.json"
            proc = subprocess.run(
                [kicad_cli, "pcb", "drc", "--format", "json", "--units", "mm", "-o", str(tmp_drc), str(pcb_path)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
                timeout=90,
            )
            if tmp_drc.is_file():
                try:
                    drc_data = json.loads(tmp_drc.read_text(encoding="utf-8"))
                    source = "kicad-cli-drc"
                except Exception as exc:
                    warnings.append(f"Failed parsing DRC JSON: {exc}")
            else:
                warnings.append(f"kicad-cli pcb drc produced no JSON (rc={proc.returncode})")

    if not isinstance(drc_data, dict):
        return [], source

    units = str(drc_data.get("coordinate_units", "mm")).lower()
    scale = 25.4 if units in ("in", "inch", "inches") else (0.0254 if units in ("mil", "mils") else 1.0)

    opens: list[dict[str, Any]] = []
    for entry in drc_data.get("unconnected_items") or []:
        if not isinstance(entry, dict):
            continue
        items = entry.get("items") or []
        pts: list[list[float]] = []
        descs: list[str] = []
        for it in items:
            if not isinstance(it, dict):
                continue
            pos = it.get("pos") or {}
            if "x" in pos and "y" in pos:
                pts.append([round(float(pos["x"]) * scale, 3), round(float(pos["y"]) * scale, 3)])
            if it.get("description"):
                descs.append(str(it["description"]))
        # Try to extract net name from `[NET]` in item description
        net_name = ""
        for d in descs:
            m = re.search(r"\[([^\]]+)\]", d)
            if m:
                net_name = m.group(1)
                break
        opens.append(
            {
                "description": str(entry.get("description", "Unconnected item")),
                "net": net_name,
                "points_mm": pts,
                "items": descs[:2],
            }
        )
    return opens, source


def _pdf_to_pngs(pdf_path: Path, out_prefix: Path, pdftoppm: str, dpi: int) -> list[Path]:
    proc = subprocess.run(
        [pdftoppm, "-png", "-r", str(dpi), str(pdf_path), str(out_prefix)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
        timeout=90,
    )
    if proc.returncode != 0:
        return []
    return sorted(out_prefix.parent.glob(f"{out_prefix.name}-*.png"))


def _stitch_vertical(png_paths: list[Path], out_path: Path) -> bool:
    if not png_paths:
        return False
    if len(png_paths) == 1:
        shutil.copy2(png_paths[0], out_path)
        return True
    if not HAS_PIL:
        shutil.copy2(png_paths[0], out_path)
        return True
    imgs = [Image.open(p).convert("RGB") for p in png_paths]
    max_w = max(im.width for im in imgs)
    pad = 12
    total_h = sum(im.height for im in imgs) + pad * (len(imgs) - 1)
    canvas = Image.new("RGB", (max_w, total_h), (240, 240, 240))
    y = 0
    for im in imgs:
        canvas.paste(im, ((max_w - im.width) // 2, y))
        y += im.height + pad
    canvas.save(out_path)
    return True


def _find_content_bbox_px(img: Any, *, transparent_bg: bool = False) -> tuple[int, int, int, int]:
    """Find tight pixel bounding box of board content in a rendered PNG."""
    w, h = img.size
    if transparent_bg and img.mode in ("RGBA", "LA"):
        alpha = img.getchannel("A")
        bbox = alpha.getbbox()
        if bbox:
            return bbox
    rgb = img.convert("RGB")
    corners = [
        rgb.getpixel((2, 2)),
        rgb.getpixel((max(0, w - 3), 2)),
        rgb.getpixel((2, max(0, h - 3))),
        rgb.getpixel((max(0, w - 3), max(0, h - 3))),
    ]
    # Pick the most common corner color (ties broken by highest luminance, i.e. white paper bg)
    bg = max(set(corners), key=lambda c: (corners.count(c), sum(c)))
    # Scan with stride 2 for speed, then refine
    min_x, min_y, max_x, max_y = w, h, 0, 0
    px = rgb.load()
    br, bg_g, bb = bg
    for y in range(0, h, 2):
        for x in range(0, w, 2):
            r, g, b = px[x, y]
            if abs(r - br) + abs(g - bg_g) + abs(b - bb) > 18:
                if x < min_x:
                    min_x = x
                if x > max_x:
                    max_x = x
                if y < min_y:
                    min_y = y
                if y > max_y:
                    max_y = y
    if max_x <= min_x or max_y <= min_y:
        return (0, 0, w, h)
    return (max(0, min_x - 2), max(0, min_y - 2), min(w, max_x + 2), min(h, max_y + 2))


def _mm_to_px(
    x_mm: float,
    y_mm: float,
    board_bbox_mm: list[float],
    content_bbox_px: tuple[int, int, int, int],
    *,
    flip_x: bool = False,
) -> tuple[float, float]:
    bx1, by1, bx2, by2 = board_bbox_mm
    px1, py1, px2, py2 = content_bbox_px
    bw = max(1e-6, bx2 - bx1)
    bh = max(1e-6, by2 - by1)
    u = (bx2 - x_mm) / bw if flip_x else (x_mm - bx1) / bw
    v = (y_mm - by1) / bh
    return (px1 + u * (px2 - px1), py1 + v * (py2 - py1))


def _crop_and_annotate_layer(png_path: Path, label: str, bg_color: tuple[int, int, int] = (24, 32, 48)) -> None:
    if not HAS_PIL or not png_path.is_file():
        return
    im = Image.open(png_path).convert("RGB")
    cx1, cy1, cx2, cy2 = _find_content_bbox_px(im, transparent_bg=False)
    margin = 24
    crop_box = (
        max(0, cx1 - margin),
        max(0, cy1 - margin),
        min(im.width, cx2 + margin),
        min(im.height, cy2 + margin),
    )
    if crop_box[2] - crop_box[0] > 32 and crop_box[3] - crop_box[1] > 32:
        im = im.crop(crop_box)
    # Upscale small board renders cleanly so detail is legible
    if im.width < 1000:
        scale = min(2.5, 1200.0 / max(1, im.width))
        im = im.resize((int(round(im.width * scale)), int(round(im.height * scale))), Image.Resampling.LANCZOS)
    bar_h = 34
    out = Image.new("RGB", (im.width, im.height + bar_h), bg_color)
    out.paste(im, (0, bar_h))
    draw = ImageDraw.Draw(out)
    draw.text((12, 10), label.encode("ascii", "replace").decode("ascii"), fill=(255, 255, 255))
    out.save(png_path)


def _draw_ratsnest_overlay(
    base_png: Path,
    out_png: Path,
    board_bbox_mm: list[float],
    opens: list[dict[str, Any]],
) -> bool:
    if not base_png.is_file():
        return False
    if not HAS_PIL:
        shutil.copy2(base_png, out_png)
        return True

    im_full = Image.open(base_png).convert("RGB")
    cx1, cy1, cx2, cy2 = _find_content_bbox_px(im_full, transparent_bg=False)
    margin = 28
    crop_box = (
        max(0, cx1 - margin),
        max(0, cy1 - margin),
        min(im_full.width, cx2 + margin),
        min(im_full.height, cy2 + margin),
    )
    if crop_box[2] - crop_box[0] > 32 and crop_box[3] - crop_box[1] > 32:
        im = im_full.crop(crop_box)
        content_px = (cx1 - crop_box[0], cy1 - crop_box[1], cx2 - crop_box[0], cy2 - crop_box[1])
    else:
        im = im_full
        content_px = (cx1, cy1, cx2, cy2)

    if im.width < 1000:
        scale = min(2.5, 1200.0 / max(1, im.width))
        im = im.resize((int(round(im.width * scale)), int(round(im.height * scale))), Image.Resampling.LANCZOS)
        content_px = (
            int(round(content_px[0] * scale)),
            int(round(content_px[1] * scale)),
            int(round(content_px[2] * scale)),
            int(round(content_px[3] * scale)),
        )

    draw = ImageDraw.Draw(im)

    magenta = (255, 0, 255)
    yellow = (255, 230, 0)
    black = (0, 0, 0)

    for idx, op in enumerate(opens, start=1):
        pts_mm = op.get("points_mm") or []
        pts_px = [_mm_to_px(p[0], p[1], board_bbox_mm, content_px, flip_x=False) for p in pts_mm]
        if len(pts_px) >= 2:
            p0, p1 = pts_px[0], pts_px[1]
            # Black halo for high contrast, then bright magenta line
            draw.line([p0, p1], fill=black, width=7)
            draw.line([p0, p1], fill=magenta, width=4)
            mx, my = (p0[0] + p1[0]) * 0.5, (p0[1] + p1[1]) * 0.5
            tag = f"#{idx}" + (f" {op['net']}" if op.get("net") else "")
            tag = tag.encode("ascii", "replace").decode("ascii")
            draw.rectangle([mx - 2, my - 12, mx + len(tag) * 6.5 + 4, my + 2], fill=black)
            draw.text((mx + 1, my - 11), tag, fill=yellow)
        for px, py in pts_px:
            r = 10
            draw.ellipse([px - r - 2, py - r - 2, px + r + 2, py + r + 2], outline=black, width=3)
            draw.ellipse([px - r, py - r, px + r, py + r], outline=magenta, width=3)
            draw.ellipse([px - 4, py - 4, px + 4, py + 4], fill=yellow, outline=magenta, width=1)

    bar_h = 40
    bg = (160, 0, 120) if opens else (18, 110, 48)
    banner_txt = (
        f"RATSNEST OVERLAY -- {len(opens)} UNCONNECTED OPEN(S) [MAGENTA = BROKEN NETS]"
        if opens
        else "RATSNEST OVERLAY -- 0 UNCONNECTED OPENS (ALL NETS CONNECTED)"
    )
    out = Image.new("RGB", (im.width, im.height + bar_h), bg)
    out.paste(im, (0, bar_h))
    bdraw = ImageDraw.Draw(out)
    bdraw.text((14, 12), banner_txt, fill=(255, 255, 255))
    out.save(out_png)
    return True


def _make_contact_grid(tiles: list[tuple[Any, str]], out_path: Path, cols: int = 3) -> bool:
    if not HAS_PIL or not tiles:
        return False
    tile_w, tile_h = 420, 420
    header_h = 30
    pad = 10
    rows = math.ceil(len(tiles) / cols)
    grid_w = cols * tile_w + (cols + 1) * pad
    grid_h = rows * (tile_h + header_h) + (rows + 1) * pad
    canvas = Image.new("RGB", (grid_w, grid_h), (28, 30, 36))
    draw = ImageDraw.Draw(canvas)

    for idx, (tile_img, caption) in enumerate(tiles):
        r = idx // cols
        c = idx % cols
        x0 = pad + c * (tile_w + pad)
        y0 = pad + r * (tile_h + header_h + pad)
        draw.rectangle([x0, y0, x0 + tile_w, y0 + header_h], fill=(45, 52, 66))
        safe_cap = caption[:58].replace("\u2013", "-").replace("\u2014", "-").encode("ascii", "replace").decode("ascii")
        draw.text((x0 + 8, y0 + 8), safe_cap, fill=(245, 245, 245))
        resized = tile_img.convert("RGB").resize((tile_w, tile_h), Image.Resampling.LANCZOS)
        canvas.paste(resized, (x0, y0 + header_h))
        draw.rectangle([x0, y0, x0 + tile_w, y0 + header_h + tile_h], outline=(90, 100, 118), width=1)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path)
    return True


def _build_zoom_crops(
    pcb_geo: dict[str, Any],
    render_top: Path | None,
    render_bot: Path | None,
    crops_dir: Path,
) -> dict[str, str | None]:
    result: dict[str, str | None] = {
        "crops_connectors_grid": None,
        "crops_worst_silk_grid": None,
    }
    if not HAS_PIL:
        return result

    top_im = Image.open(render_top).convert("RGBA") if (render_top and render_top.is_file()) else None
    bot_im = Image.open(render_bot).convert("RGBA") if (render_bot and render_bot.is_file()) else None
    if top_im is None and bot_im is None:
        return result

    board_bbox = pcb_geo["board_bbox_mm"]
    top_cbox = _find_content_bbox_px(top_im, transparent_bg=True) if top_im is not None else None
    bot_cbox = _find_content_bbox_px(bot_im, transparent_bg=True) if bot_im is not None else None

    def _crop_region(
        side: str,
        x1_mm: float,
        y1_mm: float,
        x2_mm: float,
        y2_mm: float,
    ) -> tuple[Any, tuple[int, int, int, int], Any, tuple[int, int, int, int], bool] | None:
        use_bot = side == "bottom" and bot_im is not None and bot_cbox is not None
        im = bot_im if use_bot else top_im
        cbox = bot_cbox if use_bot else top_cbox
        if im is None or cbox is None:
            return None
        p1 = _mm_to_px(x1_mm, y1_mm, board_bbox, cbox, flip_x=use_bot)
        p2 = _mm_to_px(x2_mm, y2_mm, board_bbox, cbox, flip_x=use_bot)
        cx1 = max(0, int(math.floor(min(p1[0], p2[0]))))
        cy1 = max(0, int(math.floor(min(p1[1], p2[1]))))
        cx2 = min(im.width, int(math.ceil(max(p1[0], p2[0]))))
        cy2 = min(im.height, int(math.ceil(max(p1[1], p2[1]))))
        # Make crop roughly square
        cw = max(24, cx2 - cx1)
        ch = max(24, cy2 - cy1)
        side_px = max(cw, ch)
        mid_x = (cx1 + cx2) // 2
        mid_y = (cy1 + cy2) // 2
        sq_x1 = max(0, mid_x - side_px // 2)
        sq_y1 = max(0, mid_y - side_px // 2)
        sq_x2 = min(im.width, sq_x1 + side_px)
        sq_y2 = min(im.height, sq_y1 + side_px)
        if sq_x2 - sq_x1 < 8 or sq_y2 - sq_y1 < 8:
            return None
        # Flatten alpha onto clean dark neutral backdrop for crisp visibility
        bg = Image.new("RGB", (sq_x2 - sq_x1, sq_y2 - sq_y1), (36, 40, 46))
        sub = im.crop((sq_x1, sq_y1, sq_x2, sq_y2))
        bg.paste(sub, (0, 0), sub.getchannel("A"))
        return bg, (sq_x1, sq_y1, sq_x2, sq_y2), im, cbox, use_bot

    # 1. Connectors contact grid
    conn_tiles: list[tuple[Any, str]] = []
    for conn in pcb_geo.get("connectors") or []:
        pb = conn["pad_bbox_mm"]
        cx, cy = conn["at_mm"]
        half_w = max(7.0, (pb[2] - pb[0]) * 0.5 + 5.0)
        half_h = max(7.0, (pb[3] - pb[1]) * 0.5 + 5.0)
        span = max(half_w, half_h)
        cropped = _crop_region(conn["side"], cx - span, cy - span, cx + span, cy + span)
        if cropped is None:
            continue
        tile, (sx1, sy1, _, _), _, cbox, use_bot = cropped
        # Draw crosshair on connector origin
        px, py = _mm_to_px(cx, cy, board_bbox, cbox, flip_x=use_bot)
        lx, ly = px - sx1, py - sy1
        d = ImageDraw.Draw(tile)
        d.line([(lx - 10, ly), (lx + 10, ly)], fill=(0, 255, 255), width=2)
        d.line([(lx, ly - 10), (lx, ly + 10)], fill=(0, 255, 255), width=2)
        caption = f"{conn['ref']} ({conn['value'][:16]}) [{conn['side']}] @ ({cx:.1f},{cy:.1f})"
        conn_tiles.append((tile, caption))

    if conn_tiles:
        out_conn = crops_dir / "connectors_grid.png"
        if _make_contact_grid(conn_tiles, out_conn, cols=min(3, len(conn_tiles))):
            result["crops_connectors_grid"] = str(out_conn)

    # 2. Worst-5 silkscreen RefDes tether grid
    silk_tiles: list[tuple[Any, str]] = []
    for rank, fp in enumerate(pcb_geo.get("worst_refdes") or [], start=1):
        fx, fy = fp["at_mm"]
        ra = fp.get("ref_abs_mm") or [fx, fy]
        rx, ry = ra[0], ra[1]
        x1 = min(fx, rx) - 6.0
        y1 = min(fy, ry) - 6.0
        x2 = max(fx, rx) + 6.0
        y2 = max(fy, ry) + 6.0
        cropped = _crop_region(fp["side"], x1, y1, x2, y2)
        if cropped is None:
            continue
        tile, (sx1, sy1, _, _), _, cbox, use_bot = cropped
        p_fp = _mm_to_px(fx, fy, board_bbox, cbox, flip_x=use_bot)
        p_rf = _mm_to_px(rx, ry, board_bbox, cbox, flip_x=use_bot)
        l_fp = (p_fp[0] - sx1, p_fp[1] - sy1)
        l_rf = (p_rf[0] - sx1, p_rf[1] - sy1)
        d = ImageDraw.Draw(tile)
        d.line([l_fp, l_rf], fill=(0, 240, 255), width=3)
        d.ellipse([l_fp[0] - 5, l_fp[1] - 5, l_fp[0] + 5, l_fp[1] + 5], fill=(0, 255, 80), outline=(0, 0, 0), width=1)
        d.ellipse([l_rf[0] - 5, l_rf[1] - 5, l_rf[0] + 5, l_rf[1] + 5], fill=(255, 80, 0), outline=(0, 0, 0), width=1)
        caption = f"#{rank} {fp['ref']}: dist={fp['ref_dist_mm']:.2f}mm [{fp['side']}]"
        silk_tiles.append((tile, caption))

    if silk_tiles:
        out_silk = crops_dir / "worst_silk_grid.png"
        if _make_contact_grid(silk_tiles, out_silk, cols=min(3, len(silk_tiles))):
            result["crops_worst_silk_grid"] = str(out_silk)

    return result


# ---------------------------------------------------------------------------
# Main Pack Generator
# ---------------------------------------------------------------------------


def generate_visual_pack(
    project_dir: Path,
    *,
    out_dir: Path | None = None,
    explicit_pcb: Path | None = None,
    explicit_sch: Path | None = None,
    fail_on_opens: bool = False,
    dpi: int = 200,
    width: int = 1600,
    height: int = 1200,
) -> dict[str, Any]:
    project_dir = project_dir.resolve()
    if not project_dir.is_dir():
        return report.build_report(
            verb="inspect",
            exit_code=report.EXIT_VALIDATION_INCOMPLETE,
            hashes=report.collect_hashes(tool=Path(__file__)),
            findings=[
                report.make_finding(
                    "VALIDATION_INCOMPLETE",
                    severity="error",
                    scope="board",
                    message=f"Project directory not found: {project_dir}",
                )
            ],
            extra={"schema_version": SCHEMA_VERSION, "tool": TOOL_NAME},
        )

    if out_dir is None:
        resolved_out = (project_dir / "verify" / "visual_pack").resolve()
    else:
        resolved_out = out_dir.resolve() if out_dir.is_absolute() else (project_dir / out_dir).resolve()
    resolved_out.mkdir(parents=True, exist_ok=True)
    crops_dir = resolved_out / "crops"

    pcb_path = _discover_pcb(project_dir, explicit_pcb)
    sch_path = _discover_root_sch(project_dir, explicit_sch, pcb_path)

    if pcb_path is None and sch_path is None:
        return report.build_report(
            verb="inspect",
            exit_code=report.EXIT_VALIDATION_INCOMPLETE,
            hashes=report.collect_hashes(project_dir=project_dir, tool=Path(__file__)),
            findings=[
                report.make_finding(
                    "VALIDATION_INCOMPLETE",
                    severity="error",
                    scope="board",
                    message=f"No .kicad_pcb or .kicad_sch found in {project_dir}.",
                    repair="Pass `--project-dir <dir>`, `--pcb <file>`, or `--sch <file>`.",
                )
            ],
            extra={"schema_version": SCHEMA_VERSION, "tool": TOOL_NAME},
        )

    kicad_cli = _resolve_kicad_cli()
    pdftoppm = shutil.which("pdftoppm")
    warnings: list[str] = []
    tool_status: dict[str, Any] = {
        "kicad_cli": kicad_cli,
        "pdftoppm": pdftoppm,
        "pil": HAS_PIL,
    }
    if not kicad_cli:
        warnings.append("kicad-cli not found; schematic/PCB/3D renders skipped.")
    if not pdftoppm:
        warnings.append("pdftoppm not found; PDF-to-PNG rasterization skipped.")
    if not HAS_PIL:
        warnings.append("PIL (Pillow) not available; ratsnest drawing, multi-page stitching, and zoom crops skipped.")

    artifacts: dict[str, str | None] = {
        "schematic": None,
        "ratsnest_overlay": None,
        "render_top": None,
        "render_bottom": None,
        "crops_connectors_grid": None,
        "crops_worst_silk_grid": None,
    }
    layer_artifacts: dict[str, str | None] = {}

    # Parse PCB S-expression geometry
    pcb_geo: dict[str, Any] = {
        "copper_layers": [],
        "board_bbox_mm": [0.0, 0.0, 100.0, 100.0],
        "footprint_count": 0,
        "connectors": [],
        "missing_3d_model_refs": [],
        "refdes_max_dist_mm": 0.0,
        "worst_refdes": [],
    }
    opens: list[dict[str, Any]] = []
    drc_source = "none"

    if pcb_path is not None:
        pcb_geo = _parse_pcb_geometry(pcb_path)
        opens, drc_source = _load_or_run_drc_opens(project_dir, pcb_path, kicad_cli, warnings)

    with tempfile.TemporaryDirectory(prefix="visual_pack_tmp_") as td:
        tmp = Path(td)

        # 1. Schematic PNG
        if sch_path is not None and kicad_cli and pdftoppm:
            sch_pdf = tmp / "schematic.pdf"
            proc = subprocess.run(
                [kicad_cli, "sch", "export", "pdf", "-o", str(sch_pdf), str(sch_path)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
                timeout=90,
            )
            if proc.returncode == 0 and sch_pdf.is_file():
                pages = _pdf_to_pngs(sch_pdf, tmp / "sch_page", pdftoppm, dpi=dpi)
                out_sch_png = resolved_out / "schematic.png"
                if _stitch_vertical(pages, out_sch_png):
                    artifacts["schematic"] = str(out_sch_png)
            else:
                warnings.append(f"kicad-cli sch export pdf failed (rc={proc.returncode})")

        # 2. Per-layer copper PNGs
        if pcb_path is not None and kicad_cli and pdftoppm:
            for layer in pcb_geo["copper_layers"]:
                safe_name = layer.replace(".", "_")
                key = f"layer_{safe_name}"
                pdf_p = tmp / f"{key}.pdf"
                proc = subprocess.run(
                    [
                        kicad_cli, "pcb", "export", "pdf",
                        "--mode-single",
                        "--layers", f"{layer},Edge.Cuts",
                        "-o", str(pdf_p),
                        str(pcb_path),
                    ],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=90,
                )
                if proc.returncode == 0 and pdf_p.is_file():
                    pages = _pdf_to_pngs(pdf_p, tmp / f"{key}_p", pdftoppm, dpi=dpi)
                    if pages:
                        dst = resolved_out / f"{key}.png"
                        shutil.copy2(pages[0], dst)
                        _crop_and_annotate_layer(dst, f"COPPER LAYER: {layer} (+ Edge.Cuts)")
                        layer_artifacts[key] = str(dst)
                        artifacts[key] = str(dst)
                else:
                    warnings.append(f"kicad-cli pcb export pdf failed for {layer} (rc={proc.returncode})")

            # 3. Ratsnest overlay PNG (F.Cu, B.Cu, Edge.Cuts + magenta unconnected opens)
            rn_pdf = tmp / "ratsnest_base.pdf"
            proc = subprocess.run(
                [
                    kicad_cli, "pcb", "export", "pdf",
                    "--mode-single",
                    "--layers", "F.Cu,B.Cu,Edge.Cuts",
                    "-o", str(rn_pdf),
                    str(pcb_path),
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
                timeout=90,
            )
            if proc.returncode == 0 and rn_pdf.is_file():
                pages = _pdf_to_pngs(rn_pdf, tmp / "rn_p", pdftoppm, dpi=dpi)
                if pages:
                    out_rn = resolved_out / "ratsnest_overlay.png"
                    if _draw_ratsnest_overlay(pages[0], out_rn, pcb_geo["board_bbox_mm"], opens):
                        artifacts["ratsnest_overlay"] = str(out_rn)
            else:
                warnings.append(f"kicad-cli pcb export pdf failed for ratsnest overlay (rc={proc.returncode})")

        # 4. Orthographic 3D renders (top & bottom)
        if pcb_path is not None and kicad_cli:
            for side in ("top", "bottom"):
                out_render = resolved_out / f"render_{side}.png"
                proc = subprocess.run(
                    [
                        kicad_cli, "pcb", "render",
                        "--side", side,
                        "--preset", "follow_plot_settings",
                        "--zoom", "1.0",
                        "--width", str(width),
                        "--height", str(height),
                        "-o", str(out_render),
                        str(pcb_path),
                    ],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=120,
                )
                if proc.returncode == 0 and out_render.is_file():
                    artifacts[f"render_{side}"] = str(out_render)
                else:
                    warnings.append(f"kicad-cli pcb render --side {side} failed (rc={proc.returncode})")

    # 5. Auto zoom crops (connectors & worst silkscreen RefDes)
    if pcb_path is not None:
        crop_paths = _build_zoom_crops(
            pcb_geo,
            Path(artifacts["render_top"]) if artifacts.get("render_top") else None,
            Path(artifacts["render_bottom"]) if artifacts.get("render_bottom") else None,
            crops_dir,
        )
        artifacts.update(crop_paths)

    generated_pngs = [p for p in artifacts.values() if p is not None and Path(p).is_file()]

    findings: list[dict[str, Any]] = []
    if len(opens) > 0:
        findings.append(
            report.make_finding(
                "OPENS_BLOCK_EXPORT",
                severity=("error" if fail_on_opens else "warning"),
                scope="board",
                nets=sorted({o["net"] for o in opens if o.get("net")})[:20],
                witness={
                    "opens": len(opens),
                    "drc_source": drc_source,
                    "ratsnest_overlay": artifacts.get("ratsnest_overlay"),
                    "sample_opens": opens[:10],
                },
                message=(
                    f"{len(opens)} unconnected open(s) detected on PCB (visualized in magenta on ratsnest_overlay.png)."
                ),
                repair=(
                    "Inspect `ratsnest_overlay.png` to locate every magenta open, finish routing/stitching/zone refill, "
                    "and confirm 0 unconnected items before release export."
                ),
            )
        )

    next_actions: list[str] = []
    if len(opens) > 0:
        next_actions.append(
            f"Inspect {artifacts.get('ratsnest_overlay') or 'ratsnest_overlay.png'} and resolve all {len(opens)} unconnected open(s) before release."
        )
    next_actions.append(
        "Read all generated PNGs in `visual_pack_manifest.json` (`schematic.png`, `render_top.png`, `render_bottom.png`, "
        "`layer_*.png`, `ratsnest_overlay.png`, `crops/connectors_grid.png`, `crops/worst_silk_grid.png`) "
        "and visually verify every item against `references/VISUAL_SIGNOFF.md`."
    )

    manifest: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "tool": TOOL_NAME,
        "project_dir": str(project_dir),
        "pcb": str(pcb_path) if pcb_path else None,
        "sch": str(sch_path) if sch_path else None,
        "out_dir": str(resolved_out),
        "drc_source": drc_source,
        "opens": len(opens),
        "missing_3d_models": len(pcb_geo["missing_3d_model_refs"]),
        "missing_3d_model_refs": pcb_geo["missing_3d_model_refs"],
        "refdes_max_dist_mm": pcb_geo["refdes_max_dist_mm"],
        "worst_refdes": pcb_geo["worst_refdes"],
        "connector_count": len(pcb_geo["connectors"]),
        "copper_layers": pcb_geo["copper_layers"],
        "artifacts": artifacts,
        "generated_pngs": generated_pngs,
        "tool_status": tool_status,
        "warnings": warnings,
        "next_actions": next_actions,
    }

    manifest_path = resolved_out / "visual_pack_manifest.json"
    report._write_json_atomic(manifest_path, manifest)

    rc = report.EXIT_DESIGN_VIOLATION if (fail_on_opens and len(opens) > 0) else report.EXIT_PASS

    return report.build_report(
        verb="inspect",
        exit_code=rc,
        hashes=report.collect_hashes(project_dir=project_dir, pcb=pcb_path, sch=sch_path, tool=Path(__file__)),
        findings=findings,
        next_actions=next_actions,
        summary={
            "manifest_path": str(manifest_path),
            "out_dir": str(resolved_out),
            "opens": len(opens),
            "missing_3d_models": len(pcb_geo["missing_3d_model_refs"]),
            "refdes_max_dist_mm": pcb_geo["refdes_max_dist_mm"],
            "connector_count": len(pcb_geo["connectors"]),
            "copper_layers": pcb_geo["copper_layers"],
            "generated_png_count": len(generated_pngs),
            "generated_pngs": generated_pngs,
            "warnings": warnings,
        },
        extra={
            "schema_version": SCHEMA_VERSION,
            "tool": TOOL_NAME,
            "manifest_path": str(manifest_path),
            "artifacts": artifacts,
        },
    )


# ---------------------------------------------------------------------------
# Built-in Self-Test
# ---------------------------------------------------------------------------


def _run_self_test() -> int:
    with tempfile.TemporaryDirectory(prefix="visual_pack_self_test_") as td:
        tmp = Path(td)
        pcb = tmp / "mini.kicad_pcb"
        pcb.write_text(
            '(kicad_pcb (version 20241229)\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
            '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
            '  (net 0 "") (net 1 "GND") (net 2 "+3V3")\n'
            '  (footprint "Conn:J1" (layer "F.Cu") (at 5 15 0)\n'
            '    (property "Reference" "J1" (at 0 -3 0) (layer "F.SilkS"))\n'
            '    (property "Value" "HDR_2P" (at 0 3 0) (layer "F.Fab"))\n'
            '    (pad "1" thru_hole rect (at 0 -1.27) (size 1.6 1.6) (drill 0.9) (layers "*.Cu" "*.Mask") (net 1 "GND"))\n'
            '    (pad "2" thru_hole circle (at 0 1.27) (size 1.6 1.6) (drill 0.9) (layers "*.Cu" "*.Mask") (net 2 "+3V3"))\n'
            '  )\n'
            '  (footprint "Res:R1" (layer "F.Cu") (at 20 15 0)\n'
            '    (property "Reference" "R1" (at 0 -9.5 0) (layer "F.SilkS"))\n'
            '    (property "Value" "10k" (at 0 2 0) (layer "F.Fab"))\n'
            '    (pad "1" smd rect (at -0.8 0) (size 0.9 0.9) (layers "F.Cu") (net 2 "+3V3"))\n'
            '    (pad "2" smd rect (at 0.8 0) (size 0.9 0.9) (layers "F.Cu") (net 1 "GND"))\n'
            '    (model "${KICAD9_3DMODEL_DIR}/R_0603.step")\n'
            '  )\n'
            ')\n',
            encoding="utf-8",
        )
        # Seed a synthetic verify/drc.json with 1 open to test --fail-on-opens
        (tmp / "verify").mkdir(parents=True, exist_ok=True)
        (tmp / "verify" / "drc.json").write_text(
            json.dumps(
                {
                    "coordinate_units": "mm",
                    "unconnected_items": [
                        {
                            "description": "Missing connection between items",
                            "items": [
                                {"description": "Pad 2 [+3V3] of J1", "pos": {"x": 5.0, "y": 16.27}},
                                {"description": "Pad 1 [+3V3] of R1", "pos": {"x": 19.2, "y": 15.0}},
                            ],
                        }
                    ],
                    "violations": [],
                }
            ),
            encoding="utf-8",
        )

        rep = generate_visual_pack(tmp, fail_on_opens=True, dpi=100, width=400, height=300)
        assert rep["exit_code"] == report.EXIT_DESIGN_VIOLATION, f"Expected rc=3, got {rep['exit_code']}"
        assert any(f["code"] == "OPENS_BLOCK_EXPORT" for f in rep["findings"])
        manifest_p = Path(rep["manifest_path"])
        assert manifest_p.is_file()
        manifest = json.loads(manifest_p.read_text(encoding="utf-8"))
        assert manifest["opens"] == 1
        assert manifest["missing_3d_models"] == 1
        assert manifest["missing_3d_model_refs"] == ["J1"]
        assert abs(manifest["refdes_max_dist_mm"] - 9.5) < 0.01

    print(
        json.dumps(
            {
                "tool": TOOL_NAME,
                "schema_version": SCHEMA_VERSION,
                "self_test": "PASS",
                "checks": [
                    "pcb_geometry_models_and_refdes_dist",
                    "manifest_generation",
                    "fail_on_opens_emits_OPENS_BLOCK_EXPORT",
                ],
            },
            indent=2,
        )
    )
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Senior-EE Visual Signoff Pack generator (`pcbx inspect`)."
    )
    ap.add_argument("--project-dir", type=Path, default=Path("."), help="KiCad project directory (default: .)")
    ap.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="Output directory for visual pack PNGs & manifest (default: <project-dir>/verify/visual_pack)",
    )
    ap.add_argument("--pcb", type=Path, default=None, help="Explicit .kicad_pcb path (overrides auto-discovery)")
    ap.add_argument("--sch", type=Path, default=None, help="Explicit root .kicad_sch path (overrides auto-discovery)")
    ap.add_argument(
        "--fail-on-opens",
        action="store_true",
        help="Fail with OPENS_BLOCK_EXPORT (exit 3) if DRC reports any unconnected opens",
    )
    ap.add_argument("--dpi", type=int, default=200, help="Rasterization DPI for schematic & copper PNGs (default: 200)")
    ap.add_argument("--width", type=int, default=1600, help="3D render width in pixels (default: 1600)")
    ap.add_argument("--height", type=int, default=1200, help="3D render height in pixels (default: 1200)")
    ap.add_argument("--out", "--output-json", dest="out", type=Path, default=None, help="Optional JSON report path")
    ap.add_argument("--brief", action="store_true", help="Print concise summary to stdout")
    ap.add_argument("--self-test", action="store_true", help="Run built-in unit self-test and exit")
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.self_test:
        return _run_self_test()

    rep = generate_visual_pack(
        args.project_dir,
        out_dir=args.out_dir,
        explicit_pcb=args.pcb,
        explicit_sch=args.sch,
        fail_on_opens=bool(args.fail_on_opens),
        dpi=int(args.dpi),
        width=int(args.width),
        height=int(args.height),
    )
    return report.emit_report(rep, out_path=args.out, brief=args.brief)


if __name__ == "__main__":
    sys.exit(main())

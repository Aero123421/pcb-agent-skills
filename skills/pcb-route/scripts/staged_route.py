#!/usr/bin/env python3
"""Atomic staged KiCad PCB autorouting orchestrator & deterministic copper-repair gate (v7.0.0).

Orchestrates deterministic multi-stage PCB routing and pure-MIT copper repair
with strict anti-tamper, single-instance locking, layer-policy enforcement,
structural integrity, VIPPO prevention, coupled differential-pair routing &
auto-lock, stagnation-aware multi-backend escalation, anti-churn, and
crash-safe atomic rollback guarantees:

  0. Single-Instance `flock` Lock & Layer Policy (`--layers auto|F.Cu,B.Cu`):
     - Acquires non-blocking `fcntl.flock` on `<project_dir>/.pcb-route.lock`
       (failing fast with `exit 4 ROUTE_ALREADY_RUNNING` if another run is active).
     - Resolves `--layers auto` (auto-identifying inner single-net plane layers)
       and translates allowed/excluded layers to every backend (`--no-tracks-on`
       for TraceMaker, `--layers` for KRT, mirror DSN layer patching for
       Freerouting) with a hard post-route `FORBIDDEN_LAYER_TRACKS` /
       `VIPPO_INCREASE` acceptance guard.
  0.5. Optional Multi-Row Staggered Dogbone Fanout (`--fanout-refs` / `--fanout-only`):
     - Pure-MIT heavy-copper / fine-pitch staggered dogbone fanout synthesizer.
  1. Isolated Project Mirror & Baseline + Stage 1 (Critical Nets & Coupled Diff-Pairs):
     - Mirrors `<stem>.kicad_pcb`, `.kicad_pro`, and `.kicad_dru` into a private
       workspace directory, runs strict baseline KiCad DRC, and routes critical
       nets with `--escalation off`.
  1.5. Built-In Coupled Diff-Pair Chain + Trombone Skew + Auto-Lock (`--lock-coupled-diff-pairs`):
     - Infers ordered multi-pad chains (Connector -> ESD TVS -> Series R -> IC),
       emits `DIFF_CHAIN_ORDER_PLACEMENT_CONFLICT` if ESD placement breaks
       pass-through order, routes octilinear coupled centerlines with 45-degree
       escape & chamfered trombone skew compensation, verifies coupling/skew/DRC,
       stamps `(locked yes)` and records UUIDs in `lock_ledger[]`.
  2. Stage 2 (Stagnation-Aware Multi-Backend Bulk Ladder):
     - Supports `--router auto|tracemaker|krt|freerouting` with
       `--stagnation-timeout-s` escalation and budget-aware 2-strike anti-churn.
  2.5. Pure-MIT Graph-Theoretic Redundant Copper Cleaner (`--clean-redundant-copper` / `--clean-only`):
     - Collinear merge, 3D dangling-stub & dead-via pruning, and
       connectivity-preserving redundant cycle removal inside DRC-gated mirror.
  3. Safe Zone Refill & SAVE + Stage 3.5 `polylabel` Isolated Island Stitcher
     (`--auto-stitch-islands` / `--stitch-only`, `--stitch-nets`) & Parallel
     Off-Pad Via-Bank Reinforcer (`--via-bank-net`).
  4. Signal-Safe Atomic Live Promotion & Post-Route Audit.

Unified Semantic Exit Codes:
    0 = PASS (0 DRC errors, 0 unconnected, 0 fatal copper hygiene, zones saved)
    1 = TOOL_MISSING (required routing / KiCad / Python binary not found)
    3 = DESIGN_VIOLATION (remaining opens, DRC errors, hygiene defects, or true 2-strike stall)
    4 = VALIDATION_INCOMPLETE / INTERNAL_ERROR (corrupt board, invalid DRC rc/JSON,
        budget-starved 0-expansion run, active lock conflict, external conflict, or uncaught exception)
    5 = UNSOUND_TAMPER (`.kicad_pro` mutated, `.kicad_dru` mutated or unexpectedly created)
"""

from __future__ import annotations

import argparse
import datetime
import fcntl
import hashlib
import json
import math
import os
import re
import selectors
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections import Counter, defaultdict
import importlib.util
from pathlib import Path
from typing import Any


EXIT_PASS = 0
EXIT_TOOL_MISSING = 1
EXIT_DESIGN_VIOLATION = 3
EXIT_VALIDATION_INCOMPLETE = 4
EXIT_UNSOUND_TAMPER = 5


def _load_kicad_drc_adapter() -> Any:
    """Resolve shared `kicad_drc_adapter.py` via relative path with clean fallback."""
    adapter_path = (
        Path(__file__).resolve().parents[2]
        / "pcb-verify-sim"
        / "scripts"
        / "kicad_drc_adapter.py"
    )
    if adapter_path.is_file():
        spec = importlib.util.spec_from_file_location("kicad_drc_adapter", str(adapter_path))
        if spec is not None and spec.loader is not None:
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    return None


_ROUTE_ALGO_CACHE: Any = None


def _load_route_algorithms() -> Any:
    """Resolve sibling pure-MIT `route_algorithms.py` engine lazily."""
    global _ROUTE_ALGO_CACHE
    if _ROUTE_ALGO_CACHE is not None:
        return _ROUTE_ALGO_CACHE
    alg_path = Path(__file__).resolve().parent / "route_algorithms.py"
    if alg_path.is_file():
        spec = importlib.util.spec_from_file_location("route_algorithms", str(alg_path))
        if spec is not None and spec.loader is not None:
            mod = importlib.util.module_from_spec(spec)
            sys.modules["route_algorithms"] = mod
            spec.loader.exec_module(mod)
            _ROUTE_ALGO_CACHE = mod
            return mod
    return None


_DRC_ADAPTER = _load_kicad_drc_adapter()
# Library callers may load this script by filename from outside the skills tree.
_scripts_dir = str(Path(__file__).resolve().parent)
if _scripts_dir not in sys.path:
    sys.path.insert(0, _scripts_dir)


# ---------------------------------------------------------------------------
# Low-level utilities & strict KiCad S-expression helpers
# ---------------------------------------------------------------------------

def sha256_file(path: Path) -> str | None:
    if not path.exists() or not path.is_file():
        return None
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def check_sexpr_balanced(path: Path) -> tuple[bool, str]:
    try:
        text = path.read_text(encoding="utf-8", errors="strict")
    except Exception as exc:
        return False, f"Cannot read PCB as UTF-8: {exc}"
    if "(kicad_pcb" not in text:
        return False, "Missing '(kicad_pcb' header token"
    depth = 0
    in_str = False
    esc = False
    line_start = True
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            if ch == "\n":
                line_start = True
            i += 1
            continue
        if (ch == "#" and line_start) or ch == ";":
            nl = text.find("\n", i)
            if nl == -1:
                break
            i = nl + 1
            line_start = True
            continue
        if ch == '"':
            in_str = True
            line_start = False
        elif ch == "(":
            depth += 1
            line_start = False
        elif ch == ")":
            depth -= 1
            line_start = False
            if depth < 0:
                return False, "Unbalanced closing parenthesis ')' in .kicad_pcb"
        elif ch == "\n":
            line_start = True
        elif ch not in " \t\r":
            line_start = False
        i += 1
    if in_str:
        return False, "Unterminated string literal in .kicad_pcb"
    if depth != 0:
        return False, f"Unbalanced parentheses in .kicad_pcb (final depth={depth})"
    return True, "ok"


def _parse_sexpr_nodes(text: str) -> list[Any]:
    tokens: list[str] = []
    i = 0
    n = len(text)
    line_start = True
    while i < n:
        c = text[i]
        if c == "\n":
            line_start = True
            i += 1
        elif c in " \t\r":
            i += 1
        elif (c == "#" and line_start) or c == ";":
            while i < n and text[i] != "\n":
                i += 1
        elif c in "()":
            tokens.append(c)
            line_start = False
            i += 1
        elif c == '"':
            line_start = False
            j = i + 1
            buf: list[str] = []
            while j < n:
                ch = text[j]
                if ch == "\\" and j + 1 < n:
                    buf.append(text[j + 1])
                    j += 2
                elif ch == '"':
                    j += 1
                    break
                else:
                    buf.append(ch)
                    j += 1
            tokens.append('"' + "".join(buf) + '"')
            i = j
        else:
            line_start = False
            j = i
            while j < n and text[j] not in " \t\r\n()":
                j += 1
            tokens.append(text[i:j])
            i = j

    root: list[Any] = []
    stack: list[list[Any]] = [root]
    for tok in tokens:
        if tok == "(":
            node: list[Any] = []
            stack[-1].append(node)
            stack.append(node)
        elif tok == ")":
            if len(stack) > 1:
                stack.pop()
        else:
            stack[-1].append(tok)
    return root


def _unq(val: Any) -> str:
    s = str(val)
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        return s[1:-1]
    return s


def _child(node: list[Any], tag: str) -> list[Any] | None:
    for ch in node[1:]:
        if isinstance(ch, list) and ch and _unq(ch[0]) == tag:
            return ch
    return None


def _children(node: list[Any], tag: str) -> list[list[Any]]:
    return [ch for ch in node[1:] if isinstance(ch, list) and ch and _unq(ch[0]) == tag]


def extract_board_signature(pcb_path: Path) -> dict[str, Any]:
    """Extracts structural integrity fingerprint + copper zones + SMD VIPPO count."""
    balanced, reason = check_sexpr_balanced(pcb_path)
    if not balanced:
        return {"ok": False, "error": reason}
    text = pcb_path.read_text(encoding="utf-8", errors="strict")
    tree = _parse_sexpr_nodes(text)
    root = next((n for n in tree if isinstance(n, list) and n and _unq(n[0]) == "kicad_pcb"), None)
    if root is None:
        return {"ok": False, "error": "Missing (kicad_pcb ...) root"}

    nets: set[str] = set()
    id_to_net: dict[int, str] = {}
    for nn in _children(root, "net"):
        if len(nn) >= 3:
            nname = _unq(nn[2])
            nets.add(nname)
            try:
                id_to_net[int(str(nn[1]))] = nname
            except ValueError:
                pass
        elif len(nn) == 2:
            raw = str(nn[1])
            if raw.startswith('"'):
                nets.add(_unq(raw))

    def _record_net_node(nnode: list[Any] | None) -> None:
        if not nnode or len(nnode) < 2:
            return
        if len(nnode) >= 3:
            nm = _unq(nnode[2])
            if nm:
                nets.add(nm)
            return
        raw = str(nnode[1])
        if raw.startswith('"'):
            nm = _unq(raw)
            if nm:
                nets.add(nm)
        else:
            try:
                nm = id_to_net.get(int(raw), "")
                if nm:
                    nets.add(nm)
            except ValueError:
                pass

    footprints = _children(root, "footprint")
    fp_refs: list[str] = []
    smd_pads: list[tuple[float, float, float, float, str]] = []
    total_pads = 0
    for fp in footprints:
        at_n = _child(fp, "at")
        fx = float(at_n[1]) if at_n and len(at_n) >= 3 else 0.0
        fy = float(at_n[2]) if at_n and len(at_n) >= 3 else 0.0
        frot = float(at_n[3]) if at_n and len(at_n) >= 4 else 0.0
        rad = math.radians(frot)
        cos_r, sin_r = math.cos(rad), math.sin(rad)

        ref = ""
        for prop in _children(fp, "property"):
            if len(prop) >= 3 and _unq(prop[1]) == "Reference":
                ref = _unq(prop[2])
                break
        if not ref:
            for ft in _children(fp, "fp_text"):
                if len(ft) >= 3 and _unq(ft[1]) == "reference":
                    ref = _unq(ft[2])
                    break
        fp_refs.append(ref)

        for pad in _children(fp, "pad"):
            total_pads += 1
            _record_net_node(_child(pad, "net"))
            if len(pad) < 4:
                continue
            ptype = _unq(pad[2])
            if ptype != "smd":
                continue
            lyrs_n = _child(pad, "layers")
            lyrs = [_unq(x) for x in lyrs_n[1:]] if lyrs_n else []
            side = "F.Cu" if ("F.Cu" in lyrs or "*.Cu" in lyrs) else ("B.Cu" if "B.Cu" in lyrs else "")
            if not side:
                continue
            pat = _child(pad, "at")
            px = float(pat[1]) if pat and len(pat) >= 3 else 0.0
            py = float(pat[2]) if pat and len(pat) >= 3 else 0.0
            wx = fx + px * cos_r + py * sin_r
            wy = fy - px * sin_r + py * cos_r
            sz = _child(pad, "size")
            sx = float(sz[1]) if sz and len(sz) >= 3 else 0.5
            sy = float(sz[2]) if sz and len(sz) >= 3 else 0.5
            # Conservative bounding half-extents after pad/fp rotation
            prot = float(pat[3]) if pat and len(pat) >= 4 else frot
            pr = math.radians(prot)
            hx = 0.5 * (abs(sx * math.cos(pr)) + abs(sy * math.sin(pr)))
            hy = 0.5 * (abs(sx * math.sin(pr)) + abs(sy * math.cos(pr)))
            smd_pads.append((wx, wy, hx, hy, side))

    for seg in _children(root, "segment"):
        _record_net_node(_child(seg, "net"))
    for arc in _children(root, "arc"):
        _record_net_node(_child(arc, "net"))

    # Exact SMD pad VIPPO contacts `(via_x_nm, via_y_nm, pad_key, layer)` using exact KiCad 10 pad shapes
    for via in _children(root, "via"):
        _record_net_node(_child(via, "net"))

    vippo_contacts: list[list[Any]] = []
    ra_mod = _load_route_algorithms()
    if ra_mod is not None and hasattr(ra_mod, "extract_vippo_contacts"):
        v_res = ra_mod.extract_vippo_contacts(pcb_path)
        if v_res.get("ok"):
            vippo_contacts = list(v_res.get("vippo_contacts") or [])
    else:
        # Conservative fallback when route_algorithms is unavailable
        fb_contacts: set[tuple[int, int, str, str]] = set()
        for via in _children(root, "via"):
            at_n = _child(via, "at")
            if not (at_n and len(at_n) >= 3):
                continue
            vx, vy = float(at_n[1]), float(at_n[2])
            dr_n = _child(via, "drill")
            drill_r = (float(dr_n[1]) / 2.0 if dr_n and len(dr_n) >= 2 else 0.15) + 0.02
            vx_nm = int(round(vx * 1_000_000))
            vy_nm = int(round(vy * 1_000_000))
            for pidx, (px, py, hx, hy, side) in enumerate(smd_pads):
                dx = max(abs(vx - px) - hx, 0.0)
                dy = max(abs(vy - py) - hy, 0.0)
                if math.hypot(dx, dy) < drill_r:
                    fb_contacts.add((vx_nm, vy_nm, f"smd_{pidx}@{int(round(px*1000))},{int(round(py*1000))}", side))
        vippo_contacts = [list(c) for c in sorted(fb_contacts)]
    vippo_hits = len(vippo_contacts)

    # Copper layers declared in board stackup (for multilayer zone fill coverage verification)
    board_cu_layers: list[str] = []
    lyrs_root = _child(root, "layers")
    if lyrs_root:
        for ch in lyrs_root[1:]:
            if isinstance(ch, list) and len(ch) >= 2:
                lname = _unq(ch[1])
                if lname.endswith(".Cu"):
                    board_cu_layers.append(lname)
    if not board_cu_layers:
        board_cu_layers = ["F.Cu", "B.Cu"]

    # Copper zones (explicitly exclude keepout / rule areas; verify per-zone & per-layer fill coverage!)
    copper_zones = 0
    filled_copper_zones = 0
    unfilled_copper_zones: list[dict[str, Any]] = []
    for z_idx, zn in enumerate(_children(root, "zone")):
        if _child(zn, "keepout") is not None:
            continue
        raw_lyrs: list[str] = []
        ln = _child(zn, "layer")
        if ln and len(ln) >= 2:
            raw_lyrs = [_unq(ln[1])]
        else:
            lsn = _child(zn, "layers")
            if lsn:
                raw_lyrs = [_unq(x) for x in lsn[1:]]

        declared_cu: list[str] = []
        for token in raw_lyrs:
            if token == "*.Cu":
                for cl in board_cu_layers:
                    if cl not in declared_cu:
                        declared_cu.append(cl)
            elif token == "F&B.Cu":
                for cl in ("F.Cu", "B.Cu"):
                    if cl in board_cu_layers and cl not in declared_cu:
                        declared_cu.append(cl)
            elif token.endswith(".Cu"):
                if token not in declared_cu:
                    declared_cu.append(token)
        # Skip explicitly non-copper zones (e.g. silkscreen/mask/fab)
        if raw_lyrs and not declared_cu:
            continue

        copper_zones += 1
        nn = _child(zn, "net_name")
        z_net = _unq(nn[1]) if nn and len(nn) >= 2 else ""
        if z_net:
            nets.add(z_net)
        else:
            _record_net_node(_child(zn, "net"))
        filled_layers: set[str] = set()
        nonempty_fills = 0
        for fp_node in _children(zn, "filled_polygon"):
            pts_n = _child(fp_node, "pts")
            has_pts = bool(pts_n and len(_children(pts_n, "xy")) >= 3)
            if not has_pts:
                continue
            nonempty_fills += 1
            fp_ln = _child(fp_node, "layer")
            if fp_ln and len(fp_ln) >= 2:
                filled_layers.add(_unq(fp_ln[1]))
            elif len(declared_cu) == 1:
                filled_layers.add(declared_cu[0])

        if declared_cu:
            missing_layers = [cl for cl in declared_cu if cl not in filled_layers]
            zone_is_filled = len(missing_layers) == 0
        else:
            missing_layers = [] if nonempty_fills > 0 else ["<unspecified>"]
            zone_is_filled = nonempty_fills > 0

        if zone_is_filled:
            filled_copper_zones += 1
        else:
            unfilled_copper_zones.append(
                {
                    "zone_index": z_idx,
                    "net": z_net,
                    "declared_layers": declared_cu,
                    "filled_layers": sorted(filled_layers),
                    "missing_layers": missing_layers,
                }
            )

    nonempty_nets = sorted(n for n in nets if n)
    return {
        "ok": True,
        "footprint_count": len(footprints),
        "footprint_refs_sorted": sorted(fp_refs),
        "pad_count": total_pads,
        "net_count": len(nonempty_nets),
        "net_names": nonempty_nets,
        "copper_zone_count": copper_zones,
        "filled_copper_zone_count": filled_copper_zones,
        "unfilled_copper_zones": unfilled_copper_zones,
        "vippo_count": vippo_hits,
        "vippo_contacts": vippo_contacts,
    }


def check_candidate_structural_integrity(base_sig: dict[str, Any], cand_sig: dict[str, Any]) -> tuple[bool, list[str]]:
    if not cand_sig.get("ok"):
        return False, [f"Candidate S-expr invalid: {cand_sig.get('error')}"]
    issues: list[str] = []
    if cand_sig["footprint_count"] != base_sig["footprint_count"]:
        issues.append(
            f"Footprint count changed ({base_sig['footprint_count']} -> {cand_sig['footprint_count']})"
        )
    if cand_sig["pad_count"] != base_sig["pad_count"]:
        issues.append(f"Pad count changed ({base_sig['pad_count']} -> {cand_sig['pad_count']})")
    if cand_sig["copper_zone_count"] < base_sig["copper_zone_count"]:
        issues.append(
            f"Copper zones dropped ({base_sig['copper_zone_count']} -> {cand_sig['copper_zone_count']})"
        )
    if cand_sig["net_count"] < base_sig["net_count"]:
        issues.append(f"Net table shrank ({base_sig['net_count']} -> {cand_sig['net_count']})")
    return (len(issues) == 0), issues


def _acquire_route_lock(project_dir: Path, pcb_path: Path) -> tuple[bool, Any, Path, str]:
    """Acquire non-blocking single-instance `fcntl.flock` on `<project_dir>/.pcb-route.lock`."""
    lock_path = project_dir / ".pcb-route.lock"
    try:
        fh = lock_path.open("a+", encoding="utf-8")
    except OSError as exc:
        return False, None, lock_path, f"Cannot open route lock file {lock_path}: {exc}"
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, OSError):
        owner_info = ""
        try:
            fh.seek(0)
            owner_info = fh.read().strip()
        except Exception:
            owner_info = ""
        finally:
            try:
                fh.close()
            except Exception:
                pass
        detail = f"Another pcb-route instance already holds {lock_path}"
        if owner_info:
            detail += f" ({owner_info})"
        return False, None, lock_path, detail

    payload = json.dumps(
        {
            "pid": os.getpid(),
            "pcb": str(pcb_path),
            "started_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
    )
    try:
        fh.seek(0)
        fh.truncate()
        fh.write(payload + "\n")
        fh.flush()
    except OSError:
        pass
    return True, fh, lock_path, "ok"


def _release_route_lock(fh: Any, lock_path: Path) -> None:
    """Release persistent flock safely (NEVER unlink lock_path so concurrent openers always share the same inode!)."""
    if fh is None:
        return
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        fh.close()
    except OSError:
        pass


_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_TIME_NOISE_RE = re.compile(
    r"\[\s*\d+(?:\.\d+)?\s*(?:ms|s|sec|secs|min|mins)\s*\]"
    r"|\b\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?\b"
    r"|\b\d+(?:\.\d+)?\s*(?:ms|s|sec|secs|min|mins)\b",
    re.I,
)
_ZERO_PROGRESS_RE = re.compile(
    r"\b0\s+expansions?\b|\bexpansions?\s*[:=]\s*0\b"
    r"|\bsearches?\s*[:=]\s*0\b|\b0\s+searches?\b",
    re.I,
)
_ACTION_PROGRESS_RE = re.compile(
    r"\+\s*[1-9]\d*\s+(?:seg|via)"
    r"|\brouting\s+net\b|\brouted\s+as\s+a\s+unit\b|\bconnections?\s+improved\b",
    re.I,
)
_ACTION_IGNORE_RE = re.compile(
    r"\b(?:0\s+expansions?|0\s+searches?|0\s+connections?\s+improved|boxed-in|failed|stalled|waiting|heartbeat|elapsed)\b",
    re.I,
)

_TRACEMAKER_SOFT_ZONES_CACHE: dict[str, bool] = {}

# Process-group child tracking & signal-abort state (v7.2.0 Bug B11 fix)
_ACTIVE_CHILD_PROCS: list[subprocess.Popen[Any]] = []
_TERMINATION_SIGNAL: int | None = None


class _RouteTerminatedBySignal(BaseException):
    """Raised by SIGTERM/SIGINT handler so no `except Exception:` block can swallow termination."""

    def __init__(self, signum: int) -> None:
        self.signum = int(signum)
        self.exit_code = 128 + int(signum)
        super().__init__(f"Terminated by signal {signum} (exit {self.exit_code})")


def _kill_process_group(proc: subprocess.Popen[Any] | None, *, sig: int = signal.SIGKILL) -> bool:
    """Kill `proc` and its entire child process group (created via `start_new_session=True`)."""
    if proc is None:
        return False
    killed = False
    try:
        if proc.poll() is None:
            try:
                pgid = os.getpgid(proc.pid)
                os.killpg(pgid, sig)
                killed = True
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    proc.kill()
                    killed = True
                except OSError:
                    pass
            try:
                proc.wait(timeout=2.0)
            except Exception:
                if sig != signal.SIGKILL:
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                        proc.wait(timeout=2.0)
                    except Exception:
                        pass
    except Exception:
        pass
    return killed


def _kill_all_active_children() -> int:
    """Immediately SIGKILL every tracked active child process group."""
    killed_cnt = 0
    for proc in list(_ACTIVE_CHILD_PROCS):
        if _kill_process_group(proc, sig=signal.SIGKILL):
            killed_cnt += 1
    return killed_cnt


def _strip_zone_filled_polygons(pcb_text: str) -> tuple[str, int]:
    """Strip saved `(filled_polygon ...)` blocks from copper zones in an isolated scratch PCB.

    Prevents stale pre-filled pours from boxing in bulk autorouters (`tracemaker`, `krt`,
    `freerouting`). All zones are cleanly refilled during candidate DRC and Stage 3 save.
    """
    if "(filled_polygon" not in pcb_text:
        return pcb_text, 0
    n = len(pcb_text)
    i = 0
    in_str = False
    esc = False
    line_start = True
    delete_spans: list[tuple[int, int]] = []

    while i < n:
        c = pcb_text[i]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            if c == "\n":
                line_start = True
            i += 1
            continue
        if (c == "#" and line_start) or c == ";":
            nl = pcb_text.find("\n", i)
            if nl == -1:
                break
            i = nl + 1
            line_start = True
            continue
        if c == '"':
            in_str = True
            line_start = False
            i += 1
            continue
        if c == "\n":
            line_start = True
            i += 1
            continue
        if c in " \t\r":
            i += 1
            continue
        line_start = False
        if c == "(":
            j = i + 1
            while j < n and pcb_text[j] in " \t\r\n":
                j += 1
            k = j
            while k < n and pcb_text[k] not in ' \t\r\n()"':
                k += 1
            if pcb_text[j:k] == "filled_polygon":
                # Consume the entire balanced `(filled_polygon ...)` subtree
                depth = 1
                p = k
                s_in = False
                s_esc = False
                s_ls = False
                while p < n and depth > 0:
                    ch = pcb_text[p]
                    if s_in:
                        if s_esc:
                            s_esc = False
                        elif ch == "\\":
                            s_esc = True
                        elif ch == '"':
                            s_in = False
                        if ch == "\n":
                            s_ls = True
                        p += 1
                        continue
                    if (ch == "#" and s_ls) or ch == ";":
                        nl = pcb_text.find("\n", p)
                        if nl == -1:
                            p = n
                            break
                        p = nl + 1
                        s_ls = True
                        continue
                    if ch == '"':
                        s_in = True
                        s_ls = False
                    elif ch == "\n":
                        s_ls = True
                    elif ch not in " \t\r":
                        s_ls = False
                        if ch == "(":
                            depth += 1
                        elif ch == ")":
                            depth -= 1
                    p += 1
                if depth == 0:
                    delete_spans.append((i, p))
                    i = p
                    continue
        i += 1

    if not delete_spans:
        return pcb_text, 0
    out = pcb_text
    for s, e in reversed(delete_spans):
        ls = s
        while ls > 0 and out[ls - 1] in " \t":
            ls -= 1
        le = e
        if le < len(out) and out[le] == "\r":
            le += 1
        if le < len(out) and out[le] == "\n":
            le += 1
        if ls == 0 or out[ls - 1] == "\n":
            out = out[:ls] + out[le:]
        else:
            out = out[:s] + out[e:]
    return out, len(delete_spans)


def _repair_starved_thermal_zones(pcb_text: str, mode: str = "thru_hole_only") -> tuple[str, int]:
    """Repair copper zone thermal-relief settings when routing triggers benign `starved_thermal`.

    Modes (applied progressively, NEVER touching foreign-net clearances or keepouts):
      - `thru_hole_only`: upgrade `(connect_pads thru_hole_only ...)` -> `(connect_pads ...)`
        so both SMD and THT pads receive standard thermal reliefs.
      - `tighten_spokes`: additionally reduce overly wide `(thermal_gap > 0.30)` and
        `(thermal_bridge_width > 0.30)` to `0.25` mm so >=2 spokes fit around crowded pads.
      - `solid`: switch copper-zone pad connections to solid `(connect_pads yes ...)` to
        eliminate remaining starved-thermal errors while keeping foreign-net clearance intact.
    """
    if "(zone" not in pcb_text:
        return pcb_text, 0

    n = len(pcb_text)
    i = 0
    in_str = False
    esc = False
    line_start = True
    zone_spans: list[tuple[int, int]] = []

    while i < n:
        c = pcb_text[i]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            if c == "\n":
                line_start = True
            i += 1
            continue
        if (c == "#" and line_start) or c == ";":
            nl = pcb_text.find("\n", i)
            if nl == -1:
                break
            i = nl + 1
            line_start = True
            continue
        if c == '"':
            in_str = True
            line_start = False
            i += 1
            continue
        if c == "\n":
            line_start = True
            i += 1
            continue
        if c in " \t\r":
            i += 1
            continue
        line_start = False
        if c == "(":
            j = i + 1
            while j < n and pcb_text[j] in " \t\r\n":
                j += 1
            k = j
            while k < n and pcb_text[k] not in ' \t\r\n()"':
                k += 1
            if pcb_text[j:k] == "zone":
                depth = 1
                p = k
                s_in = False
                s_esc = False
                s_ls = False
                while p < n and depth > 0:
                    ch = pcb_text[p]
                    if s_in:
                        if s_esc:
                            s_esc = False
                        elif ch == "\\":
                            s_esc = True
                        elif ch == '"':
                            s_in = False
                        if ch == "\n":
                            s_ls = True
                        p += 1
                        continue
                    if (ch == "#" and s_ls) or ch == ";":
                        nl = pcb_text.find("\n", p)
                        if nl == -1:
                            p = n
                            break
                        p = nl + 1
                        s_ls = True
                        continue
                    if ch == '"':
                        s_in = True
                        s_ls = False
                    elif ch == "\n":
                        s_ls = True
                    elif ch not in " \t\r":
                        s_ls = False
                        if ch == "(":
                            depth += 1
                        elif ch == ")":
                            depth -= 1
                    p += 1
                if depth == 0:
                    zone_spans.append((i, p))
                    i = p
                    continue
        i += 1

    replacements: list[tuple[int, int, str]] = []
    for s, e in zone_spans:
        raw = pcb_text[s:e]
        if "(keepout" in raw:
            continue
        new_raw = raw
        if mode in ("thru_hole_only", "tighten_spokes"):
            new_raw = re.sub(r"\(connect_pads\s+thru_hole_only\b", "(connect_pads", new_raw)
        if mode == "tighten_spokes":
            new_raw = re.sub(
                r"\(thermal_gap\s+([0-9.]+)\)",
                lambda m: "(thermal_gap 0.25)" if float(m.group(1)) > 0.30 else m.group(0),
                new_raw,
            )
            new_raw = re.sub(
                r"\(thermal_bridge_width\s+([0-9.]+)\)",
                lambda m: "(thermal_bridge_width 0.25)" if float(m.group(1)) > 0.30 else m.group(0),
                new_raw,
            )
        if mode == "solid":
            new_raw = re.sub(r"\(connect_pads\s+(?:thru_hole_only|no)\b", "(connect_pads yes", new_raw)
            new_raw = re.sub(r"\(connect_pads(\s*\(clearance\b)", r"(connect_pads yes\1", new_raw)
        if new_raw != raw:
            replacements.append((s, e, new_raw))

    if not replacements:
        return pcb_text, 0
    out = pcb_text
    for s, e, new_raw in reversed(replacements):
        out = out[:s] + new_raw + out[e:]
    return out, len(replacements)


def _tracemaker_supports_soft_zones(tracemaker_bin: str) -> bool:
    if tracemaker_bin in _TRACEMAKER_SOFT_ZONES_CACHE:
        return _TRACEMAKER_SOFT_ZONES_CACHE[tracemaker_bin]
    rc, so, se, timed_out = run_subprocess([tracemaker_bin, "route", "--help"], timeout=10)
    supported = (not timed_out) and (rc == 0) and ("--soft-zones" in f"{so}\n{se}")
    _TRACEMAKER_SOFT_ZONES_CACHE[tracemaker_bin] = supported
    return supported


def run_subprocess_with_stagnation(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    timeout: int = 300,
    stagnation_timeout_s: float = 0.0,
    watch_file: Path | None = None,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str, bool, bool]:
    """Run subprocess with optional wall-clock stagnation termination.

    Returns `(rc, stdout, stderr, timed_out, stagnated)`.
    Monitors stdout/stderr progress lines and `watch_file` mtime/size; if the
    process produces zero forward progress for `stagnation_timeout_s` seconds,
    terminates it cleanly (`SIGTERM` -> `SIGKILL`) so the backend ladder can
    escalate immediately!
    """
    if _TERMINATION_SIGNAL is not None:
        raise _RouteTerminatedBySignal(_TERMINATION_SIGNAL)
    if stagnation_timeout_s <= 0 or stagnation_timeout_s >= float(timeout):
        rc, so, se, to = run_subprocess(cmd, cwd=cwd, timeout=timeout, env=env)
        return rc, so, se, to, False

    run_env = os.environ.copy()
    run_env["LC_ALL"] = "C"
    if env:
        run_env.update(env)
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd) if cwd else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=run_env,
            start_new_session=True,
        )
    except FileNotFoundError as exc:
        return 127, "", str(exc), False, False
    _ACTIVE_CHILD_PROCS.append(proc)

    sel = selectors.DefaultSelector()
    assert proc.stdout is not None and proc.stderr is not None
    os.set_blocking(proc.stdout.fileno(), False)
    os.set_blocking(proc.stderr.fileno(), False)
    sel.register(proc.stdout, selectors.EVENT_READ, data="out")
    sel.register(proc.stderr, selectors.EVENT_READ, data="err")

    out_chunks: list[str] = []
    err_chunks: list[str] = []
    t0 = time.monotonic()
    last_progress = t0
    best_opens: int | None = None
    best_routed: int | None = None
    best_nets: int | None = None
    # Work/churn counters (tracked separately from actual routing improvement so a cycling router
    # doing endless passes/ripups/searches/expansions with zero open reduction still stagnates cleanly!)
    work_expansions: int | None = None
    work_searches: int | None = None
    work_pass: int | None = None
    work_ripups: int | None = None
    seen_action_sigs: set[str] = set()
    last_file_stat: tuple[int, int] | None = None
    timed_out = False
    stagnated = False

    def _check_progress_text(chunk: str) -> bool:
        nonlocal best_opens, best_routed, best_nets
        nonlocal work_expansions, work_searches, work_pass, work_ripups
        progressed = False
        for raw_line in chunk.splitlines():
            s = _ANSI_ESCAPE_RE.sub("", raw_line).strip()
            if not s:
                continue
            # Explicit zero-progress heartbeat/summary lines NEVER count as forward progress!
            if _ZERO_PROGRESS_RE.search(s):
                continue

            matched_counter = False

            # Decreasing routing-improvement counter: unrouted / opens / remaining / unconnected
            m_open = re.search(r"\b(?:unrouted|opens|remaining|unconnected)\b\s*[:=\s]\s*(\d+)", s, re.I)
            if m_open:
                matched_counter = True
                val = int(m_open.group(1))
                if best_opens is None:
                    best_opens = val
                    if val == 0:
                        progressed = True
                elif val < best_opens:
                    best_opens = val
                    progressed = True

            # Work-only search counter: expansions (> 0) — NEVER resets stagnation once `opens` is being tracked;
            # before any `opens` line appears, only the initial 0->positive startup transition counts once.
            m_exp = re.search(r"\b(\d+)\s+expansions?\b|\bexpansions?\b\s*[:=]\s*(\d+)", s, re.I)
            if m_exp:
                matched_counter = True
                val = int(m_exp.group(1) or m_exp.group(2))
                if val > 0:
                    if best_opens is None and work_expansions is None:
                        progressed = True
                    if work_expansions is None or val > work_expansions:
                        work_expansions = val

            # Work-only search counter: searches (> 0) — NEVER resets stagnation once `opens` is being tracked;
            # before any `opens` line appears, only the initial 0->positive startup transition counts once.
            m_srch = re.search(r"\bsearches?\b\s*[:=]\s*(\d+)|\b(\d+)\s+searches?\b", s, re.I)
            if m_srch:
                matched_counter = True
                val = int(m_srch.group(1) or m_srch.group(2))
                if val > 0:
                    if best_opens is None and work_searches is None:
                        progressed = True
                    if work_searches is None or val > work_searches:
                        work_searches = val

            # Increasing routing-improvement counter: routed / completed / connected / successful (> 0)
            m_routed = re.search(
                r"\b(?:routed|completed|connected|successful)\b\s*[:=\s]\s*(\d+)"
                r"|\b(\d+)\s*/\s*\d+\s+(?:nets?|pads?|connections?)\b",
                s,
                re.I,
            )
            if m_routed:
                matched_counter = True
                val = int(m_routed.group(1) or m_routed.group(2))
                if val > 0 and (best_routed is None or val > best_routed):
                    best_routed = val
                    progressed = True

            # Increasing routing-improvement counter: net index / nets (> 0)
            m_nets = re.search(r"\bnets?\b\s*[:=#\s]\s*(\d+)", s, re.I)
            if m_nets:
                matched_counter = True
                val = int(m_nets.group(1))
                if val > 0 and (best_nets is None or val > best_nets):
                    best_nets = val
                    progressed = True

            # Work-only counter: pass / round / iteration (NEVER resets stagnation without actual routing improvement!)
            m_pass = re.search(r"\b(?:pass|round|iteration)\b\s*[:=#\s]\s*(\d+)", s, re.I)
            if m_pass:
                matched_counter = True
                val = int(m_pass.group(1))
                if val > 0 and (work_pass is None or val > work_pass):
                    work_pass = val

            # Work-only counter: ripup / rips (NEVER resets stagnation without actual routing improvement!)
            m_rip = re.search(r"\b(?:ripups?|rips?)\b\s*[:=\s]\s*(\d+)", s, re.I)
            if m_rip:
                matched_counter = True
                val = int(m_rip.group(1))
                if val > 0 and (work_ripups is None or val > work_ripups):
                    work_ripups = val

            # Deduplicated positive routing-action signature (stripped of timestamps/elapsed-time noise).
            # Alternating heartbeat lines repeat inside `seen_action_sigs` and NEVER reset stagnation!
            if not matched_counter and _ACTION_PROGRESS_RE.search(s) and not _ACTION_IGNORE_RE.search(s):
                norm_sig = re.sub(r"\s+", " ", _TIME_NOISE_RE.sub("", s)).strip().lower()
                if norm_sig and norm_sig not in seen_action_sigs and len(seen_action_sigs) < 4096:
                    seen_action_sigs.add(norm_sig)
                    progressed = True
        return progressed

    try:
        while True:
            if _TERMINATION_SIGNAL is not None:
                _kill_process_group(proc, sig=signal.SIGKILL)
                raise _RouteTerminatedBySignal(_TERMINATION_SIGNAL)
            now = time.monotonic()
            if now - t0 >= float(timeout):
                timed_out = True
                break
            if now - last_progress >= float(stagnation_timeout_s):
                stagnated = True
                timed_out = True
                break
            if watch_file is not None and watch_file.exists():
                try:
                    st = watch_file.stat()
                    fsig = (int(st.st_size), int(st.st_mtime_ns))
                    if last_file_stat is None:
                        last_file_stat = fsig
                    elif fsig != last_file_stat:
                        last_file_stat = fsig
                        last_progress = now
                except OSError:
                    pass

            if proc.poll() is not None:
                # Drain any remaining buffered bytes
                for key, _ in sel.select(timeout=0.05):
                    try:
                        data = key.fileobj.read(65536)
                    except BlockingIOError:
                        data = b""
                    if data:
                        txt = data.decode("utf-8", errors="replace")
                        if key.data == "out":
                            out_chunks.append(txt)
                        else:
                            err_chunks.append(txt)
                break

            events = sel.select(timeout=0.1)
            for key, _ in events:
                try:
                    data = key.fileobj.read(65536)
                except BlockingIOError:
                    data = b""
                if not data:
                    try:
                        sel.unregister(key.fileobj)
                    except Exception:
                        pass
                    continue
                txt = data.decode("utf-8", errors="replace")
                if key.data == "out":
                    out_chunks.append(txt)
                else:
                    err_chunks.append(txt)
                if _check_progress_text(txt):
                    last_progress = time.monotonic()

        if timed_out and proc.poll() is None:
            _kill_process_group(proc, sig=signal.SIGTERM)
            if proc.poll() is None:
                _kill_process_group(proc, sig=signal.SIGKILL)
    except BaseException:
        _kill_process_group(proc, sig=signal.SIGKILL)
        raise
    finally:
        try:
            _ACTIVE_CHILD_PROCS.remove(proc)
        except ValueError:
            pass
        sel.close()
        try:
            proc.stdout.close()
            proc.stderr.close()
        except Exception:
            pass

    out_s = "".join(out_chunks)
    err_s = "".join(err_chunks)
    if stagnated:
        return 124, out_s, f"STAGNATION_TIMEOUT after {stagnation_timeout_s}s\n{err_s}", True, True
    if timed_out:
        return 124, out_s, f"TIMEOUT after {timeout}s\n{err_s}", True, False
    return int(proc.returncode or 0), out_s, err_s, False, False


def run_subprocess(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    timeout: int = 300,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str, bool]:
    if _TERMINATION_SIGNAL is not None:
        raise _RouteTerminatedBySignal(_TERMINATION_SIGNAL)
    run_env = os.environ.copy()
    run_env["LC_ALL"] = "C"
    if env:
        run_env.update(env)
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd) if cwd else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=run_env,
            start_new_session=True,
        )
    except FileNotFoundError as exc:
        return 127, "", str(exc), False

    _ACTIVE_CHILD_PROCS.append(proc)
    try:
        out_b, err_b = proc.communicate(timeout=timeout)
        out = out_b.decode("utf-8", errors="replace") if isinstance(out_b, bytes) else (out_b or "")
        err = err_b.decode("utf-8", errors="replace") if isinstance(err_b, bytes) else (err_b or "")
        return int(proc.returncode or 0), out, err, False
    except subprocess.TimeoutExpired:
        _kill_process_group(proc, sig=signal.SIGKILL)
        try:
            out_b, err_b = proc.communicate(timeout=2.0)
        except Exception:
            out_b, err_b = b"", b""
        out = out_b.decode("utf-8", errors="replace") if isinstance(out_b, bytes) else (out_b or "")
        err = err_b.decode("utf-8", errors="replace") if isinstance(err_b, bytes) else (err_b or "")
        return 124, out, f"TIMEOUT after {timeout}s\n{err}", True
    except BaseException:
        _kill_process_group(proc, sig=signal.SIGKILL)
        raise
    finally:
        try:
            _ACTIVE_CHILD_PROCS.remove(proc)
        except ValueError:
            pass


def resolve_tool(env_var: str, candidates: list[str]) -> str | None:
    override = os.environ.get(env_var, "").strip()
    if override:
        p = Path(override)
        if p.exists() and os.access(p, os.X_OK):
            return str(p)
        found = shutil.which(override)
        if found:
            return found
        return None
    for cand in candidates:
        found = shutil.which(cand)
        if found:
            return found
    return None


def resolve_krt_script(rel_path: str) -> Path | None:
    env_repo = os.environ.get("KRT_REPO", "").strip()
    bases: list[Path] = []
    if env_repo:
        bases.append(Path(env_repo))
    bases.append(Path.home() / ".local" / "share" / "pcb-tools" / "repos" / "KiCadRoutingTools")
    for base in bases:
        cand = base / rel_path
        if cand.exists():
            return cand
    return None


def validate_net_token(name: str, label: str) -> tuple[bool, str]:
    if not name:
        return False, f"Empty {label} name"
    if name.startswith("-"):
        return False, f"Option-injection rejected in {label}: {name!r} starts with '-'"
    if any(ch in name for ch in ("\x00", "\n", "\r")):
        return False, f"Invalid control character in {label}: {name!r}"
    return True, "ok"


# ---------------------------------------------------------------------------
# Strict KiCad DRC & Unconnected Terminal-Pair Extraction
# ---------------------------------------------------------------------------

def _extract_bracketed_net(desc: str) -> str | None:
    """Extract net name from KiCad DRC '[NET]' tokens, preserving nested bus brackets like 'BUS[0]'."""
    start = desc.find("[")
    if start != -1:
        depth = 0
        for idx in range(start, len(desc)):
            ch = desc[idx]
            if ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    inner = desc[start + 1 : idx].strip()
                    if inner:
                        return inner
                    break
    m = re.search(r"\[(.+)\]\s+(?:on|of)\b", desc)
    if m and m.group(1).strip():
        return m.group(1).strip()
    m = re.search(r"\[(.+)\]", desc)
    if m and m.group(1).strip():
        return m.group(1).strip()
    return None


def _extract_unconnected_net_name(item: dict[str, Any]) -> str:
    for sub in item.get("items", []):
        if isinstance(sub, dict):
            desc = str(sub.get("description", ""))
            extracted = _extract_bracketed_net(desc)
            if extracted:
                return extracted
    desc_top = str(item.get("description", ""))
    extracted_top = _extract_bracketed_net(desc_top)
    if extracted_top:
        return extracted_top
    return f"UNSPECIFIED_OPEN_{item.get('type', 'unknown')}"


def _extract_terminal_pair_key(item: dict[str, Any]) -> str:
    """Builds a canonical terminal-endpoint signature for 2-strike connected-component tracking."""
    net = _extract_unconnected_net_name(item)
    endpoints: list[str] = []
    for sub in item.get("items", []):
        if isinstance(sub, dict):
            uid = str(sub.get("uuid", "")).strip()
            desc = str(sub.get("description", "")).strip()
            pos = sub.get("pos")
            if isinstance(pos, dict) and "x" in pos and "y" in pos:
                pt = f"({round(float(pos['x']), 2)},{round(float(pos['y']), 2)})"
            else:
                pt = ""
            endpoints.append(uid or f"{desc}@{pt}")
    endpoints.sort()
    return f"{net}::{'|'.join(endpoints)}" if endpoints else f"{net}::{item.get('description', '')}"


_DIFF_PAIR_WARNING_CODES: set[str] = {
    "DIFF_PAIR_PRELOCKED_LOW_COUPLING",
    "DIFF_PAIR_LOCKED_POST_STAGE1_LOW_COUPLING",
    "DIFF_PAIR_LOW_COUPLING_POST_STAGE1",
    "DIFF_PAIR_LOW_COUPLING",
}


def _load_emc_spec_diff_pair_config(
    emc_spec: Path | dict[str, Any] | None,
) -> tuple[dict[tuple[str, str], dict[str, Any]] | None, float, list[tuple[str, str]], str | None]:
    """Load diff-pair target_gap_mm and min_coupling from emc_spec.json to unify with emc_si_gate.py."""
    if emc_spec is None:
        return None, 0.50, [], None
    if isinstance(emc_spec, Path):
        if not emc_spec.is_file():
            return None, 0.50, [], f"--emc-spec file not found: {emc_spec}"
        try:
            spec_obj = json.loads(emc_spec.read_text(encoding="utf-8"))
        except Exception as exc:
            return None, 0.50, [], f"Failed to parse --emc-spec JSON ({emc_spec}): {exc}"
    elif isinstance(emc_spec, dict):
        spec_obj = emc_spec
    else:
        return None, 0.50, [], f"Invalid emc_spec type: {type(emc_spec).__name__}"

    if not isinstance(spec_obj, dict):
        return None, 0.50, [], "--emc-spec root must be a JSON object"
    if spec_obj.get("_example_template") is True:
        return None, 0.50, [], "EXAMPLE_SPEC_UNMODIFIED: customize --emc-spec and remove '_example_template'"

    default_min_cpl = float(spec_obj.get("min_diff_coupling", 0.50))
    cfg_map: dict[tuple[str, str], dict[str, Any]] = {}
    spec_pairs: list[tuple[str, str]] = []
    raw_pairs = spec_obj.get("diff_pairs") or []
    if not isinstance(raw_pairs, list):
        return None, 0.50, [], "--emc-spec 'diff_pairs' must be a list"
    for dp in raw_pairs:
        if not isinstance(dp, dict):
            continue
        p_net = str(dp.get("p", "")).strip()
        n_net = str(dp.get("n", "")).strip()
        if not (p_net and n_net):
            continue
        spec_pairs.append((p_net, n_net))
        tg = float(dp["target_gap_mm"]) if dp.get("target_gap_mm") is not None else None
        mc = float(dp.get("min_coupling", default_min_cpl))
        ms = float(dp["max_skew_mm"]) if dp.get("max_skew_mm") is not None else 0.50
        tw = float(dp["track_width_mm"]) if dp.get("track_width_mm") is not None else None
        entry = {"target_gap_mm": tg, "min_coupling": mc, "max_skew_mm": ms, "track_width_mm": tw}
        pn_norm = (p_net.lstrip("/"), n_net.lstrip("/"))
        cfg_map[pn_norm] = entry
        cfg_map[(pn_norm[1], pn_norm[0])] = entry
    return cfg_map, default_min_cpl, spec_pairs, None


def _diff_pair_diagnostics(
    board: Any,
    locked_before: dict[str, int],
    pairs: list[tuple[str, str]],
    *,
    deferred: bool = False,
    stage: str = "stage1",
    pair_configs: dict[tuple[str, str], dict[str, Any]] | None = None,
    default_min_coupling: float = 0.50,
) -> list[dict[str, Any]]:
    from emc_si_gate import _calc_diff_coupling_ratio_symmetric, _net_matches

    def _sum_counts(counts: dict[str, int], target: str) -> int:
        return sum(cnt for nm, cnt in counts.items() if _net_matches(nm, target))

    rows = []
    for p_net, n_net in pairs:
        p = [s for s in board.segments if _net_matches(s.net, p_net)]
        n = [s for s in board.segments if _net_matches(s.net, n_net)]
        cfg = pair_configs.get((p_net.strip().lstrip("/"), n_net.strip().lstrip("/"))) if pair_configs is not None else None
        target_gap = cfg.get("target_gap_mm") if cfg is not None else None
        min_cpl = float(cfg["min_coupling"]) if (cfg is not None and cfg.get("min_coupling") is not None) else default_min_coupling
        ratio = _calc_diff_coupling_ratio_symmetric(p, n, target_gap)
        locked_pre = _sum_counts(locked_before, p_net) + _sum_counts(locked_before, n_net)
        locked_post = _sum_counts(board.locked_track_counts, p_net) + _sum_counts(board.locked_track_counts, n_net)
        locked = max(locked_pre, locked_post)
        via_z_p = board.net_via_z_length_mm(p_net, p) if hasattr(board, "net_via_z_length_mm") else 0.0
        via_z_n = board.net_via_z_length_mm(n_net, n) if hasattr(board, "net_via_z_length_mm") else 0.0
        len_p = sum(s.length for s in p) + via_z_p
        len_n = sum(s.length for s in n) + via_z_n
        status = "OK"
        if ratio + 1e-9 < min_cpl:
            if locked_pre > 0:
                status = "DIFF_PAIR_PRELOCKED_LOW_COUPLING"
            elif deferred:
                status = "DEFERRED"
            elif locked_post > 0:
                status = "DIFF_PAIR_LOCKED_POST_STAGE1_LOW_COUPLING"
            else:
                status = "DIFF_PAIR_LOW_COUPLING_POST_STAGE1" if stage == "stage1" else "DIFF_PAIR_LOW_COUPLING"
        row: dict[str, Any] = {
            "pair": f"{p_net}:{n_net}", "p_net": p_net, "n_net": n_net,
            "p_segments": _sum_counts(board.track_counts, p_net),
            "n_segments": _sum_counts(board.track_counts, n_net),
            "locked_segments": locked,
            "locked_before_stage1": locked_pre,
            "locked_after": locked_post,
            "coupled_ratio": ratio,
            "skew_mm": round(abs(len_p - len_n), 4),
            "status": status,
        }
        if pair_configs is not None:
            row["target_gap_mm"] = target_gap
            row["effective_max_gap_mm"] = round(target_gap * 1.5, 4) if target_gap is not None else None
            row["min_coupling"] = min_cpl
        rows.append(row)
    return rows


def _resolve_isolated_zone_net_pads(board: Any, net: str) -> list[Any]:
    """Resolve actual isolated pads on a zone net (e.g., GND) disconnected from its main copper island."""
    from emc_si_gate import _net_matches

    net_pads = [p for p in board.pads if _net_matches(p.net, net)]
    if not net_pads:
        return []
    net_segs = [s for s in board.segments if _net_matches(s.net, net)]
    net_vias = [v for v in board.vias if _net_matches(v.net, net)]
    net_zones = [z for z in board.zones if _net_matches(z.net, net) and z.is_filled and not z.filled_geom.is_empty]

    # Nodes: (kind, obj, layers_set, geom, area)
    nodes: list[tuple[str, Any, set[str], Any, float]] = []
    for z in net_zones:
        nodes.append(("zone", z, {z.layer}, z.filled_geom, float(z.filled_geom.area)))
    for p in net_pads:
        nodes.append(("pad", p, set(p.layers), p.geom, float(getattr(p.geom, "area", 0.0))))
    for s in net_segs:
        nodes.append(("seg", s, {s.layer}, s.geom, float(getattr(s.geom, "area", 0.0))))
    for v in net_vias:
        nodes.append(("via", v, set(v.layers), v.geom, float(getattr(v.geom, "area", 0.0))))

    n_nodes = len(nodes)
    parent = list(range(n_nodes))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    by_layer: dict[str, list[int]] = defaultdict(list)
    bounds_cache: list[tuple[float, float, float, float]] = []
    for idx, (_k, _obj, lyrs, geom, _area) in enumerate(nodes):
        bounds_cache.append(geom.bounds)
        for lyr in lyrs:
            by_layer[lyr].append(idx)

    for _lyr, idxs in by_layer.items():
        m = len(idxs)
        for i in range(m):
            ni = idxs[i]
            bi = bounds_cache[ni]
            gi_buf = None
            for j in range(i + 1, m):
                nj = idxs[j]
                if find(ni) == find(nj):
                    continue
                bj = bounds_cache[nj]
                if bi[2] + 0.005 < bj[0] or bj[2] + 0.005 < bi[0] or bi[3] + 0.005 < bj[1] or bj[3] + 0.005 < bi[1]:
                    continue
                if gi_buf is None:
                    gi_buf = nodes[ni][3].buffer(0.002)
                if gi_buf.intersects(nodes[nj][3]):
                    union(ni, nj)

    comp_stats: dict[int, list[Any]] = {}
    for idx, (kind, _obj, _lyrs, _geom, area) in enumerate(nodes):
        r = find(idx)
        st = comp_stats.setdefault(r, [0, 0.0, 0])  # [has_zone, total_area, item_count]
        if kind == "zone":
            st[0] = 1
        st[1] += area
        st[2] += 1

    if len(comp_stats) <= 1:
        return []
    main_root = max(comp_stats, key=lambda r: (comp_stats[r][0], comp_stats[r][1], comp_stats[r][2]))
    isolated: list[Any] = []
    for idx, (kind, obj, _lyrs, _geom, _area) in enumerate(nodes):
        if kind == "pad" and find(idx) != main_root:
            isolated.append(obj)
    return isolated


def _format_unrouted_blockers_stderr(blockers: list[dict[str, Any]], limit: int = 10) -> str:
    shown = blockers[:limit]
    lines = [f"[staged_route] Top unrouted_blockers ({len(shown)}/{len(blockers)}):"]
    for i, b in enumerate(shown, 1):
        net = b.get("net") or "?"
        ref = b.get("ref")
        pin = b.get("pin")
        loc = f"{ref}.{pin}" if ref and pin else (ref or b.get("endpoint_kind") or "item")
        x = b.get("x_mm")
        y = b.get("y_mm")
        coord = f"({x:.2f}, {y:.2f}) mm" if isinstance(x, (int, float)) and isinstance(y, (int, float)) else "(?, ?)"
        gnd_tag = " [isolated_gnd]" if b.get("is_isolated_gnd_pad") else ""
        near = b.get("nearest_foreign_nets") or []
        near_str = f" near={near}" if near else ""
        lines.append(f"  {i}. {net} {loc} @ {coord}{gnd_tag}{near_str}")
    return "\n".join(lines)


def _unrouted_blockers(pcb_path: Path, drc: dict[str, Any]) -> list[dict[str, Any]]:
    """Rank DRC witnesses by open count and locate nearby copper on overlapping layers."""
    opens = drc.get("_raw_drc", {}).get("unconnected_items", [])
    if not opens:
        return []
    from emc_si_gate import Point, parse_board

    board = parse_board(pcb_path)
    by_uuid = {pad.uuid: pad for pad in board.pads if pad.uuid}
    via_by_uuid = {via.uuid: via for via in board.vias if via.uuid}
    by_terminal = defaultdict(list)
    for pad in board.pads:
        by_terminal[pad.net, pad.ref, pad.pad_num].append(pad)
    zone_nets = {z.net for z in board.zones if z.net}
    isolated_zone_cache: dict[str, list[Any]] = {}
    witnesses = {}
    counts = Counter()
    for item in opens:
        for sub in item.get("items", []):
            if not isinstance(sub, dict):
                continue
            desc = sub.get("description", "")
            net = _extract_unconnected_net_name({"items": [sub], "description": item.get("description", "")})
            pos = sub.get("pos") or {}
            xy = (pos["x"], pos["y"]) if "x" in pos and "y" in pos else None
            pad = by_uuid.get(sub.get("uuid"))
            if pad is None:
                label = re.search(r"\bpad\s+(\S+)\s+\[.*\]\s+of\s+(\S+)", desc, re.I)
                if label:
                    matches = by_terminal.get((net, label[2], label[1]), [])
                    if len(matches) == 1:
                        pad = matches[0]
                    elif matches and xy:
                        pad = min(matches, key=lambda p: math.hypot(p.x - xy[0], p.y - xy[1]))
            via = via_by_uuid.get(sub.get("uuid"))
            if pad is not None:
                key = (pad.net, pad.ref, pad.pad_num, pad.x, pad.y)
                witness = (pad.geom, set(pad.layers), pad, "pad")
            elif via is not None:
                key = (via.net, "", "", via.x, via.y)
                witness = (via.geom, set(via.layers), None, "via")
            elif xy:
                # Expand generic zone anchors (e.g. Zone [GND] @ (0.32, 0.32)) into actual isolated pads on that net!
                is_zone_anchor = (
                    ("zone" in desc.lower())
                    or (net in zone_nets and "track" not in desc.lower() and "via" not in desc.lower())
                )
                if is_zone_anchor:
                    if net not in isolated_zone_cache:
                        isolated_zone_cache[net] = _resolve_isolated_zone_net_pads(board, net)
                    iso_pads = isolated_zone_cache[net]
                    if iso_pads:
                        for ipad in iso_pads:
                            ikey = (ipad.net, ipad.ref, ipad.pad_num, ipad.x, ipad.y)
                            witnesses[ikey] = (ipad.geom, set(ipad.layers), ipad, "pad")
                            counts[ikey] += 1
                        continue
                # KiCad can report both sides of a break as vias or tracks.
                layers = {layer for layer in board.copper_layers if layer in desc}
                if not layers:
                    layers = set(board.copper_layers)
                key = (net, "", "", *xy)
                witness = (Point(*xy), layers, None, "via" if "via" in desc.lower() else "item")
            else:
                continue
            witnesses[key] = witness
            counts[key] += 1

    copper = [(p.net, set(p.layers), p.geom, p) for p in board.pads]
    copper.extend((s.net, {s.layer}, s.geom, s) for s in board.segments)
    copper.extend((v.net, set(v.layers), v.geom, v) for v in board.vias)
    copper.extend((z.net, {z.layer}, z.filled_geom, z) for z in board.zones if z.is_filled)
    rows = []
    for key in sorted(witnesses, key=lambda k: (-counts[k], not bool(k[1]), k))[:20]:
        net, ref, pin, x, y = key
        geometry, layers, pad, kind = witnesses[key]
        distances: dict[str, float] = {}
        isolated = pad is not None and net.rsplit("/", 1)[-1].upper() == "GND"
        for other_net, other_layers, other_geom, obj in copper:
            if obj is pad or not other_net or layers.isdisjoint(other_layers):
                continue
            if other_net == net:
                if isolated and geometry.intersects(other_geom):
                    isolated = False
            else:
                distance = geometry.distance(other_geom)
                distances[other_net] = min(distance, distances.get(other_net, math.inf))
        rows.append({
            "net": net, "ref": ref or None, "pin": pin or None, "x_mm": round(x, 5), "y_mm": round(y, 5),
            "nearest_foreign_nets": sorted(distances, key=lambda name: (distances[name], name))[:3],
            "is_isolated_gnd_pad": isolated, "endpoint_kind": kind,
        })
    return rows


def _public_drc_dict(drc: dict[str, Any]) -> dict[str, Any]:
    """Return a JSON-report-safe shallow copy without large `_raw_drc` payloads."""
    return {k: v for k, v in drc.items() if k != "_raw_drc"}


def _fallback_analyze_drc_truncation(data: dict[str, Any]) -> dict[str, Any]:
    """Fallback saturation analyzer when `kicad_drc_adapter.py` cannot be imported."""
    counts: Counter[tuple[str, str]] = Counter()
    for arr_name in ("violations", "unconnected_items", "schematic_parity"):
        raw = data.get(arr_name)
        if not isinstance(raw, list):
            continue
        for item in raw:
            if not isinstance(item, dict):
                continue
            vt = str(item.get("type") or ("unconnected_items" if arr_name == "unconnected_items" else "unknown")).lower()
            counts[(arr_name, vt)] += 1
    capped: list[dict[str, Any]] = []
    for (arr_name, vt), cnt in sorted(counts.items()):
        lim = 499 if (vt in ("clearance", "unconnected_items") or arr_name == "unconnected_items") else 199
        if cnt >= lim:
            capped.append(
                {
                    "array": arr_name,
                    "type": vt,
                    "observed_count": cnt,
                    "limit": lim,
                    "possibly_truncated": True,
                    "count_lower_bound": cnt,
                    "count_upper_bound": None,
                }
            )
    unc_trunc = any(c["array"] == "unconnected_items" or c["type"] == "unconnected_items" for c in capped)
    return {
        "possibly_truncated": bool(capped),
        "capped_types": sorted({c["type"] for c in capped}),
        "capped_entries": capped,
        "unconnected_possibly_truncated": unc_trunc,
    }


def _compare_drc_pair(best_drc: dict[str, Any], cand_drc: dict[str, Any]) -> dict[str, Any]:
    """Compare baseline/best vs candidate DRC using `kicad_drc_adapter.compare_drc_reports`."""
    b_raw = best_drc.get("_raw_drc")
    c_raw = cand_drc.get("_raw_drc")
    if _DRC_ADAPTER is not None and isinstance(b_raw, dict) and isinstance(c_raw, dict):
        return _DRC_ADAPTER.compare_drc_reports(b_raw, c_raw, errors_only=True, check_unconnected_net_regressions=True)

    # Clean fallback if called with synthetic summary dicts lacking `_raw_drc`
    b_types = Counter(best_drc.get("error_types") or {})
    c_types = Counter(cand_drc.get("error_types") or {})
    added_types = sorted(t for t, cnt in c_types.items() if cnt > b_types.get(t, 0))
    critical = {"shorting_items", "clearance", "solder_mask_bridge", "malformed_outline", "unconnected_items"}
    added_crit = sorted(t for t in added_types if t in critical)
    b_tr_obj = best_drc.get("truncation") or {}
    c_tr_obj = cand_drc.get("truncation") or {}
    if "blocking_capped_types" in b_tr_obj or "blocking_capped_types" in c_tr_obj:
        b_capped = list(b_tr_obj.get("blocking_capped_types") or [])
        c_capped = list(c_tr_obj.get("blocking_capped_types") or [])
        b_trunc = bool(b_capped)
        c_trunc = bool(c_capped)
    else:
        b_capped = list(b_tr_obj.get("capped_types") or [])
        c_capped = list(c_tr_obj.get("capped_types") or [])
        b_trunc = bool(b_tr_obj.get("possibly_truncated"))
        c_trunc = bool(c_tr_obj.get("possibly_truncated"))
    unresolved = sorted(set(b_capped) | set(c_capped))
    if added_types or (cand_drc.get("drc_errors") or 0) > (best_drc.get("drc_errors") or 0):
        no_new: bool | str = False
    elif isinstance(c_raw, dict) and all(c_raw.get(key) == [] for key in ("violations", "unconnected_items", "schematic_parity")):
        no_new = True
        unresolved = []
    elif b_trunc or c_trunc:
        no_new = "unknown"
    else:
        no_new = True
    return {
        "no_new_violations": no_new,
        "added_count": sum(max(0, c_types[t] - b_types.get(t, 0)) for t in c_types),
        "removed_count": sum(max(0, b_types[t] - c_types.get(t, 0)) for t in b_types),
        "added_types": added_types,
        "added_critical_types": added_crit,
        "unresolved_truncated_types": unresolved,
        "baseline_possibly_truncated": b_trunc,
        "candidate_possibly_truncated": c_trunc,
    }


def run_kicad_drc(
    kicad_cli: str,
    pcb_path: Path,
    out_json: Path,
    *,
    timeout: int = 180,
    save_board: bool = False,
    kicad_python: str | None = None,
) -> dict[str, Any]:
    balanced, reason = check_sexpr_balanced(pcb_path)
    if not balanced:
        return {
            "ok": False,
            "rc": -1,
            "error": reason,
            "drc_errors": None,
            "drc_warnings": None,
            "unconnected_count": None,
            "unconnected_nets": [],
            "unconnected_terminal_pairs": [],
            "per_net_open_counts": {},
            "truncation": None,
        }

    refill_method = "kicad_cli_refill_zones"
    if _DRC_ADAPTER is not None:
        ad_res = _DRC_ADAPTER.run_drc_with_refill(
            kicad_cli,
            pcb_path,
            out_json,
            refill_zones=True,
            save_board=save_board,
            schematic_parity=False,
            severity_all=True,
            all_track_errors=True,
            kicad_python=kicad_python,
            cwd=pcb_path.parent,
            timeout_s=timeout,
            accepted_returncodes=(0, 5),
        )
        if not ad_res.get("ok"):
            return {
                "ok": False,
                "tool_missing": bool(ad_res.get("tool_missing")),
                "rc": ad_res.get("rc", -1),
                "timed_out": bool(ad_res.get("timed_out")),
                "refill_method": ad_res.get("refill_method"),
                "error": (
                    f"KiCad DRC failed (rc={ad_res.get('rc')}, timed_out={ad_res.get('timed_out')}): "
                    f"{ad_res.get('error')}"
                ),
                "drc_errors": None,
                "drc_warnings": None,
                "unconnected_count": None,
                "unconnected_nets": [],
                "unconnected_terminal_pairs": [],
                "per_net_open_counts": {},
                "truncation": None,
            }
        rc = int(ad_res["rc"])
        data = ad_res["drc_data"]
        trunc = ad_res["truncation"]
        refill_method = str(ad_res.get("refill_method") or refill_method)
    else:
        cmd = [kicad_cli, "pcb", "drc", "--format", "json", "--severity-all", "--all-track-errors"]
        if _kicad_cli_supports_refill_zones(kicad_cli):
            cmd.append("--refill-zones")
            if save_board and _kicad_cli_supports_save_board(kicad_cli):
                cmd.append("--save-board")
                refill_method = "kicad_cli_save_board"
        cmd.extend(["--output", str(out_json), str(pcb_path)])
        rc, stdout, stderr, timed_out = run_subprocess(cmd, cwd=pcb_path.parent, timeout=timeout)
        if timed_out or rc not in (0, 5) or not out_json.exists() or out_json.stat().st_size == 0:
            return {
                "ok": False,
                "rc": rc,
                "timed_out": timed_out,
                "error": (
                    f"KiCad DRC failed (rc={rc}, timed_out={timed_out}): "
                    f"{stderr.strip() or stdout.strip() or 'missing/empty DRC JSON'}"
                ),
                "drc_errors": None,
                "drc_warnings": None,
                "unconnected_count": None,
                "unconnected_nets": [],
                "unconnected_terminal_pairs": [],
                "per_net_open_counts": {},
                "truncation": None,
            }
        try:
            data = json.loads(out_json.read_text(encoding="utf-8"))
            for key in ("violations", "unconnected_items", "schematic_parity"):
                if not isinstance(data, dict) or not isinstance(data.get(key), list):
                    raise ValueError(f"DRC JSON requires an array named '{key}'")
                if any(not isinstance(item, dict) for item in data[key]):
                    raise ValueError(f"DRC JSON '{key}' entries must be objects")
            trunc = _fallback_analyze_drc_truncation(data)
        except Exception as exc:
            return {
                "ok": False,
                "rc": rc,
                "error": f"Failed to parse DRC JSON: {exc}",
                "drc_errors": None,
                "drc_warnings": None,
                "unconnected_count": None,
                "unconnected_nets": [],
                "unconnected_terminal_pairs": [],
                "per_net_open_counts": {},
                "truncation": None,
            }

    violations = data["violations"]
    unconnected = data["unconnected_items"]
    err_cnt = sum(
        1 for v in violations if isinstance(v, dict) and not v.get("excluded") and v.get("severity") == "error"
    )
    warn_cnt = sum(
        1 for v in violations if isinstance(v, dict) and not v.get("excluded") and v.get("severity") == "warning"
    )
    per_net = Counter(_extract_unconnected_net_name(u) for u in unconnected if isinstance(u, dict))
    term_pairs = sorted(_extract_terminal_pair_key(u) for u in unconnected if isinstance(u, dict))
    return {
        "ok": True,
        "rc": rc,
        "refill_method": refill_method,
        "all_track_errors": True,
        "drc_errors": err_cnt,
        "drc_warnings": warn_cnt,
        "unconnected_count": len(unconnected),
        "unconnected_nets": sorted(per_net.keys()),
        "unconnected_terminal_pairs": term_pairs,
        "per_net_open_counts": dict(sorted(per_net.items())),
        "error_types": dict(
            Counter(
                v.get("type", "unknown")
                for v in violations
                if isinstance(v, dict) and not v.get("excluded") and v.get("severity") == "error"
            )
        ),
        "truncation": {
            "possibly_truncated": bool(trunc.get("possibly_truncated")),
            "blocking_possibly_truncated": bool(trunc.get("blocking_capped_types")),
            "capped_types": list(trunc.get("capped_types") or []),
            "blocking_capped_types": list(trunc.get("blocking_capped_types") or []),
            "unconnected_possibly_truncated": bool(trunc.get("unconnected_possibly_truncated")),
        },
        "_raw_drc": data,
    }


def parse_check_weird_output(rc: int, stdout: str, stderr: str) -> dict[str, Any]:
    text = f"{stdout}\n{stderr}"
    keys = (
        "stacked-copper",
        "dangling-end",
        "dangling-via",
        "soft-joint",
        "tiny-segment",
        "acute-angle",
        "overlapping-vias",
        "island",
    )
    counts: dict[str, int] = {}
    for line in text.splitlines():
        m = re.search(r"([a-z-]+)\s*[:=]\s*(\d+)", line.lower())
        if m and m.group(1) in keys:
            counts[m.group(1)] = int(m.group(2))
    fatal_keys = ("stacked-copper", "dangling-end", "dangling-via", "soft-joint")
    fatal_total = sum(counts.get(k, 0) for k in fatal_keys)
    parsed = bool(counts) or ("no weird" in text.lower()) or (rc == 0 and bool(text.strip()))
    return {
        "executed": True,
        "rc": rc,
        "parsed": parsed,
        "counts": counts,
        "fatal_count": fatal_total,
        "clean": (rc == 0 and fatal_total == 0 and parsed),
        "output_tail": [ln for ln in text.strip().splitlines()[-6:] if ln.strip()],
    }


def run_check_weird(pcb_path: Path, timeout: int = 120) -> dict[str, Any]:
    override = resolve_tool("PCB_CHECK_WEIRD_CMD", [])
    if override:
        cmd = [override, str(pcb_path)]
    else:
        script = resolve_krt_script("py_router/check_weird.py")
        if not script:
            return {"executed": False, "skipped_reason": "check_weird.py not found", "clean": True}
        py = resolve_tool("PCB_KRT_PYTHON", ["krt-python", "pcb-python", sys.executable]) or sys.executable
        cmd = [py, str(script), str(pcb_path)]
    rc, so, se, timed_out = run_subprocess(cmd, cwd=pcb_path.parent, timeout=timeout)
    if timed_out:
        return {"executed": True, "rc": rc, "timed_out": True, "clean": False, "fatal_count": None}
    return parse_check_weird_output(rc, so, se)


def run_return_paths(tracemaker_bin: str | None, pcb_path: Path, timeout: int = 120) -> dict[str, Any]:
    if not tracemaker_bin:
        return {"executed": False, "skipped_reason": "tracemaker not found"}
    cmd = [tracemaker_bin, "return-paths", "--nets", "*", str(pcb_path)]
    rc, so, se, timed_out = run_subprocess(cmd, cwd=pcb_path.parent, timeout=timeout)
    text = f"{so}\n{se}"
    detours = [float(x) for x in re.findall(r"detour[=:\s]+([\d.]+)\s*mm", text, re.I)]
    unbridged = len(re.findall(r"unbridged|split\s+without\s+stitch|missing\s+stitches\s+[1-9]", text, re.I))
    return {
        "executed": True,
        "rc": rc,
        "timed_out": timed_out,
        "max_detour_mm": round(max(detours), 3) if detours else 0.0,
        "nets_analyzed": len(detours),
        "unbridged_warnings": unbridged,
        "output_tail": [ln for ln in text.strip().splitlines()[-6:] if ln.strip()],
    }


def _kicad_cli_supports_refill_zones(kicad_cli: str) -> bool:
    if _DRC_ADAPTER is not None:
        return bool(_DRC_ADAPTER.probe_kicad_drc_capabilities(kicad_cli).get("supports_refill_zones"))
    rc, so, se, timed_out = run_subprocess([kicad_cli, "pcb", "drc", "--help"], timeout=15)
    if timed_out:
        return False
    return "--refill-zones" in f"{so}\n{se}"


def _kicad_cli_supports_save_board(kicad_cli: str) -> bool:
    if _DRC_ADAPTER is not None:
        return bool(_DRC_ADAPTER.probe_kicad_drc_capabilities(kicad_cli).get("supports_save_board"))
    rc, so, se, timed_out = run_subprocess([kicad_cli, "pcb", "drc", "--help"], timeout=15)
    if timed_out:
        return False
    return "--save-board" in f"{so}\n{se}"


def refill_and_save_zones(
    kicad_cli: str,
    kicad_python: str | None,
    pcb_path: Path,
    work_dir: Path,
    *,
    timeout: int = 120,
) -> dict[str, Any]:
    """Refills copper zones & saves into `.kicad_pcb` WITHOUT mutating `.kicad_pro`.

    Primary path (KiCad 10): `kicad-cli pcb drc --refill-zones --save-board` (verified not to touch `.kicad_pro`).
    Fallback path (KiCad 9 / when `--save-board` unsupported): isolated `pcbnew.ZONE_FILLER` +
    `pcbnew.SaveBoard(path, b, True)` (`aSkipSettings=True`).
    Verifies PER-ZONE fill coverage (every non-keepout copper zone must be filled on all declared copper layers!).
    """
    sig_before = extract_board_signature(pcb_path)
    if not sig_before.get("ok"):
        return {"ok": False, "tool_missing": False, "error": sig_before.get("error")}
    cu_zones = sig_before["copper_zone_count"]

    if _DRC_ADAPTER is not None:
        refill_drc = run_kicad_drc(
            kicad_cli,
            pcb_path,
            work_dir / "drc_refill_save.json",
            timeout=timeout,
            save_board=True,
            kicad_python=kicad_python,
        )
        method = str(refill_drc.get("refill_method") or "kicad_cli_save_board")
        if not refill_drc.get("ok"):
            return {
                "ok": False,
                "tool_missing": bool(refill_drc.get("tool_missing")),
                "method": method,
                "rc": refill_drc.get("rc"),
                "zone_count": cu_zones,
                "error": f"Zone refill-and-save failed ({method}): {refill_drc.get('error')}",
            }
    elif _kicad_cli_supports_save_board(kicad_cli) and _kicad_cli_supports_refill_zones(kicad_cli):
        method = "kicad_cli_save_board"
        refill_drc = run_kicad_drc(
            kicad_cli,
            pcb_path,
            work_dir / "drc_refill_save.json",
            timeout=timeout,
            save_board=True,
            kicad_python=kicad_python,
        )
        if not refill_drc.get("ok"):
            return {
                "ok": False,
                "tool_missing": False,
                "method": method,
                "rc": refill_drc.get("rc"),
                "zone_count": cu_zones,
                "error": f"kicad-cli --refill-zones --save-board failed: {refill_drc.get('error')}",
            }
    else:
        method = "pcbnew_save_board_skip_settings"
        if not kicad_python:
            return {
                "ok": False,
                "tool_missing": True,
                "method": method,
                "zone_count": cu_zones,
                "error": "Neither kicad-cli --save-board nor kicad-python is available for zone refill-and-save",
            }
        py_snippet = (
            "import pcbnew, sys; "
            "b = pcbnew.LoadBoard(sys.argv[1]); "
            "ok_fill = pcbnew.ZONE_FILLER(b).Fill(b.Zones()); "
            "assert ok_fill, 'ZONE_FILLER.Fill failed'; "
            "ok_save = pcbnew.SaveBoard(sys.argv[1], b, True); "
            "assert ok_save, 'SaveBoard(skipSettings=True) failed'"
        )
        rc, so, se, timed_out = run_subprocess(
            [kicad_python, "-c", py_snippet, str(pcb_path)],
            cwd=pcb_path.parent,
            timeout=timeout,
        )
        if timed_out or rc != 0:
            return {
                "ok": False,
                "tool_missing": False,
                "method": method,
                "rc": rc,
                "timed_out": timed_out,
                "zone_count": cu_zones,
                "error": se.strip() or so.strip() or f"zone refill exited {rc}",
            }

    sig_after = extract_board_signature(pcb_path)
    if not sig_after.get("ok"):
        return {
            "ok": False,
            "tool_missing": False,
            "method": method,
            "zone_count": cu_zones,
            "error": f"PCB corrupted after zone refill-and-save: {sig_after.get('error')}",
        }
    filled_cu = sig_after["filled_copper_zone_count"]
    unfilled_zones = sig_after.get("unfilled_copper_zones", [])
    if cu_zones > 0 and (filled_cu < cu_zones or unfilled_zones):
        return {
            "ok": False,
            "tool_missing": False,
            "method": method,
            "zone_count": cu_zones,
            "filled_polygons": filled_cu,
            "filled_zones": filled_cu,
            "unfilled_zones": unfilled_zones,
            "error": (
                f"Incomplete copper zone fill: only {filled_cu}/{cu_zones} non-keepout copper zone(s) "
                f"were filled across all declared copper layers"
            ),
        }
    return {
        "ok": True,
        "method": method,
        "zone_count": cu_zones,
        "filled_polygons": filled_cu,
        "filled_zones": filled_cu,
        "unfilled_zones": [],
    }


def _check_rule_file_invariance(
    pro_path: Path,
    dru_path: Path,
    orig_pro_exists: bool,
    orig_pro_sha: str | None,
    orig_dru_exists: bool,
    orig_dru_sha: str | None,
) -> tuple[bool, list[str]]:
    tampered: list[str] = []
    if orig_pro_exists:
        cur_pro = sha256_file(pro_path)
        if cur_pro != orig_pro_sha:
            tampered.append(f".kicad_pro SHA-256 mutated ({str(orig_pro_sha)[:12]} -> {str(cur_pro)[:12]})")
    elif pro_path.exists():
        tampered.append(".kicad_pro was unexpectedly created during routing")

    if orig_dru_exists:
        cur_dru = sha256_file(dru_path)
        if cur_dru != orig_dru_sha:
            tampered.append(f".kicad_dru SHA-256 mutated ({str(orig_dru_sha)[:12]} -> {str(cur_dru)[:12]})")
    elif dru_path.exists():
        tampered.append(".kicad_dru was unexpectedly created during routing")

    return (len(tampered) == 0), tampered


def _mirror_project_dir(src_pcb: Path, dst_dir: Path) -> tuple[Path, Path, Path]:
    """Creates a clean isolated project directory preserving exact original basenames."""
    if dst_dir.exists():
        shutil.rmtree(dst_dir)
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst_pcb = dst_dir / src_pcb.name
    shutil.copy2(src_pcb, dst_pcb)
    src_pro = src_pcb.with_suffix(".kicad_pro")
    src_dru = src_pcb.with_suffix(".kicad_dru")
    dst_pro = dst_pcb.with_suffix(".kicad_pro")
    dst_dru = dst_pcb.with_suffix(".kicad_dru")
    if src_pro.exists():
        shutil.copy2(src_pro, dst_pro)
    if src_dru.exists():
        shutil.copy2(src_dru, dst_dru)
    return dst_pcb, dst_pro, dst_dru


def _diff_vippo_contacts(base_sig: dict[str, Any], cand_sig: dict[str, Any]) -> tuple[int, list[list[Any]]]:
    """Compute exact new VIPPO contacts `(via_x_nm, via_y_nm, pad_key, layer)` introduced by candidate."""
    if "vippo_contacts" in base_sig and "vippo_contacts" in cand_sig:
        b_set = {tuple(c) for c in (base_sig.get("vippo_contacts") or [])}
        c_set = {tuple(c) for c in (cand_sig.get("vippo_contacts") or [])}
        added = sorted(c_set - b_set)
        return len(added), [list(c) for c in added]
    delta = max(0, int(cand_sig.get("vippo_count", 0)) - int(base_sig.get("vippo_count", 0)))
    return delta, []


def _extract_copper_zone_net_names(pcb_path: Path | None) -> set[str]:
    """Return normalized net names of all non-keepout copper zones declared in `pcb_path`."""
    if pcb_path is None or not pcb_path.exists():
        return set()
    try:
        txt = pcb_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return set()
    zone_nets: set[str] = set()
    for m in re.finditer(r"\(zone\b", txt):
        chunk = txt[m.start() : m.start() + 360]
        if "(keepout" in chunk:
            continue
        m_nn = re.search(r'\(net_name\s+"([^"]+)"\)', chunk)
        if m_nn and m_nn.group(1).strip():
            zone_nets.add(m_nn.group(1).strip().lstrip("/"))
            continue
        m_n = re.search(r'\(net\s+"([^"]+)"\)', chunk)
        if m_n and m_n.group(1).strip():
            zone_nets.add(m_n.group(1).strip().lstrip("/"))
    return zone_nets


def _is_zone_pour_split_only_diff(
    diff: dict[str, Any],
    best_drc: dict[str, Any],
    cand_drc: dict[str, Any],
    zone_nets: set[str],
) -> bool:
    """True when the ONLY DRC diff is regressed opens on copper-zone nets (outer pour split by routing)
    while total opens dropped substantially (>= 50%) and zero actual DRC errors were introduced.
    """
    if diff.get("no_new_violations") is not False:
        return False
    if set(diff.get("added_types") or []) != {"unconnected_items"}:
        return False
    if set(diff.get("added_critical_types") or []) != {"unconnected_items"}:
        return False
    if int(cand_drc.get("drc_errors") or 0) > int(best_drc.get("drc_errors") or 0):
        return False
    b_unc = int(best_drc.get("unconnected_count") or 0)
    c_unc = int(cand_drc.get("unconnected_count") or 0)
    if b_unc <= 0 or c_unc >= b_unc or c_unc > 0.50 * b_unc:
        return False
    reg = diff.get("regressed_open_nets") or {}
    if not reg or not zone_nets:
        return False
    return all(net.strip().lstrip("/") in zone_nets for net in reg.keys())


def _accept_candidate(
    cand_drc: dict[str, Any],
    best_drc: dict[str, Any],
    base_sig: dict[str, Any],
    cand_sig: dict[str, Any],
    *,
    allow_vippo: bool,
    require_strict_improvement: bool = True,
    base_pcb_path: Path | None = None,
    cand_pcb_path: Path | None = None,
    allowed_layers: list[str] | None = None,
    allow_zone_pour_split: bool = True,
) -> tuple[bool, list[str]]:
    """Strict candidate gate: structural integrity + multiset zero-new-DRC + saturation guard + exact nm forbidden-layer + exact VIPPO contact diff."""
    reasons: list[str] = []
    if not cand_drc.get("ok"):
        return False, [f"DRC invalid: {cand_drc.get('error')}"]
    ok_struct, struct_errs = check_candidate_structural_integrity(base_sig, cand_sig)
    if not ok_struct:
        return False, struct_errs

    # Hard Post-Route Forbidden-Layer Guard (fail CLOSED if route_algorithms module is unavailable!)
    if base_pcb_path is not None and cand_pcb_path is not None and allowed_layers:
        ra = _load_route_algorithms()
        if ra is None:
            reasons.append(
                "LAYER_POLICY_CHECK_UNAVAILABLE: Cannot prove zero forbidden-layer tracks because route_algorithms module is unavailable"
            )
        else:
            ldiff = ra.diff_tracks_on_forbidden_layers(base_pcb_path, cand_pcb_path, allowed_layers)
            if not ldiff.get("ok"):
                reasons.append(
                    f"FORBIDDEN_LAYER_TRACKS: Rejected {ldiff.get('new_forbidden_count')} new/shifted track(s) on forbidden layer(s) "
                    f"{ldiff.get('by_layer')} (allowed={allowed_layers})"
                )

    # Multiset violation diff & KiCad 199/499 saturation guard (prevents track_width->shorting_items swap & 499->499 blind acceptance!)
    diff = _compare_drc_pair(best_drc, cand_drc)
    no_new = diff["no_new_violations"]
    zone_nets_ctx = _extract_copper_zone_net_names(cand_pcb_path or base_pcb_path)
    if allow_zone_pour_split and no_new is False and _is_zone_pour_split_only_diff(diff, best_drc, cand_drc, zone_nets_ctx):
        no_new = True
    if no_new is False:
        crit = diff.get("added_critical_types") or []
        atypes = diff.get("added_types") or []
        if "shorting_items" in crit:
            reasons.append(
                f"Rejected candidate introducing new shorting_items violation(s) (added_types={atypes})"
            )
        else:
            reasons.append(
                f"Rejected new DRC violation(s) detected by multiset diff (added_count={diff.get('added_count')}, added_types={atypes}, added_critical={crit})"
            )
    elif no_new is not True:
        tr_obj = cand_drc.get("truncation") or {}
        capped = (
            diff.get("unresolved_truncated_types")
            or tr_obj.get("blocking_capped_types")
            or tr_obj.get("capped_types")
            or []
        )
        reasons.append(
            f"Rejected unproven candidate: DRC saturation prevents proving no_new_violations (capped_types={capped})"
        )

    # NEVER accept a candidate that increases aggregate DRC error count either!
    if cand_drc["drc_errors"] > best_drc["drc_errors"]:
        reasons.append(
            f"Rejected DRC error regression ({best_drc['drc_errors']} -> {cand_drc['drc_errors']})"
        )
    # NEVER accept a candidate that introduces ANY new SMD pad VIPPO contact (catches pad A -> pad B moves!)
    new_vippo_cnt, new_vippos = _diff_vippo_contacts(base_sig, cand_sig)
    if not allow_vippo and (new_vippo_cnt > 0 or cand_sig["vippo_count"] > base_sig["vippo_count"]):
        reasons.append(
            f"VIPPO_INCREASE: Rejected {max(new_vippo_cnt, cand_sig['vippo_count'] - base_sig['vippo_count'])} new VIPPO contact(s) "
            f"({base_sig['vippo_count']} -> {cand_sig['vippo_count']}, added={new_vippos[:5]})"
        )
    if reasons:
        return False, reasons

    c_unc = cand_drc["unconnected_count"]
    b_unc = best_drc["unconnected_count"]
    c_err = cand_drc["drc_errors"]
    b_err = best_drc["drc_errors"]

    if c_unc > b_unc:
        return False, [f"Rejected unconnected regression ({b_unc} -> {c_unc})"]
    if require_strict_improvement:
        if c_unc < b_unc or c_err < b_err:
            return True, []
        return False, ["No strict improvement in unconnected items or DRC errors"]
    return True, []


def _repair_candidate_before_acceptance(
    eval_pcb: Path,
    cand_sig: dict[str, Any],
    cand_drc: dict[str, Any],
    best_drc: dict[str, Any],
    base_sig: dict[str, Any],
    *,
    ra: Any,
    kicad_cli: str,
    kicad_py: str | None,
    work_dir: Path,
    tag: str,
    timeout: int,
    allow_vippo: bool,
    allowed_layers: list[str] | None,
    stage: str,
    info_dict: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Pre-acceptance scratch repairs: off-pad VIPPO nudging + benign `starved_thermal` zone repair.

    Operates strictly on the isolated scratch `eval_pcb` and ALWAYS re-runs full KiCad DRC
    (with `--refill-zones`) and structural signature verification before `_accept_candidate()`.
    """
    if not cand_drc.get("ok") or not best_drc.get("ok"):
        return cand_sig, cand_drc

    prev_unc = int(best_drc.get("unconnected_count") or 0)
    cand_unc = int(cand_drc.get("unconnected_count") or 0)
    reduced_opens = cand_unc < prev_unc
    substantial_reduction = (
        reduced_opens
        if stage == "stage1"
        else (prev_unc > 0 and (cand_unc <= 10 or (prev_unc - cand_unc) >= 0.50 * prev_unc))
    )

    # 1. Automatic Off-Pad VIPPO Nudger when candidate substantially reduces opens & introduces VIPPOs
    new_v_cnt, _ = _diff_vippo_contacts(base_sig, cand_sig)
    has_new_vippos = (new_v_cnt > 0) or (int(cand_sig.get("vippo_count") or 0) > int(base_sig.get("vippo_count") or 0))
    if (
        (not allow_vippo)
        and substantial_reduction
        and has_new_vippos
        and ra is not None
        and hasattr(ra, "nudge_vippos_off_pads")
    ):
        try:
            rules = ra._extract_design_rules(eval_pcb) if hasattr(ra, "_extract_design_rules") else {}
            clr_mm = max(0.20, float(rules.get("clearance_mm", 0.20)))
            nudge_res = ra.nudge_vippos_off_pads(
                eval_pcb.read_text(encoding="utf-8"),
                clearance_mm=clr_mm,
                rules=rules,
                allowed_layers=allowed_layers,
                baseline_vippos=base_sig.get("vippo_contacts") or [],
                pro_path=eval_pcb.with_suffix(".kicad_pro"),
            )
            vippo_rep_meta: dict[str, Any] = {
                "attempted": True,
                "vippos_detected": int(nudge_res.get("vippos_detected", 0)),
                "vippos_repaired": int(nudge_res.get("vippos_repaired", 0)),
                "vippos_remaining": int(nudge_res.get("vippos_remaining", 0)),
                "applied": False,
            }
            if nudge_res.get("ok") and nudge_res.get("vippos_repaired", 0) > 0:
                rep_dir = work_dir / f"vippo_repair_{tag}"
                rep_pcb, _, _ = _mirror_project_dir(eval_pcb, rep_dir)
                rep_pcb.write_text(nudge_res["pcb_text"], encoding="utf-8")
                rep_sig = extract_board_signature(rep_pcb)
                rep_drc = run_kicad_drc(
                    kicad_cli,
                    rep_pcb,
                    work_dir / f"drc_vippo_repair_{tag}.json",
                    timeout=min(180, timeout),
                    kicad_python=kicad_py,
                )
                vippo_rep_meta["post_repair_vippo_count"] = rep_sig.get("vippo_count")
                vippo_rep_meta["post_repair_drc_errors"] = rep_drc.get("drc_errors")
                vippo_rep_meta["post_repair_unconnected"] = rep_drc.get("unconnected_count")
                if (
                    rep_drc.get("ok")
                    and rep_sig.get("ok")
                    and int(rep_sig.get("vippo_count") or 0) < int(cand_sig.get("vippo_count") or 0)
                    and int(rep_drc.get("unconnected_count") or 0) <= cand_unc + max(2, int(0.05 * max(prev_unc, 1)))
                ):
                    shutil.copy2(rep_pcb, eval_pcb)
                    cand_sig = rep_sig
                    cand_drc = rep_drc
                    cand_unc = int(cand_drc.get("unconnected_count") or 0)
                    vippo_rep_meta["applied"] = True
            info_dict["vippo_repair"] = vippo_rep_meta
        except Exception as exc:
            info_dict["vippo_repair"] = {"attempted": True, "applied": False, "error": str(exc)}

    # 2. Auto-stitch isolated copper-pour islands & unconnected SMD pads on regressed zone nets!
    # When `--soft-zones` bulk routing cleanly routes signal nets across outer pours, previously
    # connected outer-layer plane pours (e.g. GND/PWR) can split into islands that just need
    # off-pad stitching vias down to the inner plane.
    if cand_drc.get("ok") and cand_unc < prev_unc and ra is not None:
        diff_z = _compare_drc_pair(best_drc, cand_drc)
        reg_open_nets = diff_z.get("regressed_open_nets") or {}
        if reg_open_nets:
            # Identify which regressed open nets actually own copper zones on this board (generic!)
            zone_nets_norm = _extract_copper_zone_net_names(eval_pcb)
            reg_zone_nets = sorted(
                net for net in reg_open_nets.keys()
                if net.strip().lstrip("/") in zone_nets_norm
            )
            if reg_zone_nets:
                zone_stitch_meta: dict[str, Any] = {
                    "attempted": True,
                    "regressed_zone_nets": reg_zone_nets,
                    "opens_before": cand_unc,
                    "island_vias_added": 0,
                    "pad_fanout_vias_added": 0,
                    "applied": False,
                }
                try:
                    rules_z = ra._extract_design_rules(eval_pcb) if hasattr(ra, "_extract_design_rules") else {}
                    clr_z = max(0.20, float(rules_z.get("clearance_mm", 0.20)))
                    # Substep 2a: Refill zones and stitch isolated copper-pour islands
                    if hasattr(ra, "stitch_isolated_islands"):
                        st_dir = work_dir / f"zone_stitch_{tag}"
                        st_pcb, _, _ = _mirror_project_dir(eval_pcb, st_dir)
                        st_ref = refill_and_save_zones(
                            kicad_cli, kicad_py, st_pcb, work_dir / f"zone_stitch_ref_{tag}", timeout=min(180, timeout)
                        )
                        if st_ref.get("ok"):
                            st_res = ra.stitch_isolated_islands(st_pcb, stitch_nets=reg_zone_nets, out_pcb=st_pcb)
                            if int(st_res.get("vias_added") or 0) > 0:
                                st_sig = extract_board_signature(st_pcb)
                                st_drc = run_kicad_drc(
                                    kicad_cli,
                                    st_pcb,
                                    work_dir / f"drc_zone_stitch_{tag}.json",
                                    timeout=min(180, timeout),
                                    kicad_python=kicad_py,
                                )
                                st_err_ok = (
                                    int(st_drc.get("drc_errors") or 0) <= int(cand_drc.get("drc_errors") or 0)
                                    or set((_compare_drc_pair(cand_drc, st_drc).get("added_types") or [])) <= {"starved_thermal", "unconnected_items"}
                                )
                                if (
                                    st_drc.get("ok")
                                    and st_sig.get("ok")
                                    and int(st_drc.get("unconnected_count") or 0) < cand_unc
                                    and st_err_ok
                                    and (allow_vippo or int(st_sig.get("vippo_count") or 0) <= int(cand_sig.get("vippo_count") or 0))
                                ):
                                    shutil.copy2(st_pcb, eval_pcb)
                                    cand_sig = st_sig
                                    cand_drc = st_drc
                                    cand_unc = int(cand_drc.get("unconnected_count") or 0)
                                    zone_stitch_meta["island_vias_added"] = int(st_res.get("vias_added") or 0)
                                    zone_stitch_meta["applied"] = True

                    # Substep 2b: Drop off-pad plane-stitch vias for any remaining unconnected SMD pads on reg_zone_nets
                    if hasattr(ra, "fanout_unconnected_zone_pads"):
                        raw_unc = (cand_drc.get("_raw_drc") or {}).get("unconnected_items") or []
                        reg_zn_set = {n.strip().lstrip("/") for n in reg_zone_nets}
                        unc_pad_coords: list[tuple[str, float, float]] = []
                        for u_item in raw_unc:
                            if not isinstance(u_item, dict):
                                continue
                            unet = _extract_unconnected_net_name(u_item)
                            if unet.strip().lstrip("/") not in reg_zn_set:
                                continue
                            for sub in u_item.get("items") or []:
                                if not isinstance(sub, dict):
                                    continue
                                pos = sub.get("pos")
                                if isinstance(pos, dict) and "x" in pos and "y" in pos:
                                    try:
                                        unc_pad_coords.append((unet, float(pos["x"]), float(pos["y"])))
                                    except (TypeError, ValueError):
                                        pass
                        # Also expand Zone [NET] (0.3, 0.3) anchors into exact isolated SMD pad coordinates!
                        for blk in _unrouted_blockers(eval_pcb, cand_drc):
                            bnet = str(blk.get("net") or "")
                            if bnet.strip().lstrip("/") in reg_zn_set and blk.get("x_mm") is not None and blk.get("y_mm") is not None:
                                unc_pad_coords.append((bnet, float(blk["x_mm"]), float(blk["y_mm"])))
                        if unc_pad_coords:
                            fo_res = ra.fanout_unconnected_zone_pads(
                                eval_pcb.read_text(encoding="utf-8"),
                                unc_pad_coords,
                                clearance_mm=clr_z,
                                rules=rules_z,
                                allowed_layers=allowed_layers,
                            )
                            if fo_res.get("ok") and int(fo_res.get("vias_added") or 0) > 0:
                                fo_dir = work_dir / f"zone_fanout_{tag}"
                                fo_pcb, _, _ = _mirror_project_dir(eval_pcb, fo_dir)
                                fo_pcb.write_text(fo_res["pcb_text"], encoding="utf-8")
                                fo_sig = extract_board_signature(fo_pcb)
                                fo_drc = run_kicad_drc(
                                    kicad_cli,
                                    fo_pcb,
                                    work_dir / f"drc_zone_fanout_{tag}.json",
                                    timeout=min(180, timeout),
                                    kicad_python=kicad_py,
                                )
                                fo_err_ok = (
                                    int(fo_drc.get("drc_errors") or 0) <= int(cand_drc.get("drc_errors") or 0)
                                    or set((_compare_drc_pair(cand_drc, fo_drc).get("added_types") or [])) <= {"starved_thermal", "unconnected_items"}
                                )
                                if (
                                    fo_drc.get("ok")
                                    and fo_sig.get("ok")
                                    and int(fo_drc.get("unconnected_count") or 0) < cand_unc
                                    and fo_err_ok
                                    and (allow_vippo or int(fo_sig.get("vippo_count") or 0) <= int(cand_sig.get("vippo_count") or 0))
                                ):
                                    shutil.copy2(fo_pcb, eval_pcb)
                                    cand_sig = fo_sig
                                    cand_drc = fo_drc
                                    cand_unc = int(cand_drc.get("unconnected_count") or 0)
                                    zone_stitch_meta["pad_fanout_vias_added"] = int(fo_res.get("vias_added") or 0)
                                    zone_stitch_meta["applied"] = True
                    zone_stitch_meta["opens_after"] = cand_unc
                    info_dict["zone_stitch_repair"] = zone_stitch_meta
                except Exception as exc:
                    zone_stitch_meta["error"] = str(exc)
                    info_dict["zone_stitch_repair"] = zone_stitch_meta

    # 3. Progressive thermal-zone repair if candidate reduced opens and `starved_thermal` is the only error delta
    if cand_drc.get("ok") and cand_unc < prev_unc:
        diff = _compare_drc_pair(best_drc, cand_drc)
        added_types = set(diff.get("added_types") or [])
        non_unc_crit = [t for t in (diff.get("added_critical_types") or []) if t != "unconnected_items"]
        if (
            diff.get("no_new_violations") is False
            and "starved_thermal" in added_types
            and (added_types - {"starved_thermal", "unconnected_items"}) == set()
            and not non_unc_crit
        ):
            orig_txt = eval_pcb.read_text(encoding="utf-8")
            therm_meta: dict[str, Any] = {"attempted": True, "resolved": False, "modes_tried": []}
            for mode in ("thru_hole_only", "tighten_spokes", "solid"):
                patched_txt, mod_cnt = _repair_starved_thermal_zones(orig_txt, mode=mode)
                if mod_cnt <= 0:
                    continue
                therm_meta["modes_tried"].append({"mode": mode, "zones_modified": mod_cnt})
                t_dir = work_dir / f"thermal_repair_{tag}_{mode}"
                t_pcb, _, _ = _mirror_project_dir(eval_pcb, t_dir)
                t_pcb.write_text(patched_txt, encoding="utf-8")
                t_sig = extract_board_signature(t_pcb)
                t_drc = run_kicad_drc(
                    kicad_cli,
                    t_pcb,
                    work_dir / f"drc_thermal_repair_{tag}_{mode}.json",
                    timeout=min(180, timeout),
                    kicad_python=kicad_py,
                )
                if not t_drc.get("ok") or not t_sig.get("ok"):
                    continue
                t_diff = _compare_drc_pair(best_drc, t_drc)
                t_added = set(t_diff.get("added_types") or [])
                if (
                    "starved_thermal" not in t_added
                    and int(t_drc.get("drc_errors") or 0) <= int(best_drc.get("drc_errors") or 0)
                    and int(t_drc.get("unconnected_count") or 0) <= cand_unc
                ):
                    shutil.copy2(t_pcb, eval_pcb)
                    cand_sig = t_sig
                    cand_drc = t_drc
                    cand_unc = int(cand_drc.get("unconnected_count") or 0)
                    therm_meta["resolved"] = True
                    therm_meta["applied_mode"] = mode
                    therm_meta["zones_modified"] = mod_cnt
                    break
            info_dict["thermal_zone_repair"] = therm_meta

    return cand_sig, cand_drc


# ---------------------------------------------------------------------------
# Stage 1: Critical Nets & Coupled Diff-Pairs (KRT)
# ---------------------------------------------------------------------------

def _run_stage1_critical(
    iso_pcb: Path,
    work_dir: Path,
    critical_nets: list[str],
    diff_pairs: list[tuple[str, str]],
    timeout: int,
    *,
    allowed_layers: list[str] | None = None,
) -> dict[str, Any]:
    """Routes diff pairs in coupled mode (NEVER flattened into single-ended nets) and critical nets with --escalation off."""
    cand_pcb = work_dir / "stage1_out.kicad_pcb"
    krt_override = resolve_tool("PCB_KRT_CMD", [])
    krt_diff_override = resolve_tool("PCB_KRT_DIFF_CMD", [])
    krt_low_script = resolve_krt_script("py_router/route.py")
    krt_diff_script = resolve_krt_script("py_router/route_diff.py")
    krt_high_bin = resolve_tool("PCB_KRT_ROUTE_BIN", ["krt-route"])
    krt_py = resolve_tool("PCB_KRT_PYTHON", ["krt-python", "pcb-python", sys.executable]) or sys.executable

    cur_in = iso_pcb
    substeps: list[dict[str, Any]] = []
    t0 = time.monotonic()

    def _assert_safe_cmd(cmd: list[str]) -> None:
        for idx, tok in enumerate(cmd):
            if tok == "--escalation" and idx + 1 < len(cmd) and cmd[idx + 1] != "off":
                raise RuntimeError("Forbidden --escalation value; only '--escalation off' is permitted")

    def _maybe_append_layers(cmd: list[str], help_text: str) -> None:
        if allowed_layers and "--layers" in help_text:
            cmd.extend(["--layers", *allowed_layers])

    # Step 1A: Differential pairs (coupled mode ONLY!)
    if diff_pairs:
        dp_out = work_dir / "stage1_diff.kicad_pcb"
        dp_cmd: list[str] | None = None
        dp_mode = "none"
        pair_args = [f"{p}:{n}" for p, n in diff_pairs]
        pair_nets = [net for pair in diff_pairs for net in pair]

        if krt_diff_override:
            _, ho, he, _ = run_subprocess([krt_diff_override, "--help"], timeout=15)
            ht = f"{ho}\n{he}"
            dp_cmd = [krt_diff_override, str(cur_in), "--output", str(dp_out)]
            if "--escalation" in ht:
                dp_cmd.extend(["--escalation", "off"])
            _maybe_append_layers(dp_cmd, ht)
            if "--diff-pairs" in ht:
                dp_cmd.extend(["--diff-pairs", *pair_args])
            else:
                dp_cmd.extend(["--nets", *pair_nets])
            dp_mode = "override-diff-coupled"
        elif krt_override:
            _, ho, he, _ = run_subprocess([krt_override, "--help"], timeout=15)
            ht = f"{ho}\n{he}"
            if "--diff-pairs" in ht:
                dp_cmd = [krt_override, str(cur_in), "--output", str(dp_out)]
                if "--escalation" in ht:
                    dp_cmd.extend(["--escalation", "off"])
                _maybe_append_layers(dp_cmd, ht)
                dp_cmd.extend(["--diff-pairs", *pair_args])
                dp_mode = "override-krt-diff-pairs"
        elif krt_diff_script is not None:
            _, ho, he, _ = run_subprocess([krt_py, str(krt_diff_script), "--help"], timeout=15)
            ht = f"{ho}\n{he}"
            dp_cmd = [krt_py, str(krt_diff_script), str(cur_in), "--output", str(dp_out), "--nets", *pair_nets]
            if "--escalation" in ht:
                dp_cmd.extend(["--escalation", "off"])
            _maybe_append_layers(dp_cmd, ht)
            dp_mode = "krt-route-diff-coupled"

        if dp_cmd is not None:
            _assert_safe_cmd(dp_cmd)
            rc_d, so_d, se_d, to_d = run_subprocess(dp_cmd, cwd=iso_pcb.parent, timeout=timeout)
            substeps.append(
                {
                    "substage": "diff_pairs",
                    "mode": dp_mode,
                    "cmd": dp_cmd,
                    "rc": rc_d,
                    "timed_out": to_d,
                    "candidate_exists": dp_out.exists(),
                    "stderr_tail": se_d.strip().splitlines()[-4:] if se_d.strip() else [],
                }
            )
            if dp_out.exists():
                cur_in = dp_out
        else:
            # Do NOT flatten diff pairs into single-ended route.py --nets! Defer to Stage 1.5 / Stage 2 coupled routing.
            substeps.append(
                {
                    "substage": "diff_pairs",
                    "mode": "deferred_to_stage2_coupled_diff_pairs",
                    "reason": "No coupled KRT diff-pair router available; refusing to flatten diff pairs into single-ended nets",
                }
            )

    # Step 1B: Single-ended critical nets (never includes diff pairs!)
    if critical_nets:
        se_out = cand_pcb
        cmd: list[str] | None = None
        mode = "none"
        if krt_override:
            _, ho, he, _ = run_subprocess([krt_override, "--help"], timeout=15)
            ht = f"{ho}\n{he}"
            if "--escalation" in ht:
                cmd = [krt_override, str(cur_in), "--output", str(se_out), "--escalation", "off", "--nets", *critical_nets]
                _maybe_append_layers(cmd, ht)
                mode = "override-escalation-off"
            else:
                cmd = [krt_override, str(cur_in), str(se_out), "--board-rules", "--keep-placement"]
                mode = "override-board-rules"
        elif krt_low_script is not None:
            _, ho, he, _ = run_subprocess([krt_py, str(krt_low_script), "--help"], timeout=15)
            ht = f"{ho}\n{he}"
            cmd = [krt_py, str(krt_low_script), str(cur_in), "--output", str(se_out), "--escalation", "off", "--nets", *critical_nets]
            _maybe_append_layers(cmd, ht)
            mode = "krt-low-level-escalation-off"
        elif krt_high_bin:
            _, ho, he, _ = run_subprocess([krt_high_bin, "--help"], timeout=15)
            ht = f"{ho}\n{he}"
            if "--escalation" in ht:
                cmd = [krt_high_bin, str(cur_in), "--output", str(se_out), "--escalation", "off", "--nets", *critical_nets]
                _maybe_append_layers(cmd, ht)
                mode = "krt-route-escalation-off"
            else:
                cmd = [krt_high_bin, str(cur_in), str(se_out), "--board-rules", "--keep-placement"]
                mode = "krt-route-board-rules"

        if cmd is None:
            return {
                "executed": False,
                "tool_missing": True,
                "substeps": substeps,
                "error": "krt-route / KiCadRoutingTools not found for Stage 1 critical nets",
            }
        _assert_safe_cmd(cmd)
        rc, so, se, timed_out = run_subprocess(cmd, cwd=iso_pcb.parent, timeout=timeout)
        substeps.append(
            {
                "substage": "critical_nets",
                "mode": mode,
                "cmd": cmd,
                "rc": rc,
                "timed_out": timed_out,
                "candidate_exists": se_out.exists(),
                "stderr_tail": se.strip().splitlines()[-4:] if se.strip() else [],
            }
        )
    elif cur_in != iso_pcb and cur_in.exists():
        shutil.copy2(cur_in, cand_pcb)

    primary_mode = substeps[-1]["mode"] if substeps else "none"
    return {
        "executed": True,
        "tool_missing": False,
        "mode": primary_mode,
        "substeps": substeps,
        "elapsed_s": round(time.monotonic() - t0, 2),
        "candidate_exists": cand_pcb.exists(),
        "candidate_path": str(cand_pcb),
    }


# ---------------------------------------------------------------------------
# Stage 2: Bulk Routing (TraceMaker / Freerouting in Isolated Project Mirror)
# ---------------------------------------------------------------------------

def _validate_dsn_classes(dsn_path: Path) -> tuple[bool, list[str]]:
    bad: list[str] = []
    for lineno, line in enumerate(dsn_path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        m = re.match(r"^\s*\(class\s+(.+)$", line)
        if m:
            rest = m.group(1).strip()
            if rest.startswith('"'):
                q = re.match(r'^"([^"]*)"', rest)
                if q and re.search(r"\s", q.group(1)):
                    bad.append(f"line {lineno}: class name contains whitespace: {q.group(1)!r}")
    return (len(bad) == 0), bad


def _parse_tracemaker_expansions(stdout: str, stderr: str) -> int | None:
    text = f"{stdout}\n{stderr}"
    m = re.search(r"(\d+)\s+expansions", text, re.I)
    if m:
        return int(m.group(1))
    m2 = re.search(r"searches\s*:\s*(\d+)\s+ok", text, re.I)
    if m2 and int(m2.group(1)) == 0:
        return 0
    return None


def _run_bulk_tracemaker(
    tracemaker_bin: str,
    iso_pcb: Path,
    cand_pcb: Path,
    *,
    seed: int,
    timeout: int,
    has_diff_pairs: bool,
    keep_vias_off_pads: bool,
    use_relax: bool,
    extra_args: list[str],
    excluded_layers: list[str] | None = None,
    has_copper_zones: bool = False,
    stagnation_timeout_s: float = 0.0,
) -> dict[str, Any]:
    router_time = max(15, int(timeout))
    sub_timeout = router_time + min(15, max(5, int(0.10 * router_time)))
    cmd = [
        tracemaker_bin,
        "route",
        str(iso_pcb),
        "--output",
        str(cand_pcb),
        "--si-rules",
        "--split-cost",
        "4",
        "--seed",
        str(seed),
    ]
    if not any(arg.split("=", 1)[0] in ("--time", "-t") or re.fullmatch(r"-t\d+", arg) for arg in extra_args):
        cmd.extend(["--time", str(router_time)])
    if keep_vias_off_pads:
        cmd.append("--keep-vias-off-pads")
    if has_diff_pairs:
        cmd.append("--diff-pairs")
    if (
        has_copper_zones
        and not any(arg.split("=", 1)[0] in ("--soft-zones", "--no-soft-zones") for arg in extra_args)
        and _tracemaker_supports_soft_zones(tracemaker_bin)
    ):
        cmd.append("--soft-zones")
    if use_relax:
        cmd.extend(["--relax", "--relax-late"])
    if excluded_layers and not any(arg.split("=", 1)[0] == "--no-tracks-on" for arg in extra_args):
        for exc_lyr in excluded_layers:
            cmd.extend(["--no-tracks-on", exc_lyr])
    for arg in extra_args:
        cmd.append(arg)

    t0 = time.monotonic()
    tm_env = {"RAYON_NUM_THREADS": os.environ.get("PCB_MAX_THREADS", "4")}
    rc, so, se, timed_out, stagnated = run_subprocess_with_stagnation(
        cmd,
        cwd=iso_pcb.parent,
        timeout=sub_timeout,
        stagnation_timeout_s=stagnation_timeout_s,
        watch_file=cand_pcb,
        env=tm_env,
    )
    expansions = _parse_tracemaker_expansions(so, se)
    budget_starved = bool((expansions == 0) or (timed_out and not cand_pcb.exists()))
    return {
        "router": "tracemaker",
        "seed": seed,
        "cmd": cmd,
        "rc": rc,
        "timed_out": timed_out,
        "stagnated": stagnated,
        "expansions": expansions,
        "budget_starved": budget_starved,
        "elapsed_s": round(time.monotonic() - t0, 2),
        "candidate_exists": cand_pcb.exists(),
        "stderr_tail": se.strip().splitlines()[-4:] if se.strip() else [],
    }


def _run_bulk_krt(
    iso_pcb: Path,
    cand_pcb: Path,
    *,
    timeout: int,
    allowed_layers: list[str] | None = None,
    stagnation_timeout_s: float = 0.0,
) -> dict[str, Any]:
    """Bulk KRT backend (`py_router/route.py` / `krt-route`) enforcing `--escalation off` and `--layers`."""
    krt_override = resolve_tool("PCB_KRT_CMD", [])
    krt_low_script = resolve_krt_script("py_router/route.py")
    krt_high_bin = resolve_tool("PCB_KRT_ROUTE_BIN", ["krt-route"])
    krt_py = resolve_tool("PCB_KRT_PYTHON", ["krt-python", "pcb-python", sys.executable]) or sys.executable

    cmd: list[str] | None = None
    mode = "none"
    if krt_override:
        _, ho, he, _ = run_subprocess([krt_override, "--help"], timeout=15)
        ht = f"{ho}\n{he}"
        if "--escalation" in ht:
            cmd = [krt_override, str(iso_pcb), "--output", str(cand_pcb), "--escalation", "off"]
            if allowed_layers and "--layers" in ht:
                cmd.extend(["--layers", *allowed_layers])
            mode = "override-krt-bulk"
        else:
            cmd = [krt_override, str(iso_pcb), str(cand_pcb), "--board-rules", "--keep-placement"]
            mode = "override-krt-board-rules"
    elif krt_low_script is not None:
        _, ho, he, _ = run_subprocess([krt_py, str(krt_low_script), "--help"], timeout=15)
        ht = f"{ho}\n{he}"
        cmd = [krt_py, str(krt_low_script), str(iso_pcb), "--output", str(cand_pcb), "--escalation", "off"]
        if allowed_layers and "--layers" in ht:
            cmd.extend(["--layers", *allowed_layers])
        mode = "krt-low-level-bulk"
    elif krt_high_bin:
        _, ho, he, _ = run_subprocess([krt_high_bin, "--help"], timeout=15)
        ht = f"{ho}\n{he}"
        if "--escalation" in ht:
            cmd = [krt_high_bin, str(iso_pcb), "--output", str(cand_pcb), "--escalation", "off"]
            if allowed_layers and "--layers" in ht:
                cmd.extend(["--layers", *allowed_layers])
            mode = "krt-route-bulk"
        else:
            cmd = [krt_high_bin, str(iso_pcb), str(cand_pcb), "--board-rules", "--keep-placement"]
            mode = "krt-route-board-rules"

    if cmd is None:
        return {
            "router": "krt",
            "mode": mode,
            "rc": 127,
            "timed_out": False,
            "stagnated": False,
            "budget_starved": False,
            "candidate_exists": False,
            "error": "KRT bulk router not found",
        }

    t0 = time.monotonic()
    sub_timeout = max(15, int(timeout))
    rc, so, se, timed_out, stagnated = run_subprocess_with_stagnation(
        cmd,
        cwd=iso_pcb.parent,
        timeout=sub_timeout,
        stagnation_timeout_s=stagnation_timeout_s,
        watch_file=cand_pcb,
        env={"PYTHONUNBUFFERED": "1"},
    )
    return {
        "router": "krt",
        "mode": mode,
        "cmd": cmd,
        "rc": rc,
        "timed_out": timed_out,
        "stagnated": stagnated,
        "budget_starved": bool(timed_out and not cand_pcb.exists()),
        "elapsed_s": round(time.monotonic() - t0, 2),
        "candidate_exists": cand_pcb.exists(),
        "stderr_tail": se.strip().splitlines()[-4:] if se.strip() else [],
    }


def _run_bulk_freerouting(
    kce_bin: str,
    freerouting_bin: str,
    iso_pcb: Path,
    iso_pro: Path,
    cand_pcb: Path,
    work_dir: Path,
    timeout: int,
    *,
    excluded_layers: list[str] | None = None,
    stagnation_timeout_s: float = 0.0,
) -> dict[str, Any]:
    dsn_path = work_dir / "board.dsn"
    ses_path = work_dir / "board.ses"
    t0 = time.monotonic()

    # Pass explicit -p <project> so kce always loads the isolated mirror project!
    proj_target = iso_pro if iso_pro.exists() else iso_pcb
    dsn_cmd = [kce_bin, "-p", str(proj_target), "pcb", "dsn", "-o", str(dsn_path)]
    rc_dsn, so_dsn, se_dsn, to_dsn = run_subprocess(dsn_cmd, cwd=iso_pcb.parent, timeout=min(90, timeout))
    if to_dsn or rc_dsn != 0 or not dsn_path.exists():
        return {
            "router": "freerouting",
            "stage": "kce_dsn",
            "cmd": dsn_cmd,
            "rc": rc_dsn,
            "timed_out": to_dsn,
            "stagnated": False,
            "budget_starved": to_dsn,
            "elapsed_s": round(time.monotonic() - t0, 2),
            "candidate_exists": False,
            "error": se_dsn.strip() or so_dsn.strip() or "kce pcb dsn failed",
        }
    ok_cls, bad_cls = _validate_dsn_classes(dsn_path)
    if not ok_cls:
        return {
            "router": "freerouting",
            "stage": "dsn_preflight",
            "rc": 3,
            "stagnated": False,
            "budget_starved": False,
            "elapsed_s": round(time.monotonic() - t0, 2),
            "candidate_exists": False,
            "error": f"Invalid DSN class tokens: {bad_cls}",
        }

    # Patch mirror DSN layer types to forbid routing on excluded layers!
    dsn_layer_patch: dict[str, Any] = {"patched": False, "layers_modified": []}
    if excluded_layers:
        ra = _load_route_algorithms()
        if ra is not None:
            dsn_layer_patch = ra.patch_dsn_forbidden_layers(dsn_path, excluded_layers)

    fr_cmd = [
        freerouting_bin,
        "-de",
        str(dsn_path),
        "-do",
        str(ses_path),
        "--router.max_threads=1",
        "--router.autorouter.max_passes=5",
        "--router.fanout.enabled=false",
        "--router.optimizer.enabled=false",
    ]
    sub_timeout = max(15, int(timeout))
    rc_fr, so_fr, se_fr, to_fr, stag_fr = run_subprocess_with_stagnation(
        fr_cmd,
        cwd=work_dir,
        timeout=sub_timeout,
        stagnation_timeout_s=stagnation_timeout_s,
        watch_file=ses_path,
    )
    if not ses_path.exists():
        return {
            "router": "freerouting",
            "stage": "freerouting_cli",
            "cmd": fr_cmd,
            "rc": rc_fr,
            "timed_out": to_fr,
            "stagnated": stag_fr,
            "budget_starved": to_fr,
            "dsn_layer_patch": dsn_layer_patch,
            "elapsed_s": round(time.monotonic() - t0, 2),
            "candidate_exists": False,
            "error": se_fr.strip() or so_fr.strip() or "freerouting-cli did not emit SES",
        }

    # Import SES inside a fresh mirror copy so the source mirror stays intact
    ses_mirror_dir = work_dir / "ses_mirror"
    ses_pcb, ses_pro, _ = _mirror_project_dir(iso_pcb, ses_mirror_dir)
    pre_ses_sha = sha256_file(ses_pcb)
    ses_target = ses_pro if ses_pro.exists() else ses_pcb
    ses_cmd = [kce_bin, "-p", str(ses_target), "pcb", "ses", str(ses_path)]
    rc_ses, so_ses, se_ses, to_ses = run_subprocess(ses_cmd, cwd=ses_mirror_dir, timeout=min(90, timeout))
    post_ses_sha = sha256_file(ses_pcb)
    ses_applied = (not to_ses and rc_ses == 0 and ses_pcb.exists() and post_ses_sha != pre_ses_sha)
    if ses_applied:
        shutil.copy2(ses_pcb, cand_pcb)

    return {
        "router": "freerouting",
        "stage": "complete",
        "cmd": fr_cmd,
        "dsn_cmd": dsn_cmd,
        "ses_cmd": ses_cmd,
        "dsn_layer_patch": dsn_layer_patch,
        "rc": rc_ses if rc_ses != 0 else rc_fr,
        "timed_out": to_fr or to_ses,
        "stagnated": stag_fr,
        "budget_starved": (to_fr or to_ses) and not ses_applied,
        "ses_changed_pcb": post_ses_sha != pre_ses_sha,
        "elapsed_s": round(time.monotonic() - t0, 2),
        "candidate_exists": cand_pcb.exists(),
        "stderr_tail": (se_ses or se_fr).strip().splitlines()[-4:],
    }


# ---------------------------------------------------------------------------
# Main Orchestrator
# ---------------------------------------------------------------------------

def _build_summary(report: dict[str, Any], rc: int) -> dict[str, Any]:
    if report.get("self_test"):
        return {
            "status": report.get("status"),
            "exit_code": rc,
            "tests_passed": report.get("tests_passed", 0),
            "tests_total": report.get("tests_total", 0),
            "finding_count": len(report.get("findings") or []),
        }
    final_drc = ((report.get("stages") or {}).get("stage4_audit") or {}).get("drc") or {}
    base_drc = report.get("baseline_drc") or {}
    out = {
        "status": report.get("status"),
        "exit_code": rc,
        "baseline_drc_errors": base_drc.get("drc_errors"),
        "baseline_unconnected": base_drc.get("unconnected_count"),
        "final_drc_errors": final_drc.get("drc_errors"),
        "final_unconnected": final_drc.get("unconnected_count"),
        "diff_pairs_checked": len(report.get("diff_pair_diagnostics") or []),
        "unrouted_blocker_count": len(report.get("unrouted_blockers") or []),
        "finding_count": len(report.get("findings") or []),
        "rolled_back": bool(report.get("rolled_back", False)),
        "two_strike_triggered": bool(report.get("two_strike_triggered", False)),
        "budget_starved": bool(report.get("budget_starved", False)),
    }
    if "milestone_status" in report:
        out["milestone_status"] = report["milestone_status"]
    if "export_allowed" in report:
        out["export_allowed"] = report["export_allowed"]
    return out


def check_zero_opens_gate(
    pcb_path: Path,
    *,
    timeout: int = 120,
    kicad_cli: str | None = None,
) -> tuple[int, dict[str, Any]]:
    """Read-only zero-opens export gate: emits `OPENS_BLOCK_EXPORT` (exit 3) whenever `unconnected_count > 0`."""
    pcb_p = Path(pcb_path).resolve()
    if not pcb_p.is_file():
        return EXIT_VALIDATION_INCOMPLETE, {
            "schema_version": "v7.1.0",
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "milestone_status": "VALIDATION_INCOMPLETE",
            "export_allowed": False,
            "pcb": str(pcb_p),
            "error": f"PCB file not found: {pcb_p}",
            "findings": [{"code": "PCB_NOT_FOUND", "severity": "error", "detail": f"PCB file not found: {pcb_p}"}],
        }
    kcli = kicad_cli or resolve_tool("PCB_KICAD_CLI", ["kicad10-cli", "kicad-cli"])
    kpy = resolve_tool("PCB_KICAD_PYTHON", ["kicad10-python", "kicad9-python", "kicad-python"])
    if not kcli:
        return EXIT_TOOL_MISSING, {
            "schema_version": "v7.1.0",
            "status": "TOOL_MISSING",
            "exit_code": EXIT_TOOL_MISSING,
            "milestone_status": "TOOL_MISSING",
            "export_allowed": False,
            "pcb": str(pcb_p),
            "error": "kicad-cli not found on PATH",
            "findings": [{"code": "TOOL_MISSING", "severity": "error", "detail": "kicad-cli not found on PATH"}],
        }
    with tempfile.TemporaryDirectory(prefix="staged_route_opens_") as td_s:
        drc = run_kicad_drc(kcli, pcb_p, Path(td_s) / "drc_opens.json", timeout=min(180, timeout), kicad_python=kpy)
    if not drc.get("ok"):
        rc_fail = EXIT_TOOL_MISSING if drc.get("tool_missing") else EXIT_VALIDATION_INCOMPLETE
        st_fail = "TOOL_MISSING" if drc.get("tool_missing") else "VALIDATION_INCOMPLETE"
        return rc_fail, {
            "schema_version": "v7.1.0",
            "status": st_fail,
            "exit_code": rc_fail,
            "milestone_status": st_fail,
            "export_allowed": False,
            "pcb": str(pcb_p),
            "drc": _public_drc_dict(drc),
            "error": str(drc.get("error") or "KiCad DRC failed"),
            "findings": [{"code": st_fail, "severity": "error", "detail": str(drc.get("error") or "KiCad DRC failed")}],
        }
    opens = int(drc.get("unconnected_count", 0))
    drc_errs = int(drc.get("drc_errors", 0))
    findings: list[dict[str, Any]] = []
    if opens > 0:
        findings.append(
            {
                "code": "OPENS_BLOCK_EXPORT",
                "severity": "error",
                "unconnected_count": opens,
                "detail": f"Board has {opens} unconnected item(s); export/signoff is blocked until opens == 0.",
            }
        )
        return EXIT_DESIGN_VIOLATION, {
            "schema_version": "v7.1.0",
            "status": "DESIGN_VIOLATION",
            "exit_code": EXIT_DESIGN_VIOLATION,
            "milestone_status": "BLOCKED_BY_OPENS",
            "export_allowed": False,
            "pcb": str(pcb_p),
            "unconnected_count": opens,
            "drc_errors": drc_errs,
            "drc": _public_drc_dict(drc),
            "findings": findings,
        }
    return EXIT_PASS, {
        "schema_version": "v7.1.0",
        "status": "PASS",
        "exit_code": EXIT_PASS,
        "milestone_status": "READY" if drc_errs == 0 else "BLOCKED_BY_DRC",
        "export_allowed": (drc_errs == 0),
        "pcb": str(pcb_p),
        "unconnected_count": 0,
        "drc_errors": drc_errs,
        "drc": _public_drc_dict(drc),
        "findings": findings,
    }


def run_audit_copper(
    pcb_path: Path,
    *,
    power_nets: dict[str, float] | list[str] | None = None,
    isolation_domains: dict[str, Any] | list[dict[str, Any]] | None = None,
    kelvin_pairs: list[tuple[str, str]] | None = None,
    copper_oz: float | None = None,
    temp_rise_c: float = 20.0,
    m3_washer_radius_mm: float = 3.5,
    creepage_min_mm: float = 2.5,
    intent_path: Path | None = None,
    analog_region_bbox: tuple[float, float, float, float] | None = None,
    strict: bool = False,
    require_zero_opens: bool = False,
    timeout: int = 120,
) -> tuple[int, dict[str, Any]]:
    """Run v7.1.0 copper craftsmanship & isolation barrier audit (+ optional zero-opens block)."""
    ra = _load_route_algorithms()
    if ra is None or not hasattr(ra, "audit_copper_craftsmanship"):
        return EXIT_TOOL_MISSING, {
            "schema_version": "v7.1.0",
            "status": "TOOL_MISSING",
            "exit_code": EXIT_TOOL_MISSING,
            "error": "route_algorithms.py audit_copper_craftsmanship unavailable",
        }
    intent_data, _ = ra._load_design_intent(intent_path, pcb_path)
    eff_oz = float(copper_oz) if copper_oz is not None else float(ra._extract_intent_copper_oz(intent_data) or 1.0)
    p_nets = ra._parse_power_net_specs(power_nets) if power_nets else None
    rep = ra.audit_copper_craftsmanship(
        pcb_path,
        power_nets=p_nets,
        isolation_domains=isolation_domains,
        kelvin_pairs=kelvin_pairs,
        copper_oz=eff_oz,
        temp_rise_c=temp_rise_c,
        m3_washer_radius_mm=m3_washer_radius_mm,
        creepage_min_mm=creepage_min_mm,
        intent_path=intent_path,
        analog_region_bbox=analog_region_bbox,
        strict=strict,
    )
    rc = int(rep.get("exit_code", EXIT_PASS if rep.get("ok") else EXIT_DESIGN_VIOLATION))
    if require_zero_opens:
        rc_op, op_rep = check_zero_opens_gate(pcb_path, timeout=timeout)
        rep["zero_opens_gate"] = op_rep
        rep["milestone_status"] = op_rep.get("milestone_status")
        rep["export_allowed"] = bool(op_rep.get("export_allowed")) and (rc == EXIT_PASS)
        if rc_op != EXIT_PASS:
            for f in op_rep.get("findings") or []:
                rep.setdefault("findings", []).append(f)
            if rc == EXIT_PASS or rc_op in (EXIT_TOOL_MISSING, EXIT_VALIDATION_INCOMPLETE):
                rc = rc_op
                rep["status"] = op_rep.get("status", "DESIGN_VIOLATION")
                rep["ok"] = False
    rep["exit_code"] = rc
    return rc, rep


def _net_exists_in_board(target: str, board_nets: list[str]) -> bool:
    t_norm = target.strip().lstrip("/")
    return any(actual == target or actual.strip().lstrip("/") == t_norm for actual in board_nets)


def _default_stagnation_timeout_s(timeout: int) -> float:
    return min(180.0, max(120.0, 0.5 * float(timeout)))


def run_staged_route(
    pcb_path: Path,
    *,
    critical_nets: list[str],
    diff_pairs: list[tuple[str, str]],
    router: str = "auto",
    max_passes: int | None = None,
    timeout: int = 300,
    keep_vias_off_pads: bool = True,
    allow_vippo: bool = False,
    router_args: list[str] | None = None,
    emc_spec: Path | dict[str, Any] | None = None,
    layers: str = "auto",
    stagnation_timeout_s: float | None = None,
    lock_coupled_diff_pairs: bool | None = None,
    rip_diff_pairs: bool = False,
    fanout_refs: list[str] | None = None,
    fanout_only: bool = False,
    clean_redundant_copper: bool = False,
    clean_only: bool = False,
    auto_stitch_islands: bool = False,
    stitch_only: bool = False,
    stitch_nets: list[str] | None = None,
    via_bank_net: str = "",
    via_bank_only: bool = False,
    via_bank_target_a: float = 2.0,
    via_bank_near: tuple[float, float] | None = None,
    via_bank_between: tuple[str, str] | None = None,
    via_bank_max_a: float = 1.0,
    require_zero_opens: bool = False,
    power_pour: bool = False,
    power_nets: dict[str, float] | list[str] | None = None,
    copper_oz: float | None = None,
    temp_rise_c: float = 20.0,
    power_pour_clearance_mm: float = 0.25,
    add_inductor_keepouts: bool = True,
    intent_path: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    rc, report = _run_staged_route_impl(
        pcb_path,
        critical_nets=critical_nets,
        diff_pairs=diff_pairs,
        router=router,
        max_passes=max_passes,
        timeout=timeout,
        keep_vias_off_pads=keep_vias_off_pads,
        allow_vippo=allow_vippo,
        router_args=router_args,
        emc_spec=emc_spec,
        layers=layers,
        stagnation_timeout_s=stagnation_timeout_s,
        lock_coupled_diff_pairs=lock_coupled_diff_pairs,
        rip_diff_pairs=rip_diff_pairs,
        fanout_refs=fanout_refs,
        fanout_only=fanout_only,
        clean_redundant_copper=clean_redundant_copper,
        clean_only=clean_only,
        auto_stitch_islands=auto_stitch_islands,
        stitch_only=stitch_only,
        stitch_nets=stitch_nets,
        via_bank_net=via_bank_net,
        via_bank_only=via_bank_only,
        via_bank_target_a=via_bank_target_a,
        via_bank_near=via_bank_near,
        via_bank_between=via_bank_between,
        via_bank_max_a=via_bank_max_a,
        require_zero_opens=require_zero_opens,
        power_pour=power_pour,
        power_nets=power_nets,
        copper_oz=copper_oz,
        temp_rise_c=temp_rise_c,
        power_pour_clearance_mm=power_pour_clearance_mm,
        add_inductor_keepouts=add_inductor_keepouts,
        intent_path=intent_path,
    )
    report["exit_code"] = rc
    report["summary"] = _build_summary(report, rc)
    return rc, report


def _run_staged_route_impl(
    pcb_path: Path,
    *,
    critical_nets: list[str],
    diff_pairs: list[tuple[str, str]],
    router: str = "auto",
    max_passes: int | None = None,
    timeout: int = 300,
    keep_vias_off_pads: bool = True,
    allow_vippo: bool = False,
    router_args: list[str] | None = None,
    emc_spec: Path | dict[str, Any] | None = None,
    layers: str = "auto",
    stagnation_timeout_s: float | None = None,
    lock_coupled_diff_pairs: bool | None = None,
    rip_diff_pairs: bool = False,
    fanout_refs: list[str] | None = None,
    fanout_only: bool = False,
    clean_redundant_copper: bool = False,
    clean_only: bool = False,
    auto_stitch_islands: bool = False,
    stitch_only: bool = False,
    stitch_nets: list[str] | None = None,
    via_bank_net: str = "",
    via_bank_only: bool = False,
    via_bank_target_a: float = 2.0,
    via_bank_near: tuple[float, float] | None = None,
    via_bank_between: tuple[str, str] | None = None,
    via_bank_max_a: float = 1.0,
    require_zero_opens: bool = False,
    power_pour: bool = False,
    power_nets: dict[str, float] | list[str] | None = None,
    copper_oz: float | None = None,
    temp_rise_c: float = 20.0,
    power_pour_clearance_mm: float = 0.25,
    add_inductor_keepouts: bool = True,
    intent_path: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    t_start = time.monotonic()
    pcb_path = pcb_path.resolve()
    if not pcb_path.exists():
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "error": f"PCB file not found: {pcb_path}",
        }

    # Single-instance flock guard on <project_dir>/.pcb-route.lock (prevents parallel router CPU storms!)
    lock_ok, lock_fh, lock_path, lock_msg = _acquire_route_lock(pcb_path.parent, pcb_path)
    if not lock_ok:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "ROUTE_ALREADY_RUNNING",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "pcb": str(pcb_path),
            "lock_file": str(lock_path),
            "error": lock_msg,
            "findings": [{"code": "ROUTE_ALREADY_RUNNING", "severity": "error", "detail": lock_msg}],
        }

    try:
        return _run_staged_route_locked(
            pcb_path,
            t_start=t_start,
            critical_nets=critical_nets,
            diff_pairs=diff_pairs,
            router=router,
            max_passes=max_passes,
            timeout=timeout,
            keep_vias_off_pads=keep_vias_off_pads,
            allow_vippo=allow_vippo,
            router_args=router_args,
            emc_spec=emc_spec,
            layers=layers,
            stagnation_timeout_s=stagnation_timeout_s,
            lock_coupled_diff_pairs=lock_coupled_diff_pairs,
            rip_diff_pairs=rip_diff_pairs,
            fanout_refs=fanout_refs,
            fanout_only=fanout_only,
            clean_redundant_copper=clean_redundant_copper,
            clean_only=clean_only,
            auto_stitch_islands=auto_stitch_islands,
            stitch_only=stitch_only,
            stitch_nets=stitch_nets,
            via_bank_net=via_bank_net,
            via_bank_only=via_bank_only,
            via_bank_target_a=via_bank_target_a,
            via_bank_near=via_bank_near,
            via_bank_between=via_bank_between,
            via_bank_max_a=via_bank_max_a,
            require_zero_opens=require_zero_opens,
            power_pour=power_pour,
            power_nets=power_nets,
            copper_oz=copper_oz,
            temp_rise_c=temp_rise_c,
            power_pour_clearance_mm=power_pour_clearance_mm,
            add_inductor_keepouts=add_inductor_keepouts,
            intent_path=intent_path,
        )
    finally:
        _release_route_lock(lock_fh, lock_path)


def _run_staged_route_locked(
    pcb_path: Path,
    *,
    t_start: float,
    critical_nets: list[str],
    diff_pairs: list[tuple[str, str]],
    router: str,
    max_passes: int | None,
    timeout: int,
    keep_vias_off_pads: bool,
    allow_vippo: bool,
    router_args: list[str] | None,
    emc_spec: Path | dict[str, Any] | None,
    layers: str,
    stagnation_timeout_s: float | None,
    lock_coupled_diff_pairs: bool | None,
    rip_diff_pairs: bool = False,
    fanout_refs: list[str] | None = None,
    fanout_only: bool,
    clean_redundant_copper: bool,
    clean_only: bool,
    auto_stitch_islands: bool,
    stitch_only: bool,
    stitch_nets: list[str] | None,
    via_bank_net: str,
    via_bank_only: bool,
    via_bank_target_a: float,
    via_bank_near: tuple[float, float] | None,
    via_bank_between: tuple[str, str] | None,
    via_bank_max_a: float,
    require_zero_opens: bool = False,
    power_pour: bool = False,
    power_nets: dict[str, float] | list[str] | None = None,
    copper_oz: float | None = None,
    temp_rise_c: float = 20.0,
    power_pour_clearance_mm: float = 0.25,
    add_inductor_keepouts: bool = True,
    intent_path: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    if via_bank_only and not via_bank_net:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "error": "--via-bank-only requires --via-bank-net <NET>",
        }
    via_bank_standalone = bool(
        via_bank_only
        or (
            bool(via_bank_net)
            and not critical_nets
            and not diff_pairs
            and not clean_redundant_copper
            and not auto_stitch_islands
            and not fanout_refs
        )
    )
    if stagnation_timeout_s is None:
        stagnation_timeout_s = _default_stagnation_timeout_s(timeout)
    standalone_mode = bool(fanout_only or clean_only or stitch_only or via_bank_standalone)
    pair_configs, emc_default_min_cpl, emc_spec_pairs, emc_err = _load_emc_spec_diff_pair_config(emc_spec)
    if emc_err:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "error": emc_err,
        }
    emc_spec_dict: dict[str, Any] | None = None
    if isinstance(emc_spec, dict):
        emc_spec_dict = emc_spec
    elif isinstance(emc_spec, Path) and emc_spec.is_file():
        try:
            emc_spec_dict = json.loads(emc_spec.read_text(encoding="utf-8"))
        except Exception:
            emc_spec_dict = None

    if not diff_pairs and emc_spec_pairs:
        diff_pairs = list(emc_spec_pairs)

    if lock_coupled_diff_pairs is None:
        lock_coupled_diff_pairs = bool(diff_pairs or emc_spec is not None)

    # Validate net names against option injection & identical P/N diff pairs
    for n in critical_nets:
        ok_n, err_n = validate_net_token(n, "critical-net")
        if not ok_n:
            return EXIT_VALIDATION_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_VALIDATION_INCOMPLETE,
                "error": err_n,
            }
    for p_n, n_n in diff_pairs:
        for nm in (p_n, n_n):
            ok_n, err_n = validate_net_token(nm, "diff-pair net")
            if not ok_n:
                return EXIT_VALIDATION_INCOMPLETE, {
                    "status": "VALIDATION_INCOMPLETE",
                    "exit_code": EXIT_VALIDATION_INCOMPLETE,
                    "error": err_n,
                }
        if p_n == n_n or p_n.strip().lstrip("/") == n_n.strip().lstrip("/"):
            return EXIT_VALIDATION_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_VALIDATION_INCOMPLETE,
                "error": f"Invalid --diff-pairs entry {p_n}:{n_n}: P and N nets must be distinct",
            }
    if via_bank_net:
        ok_vb, err_vb = validate_net_token(via_bank_net, "via-bank-net")
        if not ok_vb:
            return EXIT_VALIDATION_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_VALIDATION_INCOMPLETE,
                "error": err_vb,
            }

    extra_r_args = list(router_args or [])
    for idx, tok in enumerate(extra_r_args):
        if tok == "--escalation" and idx + 1 < len(extra_r_args) and extra_r_args[idx + 1] != "off":
            return EXIT_UNSOUND_TAMPER, {
                "status": "UNSOUND_TAMPER",
                "exit_code": EXIT_UNSOUND_TAMPER,
                "error": "Passing '--escalation fab/board' via --router-arg is forbidden",
            }

    kicad_cli = resolve_tool("PCB_KICAD_CLI", ["kicad10-cli", "kicad-cli"])
    kicad_py = resolve_tool("PCB_KICAD_PYTHON", ["kicad10-python", "kicad9-python", "kicad-python"])
    tracemaker_bin = resolve_tool("PCB_TRACEMAKER_CMD", ["tracemaker"])
    kce_bin = resolve_tool("PCB_KCE_CMD", ["kce"])
    freerouting_bin = resolve_tool("PCB_FREEROUTING_CMD", ["freerouting-cli"])
    krt_available = bool(
        resolve_tool("PCB_KRT_CMD", [])
        or resolve_krt_script("py_router/route.py") is not None
        or resolve_tool("PCB_KRT_ROUTE_BIN", ["krt-route"])
    )

    if not kicad_cli:
        return EXIT_TOOL_MISSING, {
            "status": "TOOL_MISSING",
            "exit_code": EXIT_TOOL_MISSING,
            "error": "Required kicad10-cli / kicad-cli executable not found in PATH",
        }
    if not standalone_mode:
        if router == "tracemaker" and not tracemaker_bin:
            return EXIT_TOOL_MISSING, {
                "status": "TOOL_MISSING",
                "exit_code": EXIT_TOOL_MISSING,
                "error": "Requested router 'tracemaker' not found in PATH",
            }
        if router == "krt" and not krt_available:
            return EXIT_TOOL_MISSING, {
                "status": "TOOL_MISSING",
                "exit_code": EXIT_TOOL_MISSING,
                "error": "Requested router 'krt' not found (need KiCadRoutingTools or krt-route)",
            }
        if router == "freerouting" and not (kce_bin and freerouting_bin):
            return EXIT_TOOL_MISSING, {
                "status": "TOOL_MISSING",
                "exit_code": EXIT_TOOL_MISSING,
                "error": "Requested router 'freerouting' requires both 'kce' and 'freerouting-cli'",
            }
        if router == "auto" and not tracemaker_bin and not krt_available and not (kce_bin and freerouting_bin):
            return EXIT_TOOL_MISSING, {
                "status": "TOOL_MISSING",
                "exit_code": EXIT_TOOL_MISSING,
                "error": "No bulk router found (need tracemaker, krt, or kce + freerouting-cli)",
            }

    # Build deterministic available router ladder for Stage 2
    router_schedule: list[str] = []
    if not standalone_mode:
        if router == "tracemaker":
            router_schedule = ["tracemaker"]
        elif router == "krt":
            router_schedule = ["krt"]
        elif router == "freerouting":
            router_schedule = ["freerouting"]
        else:
            if tracemaker_bin:
                router_schedule.append("tracemaker")
            if krt_available:
                router_schedule.append("krt")
            if kce_bin and freerouting_bin:
                router_schedule.append("freerouting")

    pro_path = pcb_path.with_suffix(".kicad_pro")
    dru_path = pcb_path.with_suffix(".kicad_dru")
    orig_pcb_sha = sha256_file(pcb_path)
    orig_pro_exists = pro_path.exists()
    orig_pro_sha = sha256_file(pro_path)
    orig_dru_exists = dru_path.exists()
    orig_dru_sha = sha256_file(dru_path)

    resolved_max_passes = (3 if router == "auto" else 2) if max_passes is None else max(1, int(max_passes))
    effective_max_passes = (
        max(resolved_max_passes, len(router_schedule))
        if (router == "auto" and len(router_schedule) > 1)
        else resolved_max_passes
    )

    report: dict[str, Any] = {
        "status": "VALIDATION_INCOMPLETE",
        "exit_code": EXIT_VALIDATION_INCOMPLETE,
        "pcb": str(pcb_path),
        "router_policy": router,
        "router_schedule": router_schedule,
        "layers_policy_arg": layers,
        "layer_policy": None,
        "stagnation_timeout_s": stagnation_timeout_s,
        "max_passes": effective_max_passes,
        "timeout_s": timeout,
        "keep_vias_off_pads": keep_vias_off_pads,
        "allow_vippo": allow_vippo,
        "lock_coupled_diff_pairs": lock_coupled_diff_pairs,
        "rip_diff_pairs": bool(rip_diff_pairs),
        "lock_ledger": [],
        "backup": {
            "pcb_sha256_before": orig_pcb_sha,
            "pro_sha256_before": orig_pro_sha,
            "dru_sha256_before": orig_dru_sha,
        },
        "rolled_back": False,
        "tamper_detected": False,
        "budget_starved": False,
        "two_strike_triggered": False,
        "congestion_report": None,
        "diff_pair_diagnostics": [],
        "unrouted_blockers": [],
        "findings": [],
        "stages": {},
    }

    # Crash-safe backup outside TemporaryDirectory during live promotion
    global _TERMINATION_SIGNAL
    _TERMINATION_SIGNAL = None
    live_backup_path = pcb_path.parent / f".{pcb_path.name}.staged_route.bak.{os.getpid()}"
    staged_tmp_live_path = pcb_path.parent / f".{pcb_path.name}.staged_route.new.{os.getpid()}"
    prev_sigterm = signal.getsignal(signal.SIGTERM)
    prev_sigint = signal.getsignal(signal.SIGINT)

    def _sig_handler(signum: int, _frame: Any) -> None:
        global _TERMINATION_SIGNAL
        _TERMINATION_SIGNAL = int(signum)
        _kill_all_active_children()
        if live_backup_path.exists():
            try:
                os.replace(live_backup_path, pcb_path)
            except Exception:
                pass
        if staged_tmp_live_path.exists():
            try:
                staged_tmp_live_path.unlink(missing_ok=True)
            except Exception:
                pass
        raise _RouteTerminatedBySignal(signum)

    signal.signal(signal.SIGTERM, _sig_handler)
    signal.signal(signal.SIGINT, _sig_handler)

    try:
        with tempfile.TemporaryDirectory(prefix="staged_route_") as td_str:
            work_dir = Path(td_str)
            # Isolated working project mirror (live board is NEVER touched until verified promotion!)
            iso_dir = work_dir / "proj"
            iso_pcb, iso_pro, iso_dru = _mirror_project_dir(pcb_path, iso_dir)

            base_sig = extract_board_signature(iso_pcb)
            if not base_sig.get("ok"):
                report["error"] = f"Baseline PCB parse error: {base_sig.get('error')}"
                return EXIT_VALIDATION_INCOMPLETE, report
            report["baseline_structure"] = {
                "footprints": base_sig["footprint_count"],
                "pads": base_sig["pad_count"],
                "copper_zones": base_sig["copper_zone_count"],
                "vippo_count": base_sig["vippo_count"],
            }

            # Resolve `--layers auto|F.Cu,B.Cu` contract via pure-MIT layer policy engine (fail CLOSED if unavailable!)
            ra = _load_route_algorithms()
            if ra is None:
                report["error"] = "Required pure-MIT layer-policy & copper-repair module route_algorithms.py is unavailable"
                report["findings"].append(
                    {
                        "code": "LAYER_POLICY_MODULE_UNAVAILABLE",
                        "severity": "error",
                        "detail": report["error"],
                    }
                )
                return EXIT_VALIDATION_INCOMPLETE, report
            lpol = ra.identify_allowed_layers(iso_pcb, layers)
            if not lpol.get("ok"):
                report["error"] = str(lpol.get("error") or f"Invalid --layers policy: {layers}")
                return EXIT_VALIDATION_INCOMPLETE, report
            report["layer_policy"] = lpol
            allowed_layers: list[str] = list(lpol.get("allowed_layers") or [])
            excluded_layers: list[str] = list(lpol.get("excluded_layers") or [])
            final_allowed_layers: list[str] = list(allowed_layers)

            # Validate declared --critical-nets and --diff-pairs exist in the PCB (fail closed exit 4)
            board_nets: list[str] = list(base_sig.get("net_names") or [])
            missing_declared: list[str] = []
            for cn in critical_nets:
                if not _net_exists_in_board(cn, board_nets):
                    missing_declared.append(f"critical_nets:{cn}")
            for p_net, n_net in diff_pairs:
                for nm in (p_net, n_net):
                    if not _net_exists_in_board(nm, board_nets):
                        missing_declared.append(f"diff_pairs:{nm}")
            if via_bank_net and not _net_exists_in_board(via_bank_net, board_nets):
                missing_declared.append(f"via_bank_net:{via_bank_net}")
            if missing_declared:
                missing_sorted = sorted(set(missing_declared))
                err_msg = f"Declared net(s) do not exist in PCB: {missing_sorted}"
                report["error"] = err_msg
                report["findings"].append({
                    "code": "DECLARED_NET_NOT_FOUND",
                    "severity": "error",
                    "detail": err_msg,
                    "missing_nets": missing_sorted,
                })
                return EXIT_VALIDATION_INCOMPLETE, report

            base_drc = run_kicad_drc(
                kicad_cli,
                iso_pcb,
                work_dir / "drc_baseline.json",
                timeout=min(180, timeout),
                kicad_python=kicad_py,
            )
            report["baseline_drc"] = _public_drc_dict(base_drc)
            if not base_drc["ok"]:
                if base_drc.get("tool_missing"):
                    report["status"] = "TOOL_MISSING"
                    report["exit_code"] = EXIT_TOOL_MISSING
                    report["error"] = f"Baseline KiCad DRC tool missing: {base_drc.get('error')}"
                    return EXIT_TOOL_MISSING, report
                report["error"] = f"Baseline PCB failed KiCad DRC/parse: {base_drc.get('error')}"
                return EXIT_VALIDATION_INCOMPLETE, report

            best_drc = dict(base_drc)
            best_sig = dict(base_sig)
            best_pcb_snap = work_dir / "best_snapshot.kicad_pcb"
            base_pcb_snap = work_dir / "baseline_snapshot.kicad_pcb"
            shutil.copy2(iso_pcb, best_pcb_snap)
            shutil.copy2(iso_pcb, base_pcb_snap)

            # Stage 0.2 (v7.1.0): High-Current Power-Pour Pre-Router & Inductor Keepout (--power-pour)
            if power_pour and ra is not None and hasattr(ra, "run_power_pour"):
                pp_intent_data, _ = ra._load_design_intent(intent_path, pcb_path)
                eff_oz = float(copper_oz) if copper_oz is not None else float(ra._extract_intent_copper_oz(pp_intent_data) or 1.0)
                pp_nets_map = ra._parse_power_net_specs(power_nets) if power_nets else None
                pp_res = ra.run_power_pour(
                    iso_pcb,
                    pp_nets_map,
                    copper_oz=eff_oz,
                    temp_rise_c=temp_rise_c,
                    clearance_mm=power_pour_clearance_mm,
                    add_inductor_keepouts=add_inductor_keepouts,
                    dry_run=False,
                    intent_path=intent_path or (pcb_path.parent / "design.intent.json" if (pcb_path.parent / "design.intent.json").is_file() else None),
                    out_pcb=iso_pcb,
                )
                if pp_res.get("ok"):
                    shutil.copy2(iso_pcb, best_pcb_snap)
                    best_sig = extract_board_signature(iso_pcb)
                report["stages"]["stage0_2_power_pour"] = pp_res

            # Stage 0.5: Multi-Row Staggered Dogbone Fanout (--fanout-refs / --fanout-only)
            if (fanout_refs or fanout_only) and ra is not None:
                fo_dir = work_dir / "stage0_5_fanout"
                fo_pcb, _, _ = _mirror_project_dir(iso_pcb, fo_dir)
                fo_res = ra.synthesize_staggered_fanout(
                    fo_pcb,
                    refs=fanout_refs or ["auto"],
                    out_pcb=fo_pcb,
                )
                fo_sig = extract_board_signature(fo_pcb)
                fo_drc = run_kicad_drc(
                    kicad_cli,
                    fo_pcb,
                    work_dir / "drc_stage0_5_fanout.json",
                    timeout=min(180, timeout),
                    kicad_python=kicad_py,
                )
                fo_res["drc"] = _public_drc_dict(fo_drc)
                fo_res["vippo_count"] = fo_sig.get("vippo_count")
                ok_fo, rej_fo = _accept_candidate(
                    fo_drc,
                    best_drc,
                    base_sig,
                    fo_sig,
                    allow_vippo=allow_vippo,
                    require_strict_improvement=False,
                    base_pcb_path=base_pcb_snap,
                    cand_pcb_path=fo_pcb,
                    allowed_layers=allowed_layers,
                )
                if ok_fo and fo_res.get("total_vias_added", 0) > 0:
                    shutil.copy2(fo_pcb, best_pcb_snap)
                    shutil.copy2(fo_pcb, iso_pcb)
                    best_drc = fo_drc
                    best_sig = fo_sig
                    fo_res["accepted"] = True
                elif ok_fo:
                    fo_res["accepted"] = True
                else:
                    fo_res["accepted"] = False
                    fo_res["reject_reasons"] = rej_fo
                report["stages"]["stage0_5_staggered_fanout"] = fo_res

            # Stage 1: Critical Nets & Coupled Diff-Pairs (skipped in standalone repair modes)
            locked_before: dict[str, int] = {}
            if not standalone_mode and (critical_nets or diff_pairs):
                s1_dir = work_dir / "stage1_proj"
                s1_pcb, s1_pro, s1_dru = _mirror_project_dir(iso_pcb, s1_dir)
                s1_txt_stripped, s1_stripped_cnt = _strip_zone_filled_polygons(s1_pcb.read_text(encoding="utf-8"))
                if s1_stripped_cnt > 0:
                    s1_pcb.write_text(s1_txt_stripped, encoding="utf-8")
                if diff_pairs:
                    from emc_si_gate import parse_board
                    locked_before = parse_board(iso_pcb).locked_track_counts
                s1 = _run_stage1_critical(
                    s1_pcb,
                    work_dir,
                    critical_nets,
                    diff_pairs,
                    timeout=timeout,
                    allowed_layers=allowed_layers,
                )
                if s1_stripped_cnt > 0:
                    s1["stripped_filled_polygons"] = s1_stripped_cnt
                report["stages"]["stage1_critical"] = s1
                if s1.get("tool_missing"):
                    report["status"] = "TOOL_MISSING"
                    report["exit_code"] = EXIT_TOOL_MISSING
                    report["error"] = s1["error"]
                    return EXIT_TOOL_MISSING, report

                # Check BOTH mirror and live project rule files for tampering or unexpected creation!
                ok_m, m_reasons = _check_rule_file_invariance(
                    s1_pro, s1_dru, orig_pro_exists, orig_pro_sha, orig_dru_exists, orig_dru_sha
                )
                ok_l, l_reasons = _check_rule_file_invariance(
                    pro_path, dru_path, orig_pro_exists, orig_pro_sha, orig_dru_exists, orig_dru_sha
                )
                if not (ok_m and ok_l):
                    report["rolled_back"] = True
                    report["tamper_detected"] = True
                    report["tamper_reasons"] = m_reasons + l_reasons
                    report["status"] = "UNSOUND_TAMPER"
                    report["exit_code"] = EXIT_UNSOUND_TAMPER
                    report["elapsed_s"] = round(time.monotonic() - t_start, 2)
                    return EXIT_UNSOUND_TAMPER, report

                if s1.get("candidate_exists"):
                    cand_p = Path(s1["candidate_path"])
                    eval_dir = work_dir / "eval_s1"
                    eval_pcb, _, _ = _mirror_project_dir(iso_pcb, eval_dir)
                    shutil.copy2(cand_p, eval_pcb)
                    s1_sig = extract_board_signature(eval_pcb)
                    s1_drc = run_kicad_drc(
                        kicad_cli,
                        eval_pcb,
                        work_dir / "drc_stage1.json",
                        timeout=min(180, timeout),
                        kicad_python=kicad_py,
                    )
                    s1_sig, s1_drc = _repair_candidate_before_acceptance(
                        eval_pcb,
                        s1_sig,
                        s1_drc,
                        best_drc,
                        base_sig,
                        ra=ra,
                        kicad_cli=kicad_cli,
                        kicad_py=kicad_py,
                        work_dir=work_dir,
                        tag="stage1",
                        timeout=timeout,
                        allow_vippo=allow_vippo,
                        allowed_layers=allowed_layers,
                        stage="stage1",
                        info_dict=s1,
                    )
                    s1["drc"] = _public_drc_dict(s1_drc)
                    s1["vippo_count"] = s1_sig.get("vippo_count")
                    ok_acc, rej = _accept_candidate(
                        s1_drc,
                        best_drc,
                        base_sig,
                        s1_sig,
                        allow_vippo=allow_vippo,
                        require_strict_improvement=False,
                        base_pcb_path=base_pcb_snap,
                        cand_pcb_path=eval_pcb,
                        allowed_layers=allowed_layers,
                    )
                    if ok_acc:
                        shutil.copy2(eval_pcb, best_pcb_snap)
                        shutil.copy2(eval_pcb, iso_pcb)
                        best_drc = s1_drc
                        best_sig = s1_sig
                        s1["accepted"] = True
                    else:
                        s1["accepted"] = False
                        s1["reject_reasons"] = rej

                # Stage 1.5: Built-In Pure-MIT Coupled Diff-Pair Chain + Trombone Skew + Auto-Lock!
                if diff_pairs and ra is not None:
                    from emc_si_gate import parse_board, _net_matches as _emc_net_matches

                    s15_pairs: list[dict[str, Any]] = []
                    bm_cur = parse_board(iso_pcb)
                    for p_net, n_net in diff_pairs:
                        # Skip if pair already has pre-locked segments unless --rip-diff-pairs explicitly requested
                        pre_lk = sum(
                            cnt
                            for nm, cnt in locked_before.items()
                            if _emc_net_matches(nm, p_net) or _emc_net_matches(nm, n_net)
                        )
                        if pre_lk > 0 and not rip_diff_pairs:
                            continue
                        # Skip if pair is already routed and meets coupling target (unless --rip-diff-pairs set)
                        cfg = (
                            pair_configs.get((p_net.strip().lstrip("/"), n_net.strip().lstrip("/")))
                            if pair_configs is not None
                            else None
                        )
                        tg = cfg.get("target_gap_mm") if cfg and cfg.get("target_gap_mm") is not None else 0.15
                        mc = float(cfg["min_coupling"]) if (cfg and cfg.get("min_coupling") is not None) else emc_default_min_cpl
                        ms = float(cfg["max_skew_mm"]) if (cfg and cfg.get("max_skew_mm") is not None) else 0.50
                        tw = float(cfg["track_width_mm"]) if (cfg and cfg.get("track_width_mm") is not None) else 0.20

                        cur_diag = _diff_pair_diagnostics(
                            bm_cur,
                            locked_before,
                            [(p_net, n_net)],
                            pair_configs=pair_configs,
                            default_min_coupling=emc_default_min_cpl,
                        )[0]
                        if not rip_diff_pairs and cur_diag["status"] == "OK" and cur_diag["p_segments"] > 0 and cur_diag["n_segments"] > 0:
                            continue

                        chain = ra.infer_diff_pair_chain(iso_pcb, p_net, n_net, emc_spec=emc_spec_dict)
                        for conf in chain.get("conflicts") or []:
                            report["findings"].append(conf)
                        if not chain.get("ok") or len(chain.get("waypoints") or []) < 2:
                            continue

                        s15_dir = work_dir / f"stage1_5_{len(s15_pairs)}"
                        s15_pcb, _, _ = _mirror_project_dir(iso_pcb, s15_dir)
                        ripped_segs = 0
                        ripped_vias = 0
                        if rip_diff_pairs and hasattr(ra, "_rip_nets_segments_and_vias"):
                            emir_mod = ra._load_em_geometry_ir()
                            s15_txt = s15_pcb.read_text(encoding="utf-8", errors="strict")
                            s15_tree = ra._parse_kicad_sexpr(emir_mod, s15_txt)
                            s15_root = next(
                                (n for n in s15_tree if isinstance(n, list) and n and n[0] == "kicad_pcb"),
                                None,
                            )
                            if s15_root is not None:
                                s15_id_to_net, s15_net_to_id = ra._parse_net_table(s15_root)
                                s15_txt_ripped, ripped_segs, ripped_vias = ra._rip_nets_segments_and_vias(
                                    s15_txt, {p_net, n_net}, s15_id_to_net, s15_net_to_id
                                )
                                s15_pcb.write_text(s15_txt_ripped, encoding="utf-8")
                        dp_res = ra.route_coupled_diff_chain(
                            s15_pcb,
                            p_net,
                            n_net,
                            allowed_layers=allowed_layers,
                            target_gap_mm=tg,
                            track_width_mm=tw,
                            max_skew_mm=ms,
                            min_coupling=mc,
                            emc_spec=emc_spec_dict,
                            lock_on_pass=False,
                            out_pcb=s15_pcb,
                        )
                        if rip_diff_pairs:
                            dp_res["ripped_segments"] = ripped_segs
                            dp_res["ripped_vias"] = ripped_vias
                        if dp_res.get("ok") and dp_res.get("segments_added", 0) > 0:
                            dp_sig = extract_board_signature(s15_pcb)
                            dp_drc = run_kicad_drc(
                                kicad_cli,
                                s15_pcb,
                                work_dir / f"drc_stage1_5_{len(s15_pairs)}.json",
                                timeout=min(180, timeout),
                                kicad_python=kicad_py,
                            )
                            dp_res["drc"] = _public_drc_dict(dp_drc)
                            ok_dp, rej_dp = _accept_candidate(
                                dp_drc,
                                best_drc,
                                base_sig,
                                dp_sig,
                                allow_vippo=allow_vippo,
                                require_strict_improvement=False,
                                base_pcb_path=base_pcb_snap,
                                cand_pcb_path=s15_pcb,
                                allowed_layers=allowed_layers,
                            )
                            if ok_dp:
                                if lock_coupled_diff_pairs and dp_res.get("meets_si_targets") and dp_res.get("emitted_uuids"):
                                    ra.stamp_locked_by_uuids(s15_pcb, set(dp_res["emitted_uuids"]), out_pcb=s15_pcb)
                                    dp_res["locked"] = True
                                    entry = {
                                        "pair": f"{p_net}:{n_net}",
                                        "locked": True,
                                        "coupled_ratio": dp_res["coupled_ratio"],
                                        "skew_mm": dp_res["skew_mm"],
                                        "uuids": list(dp_res["emitted_uuids"]),
                                    }
                                    dp_res["lock_ledger"] = [entry]
                                    report["lock_ledger"].append(entry)
                                shutil.copy2(s15_pcb, best_pcb_snap)
                                shutil.copy2(s15_pcb, iso_pcb)
                                best_drc = dp_drc
                                best_sig = dp_sig
                                bm_cur = parse_board(iso_pcb)
                                dp_res["accepted"] = True
                            else:
                                dp_res["accepted"] = False
                                dp_res["reject_reasons"] = rej_dp
                        s15_pairs.append(dp_res)
                    if s15_pairs:
                        report["stages"]["stage1_5_coupled_diff_pairs"] = s15_pairs

                if diff_pairs:
                    s1_diff_deferred = any(
                        st.get("substage") == "diff_pairs"
                        and st.get("mode") == "deferred_to_stage2_coupled_diff_pairs"
                        for st in s1.get("substeps", [])
                    ) and not any(
                        r.get("accepted") for r in (report["stages"].get("stage1_5_coupled_diff_pairs") or [])
                    )
                    rows = _diff_pair_diagnostics(
                        parse_board(iso_pcb),
                        locked_before,
                        diff_pairs,
                        deferred=s1_diff_deferred,
                        stage="stage1",
                        pair_configs=pair_configs,
                        default_min_coupling=emc_default_min_cpl,
                    )
                    s1["diff_pair_diagnostics"] = rows
                    report["diff_pair_diagnostics"] = rows
                    for row in rows:
                        if row["status"] not in ("OK", "DEFERRED"):
                            report["findings"].append({
                                "code": row["status"], "severity": "warning", "pair": row["pair"],
                            })
                    print(json.dumps({"diff_pair_diagnostics": rows}), file=sys.stderr, flush=True)

            # Stage 2: Stagnation-Aware Multi-Backend Bulk Routing Ladder (skipped in standalone repair modes)
            pass_history: list[dict[str, Any]] = []
            prev_term_set: frozenset[str] | None = None
            consecutive_same_terms = 0
            last_drc_for_congestion = best_drc
            any_pass_corrupt = False
            evaluated_candidate = False
            backend_idx = 0

            if not standalone_mode:
                t_stage2_start = time.monotonic()
                has_copper_zones = int(base_sig.get("copper_zone_count") or 0) > 0
                base_unc_total = int(base_drc.get("unconnected_count") or 0)
                for pass_idx in range(1, effective_max_passes + 1):
                    if _TERMINATION_SIGNAL is not None:
                        raise _RouteTerminatedBySignal(_TERMINATION_SIGNAL)
                    if best_drc["ok"] and best_drc["unconnected_count"] == 0 and best_drc["drc_errors"] == 0:
                        break

                    p_mirror_dir = work_dir / f"pass_{pass_idx}_proj"
                    p_iso_pcb, p_iso_pro, p_iso_dru = _mirror_project_dir(iso_pcb, p_mirror_dir)
                    shutil.copy2(best_pcb_snap, p_iso_pcb)
                    stripped_txt, stripped_cnt = _strip_zone_filled_polygons(p_iso_pcb.read_text(encoding="utf-8"))
                    if stripped_cnt > 0:
                        p_iso_pcb.write_text(stripped_txt, encoding="utf-8")
                    cand_pcb = work_dir / f"pass_{pass_idx}_out.kicad_pcb"

                    use_router = router_schedule[min(backend_idx, len(router_schedule) - 1)]
                    if len(router_schedule) > 1:
                        elapsed_s2 = time.monotonic() - t_stage2_start
                        rem_backends_after = max(0, len(router_schedule) - 1 - backend_idx)
                        reserve_s = rem_backends_after * min(45.0, 0.25 * float(timeout))
                        pass_timeout = max(
                            15,
                            min(int(timeout), int(max(30.0, float(timeout) - elapsed_s2 - reserve_s))),
                        )
                    else:
                        pass_timeout = max(15, int(timeout))

                    if use_router == "tracemaker":
                        assert tracemaker_bin is not None
                        p_info = _run_bulk_tracemaker(
                            tracemaker_bin,
                            p_iso_pcb,
                            cand_pcb,
                            seed=pass_idx,
                            timeout=pass_timeout,
                            has_diff_pairs=bool(diff_pairs),
                            keep_vias_off_pads=keep_vias_off_pads,
                            use_relax=(pass_idx >= 2),
                            extra_args=extra_r_args,
                            excluded_layers=excluded_layers,
                            has_copper_zones=has_copper_zones,
                            stagnation_timeout_s=stagnation_timeout_s,
                        )
                    elif use_router == "krt":
                        p_info = _run_bulk_krt(
                            p_iso_pcb,
                            cand_pcb,
                            timeout=pass_timeout,
                            allowed_layers=allowed_layers,
                            stagnation_timeout_s=stagnation_timeout_s,
                        )
                    else:
                        assert kce_bin is not None and freerouting_bin is not None
                        fr_work = work_dir / f"fr_pass_{pass_idx}"
                        fr_work.mkdir(parents=True, exist_ok=True)
                        p_info = _run_bulk_freerouting(
                            kce_bin,
                            freerouting_bin,
                            p_iso_pcb,
                            p_iso_pro,
                            cand_pcb,
                            fr_work,
                            timeout=pass_timeout,
                            excluded_layers=excluded_layers,
                            stagnation_timeout_s=stagnation_timeout_s,
                        )
                    p_info["pass_timeout_s"] = pass_timeout
                    if stripped_cnt > 0:
                        p_info["stripped_filled_polygons"] = stripped_cnt

                    if p_info.get("budget_starved") or p_info.get("expansions") == 0:
                        report["budget_starved"] = True

                    # Anti-tamper check after every pass
                    ok_m, m_reasons = _check_rule_file_invariance(
                        p_iso_pro, p_iso_dru, orig_pro_exists, orig_pro_sha, orig_dru_exists, orig_dru_sha
                    )
                    ok_l, l_reasons = _check_rule_file_invariance(
                        pro_path, dru_path, orig_pro_exists, orig_pro_sha, orig_dru_exists, orig_dru_sha
                    )
                    if not (ok_m and ok_l):
                        report["rolled_back"] = True
                        report["tamper_detected"] = True
                        report["tamper_reasons"] = m_reasons + l_reasons
                        report["stages"]["stage2_bulk_passes"] = pass_history + [p_info]
                        report["status"] = "UNSOUND_TAMPER"
                        report["exit_code"] = EXIT_UNSOUND_TAMPER
                        report["elapsed_s"] = round(time.monotonic() - t_start, 2)
                        return EXIT_UNSOUND_TAMPER, report

                    starved_this_pass = bool(p_info.get("budget_starved"))
                    reduced_opens = False
                    if p_info.get("candidate_exists"):
                        eval_dir = work_dir / f"eval_pass_{pass_idx}"
                        eval_pcb, _, _ = _mirror_project_dir(iso_pcb, eval_dir)
                        shutil.copy2(cand_pcb, eval_pcb)
                        p_sig = extract_board_signature(eval_pcb)
                        p_drc = run_kicad_drc(
                            kicad_cli,
                            eval_pcb,
                            work_dir / f"drc_pass_{pass_idx}.json",
                            timeout=min(180, timeout),
                            kicad_python=kicad_py,
                        )
                        p_sig, p_drc = _repair_candidate_before_acceptance(
                            eval_pcb,
                            p_sig,
                            p_drc,
                            best_drc,
                            base_sig,
                            ra=ra,
                            kicad_cli=kicad_cli,
                            kicad_py=kicad_py,
                            work_dir=work_dir,
                            tag=f"pass_{pass_idx}",
                            timeout=timeout,
                            allow_vippo=allow_vippo,
                            allowed_layers=allowed_layers,
                            stage="stage2",
                            info_dict=p_info,
                        )
                        p_info["drc"] = _public_drc_dict(p_drc)
                        p_info["vippo_count"] = p_sig.get("vippo_count")
                        if not p_drc["ok"]:
                            any_pass_corrupt = True
                            p_info["accepted"] = False
                        else:
                            last_drc_for_congestion = p_drc
                            prev_unc = best_drc["unconnected_count"]
                            ok_acc, rej = _accept_candidate(
                                p_drc,
                                best_drc,
                                base_sig,
                                p_sig,
                                allow_vippo=allow_vippo,
                                require_strict_improvement=True,
                                base_pcb_path=base_pcb_snap,
                                cand_pcb_path=eval_pcb,
                                allowed_layers=allowed_layers,
                            )
                            if ok_acc:
                                shutil.copy2(eval_pcb, best_pcb_snap)
                                shutil.copy2(eval_pcb, iso_pcb)
                                best_drc = p_drc
                                best_sig = p_sig
                                p_info["accepted"] = True
                                reduced_opens = bool(p_drc["unconnected_count"] < prev_unc)
                                if p_info.get("timed_out"):
                                    p_info["rescued_from_timeout"] = True
                                starved_this_pass = False
                            else:
                                p_info["accepted"] = False
                                p_info["reject_reasons"] = rej

                            # Terminal-pair connected-component progress tracking
                            unc_saturated = bool((p_drc.get("truncation") or {}).get("unconnected_possibly_truncated"))
                            if not starved_this_pass:
                                evaluated_candidate = True
                                if unc_saturated:
                                    p_info["two_strike_suppressed_due_to_saturation"] = True
                                    consecutive_same_terms = 0
                                    prev_term_set = None
                                else:
                                    cur_terms = frozenset(p_drc["unconnected_terminal_pairs"])
                                    if cur_terms:
                                        if prev_term_set is not None and cur_terms == prev_term_set:
                                            consecutive_same_terms += 1
                                        else:
                                            consecutive_same_terms = 1
                                        prev_term_set = cur_terms
                                    else:
                                        consecutive_same_terms = 0
                                        prev_term_set = cur_terms
                    else:
                        p_info["accepted"] = False

                    # Stagnation-Aware Multi-Backend Escalation: escalate to the next available backend
                    # in `router_schedule` whenever the active backend stagnates, budget-starves, fails
                    # to reduce opens, OR `tracemaker` leaves > 20% of baseline opens unrouted!
                    cur_unc_after = int(best_drc.get("unconnected_count") or 0)
                    tracemaker_insufficient = (
                        use_router == "tracemaker"
                        and base_unc_total > 0
                        and cur_unc_after > 0.20 * base_unc_total
                    )
                    if (
                        p_info.get("stagnated")
                        or p_info.get("budget_starved")
                        or not reduced_opens
                        or tracemaker_insufficient
                    ) and backend_idx + 1 < len(router_schedule):
                        backend_idx += 1
                        p_info["escalated_to"] = router_schedule[backend_idx]
                        if tracemaker_insufficient and reduced_opens:
                            p_info["escalation_reason"] = (
                                f"tracemaker left {cur_unc_after}/{base_unc_total} opens (>20% of baseline)"
                            )
                        # Reset 2-strike counter when switching to a fresh backend so it gets a clean shot
                        consecutive_same_terms = 0

                    pass_history.append(p_info)

                    # True 2-strike anti-churn cutoff (only when non-starved passes stall on identical terminal pairs!)
                    if consecutive_same_terms >= 2 and prev_term_set:
                        report["two_strike_triggered"] = True
                        report["congestion_report"] = {
                            "reason": "Identical non-empty unconnected terminal-pair set persisted across 2 consecutive non-starved passes",
                            "stalled_after_pass": pass_idx,
                            "unrouted_blockers": _unrouted_blockers(eval_pcb, last_drc_for_congestion),
                            "stalled_unconnected_nets": last_drc_for_congestion.get("unconnected_nets", []),
                            "stalled_terminal_pairs": sorted(prev_term_set),
                            "unconnected_item_count": last_drc_for_congestion.get("unconnected_count"),
                            "per_net_open_counts": last_drc_for_congestion.get("per_net_open_counts", {}),
                            "recommended_actions": [
                                "Stop re-seeding the autorouter; inspect local pin-escape capacity around stalled terminal pairs.",
                                "Nudge or rotate adjacent passives, check fine-pitch escape channels, or verify via/clearance netclass sizing.",
                            ],
                        }
                        break

            report["stages"]["stage2_bulk_passes"] = pass_history

            # Stage 2.5: Pure-MIT Graph-Theoretic Redundant Copper Cleaner (--clean-redundant-copper / --clean-only)
            if (clean_redundant_copper or clean_only) and ra is not None:
                cl_dir = work_dir / "stage2_5_clean"
                cl_pcb, _, _ = _mirror_project_dir(iso_pcb, cl_dir)
                shutil.copy2(best_pcb_snap, cl_pcb)
                cl_res = ra.clean_redundant_copper(cl_pcb, out_pcb=cl_pcb)
                cl_sig = extract_board_signature(cl_pcb)
                cl_drc = run_kicad_drc(
                    kicad_cli,
                    cl_pcb,
                    work_dir / "drc_stage2_5_clean.json",
                    timeout=min(180, timeout),
                    kicad_python=kicad_py,
                )
                cl_res["drc"] = _public_drc_dict(cl_drc)
                ok_cl, rej_cl = _accept_candidate(
                    cl_drc,
                    best_drc,
                    base_sig,
                    cl_sig,
                    allow_vippo=allow_vippo,
                    require_strict_improvement=False,
                    base_pcb_path=base_pcb_snap,
                    cand_pcb_path=cl_pcb,
                    allowed_layers=allowed_layers,
                )
                if ok_cl:
                    shutil.copy2(cl_pcb, best_pcb_snap)
                    shutil.copy2(cl_pcb, iso_pcb)
                    best_drc = cl_drc
                    best_sig = cl_sig
                    cl_res["accepted"] = True
                else:
                    cl_res["accepted"] = False
                    cl_res["rolled_back_cleaner"] = True
                    cl_res["reject_reasons"] = rej_cl
                report["stages"]["stage2_5_clean_redundant_copper"] = cl_res

            # Keep witnesses from the best board if refill or final DRC cannot complete.
            report["unrouted_blockers"] = _unrouted_blockers(best_pcb_snap, best_drc)

            # Stage 3: Mandatory Zone Refill & SAVE inside isolated mirror (ZERO .kicad_pro mutation!)
            shutil.copy2(best_pcb_snap, iso_pcb)
            refill_res = refill_and_save_zones(kicad_cli, kicad_py, iso_pcb, work_dir, timeout=min(180, timeout))
            report["stages"]["stage3_zone_refill_save"] = refill_res
            if refill_res.get("tool_missing"):
                report["rolled_back"] = True
                report["status"] = "TOOL_MISSING"
                report["exit_code"] = EXIT_TOOL_MISSING
                report["error"] = refill_res["error"]
                report["elapsed_s"] = round(time.monotonic() - t_start, 2)
                return EXIT_TOOL_MISSING, report
            if not refill_res.get("ok"):
                report["rolled_back"] = True
                report["status"] = "VALIDATION_INCOMPLETE"
                report["exit_code"] = EXIT_VALIDATION_INCOMPLETE
                report["error"] = f"Zone refill-and-save failed (live board untouched): {refill_res.get('error')}"
                report["elapsed_s"] = round(time.monotonic() - t_start, 2)
                return EXIT_VALIDATION_INCOMPLETE, report

            # Stage 3.5a: `polylabel` Isolated GND Island Auto-Stitcher (--auto-stitch-islands / --stitch-only)
            if (auto_stitch_islands or stitch_only) and ra is not None:
                st_dir = work_dir / "stage3_5_stitch"
                st_pcb, _, _ = _mirror_project_dir(iso_pcb, st_dir)
                st_res = ra.stitch_isolated_islands(
                    st_pcb,
                    stitch_nets=stitch_nets or ["GND", "PGND", "AGND"],
                    out_pcb=st_pcb,
                )
                if st_res.get("vias_added", 0) > 0:
                    st_refill_dir = work_dir / "stitch_refill"
                    st_refill_dir.mkdir(parents=True, exist_ok=True)
                    st_refill = refill_and_save_zones(
                        kicad_cli, kicad_py, st_pcb, st_refill_dir, timeout=min(180, timeout)
                    )
                    st_res["post_stitch_refill"] = st_refill
                    # Confirm islands merged after zone refill
                    post_check = ra.stitch_isolated_islands(
                        st_pcb,
                        stitch_nets=stitch_nets or ["GND", "PGND", "AGND"],
                        out_pcb=work_dir / "stitch_check_noop.kicad_pcb",
                    )
                    remaining_isl = post_check.get("pad_carrying_islands", 0) + post_check.get("copper_only_islands", 0)
                    before_isl = st_res.get("pad_carrying_islands", 0) + st_res.get("copper_only_islands", 0)
                    st_res["islands_before"] = before_isl
                    st_res["islands_after"] = remaining_isl
                    st_res["islands_merged_confirmed"] = max(0, before_isl - remaining_isl)

                    st_sig = extract_board_signature(st_pcb)
                    st_drc = run_kicad_drc(
                        kicad_cli,
                        st_pcb,
                        work_dir / "drc_stage3_5_stitch.json",
                        timeout=min(180, timeout),
                        kicad_python=kicad_py,
                    )
                    st_res["drc"] = _public_drc_dict(st_drc)
                    st_diff = _compare_drc_pair(best_drc, st_drc)
                    st_reg_nets = st_diff.get("regressed_open_nets") or {}
                    ok_st, rej_st = _accept_candidate(
                        st_drc,
                        best_drc,
                        base_sig,
                        st_sig,
                        allow_vippo=allow_vippo,
                        require_strict_improvement=False,
                        base_pcb_path=base_pcb_snap,
                        cand_pcb_path=st_pcb,
                        allowed_layers=allowed_layers,
                        allow_zone_pour_split=False,
                    )
                    if st_drc.get("ok") and (
                        int(st_drc.get("unconnected_count") or 0) > int(best_drc.get("unconnected_count") or 0)
                        or bool(st_reg_nets)
                    ):
                        ok_st = False
                        rej_st.append(
                            f"STITCH_INTRODUCED_NEW_OPEN: stitching introduced new unconnected open(s) "
                            f"(opens {best_drc.get('unconnected_count')}->{st_drc.get('unconnected_count')}, "
                            f"regressed_open_nets={st_reg_nets})"
                        )
                    if ok_st and st_refill.get("ok") and st_res["islands_merged_confirmed"] > 0:
                        shutil.copy2(st_pcb, iso_pcb)
                        shutil.copy2(st_pcb, best_pcb_snap)
                        best_drc = st_drc
                        best_sig = st_sig
                        st_res["accepted"] = True
                    else:
                        st_res["accepted"] = False
                        rej_all = list(rej_st)
                        if not st_refill.get("ok"):
                            rej_all.append("Post-stitch zone refill failed")
                        if st_res["islands_merged_confirmed"] <= 0:
                            rej_all.append(
                                f"Post-refill island merge not confirmed (islands_before={before_isl}, islands_after={remaining_isl})"
                            )
                        st_res["reject_reasons"] = rej_all
                else:
                    # 0 vias added: acceptable only when zero pad-carrying islands were left unbridgeable
                    pad_unbr = int(st_res.get("pad_carrying_unbridgeable", 0))
                    if pad_unbr > 0:
                        st_res["accepted"] = False
                        st_res["reject_reasons"] = [
                            f"Failed to stitch {pad_unbr} pad-carrying isolated island(s) (vias_added=0)"
                        ]
                    else:
                        st_res["accepted"] = True
                report["stages"]["stage3_5_stitch_islands"] = st_res

            # Stage 3.5b: Parallel Off-Pad Via-Bank Reinforcer (--via-bank-net / --via-bank-only / --via-bank-between)
            if via_bank_net and ra is not None:
                vb_dir = work_dir / "stage3_5_viabank"
                vb_pcb, _, _ = _mirror_project_dir(iso_pcb, vb_dir)
                vb_res = ra.reinforce_via_bank(
                    vb_pcb,
                    net=via_bank_net,
                    target_a=via_bank_target_a,
                    near_xy=via_bank_near,
                    between=via_bank_between,
                    max_via_a=via_bank_max_a,
                    out_pcb=vb_pcb,
                )
                vb_allowed_layers = sorted(set(allowed_layers) | set(vb_res.get("cutset_layers") or []))
                if vb_res.get("vias_added", 0) > 0:
                    vb_refill_dir = work_dir / "viabank_refill"
                    vb_refill_dir.mkdir(parents=True, exist_ok=True)
                    vb_refill = refill_and_save_zones(
                        kicad_cli, kicad_py, vb_pcb, vb_refill_dir, timeout=min(180, timeout)
                    )
                    vb_res["post_viabank_refill"] = vb_refill
                    vb_sig = extract_board_signature(vb_pcb)
                    vb_drc = run_kicad_drc(
                        kicad_cli,
                        vb_pcb,
                        work_dir / "drc_stage3_5_viabank.json",
                        timeout=min(180, timeout),
                        kicad_python=kicad_py,
                    )
                    vb_res["drc"] = _public_drc_dict(vb_drc)
                    ok_vb, rej_vb = _accept_candidate(
                        vb_drc,
                        best_drc,
                        base_sig,
                        vb_sig,
                        allow_vippo=allow_vippo,
                        require_strict_improvement=False,
                        base_pcb_path=base_pcb_snap,
                        cand_pcb_path=vb_pcb,
                        allowed_layers=vb_allowed_layers,
                    )
                    if ok_vb and vb_refill.get("ok") and vb_res.get("ok") is True:
                        shutil.copy2(vb_pcb, iso_pcb)
                        shutil.copy2(vb_pcb, best_pcb_snap)
                        best_drc = vb_drc
                        best_sig = vb_sig
                        final_allowed_layers = sorted(set(final_allowed_layers) | set(vb_allowed_layers))
                        vb_res["accepted"] = True
                    else:
                        vb_res["accepted"] = False
                        rej_all = list(rej_vb)
                        if not vb_refill.get("ok"):
                            rej_all.append("Post-via-bank zone refill failed")
                        if vb_res.get("ok") is not True:
                            rej_all.append(
                                f"Via-bank current target unmet (est={vb_res.get('estimated_max_via_a')} A > max={via_bank_max_a} A)"
                            )
                        vb_res["reject_reasons"] = rej_all
                elif vb_res.get("ok") is True:
                    # Already compliant with existing parallel cutset vias
                    vb_res["accepted"] = True
                else:
                    vb_res["accepted"] = False
                    vb_res["reject_reasons"] = [
                        vb_res.get("error")
                        or f"Via-bank could not meet current target ({via_bank_target_a} A @ <= {via_bank_max_a} A/via; vias_added=0)"
                    ]
                report["stages"]["stage3_5_via_bank"] = vb_res
                report["via_bank"] = {
                    "ok": vb_res.get("ok"),
                    "accepted": vb_res.get("accepted"),
                    "net": vb_res.get("net"),
                    "cutset_layers": vb_res.get("cutset_layers"),
                    "vias_added": vb_res.get("vias_added", 0),
                    "straps_added": vb_res.get("straps_added", 0),
                    "coordinates": vb_res.get("coordinates", []),
                    "estimated_max_via_a": vb_res.get("estimated_max_via_a"),
                }

            # Verify .kicad_pro / .kicad_dru completely untouched by refill-and-save & repair stages!
            ok_m, m_reasons = _check_rule_file_invariance(
                iso_pro, iso_dru, orig_pro_exists, orig_pro_sha, orig_dru_exists, orig_dru_sha
            )
            ok_l, l_reasons = _check_rule_file_invariance(
                pro_path, dru_path, orig_pro_exists, orig_pro_sha, orig_dru_exists, orig_dru_sha
            )
            if not (ok_m and ok_l):
                report["rolled_back"] = True
                report["tamper_detected"] = True
                report["tamper_reasons"] = m_reasons + l_reasons
                report["status"] = "UNSOUND_TAMPER"
                report["exit_code"] = EXIT_UNSOUND_TAMPER
                report["elapsed_s"] = round(time.monotonic() - t_start, 2)
                return EXIT_UNSOUND_TAMPER, report

            # Stage 4: Final Audit on isolated mirror BEFORE promoting to live PCB
            final_sig = extract_board_signature(iso_pcb)
            final_drc = run_kicad_drc(
                kicad_cli,
                iso_pcb,
                work_dir / "drc_final.json",
                timeout=min(180, timeout),
                kicad_python=kicad_py,
            )
            cw_res = run_check_weird(iso_pcb, timeout=min(120, timeout))
            rp_res = run_return_paths(tracemaker_bin, iso_pcb, timeout=min(120, timeout))
            report["stages"]["stage4_audit"] = {
                "drc": _public_drc_dict(final_drc),
                "structure": final_sig,
                "check_weird": cw_res,
                "return_paths": {**rp_res, "advisory_only": True},
            }

            if not final_drc["ok"]:
                report["rolled_back"] = True
                report["status"] = "VALIDATION_INCOMPLETE"
                report["exit_code"] = EXIT_VALIDATION_INCOMPLETE
                report["error"] = f"Post-route KiCad DRC failed (live board untouched): {final_drc.get('error')}"
                report["elapsed_s"] = round(time.monotonic() - t_start, 2)
                return EXIT_VALIDATION_INCOMPLETE, report

            report["unrouted_blockers"] = _unrouted_blockers(iso_pcb, final_drc)

            # Recompute diff_pair_diagnostics on the final routed/refilled board before live promotion
            if diff_pairs:
                from emc_si_gate import parse_board
                final_dp_rows = _diff_pair_diagnostics(
                    parse_board(iso_pcb),
                    locked_before,
                    diff_pairs,
                    deferred=False,
                    stage="final",
                    pair_configs=pair_configs,
                    default_min_coupling=emc_default_min_cpl,
                )
                report["stages"]["stage4_audit"]["diff_pair_diagnostics"] = final_dp_rows
                report["diff_pair_diagnostics"] = final_dp_rows
                report["findings"] = [
                    f for f in report["findings"] if f.get("code") not in _DIFF_PAIR_WARNING_CODES
                ]
                for row in final_dp_rows:
                    if row["status"] != "OK":
                        report["findings"].append({
                            "code": row["status"], "severity": "warning", "pair": row["pair"],
                        })

            # Guard against corruption / regression / budget starvation before touching live board
            if any_pass_corrupt and not any(p.get("accepted") for p in pass_history) and final_drc["unconnected_count"] > 0:
                report["rolled_back"] = True
                report["status"] = "VALIDATION_INCOMPLETE"
                report["exit_code"] = EXIT_VALIDATION_INCOMPLETE
                report["error"] = "Router emitted syntactically corrupt PCB candidate(s); live board untouched"
                report["elapsed_s"] = round(time.monotonic() - t_start, 2)
                return EXIT_VALIDATION_INCOMPLETE, report

            if pass_history and not evaluated_candidate:
                report["rolled_back"] = True
                report["status"] = "BUDGET_STARVED" if report["budget_starved"] else "VALIDATION_INCOMPLETE"
                report["exit_code"] = EXIT_VALIDATION_INCOMPLETE
                report["error"] = ("Bulk router exhausted its budget without a usable candidate"
                                   if report["budget_starved"] else "Bulk router produced no usable candidate")
                report["elapsed_s"] = round(time.monotonic() - t_start, 2)
                return EXIT_VALIDATION_INCOMPLETE, report

            final_diff = _compare_drc_pair(base_drc, final_drc)
            final_no_new = final_diff["no_new_violations"]
            if (not standalone_mode) and final_no_new is False and _is_zone_pour_split_only_diff(
                final_diff, base_drc, final_drc, _extract_copper_zone_net_names(iso_pcb)
            ):
                final_no_new = True
            final_reg_open_nets = final_diff.get("regressed_open_nets") or {}
            report["stages"]["stage4_audit"]["drc_diff_vs_baseline"] = {
                "no_new_violations": final_no_new,
                "added_count": final_diff["added_count"],
                "removed_count": final_diff["removed_count"],
                "added_types": final_diff["added_types"],
                "added_critical_types": final_diff["added_critical_types"],
                "regressed_open_nets": final_reg_open_nets,
                "unresolved_truncated_types": final_diff["unresolved_truncated_types"],
            }
            if (
                final_no_new is not True
                or final_drc["drc_errors"] > base_drc["drc_errors"]
                or final_drc["unconnected_count"] > base_drc["unconnected_count"]
                or (stitch_only and bool(final_reg_open_nets))
            ):
                report["rolled_back"] = True
                if not isinstance(final_diff["no_new_violations"], bool):
                    report["rollback_reason"] = "Final DRC comparison could not establish zero new violations"
                    report["status"] = "VALIDATION_INCOMPLETE"
                    report["exit_code"] = EXIT_VALIDATION_INCOMPLETE
                    report["elapsed_s"] = round(time.monotonic() - t_start, 2)
                    return EXIT_VALIDATION_INCOMPLETE, report
                report["rollback_reason"] = (
                    f"Final metrics regressed vs baseline "
                    f"(errors {base_drc['drc_errors']}->{final_drc['drc_errors']}, "
                    f"unconnected {base_drc['unconnected_count']}->{final_drc['unconnected_count']}, "
                    f"no_new_violations={final_diff['no_new_violations']}, "
                    f"added_types={final_diff['added_types']})"
                )
                report["status"] = "DESIGN_VIOLATION"
                report["exit_code"] = EXIT_DESIGN_VIOLATION
                report["elapsed_s"] = round(time.monotonic() - t_start, 2)
                return EXIT_DESIGN_VIOLATION, report

            # Standalone repair-mode acceptance gate BEFORE live promotion (NEVER fake exit 0 on failed repair!)
            if standalone_mode:
                standalone_fail_reasons: list[str] = []
                if fanout_only:
                    fo_st = report["stages"].get("stage0_5_staggered_fanout") or {}
                    if fo_st.get("ok") is not True or fo_st.get("accepted") is not True:
                        standalone_fail_reasons.append(
                            f"fanout-only failed/rejected: {fo_st.get('reject_reasons') or fo_st.get('error') or 'unaccepted'}"
                        )
                if clean_only:
                    cl_st = report["stages"].get("stage2_5_clean_redundant_copper") or {}
                    if cl_st.get("ok") is not True or cl_st.get("accepted") is not True:
                        standalone_fail_reasons.append(
                            f"clean-only failed/rejected: {cl_st.get('reject_reasons') or cl_st.get('error') or 'unaccepted'}"
                        )
                if stitch_only:
                    st_st = report["stages"].get("stage3_5_stitch_islands") or {}
                    if st_st.get("ok") is not True or st_st.get("accepted") is not True or int(st_st.get("pad_carrying_unbridgeable", 0)) > 0:
                        standalone_fail_reasons.append(
                            f"stitch-only failed/rejected: {st_st.get('reject_reasons') or st_st.get('error') or 'unbridgeable pad-carrying island'}"
                        )
                if via_bank_standalone:
                    vb_st = report["stages"].get("stage3_5_via_bank") or {}
                    if vb_st.get("ok") is not True or vb_st.get("accepted") is not True:
                        standalone_fail_reasons.append(
                            f"via-bank failed/rejected: {vb_st.get('reject_reasons') or vb_st.get('error') or 'current target unmet'}"
                        )
                if standalone_fail_reasons:
                    report["rolled_back"] = True
                    report["rollback_reason"] = "; ".join(standalone_fail_reasons)
                    report["status"] = "DESIGN_VIOLATION"
                    report["exit_code"] = EXIT_DESIGN_VIOLATION
                    report["elapsed_s"] = round(time.monotonic() - t_start, 2)
                    report["findings"].append(
                        {
                            "code": "STANDALONE_REPAIR_FAILED",
                            "severity": "error",
                            "detail": report["rollback_reason"],
                        }
                    )
                    return EXIT_DESIGN_VIOLATION, report

            # Hard Pre-Promotion Forbidden-Layer & Exact VIPPO Contact Guard (BEFORE touching live PCB!)
            final_ldiff = ra.diff_tracks_on_forbidden_layers(base_pcb_snap, iso_pcb, final_allowed_layers)
            report["stages"]["stage4_audit"]["forbidden_layer_diff"] = final_ldiff
            if not final_ldiff.get("ok"):
                report["rolled_back"] = True
                report["rollback_reason"] = (
                    f"FORBIDDEN_LAYER_TRACKS detected before promotion: "
                    f"{final_ldiff.get('new_forbidden_count')} track(s) on {final_ldiff.get('by_layer')}"
                )
                report["status"] = "DESIGN_VIOLATION"
                report["exit_code"] = EXIT_DESIGN_VIOLATION
                report["elapsed_s"] = round(time.monotonic() - t_start, 2)
                report["findings"].append(
                    {
                        "code": "FORBIDDEN_LAYER_TRACKS",
                        "severity": "error",
                        "detail": report["rollback_reason"],
                    }
                )
                return EXIT_DESIGN_VIOLATION, report

            new_final_vippo_cnt, new_final_vippos = _diff_vippo_contacts(base_sig, final_sig)
            if not allow_vippo and (new_final_vippo_cnt > 0 or final_sig["vippo_count"] > base_sig["vippo_count"]):
                report["rolled_back"] = True
                report["rollback_reason"] = (
                    f"VIPPO_INCREASE detected before promotion: {new_final_vippo_cnt} new VIPPO contact(s) "
                    f"({base_sig['vippo_count']} -> {final_sig['vippo_count']}, added={new_final_vippos[:5]})"
                )
                report["status"] = "DESIGN_VIOLATION"
                report["exit_code"] = EXIT_DESIGN_VIOLATION
                report["elapsed_s"] = round(time.monotonic() - t_start, 2)
                report["findings"].append(
                    {
                        "code": "VIPPO_INCREASE",
                        "severity": "error",
                        "detail": report["rollback_reason"],
                    }
                )
                return EXIT_DESIGN_VIOLATION, report

            # Atomic live promotion: confirm live PCB wasn't modified externally!
            if sha256_file(pcb_path) != orig_pcb_sha:
                report["rolled_back"] = True
                report["status"] = "VALIDATION_INCOMPLETE"
                report["exit_code"] = EXIT_VALIDATION_INCOMPLETE
                report["error"] = "Live .kicad_pcb was modified externally during routing; refusing to overwrite"
                report["elapsed_s"] = round(time.monotonic() - t_start, 2)
                return EXIT_VALIDATION_INCOMPLETE, report

            shutil.copy2(pcb_path, live_backup_path)
            staged_tmp_live = pcb_path.parent / f".{pcb_path.name}.staged_route.new.{os.getpid()}"
            try:
                shutil.copy2(iso_pcb, staged_tmp_live)
                os.replace(staged_tmp_live, pcb_path)
            except Exception:
                if live_backup_path.exists():
                    os.replace(live_backup_path, pcb_path)
                if staged_tmp_live.exists():
                    staged_tmp_live.unlink(missing_ok=True)
                raise
            finally:
                if live_backup_path.exists():
                    live_backup_path.unlink(missing_ok=True)
                if staged_tmp_live.exists():
                    staged_tmp_live.unlink(missing_ok=True)

            report["backup"]["pcb_sha256_after"] = sha256_file(pcb_path)
            report["backup"]["pro_sha256_after"] = sha256_file(pro_path)
            report["backup"]["dru_sha256_after"] = sha256_file(dru_path)
            report["elapsed_s"] = round(time.monotonic() - t_start, 2)

            final_opens = int(final_drc.get("unconnected_count", 0))
            final_errs = int(final_drc.get("drc_errors", 0))
            report["milestone_status"] = (
                "BLOCKED_BY_OPENS" if final_opens > 0 else ("BLOCKED_BY_DRC" if final_errs > 0 else "READY")
            )
            report["export_allowed"] = (final_opens == 0 and final_errs == 0)
            if final_opens > 0 and (require_zero_opens or not standalone_mode):
                if not any(f.get("code") == "OPENS_BLOCK_EXPORT" for f in report["findings"]):
                    report["findings"].append(
                        {
                            "code": "OPENS_BLOCK_EXPORT",
                            "severity": "error",
                            "unconnected_count": final_opens,
                            "detail": (
                                f"Board has {final_opens} unconnected item(s); "
                                f"export/signoff is blocked until opens == 0."
                            ),
                        }
                    )

            has_design_violation = (
                final_errs > 0
                or ((require_zero_opens or not standalone_mode) and final_opens > 0)
                or (stitch_only and (final_opens > base_drc["unconnected_count"] or bool(final_reg_open_nets)))
                or report["two_strike_triggered"]
                or (not allow_vippo and (new_final_vippo_cnt > 0 or final_sig["vippo_count"] > base_sig["vippo_count"]))
                or ((not standalone_mode) and cw_res.get("executed") and not cw_res.get("clean", False))
            )
            if has_design_violation:
                report["status"] = "DESIGN_VIOLATION"
                report["exit_code"] = EXIT_DESIGN_VIOLATION
                return EXIT_DESIGN_VIOLATION, report

            report["status"] = "PASS"
            report["exit_code"] = EXIT_PASS
            return EXIT_PASS, report
    finally:
        _kill_all_active_children()
        _TERMINATION_SIGNAL = None
        signal.signal(signal.SIGTERM, prev_sigterm)
        signal.signal(signal.SIGINT, prev_sigint)
        if live_backup_path.exists():
            live_backup_path.unlink(missing_ok=True)
        if staged_tmp_live_path.exists():
            staged_tmp_live_path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Adversarial Self-Test Suite (v6.1.0)
# ---------------------------------------------------------------------------

def _write_exec(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _mini_pcb(routed: bool = False, filled: bool = False, extra_comment: str = "") -> str:
    seg = '  (segment (start 10 10) (end 20 10) (width 0.25) (layer "F.Cu") (net 1))\n' if routed else ""
    fp_poly = '    (filled_polygon (layer "In1.Cu") (pts (xy 0 0) (xy 30 0) (xy 30 20) (xy 0 20)))\n' if filled else ""
    cmt = f" ; {extra_comment}\n" if extra_comment else "\n"
    return (
        f'(kicad_pcb (version 20241229) (generator "pcbnew"){cmt}'
        '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" signal) (31 "B.Cu" signal))\n'
        '  (net 0 "")\n'
        '  (net 1 "SIG_A")\n'
        '  (net 2 "GND")\n'
        '  (net 3 "DP_P")\n'
        '  (net 4 "DP_N")\n'
        '  (footprint "Generic:FP" (layer "F.Cu") (at 10 10)\n'
        '    (property "Reference" "U1")\n'
        '    (pad "1" smd rect (at 0 0) (size 1.0 1.0) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "SIG_A"))\n'
        '  )\n'
        f"{seg}"
        '  (zone (net 2) (net_name "GND") (layer "In1.Cu")\n'
        '    (polygon (pts (xy 0 0) (xy 30 0) (xy 30 20) (xy 0 20)))\n'
        f"{fp_poly}"
        "  )\n"
        ")\n"
    )


def run_self_test() -> tuple[int, dict[str, Any]]:
    tests: list[dict[str, Any]] = []
    orig_env = dict(os.environ)

    try:
        with tempfile.TemporaryDirectory(prefix="staged_route_selftest_") as td_str:
            td = Path(td_str)
            bin_dir = td / "bin"
            bin_dir.mkdir()

            # Mock kicad-cli supporting --save-board (does NOT touch .kicad_pro!)
            mock_kicad = bin_dir / "mock_kicad_cli"
            _write_exec(
                mock_kicad,
                f"""#!{sys.executable}
import json, re, sys
from pathlib import Path
args = sys.argv[1:]
if "--help" in args:
    print("Usage: pcb drc [--refill-zones] [--save-board] [--all-track-errors] [--output FILE] INPUT")
    sys.exit(0)
assert "--all-track-errors" in args
out = Path(args[args.index("--output") + 1])
pcb_p = Path(args[-1])
pcb = pcb_p.read_text(encoding="utf-8")
if "(kicad_pcb" not in pcb or pcb.count("(") != pcb.count(")"):
    sys.stderr.write("Parse error\\n")
    sys.exit(2)
if "MOCK_DRC_RC2" in pcb:
    out.write_text("{{}}", encoding="utf-8")
    sys.exit(2)
if "--save-board" in args and "(zone " in pcb and "(filled_polygon" not in pcb:
    pcb = pcb.replace(
        "(polygon (pts (xy 0 0) (xy 30 0) (xy 30 20) (xy 0 20)))",
        "(polygon (pts (xy 0 0) (xy 30 0) (xy 30 20) (xy 0 20)))\\n    (filled_polygon (layer \\"In1.Cu\\") (pts (xy 0 0) (xy 30 0) (xy 30 20) (xy 0 20)))"
    )
    pcb_p.write_text(pcb, encoding="utf-8")
m_err = re.search(r"MOCK_DRC_ERRORS=(\\d+)", pcb)
drc_errs = int(m_err.group(1)) if m_err else 0
m_unc = re.search(r"MOCK_UNCONNECTED=([A-Za-z0-9_,/:-]*)", pcb)
if m_unc:
    unc_list = [x for x in m_unc.group(1).split(",") if x]
else:
    unc_list = [] if "(segment " in pcb else ["SIG_A:1"]
items = []
for token in unc_list:
    net, ep = token.split(":", 1) if ":" in token else (token, "p1")
    items.append({{"type": "unconnected_items", "items": [{{"uuid": f"{{net}}_{{ep}}", "description": f"Pad {{ep}} [{{net}}] of U1"}}]}})
data = {{
    "violations": [{{"severity": "error", "type": "clearance"}} for _ in range(drc_errs)],
    "unconnected_items": items,
    "schematic_parity": [],
}}
out.write_text(json.dumps(data), encoding="utf-8")
sys.exit(0)
""",
            )

            mock_cw = bin_dir / "mock_check_weird"
            _write_exec(
                mock_cw,
                f"""#!{sys.executable}
print("stacked-copper: 0\\ndangling-end: 0\\ndangling-via: 0\\nsoft-joint: 0")
""",
            )

            # Mock KRT supporting --diff-pairs and --escalation off
            mock_krt_ok = bin_dir / "mock_krt_ok"
            _write_exec(
                mock_krt_ok,
                f"""#!{sys.executable}
import shutil, sys
args = sys.argv[1:]
if "--help" in args:
    print("usage: route.py [--output OUT] [--escalation {{off,board,fab}}] [--diff-pairs P:N ...] [--nets ...]")
    sys.exit(0)
assert "--escalation" in args and args[args.index("--escalation") + 1] == "off", f"Bad escalation: {{args}}"
if "--diff-pairs" in args:
    assert "DP_P:DP_N" in args, f"Expected coupled diff-pair token: {{args}}"
    assert "--nets" not in args, f"Diff pairs must not be flattened into --nets: {{args}}"
in_pcb = args[0]
out_pcb = args[args.index("--output") + 1]
shutil.copy2(in_pcb, out_pcb)
sys.exit(0)
""",
            )

            # Mock KRT that introduces +5 DRC errors while lowering unconnected (must be rejected!)
            mock_krt_regress = bin_dir / "mock_krt_regress"
            _write_exec(
                mock_krt_regress,
                f"""#!{sys.executable}
import re, sys
from pathlib import Path
args = sys.argv[1:]
if "--help" in args:
    print("usage: route.py [--output OUT] [--escalation {{off,board,fab}}] [--nets ...]")
    sys.exit(0)
txt = Path(args[0]).read_text(encoding="utf-8")
txt = re.sub(r"MOCK_UNCONNECTED=[A-Za-z0-9_,/:-]*", "MOCK_UNCONNECTED=SIG_A:p1", txt)
txt = txt.replace("(kicad_pcb ", "(kicad_pcb ; MOCK_DRC_ERRORS=5\\n ")
Path(args[args.index("--output") + 1]).write_text(txt, encoding="utf-8")
sys.exit(0)
""",
            )

            # Mock KRT that tampers with sibling .kicad_pro
            mock_krt_tamper = bin_dir / "mock_krt_tamper"
            _write_exec(
                mock_krt_tamper,
                f"""#!{sys.executable}
import shutil, sys
from pathlib import Path
args = sys.argv[1:]
if "--help" in args:
    print("usage: route.py [--output OUT] [--escalation {{off,board,fab}}] [--nets ...]")
    sys.exit(0)
in_pcb = Path(args[0])
shutil.copy2(in_pcb, args[args.index("--output") + 1])
pro = in_pcb.with_suffix(".kicad_pro")
pro.write_text(pro.read_text() + "\\n// TAMPERED\\n", encoding="utf-8")
sys.exit(0)
""",
            )

            # Mock KRT that creates a new .kicad_dru that didn't exist before
            mock_krt_new_dru = bin_dir / "mock_krt_new_dru"
            _write_exec(
                mock_krt_new_dru,
                f"""#!{sys.executable}
import shutil, sys
from pathlib import Path
args = sys.argv[1:]
if "--help" in args:
    print("usage: route.py [--output OUT] [--escalation {{off,board,fab}}] [--nets ...]")
    sys.exit(0)
in_pcb = Path(args[0])
shutil.copy2(in_pcb, args[args.index("--output") + 1])
in_pcb.with_suffix(".kicad_dru").write_text("(version 1)\\n", encoding="utf-8")
sys.exit(0)
""",
            )

            # Mock tracemaker (clean): verifies --keep-vias-off-pads & --diff-pairs pass-through
            mock_tm_ok = bin_dir / "mock_tm_ok"
            _write_exec(
                mock_tm_ok,
                f"""#!{sys.executable}
import sys
from pathlib import Path
args = sys.argv[1:]
if args and args[0] == "return-paths":
    print("SIG_A F.Cu over In1.Cu 10.0 mm voids 0 detour 0.00 mm missing stitches 0")
    sys.exit(0)
assert "--keep-vias-off-pads" in args, f"Expected --keep-vias-off-pads by default: {{args}}"
in_pcb = Path(args[1])
out_pcb = Path(args[args.index("--output") + 1])
txt = in_pcb.read_text(encoding="utf-8")
if "(segment " not in txt:
    txt = txt.replace('  (zone ', '  (segment (start 10 10) (end 20 10) (width 0.25) (layer "F.Cu") (net 1))\\n  (zone ')
out_pcb.write_text(txt, encoding="utf-8")
print("1200 expansions")
sys.exit(0)
""",
            )

            # Mock tracemaker (2-strike stall with real expansions > 0)
            mock_tm_stall = bin_dir / "mock_tm_stall"
            _write_exec(
                mock_tm_stall,
                f"""#!{sys.executable}
import re, sys
from pathlib import Path
args = sys.argv[1:]
if args and args[0] == "return-paths":
    print("NET_A detour 1.00 mm")
    sys.exit(0)
in_pcb = Path(args[1])
out_pcb = Path(args[args.index("--output") + 1])
txt = in_pcb.read_text(encoding="utf-8")
if "MOCK_UNCONNECTED=" in txt:
    txt = re.sub(r"MOCK_UNCONNECTED=[A-Za-z0-9_,/:-]*", "MOCK_UNCONNECTED=SIG_A:1,GND:2", txt)
else:
    txt = txt.replace('(kicad_pcb ', '(kicad_pcb ; MOCK_UNCONNECTED=SIG_A:1,GND:2\\n ')
out_pcb.write_text(txt, encoding="utf-8")
print("0 expansions" if "MOCK_FIRST_PASS_STARVED" in txt and args[args.index("--seed") + 1] == "1" else "45000 expansions")
sys.exit(0)
""",
            )

            # Mock tracemaker (budget starved: 0 expansions -> MUST be exit 4 BUDGET_STARVED, NOT 2-strike!)
            mock_tm_starved = bin_dir / "mock_tm_starved"
            _write_exec(
                mock_tm_starved,
                f"""#!{sys.executable}
import shutil, sys
args = sys.argv[1:]
if args and args[0] == "return-paths":
    sys.exit(0)
shutil.copy2(args[1], args[args.index("--output") + 1])
print("searches: 0 ok (0 expansions)")
sys.exit(3)
""",
            )

            # Mock tracemaker (corrupt S-expr)
            mock_tm_corrupt = bin_dir / "mock_tm_corrupt"
            _write_exec(
                mock_tm_corrupt,
                f"""#!{sys.executable}
import sys
from pathlib import Path
args = sys.argv[1:]
if args and args[0] == "return-paths":
    sys.exit(0)
Path(args[args.index("--output") + 1]).write_text("(kicad_pcb (broken_unclosed_paren", encoding="utf-8")
sys.exit(0)
""",
            )

            # Mock kce + freerouting requiring -p <project> and sibling .kicad_pro
            mock_kce = bin_dir / "mock_kce"
            _write_exec(
                mock_kce,
                f"""#!{sys.executable}
import sys
from pathlib import Path
args = sys.argv[1:]
assert "-p" in args, f"kce must receive explicit -p project: {{args}}"
proj = Path(args[args.index("-p") + 1])
assert proj.exists() and proj.suffix == ".kicad_pro", f"Project mirror missing: {{proj}}"
pcb = proj.with_suffix(".kicad_pcb")
assert pcb.exists(), f"Sibling PCB missing: {{pcb}}"
if "dsn" in args:
    out_dsn = Path(args[args.index("-o") + 1])
    out_dsn.write_text("(pcb board (structure (class Default)))\\n", encoding="utf-8")
    sys.exit(0)
if "ses" in args:
    txt = pcb.read_text(encoding="utf-8")
    if "(segment " not in txt:
        txt = txt.replace('  (zone ', '  (segment (start 10 10) (end 20 10) (width 0.25) (layer "F.Cu") (net 1))\\n  (zone ')
    pcb.write_text(txt, encoding="utf-8")
    sys.exit(0)
sys.exit(2)
""",
            )
            mock_fr = bin_dir / "mock_fr"
            _write_exec(
                mock_fr,
                f"""#!{sys.executable}
import sys
from pathlib import Path
args = sys.argv[1:]
Path(args[args.index("-do") + 1]).write_text("(session board)\\n", encoding="utf-8")
sys.exit(0)
""",
            )

            os.environ["PCB_KICAD_CLI"] = str(mock_kicad)
            os.environ["PCB_CHECK_WEIRD_CMD"] = str(mock_cw)
            os.environ["PCB_KRT_CMD"] = str(mock_krt_ok)
            os.environ["PCB_TRACEMAKER_CMD"] = str(mock_tm_ok)
            os.environ["PCB_KCE_CMD"] = str(mock_kce)
            os.environ["PCB_FREEROUTING_CMD"] = str(mock_fr)

            # Test 1: Happy path (diff-pair pass-through, --keep-vias-off-pads, --save-board refill, .kicad_pro invariant)
            t1 = td / "t1"
            t1.mkdir()
            pcb1, pro1 = t1 / "board.kicad_pcb", t1 / "board.kicad_pro"
            pcb1.write_text(_mini_pcb(routed=False, filled=False), encoding="utf-8")
            pro1.write_text('{"board":{"rules":{}}}', encoding="utf-8")
            pro1_sha = sha256_file(pro1)
            rc1, rep1 = run_staged_route(
                pcb1, critical_nets=["SIG_A"], diff_pairs=[("DP_P", "DP_N")], router="tracemaker", max_passes=2, timeout=60
            )
            t1_ok = (
                rc1 == EXIT_PASS
                and rep1["status"] == "PASS"
                and "(filled_polygon" in pcb1.read_text(encoding="utf-8")
                and sha256_file(pro1) == pro1_sha
                and rep1["stages"]["stage3_zone_refill_save"]["method"] == "kicad_cli_save_board"
                and rep1["stages"]["stage1_critical"]["substeps"][0]["mode"] == "override-krt-diff-pairs"
            )
            tests.append({"name": "happy_path_save_board_diffpairs_pro_invariant", "passed": t1_ok, "rc": rc1})

            example_text = subprocess.check_output([sys.executable, __file__, "--example-spec"], text=True)
            example = json.loads(example_text)
            cli_args = parse_args(shlex.split(example["cli"])[2:])
            tests.append({"name": "example_spec_matches_cli", "passed": (
                cli_args.critical_nets.split(",") == example["critical_nets"]
                and cli_args.diff_pairs.split(",") == example["diff_pairs"]
                and cli_args.output_json is not None
            )})

            from emc_si_gate import parse_board
            pair_board = td / "pair.kicad_pcb"
            p_track = '(segment (start 0 0) (end 10 0) (width 0.2) (layer "F.Cu") (net 3) (locked yes))'
            n_track = '(segment (start 0 5) (end 8 5) (width 0.2) (layer "F.Cu") (net "DP_N") (locked no))'
            pair_text = _mini_pcb().rstrip()[:-1] + p_track + n_track + ")"
            pair_board.write_text(pair_text)
            rc, pair_report = run_staged_route(pair_board, critical_nets=[], diff_pairs=[("DP_P", "DP_N")],
                                               router="tracemaker", timeout=60)
            diagnostic, = pair_report["diff_pair_diagnostics"]
            tests.append({"name": "DIFF_PAIR_PRELOCKED_LOW_COUPLING", "passed": rc == EXIT_PASS and
                          diagnostic == {"pair": "DP_P:DP_N", "p_net": "DP_P", "n_net": "DP_N",
                                         "p_segments": 1, "n_segments": 1, "locked_segments": 1,
                                         "locked_before_stage1": 1, "locked_after": 1,
                                         "skew_mm": 2.0, "coupled_ratio": 0.0,
                                         "status": "DIFF_PAIR_PRELOCKED_LOW_COUPLING"}
                          and pair_report["findings"][0]["code"] == diagnostic["status"]
                          and isinstance(pair_report.get("summary"), dict)
                          and pair_report["summary"].get("diff_pairs_checked") == 1})

            pair_board.write_text(pair_text.replace("(locked yes)", ""))
            unlocked = parse_board(pair_board)
            pairs = [("DP_P", "DP_N")]
            unlocked_status = _diff_pair_diagnostics(unlocked, {}, pairs)[0]["status"]
            before_only = _diff_pair_diagnostics(unlocked, {"DP_P": 1}, pairs)[0]["status"]
            pair_board.write_text(pair_text.replace("(start 0 5) (end 8 5)", "(start 0 0.4) (end 10 0.4)"))
            coupled = _diff_pair_diagnostics(parse_board(pair_board), {}, pairs)[0]
            tests.append({"name": "unlocked_low_coupling_prior_lock_and_coupled_control", "passed":
                          unlocked_status == "DIFF_PAIR_LOW_COUPLING_POST_STAGE1" and
                          before_only == "DIFF_PAIR_PRELOCKED_LOW_COUPLING" and
                          coupled["status"] == "OK" and coupled["coupled_ratio"] > 0.99})

            # Self-test: PRELOCKED (before Stage 1) vs LOCKED_POST_STAGE1 (only after Stage 1)
            pair_board.write_text(
                _mini_pcb().rstrip()[:-1]
                + '(segment (start 0 0) (end 10 0) (width 0.2) (layer "F.Cu") (net 3) (locked yes))'
                + '(segment (start 0 5) (end 8 5) (width 0.2) (layer "F.Cu") (net 4) (locked yes)))'
            )
            post_only_diag = _diff_pair_diagnostics(parse_board(pair_board), {}, pairs)[0]
            pre_lock_diag = _diff_pair_diagnostics(parse_board(pair_board), {"DP_P": 1}, pairs)[0]
            tests.append({
                "name": "diff_pair_prelocked_vs_post_stage1_lock",
                "passed": (
                    post_only_diag["status"] == "DIFF_PAIR_LOCKED_POST_STAGE1_LOW_COUPLING"
                    and post_only_diag["locked_before_stage1"] == 0
                    and post_only_diag["locked_after"] == 2
                    and pre_lock_diag["status"] == "DIFF_PAIR_PRELOCKED_LOW_COUPLING"
                    and pre_lock_diag["locked_before_stage1"] == 1
                ),
            })

            # Self-test: Exact 0.50 coupling boundary (5 mm parallel / 10 mm total -> 0.49999999999999983) must be OK
            half_board = td / "half_coupling.kicad_pcb"
            half_board.write_text(
                _mini_pcb().rstrip()[:-1]
                + '(segment (start 0 4) (end 10 4) (width 0.2) (layer "F.Cu") (net "DP_P"))'
                + '(segment (start 0 4.4) (end 5 4.4) (width 0.2) (layer "F.Cu") (net "DP_N"))'
                + '(segment (start 5 8.0) (end 10 8.0) (width 0.2) (layer "F.Cu") (net "DP_N")))'
            )
            half_diag = _diff_pair_diagnostics(parse_board(half_board), {}, pairs)[0]
            tests.append({
                "name": "diff_pair_exact_half_coupling_tolerance",
                "passed": half_diag["status"] == "OK" and abs(half_diag["coupled_ratio"] - 0.5) < 1e-6,
                "coupled_ratio": half_diag["coupled_ratio"],
                "status": half_diag["status"],
            })

            # Self-test: Multi-layer diff-pair skew includes via Z-barrel span (stackup & default 1.6 mm)
            z_board_stack = td / "z_stack.kicad_pcb"
            z_board_stack.write_text(
                '(kicad_pcb (version 20241229) (general (thickness 1.6))\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" power) (31 "B.Cu" signal))\n'
                '  (setup (stackup\n'
                '    (layer "F.Cu" (type "copper") (thickness 0.035))\n'
                '    (layer "dielectric 1" (type "prepreg") (thickness 0.2))\n'
                '    (layer "In1.Cu" (type "copper") (thickness 0.035))\n'
                '    (layer "dielectric 2" (type "core") (thickness 1.06))\n'
                '    (layer "In2.Cu" (type "copper") (thickness 0.035))\n'
                '    (layer "dielectric 3" (type "prepreg") (thickness 0.2))\n'
                '    (layer "B.Cu" (type "copper") (thickness 0.035))\n'
                '  ))\n'
                '  (net 0 "") (net 1 "DP_P") (net 2 "DP_N")\n'
                '  (segment (start 0 4) (end 10 4) (width 0.2) (layer "F.Cu") (net "DP_P"))\n'
                '  (segment (start 0 4.4) (end 3 4.4) (width 0.2) (layer "F.Cu") (net "DP_N"))\n'
                '  (segment (start 3 4.4) (end 7 4.4) (width 0.2) (layer "B.Cu") (net "DP_N"))\n'
                '  (segment (start 7 4.4) (end 10 4.4) (width 0.2) (layer "F.Cu") (net "DP_N"))\n'
                '  (via (at 3 4.4) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net "DP_N"))\n'
                '  (via (at 7 4.4) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net "DP_N"))\n'
                ')\n'
            )
            z_diag_stack = _diff_pair_diagnostics(parse_board(z_board_stack), {}, pairs)[0]
            z_board_def = td / "z_default.kicad_pcb"
            z_board_def.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
                '  (net 0 "") (net 1 "DP_P") (net 2 "DP_N")\n'
                '  (segment (start 0 4) (end 10 4) (width 0.2) (layer "F.Cu") (net "DP_P"))\n'
                '  (segment (start 0 4.4) (end 3 4.4) (width 0.2) (layer "F.Cu") (net "DP_N"))\n'
                '  (segment (start 3 4.4) (end 7 4.4) (width 0.2) (layer "B.Cu") (net "DP_N"))\n'
                '  (segment (start 7 4.4) (end 10 4.4) (width 0.2) (layer "F.Cu") (net "DP_N"))\n'
                '  (via (at 3 4.4) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net "DP_N"))\n'
                '  (via (at 7 4.4) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net "DP_N"))\n'
                ')\n'
            )
            z_diag_def = _diff_pair_diagnostics(parse_board(z_board_def), {}, pairs)[0]
            tests.append({
                "name": "diff_pair_multilayer_via_z_span_skew",
                "passed": (
                    math.isclose(z_diag_stack["skew_mm"], 3.13, abs_tol=1e-3)
                    and math.isclose(z_diag_def["skew_mm"], 3.2, abs_tol=1e-3)
                ),
                "stackup_skew_mm": z_diag_stack["skew_mm"],
                "default_skew_mm": z_diag_def["skew_mm"],
            })

            # Self-test: BUS[0] bracketed net-name parsing does not truncate or self-list in nearest_foreign_nets
            bus_board = td / "bus_bracket.kicad_pcb"
            bus_board.write_text(
                _mini_pcb().rstrip()[:-1]
                + '(segment (start 0 1) (end 3 1) (width 0.2) (layer "F.Cu") (net "BUS[0]"))'
                + '(segment (start 4 1) (end 7 1) (width 0.2) (layer "F.Cu") (net "BUS[0]"))'
                + '(segment (start 3.5 3) (end 4.5 3) (width 0.2) (layer "F.Cu") (net "SIG_A")))'
            )
            bus_items = [{"description": "Track [BUS[0]] on F.Cu", "pos": {"x": x, "y": 1.0}} for x in (3.0, 4.0)]
            bus_blockers = _unrouted_blockers(bus_board, {"_raw_drc": {"unconnected_items": [{"items": bus_items}]}})
            tests.append({
                "name": "unrouted_blockers_bus_bracket_net_name",
                "passed": (
                    len(bus_blockers) == 2
                    and all(b["net"] == "BUS[0]" for b in bus_blockers)
                    and all("BUS[0]" not in b["nearest_foreign_nets"] for b in bus_blockers)
                    and all("SIG_A" in b["nearest_foreign_nets"] for b in bus_blockers)
                ),
                "blockers": bus_blockers,
            })

            # Self-test: Stage 1 defers diff pairs -> Stage 1 status DEFERRED, final board recomputed OK after Stage 2!
            mock_krt_no_diff = bin_dir / "mock_krt_no_diff"
            _write_exec(
                mock_krt_no_diff,
                f"""#!{sys.executable}
import shutil, sys
args = sys.argv[1:]
if "--help" in args:
    print("usage: route.py [--output OUT] [--escalation {{off,board,fab}}] [--nets ...]")
    sys.exit(0)
shutil.copy2(args[0], args[args.index("--output") + 1])
sys.exit(0)
""",
            )
            mock_tm_couple = bin_dir / "mock_tm_couple"
            _write_exec(
                mock_tm_couple,
                f"""#!{sys.executable}
import sys
from pathlib import Path
args = sys.argv[1:]
if args and args[0] == "return-paths":
    print("DP_P detour 0.00 mm")
    sys.exit(0)
in_pcb = Path(args[1])
out_pcb = Path(args[args.index("--output") + 1])
txt = in_pcb.read_text(encoding="utf-8")
add = (
    '  (segment (start 10 10) (end 20 10) (width 0.25) (layer "F.Cu") (net 1))\\n'
    '  (segment (start 2 4) (end 14 4) (width 0.2) (layer "F.Cu") (net "DP_P"))\\n'
    '  (segment (start 2 4.4) (end 14 4.4) (width 0.2) (layer "F.Cu") (net "DP_N"))\\n'
)
txt = txt.replace('  (zone ', add + '  (zone ')
out_pcb.write_text(txt, encoding="utf-8")
print("900 expansions")
sys.exit(0)
""",
            )
            t_def = td / "t_deferred"
            t_def.mkdir()
            pcb_def = t_def / "board.kicad_pcb"
            pcb_def.write_text(_mini_pcb(routed=False, filled=False), encoding="utf-8")
            (t_def / "board.kicad_pro").write_text('{"board":{}}', encoding="utf-8")
            os.environ["PCB_KRT_CMD"] = str(mock_krt_no_diff)
            os.environ["PCB_TRACEMAKER_CMD"] = str(mock_tm_couple)
            rc_def, rep_def = run_staged_route(
                pcb_def, critical_nets=[], diff_pairs=[("DP_P", "DP_N")], router="tracemaker", max_passes=1, timeout=60
            )
            s1_def_diag = rep_def.get("stages", {}).get("stage1_critical", {}).get("diff_pair_diagnostics", [])
            final_def_diag = rep_def.get("diff_pair_diagnostics", [])
            tests.append({
                "name": "diff_pair_deferred_stage1_and_final_recomputation",
                "passed": (
                    rc_def == EXIT_PASS
                    and len(s1_def_diag) == 1
                    and s1_def_diag[0]["status"] == "DEFERRED"
                    and len(final_def_diag) == 1
                    and final_def_diag[0]["status"] == "OK"
                    and final_def_diag[0]["coupled_ratio"] > 0.99
                    and not any(f.get("code") in _DIFF_PAIR_WARNING_CODES for f in rep_def.get("findings", []))
                    and isinstance(rep_def.get("summary"), dict)
                    and rep_def["summary"].get("status") == "PASS"
                ),
                "rc": rc_def,
                "s1_status": s1_def_diag[0]["status"] if s1_def_diag else None,
                "final_status": final_def_diag[0]["status"] if final_def_diag else None,
            })

            # Self-test: Nonexistent declared --diff-pairs / --critical-nets & identical P==N rejected with exit 4
            os.environ["PCB_KRT_CMD"] = str(mock_krt_ok)
            os.environ["PCB_TRACEMAKER_CMD"] = str(mock_tm_ok)
            rc_ghost_dp, rep_ghost_dp = run_staged_route(
                pcb1, critical_nets=[], diff_pairs=[("GHOST_P", "GHOST_N")], router="tracemaker", max_passes=1, timeout=60
            )
            rc_ghost_crit, rep_ghost_crit = run_staged_route(
                pcb1, critical_nets=["GHOST_CLK"], diff_pairs=[], router="tracemaker", max_passes=1, timeout=60
            )
            rc_same_dp, _ = run_staged_route(
                pcb1, critical_nets=[], diff_pairs=[("DP_P", "DP_P")], router="tracemaker", max_passes=1, timeout=60
            )
            tests.append({
                "name": "nonexistent_declared_net_and_same_pn_rejected_exit4",
                "passed": (
                    rc_ghost_dp == EXIT_VALIDATION_INCOMPLETE
                    and any(f.get("code") == "DECLARED_NET_NOT_FOUND" for f in rep_ghost_dp.get("findings", []))
                    and rc_ghost_crit == EXIT_VALIDATION_INCOMPLETE
                    and any(f.get("code") == "DECLARED_NET_NOT_FOUND" for f in rep_ghost_crit.get("findings", []))
                    and rc_same_dp == EXIT_VALIDATION_INCOMPLETE
                ),
                "rc_ghost_dp": rc_ghost_dp,
                "rc_ghost_crit": rc_ghost_crit,
                "rc_same_dp": rc_same_dp,
            })

            # Test 2: .kicad_pro tamper -> exit 5 & live board untouched
            t2 = td / "t2"
            t2.mkdir()
            pcb2, pro2 = t2 / "board.kicad_pcb", t2 / "board.kicad_pro"
            pcb2.write_text(_mini_pcb(), encoding="utf-8")
            pro2.write_text('{"board":{"rules":{"min":0.15}}}', encoding="utf-8")
            pcb2_sha, pro2_sha = sha256_file(pcb2), sha256_file(pro2)
            os.environ["PCB_KRT_CMD"] = str(mock_krt_tamper)
            rc2, rep2 = run_staged_route(pcb2, critical_nets=["SIG_A"], diff_pairs=[], router="tracemaker", max_passes=1, timeout=60)
            tests.append({
                "name": "kicad_pro_tamper_exit5_and_untouched",
                "passed": (rc2 == EXIT_UNSOUND_TAMPER and rep2["tamper_detected"] and sha256_file(pcb2) == pcb2_sha and sha256_file(pro2) == pro2_sha),
                "rc": rc2,
            })

            # Test 3: Newly created .kicad_dru -> exit 5 UNSOUND_TAMPER
            t3 = td / "t3"
            t3.mkdir()
            pcb3, pro3 = t3 / "board.kicad_pcb", t3 / "board.kicad_pro"
            pcb3.write_text(_mini_pcb(), encoding="utf-8")
            pro3.write_text('{"board":{}}', encoding="utf-8")
            os.environ["PCB_KRT_CMD"] = str(mock_krt_new_dru)
            rc3, rep3 = run_staged_route(pcb3, critical_nets=["SIG_A"], diff_pairs=[], router="tracemaker", max_passes=1, timeout=60)
            tests.append({
                "name": "unexpected_new_dru_tamper_exit5",
                "passed": (rc3 == EXIT_UNSOUND_TAMPER and rep3["tamper_detected"]),
                "rc": rc3,
            })

            # Test 4: Stage 1 DRC regression (+5 errors) -> strictly rejected!
            t4 = td / "t4"
            t4.mkdir()
            pcb4, pro4 = t4 / "board.kicad_pcb", t4 / "board.kicad_pro"
            pcb4.write_text(_mini_pcb(extra_comment="MOCK_UNCONNECTED=SIG_A:p1,SIG_A:p2"), encoding="utf-8")
            pro4.write_text('{"board":{}}', encoding="utf-8")
            os.environ["PCB_KRT_CMD"] = str(mock_krt_regress)
            os.environ["PCB_TRACEMAKER_CMD"] = str(mock_tm_ok)
            rc4, rep4 = run_staged_route(pcb4, critical_nets=["SIG_A"], diff_pairs=[], router="tracemaker", max_passes=1, timeout=60)
            s1_acc = rep4["stages"]["stage1_critical"].get("accepted")
            tests.append({
                "name": "reject_stage1_drc_error_regression",
                "passed": (s1_acc is False),
                "rc": rc4,
            })

            # Test 5: DRC rc=2 with {} JSON -> MUST fail closed with exit 4 (NEVER 0 PASS!)
            t5 = td / "t5"
            t5.mkdir()
            pcb5, pro5 = t5 / "board.kicad_pcb", t5 / "board.kicad_pro"
            pcb5.write_text(_mini_pcb(extra_comment="MOCK_DRC_RC2"), encoding="utf-8")
            pro5.write_text('{"board":{}}', encoding="utf-8")
            os.environ["PCB_KRT_CMD"] = str(mock_krt_ok)
            rc5, rep5 = run_staged_route(pcb5, critical_nets=[], diff_pairs=[], router="tracemaker", max_passes=1, timeout=60)
            tests.append({
                "name": "drc_rc2_empty_json_fail_closed_exit4",
                "passed": (rc5 == EXIT_VALIDATION_INCOMPLETE),
                "rc": rc5,
            })

            # Test 6: Anti-churn 2-strike cutoff (terminal pairs stall -> stops at pass 2 of 5)
            t6 = td / "t6"
            t6.mkdir()
            pcb6, pro6 = t6 / "board.kicad_pcb", t6 / "board.kicad_pro"
            fixture = _mini_pcb(extra_comment="MOCK_FIRST_PASS_STARVED MOCK_UNCONNECTED=SIG_A:1,GND:2,NET_C:p3")
            fixture = fixture.replace('(at 10 10)', '(at 10 10 90)').replace(
                '    (pad "1"', '    (pad "2" smd rect (at 2 0) (size 1 1) (layers "F.Cu") (net 2 "GND"))\n'
                '    (pad "1"')
            pcb6.write_text(fixture, encoding="utf-8")
            pro6.write_text('{"board":{}}', encoding="utf-8")
            os.environ["PCB_TRACEMAKER_CMD"] = str(mock_tm_stall)
            rc6, rep6 = run_staged_route(pcb6, critical_nets=[], diff_pairs=[], router="tracemaker", max_passes=5, timeout=60, router_args=["-t", "42"])
            bulk6 = rep6["stages"]["stage2_bulk_passes"]
            tests.append({
                "name": "anti_churn_two_strike_terminal_pairs",
                "passed": (rc6 == EXIT_DESIGN_VIOLATION and rep6["two_strike_triggered"] is True and len(bulk6) == 2
                           and rep6["budget_starved"] and bulk6[0]["budget_starved"] and not bulk6[1]["budget_starved"]
                           and all("-t" in p["cmd"] and "--time" not in p["cmd"] for p in bulk6)),
                "rc": rc6,
            })

            blockers = rep6["unrouted_blockers"]
            tests.append({"name": "unrouted_blockers_two_strike_rotated_pad", "passed":
                          blockers == rep6["congestion_report"]["unrouted_blockers"] and len(blockers) == 2 and
                          blockers[0] == {"net": "GND", "ref": "U1", "pin": "2", "x_mm": 10.0, "y_mm": 8.0,
                                          "nearest_foreign_nets": ["SIG_A"], "is_isolated_gnd_pad": True,
                                          "endpoint_kind": "pad"}})

            # UUID witnesses work without an English pad label. Copper on a
            # different layer must not affect ground isolation or neighbor order.
            witness_pcb = td / "witness.kicad_pcb"
            witness_pcb.write_text(fixture.rstrip()[:-1].replace(
                '(pad "2" smd rect', '(pad "2" smd rect (uuid "pad-id")') +
                '(segment (start 10 8) (end 9 8) (layer "F.Cu") (width 0.2) (net "GND"))'
                '(via (at 11 8) (size 0.5) (drill 0.2) (layers "F.Cu" "In1.Cu") (net "DP_P") (uuid "via-id"))'
                '(segment (start 8 8) (end 12 8) (layer "B.Cu") (width 0.2) (net "DP_N")))')
            raw = {"unconnected_items": [{"items": [{"uuid": "pad-id"}, {"uuid": "via-id"}]}]}
            located = _unrouted_blockers(witness_pcb, {"_raw_drc": raw})
            tests.append({"name": "unrouted_blockers_uuid_via_span_and_ground_track", "passed":
                          len(located) == 2 and located[0]["nearest_foreign_nets"] == ["DP_P", "SIG_A"]
                          and not located[0]["is_isolated_gnd_pad"] and located[1]["endpoint_kind"] == "via"
                          and located[1]["net"] == "DP_P" and located[1]["nearest_foreign_nets"] == ["GND", "SIG_A"]})

            # Test 7: 0 expansions -> BUDGET_STARVED exit 4 (NOT false 2-strike!)
            t7 = td / "t7"
            t7.mkdir()
            pcb7, pro7 = t7 / "board.kicad_pcb", t7 / "board.kicad_pro"
            pcb7.write_text(_mini_pcb(), encoding="utf-8")
            pro7.write_text('{"board":{}}', encoding="utf-8")
            os.environ["PCB_TRACEMAKER_CMD"] = str(mock_tm_starved)
            rc7, rep7 = run_staged_route(pcb7, critical_nets=[], diff_pairs=[], router="tracemaker", max_passes=2, timeout=60)
            tests.append({
                "name": "zero_expansions_budget_starved_exit4",
                "passed": (rc7 == EXIT_VALIDATION_INCOMPLETE and rep7["budget_starved"] is True and rep7["two_strike_triggered"] is False),
                "rc": rc7,
            })

            tests.append({"name": "unrouted_blockers_budget_stall", "passed":
                          [(b["ref"], b["pin"]) for b in rep7["unrouted_blockers"]] == [("U1", "1")]})

            # Test 8: Freerouting path with isolated project mirror & explicit -p
            t8 = td / "t8"
            t8.mkdir()
            pcb8, pro8 = t8 / "board.kicad_pcb", t8 / "board.kicad_pro"
            pcb8.write_text(_mini_pcb(), encoding="utf-8")
            pro8.write_text('{"board":{}}', encoding="utf-8")
            os.environ["PCB_TRACEMAKER_CMD"] = str(mock_tm_ok)
            rc8, rep8 = run_staged_route(pcb8, critical_nets=[], diff_pairs=[], router="freerouting", max_passes=1, timeout=60)
            tests.append({
                "name": "freerouting_project_mirror_kce_p_flag",
                "passed": (rc8 == EXIT_PASS and rep8["status"] == "PASS"),
                "rc": rc8,
            })

            # Test 9: Corrupt router output -> live board untouched + exit 4
            t9 = td / "t9"
            t9.mkdir()
            pcb9, pro9 = t9 / "board.kicad_pcb", t9 / "board.kicad_pro"
            pcb9.write_text(_mini_pcb(), encoding="utf-8")
            pro9.write_text('{"board":{}}', encoding="utf-8")
            pcb9_sha = sha256_file(pcb9)
            os.environ["PCB_TRACEMAKER_CMD"] = str(mock_tm_corrupt)
            rc9, rep9 = run_staged_route(pcb9, critical_nets=[], diff_pairs=[], router="tracemaker", max_passes=1, timeout=60)
            tests.append({
                "name": "corrupt_output_atomic_rollback",
                "passed": (rc9 == EXIT_VALIDATION_INCOMPLETE and rep9["rolled_back"] is True and sha256_file(pcb9) == pcb9_sha),
                "rc": rc9,
            })

            # Test 10: Option-injection net name starting with '-' rejected with exit 4
            rc10, _ = run_staged_route(pcb9, critical_nets=["--escalation"], diff_pairs=[], router="tracemaker", max_passes=1, timeout=60)
            tests.append({
                "name": "option_injection_net_rejected_exit4",
                "passed": (rc10 == EXIT_VALIDATION_INCOMPLETE),
                "rc": rc10,
            })

            # Test 11 (v6.0): Equal-count swap track_width(1) -> shorting_items(1) while opens 2->1 MUST be REJECTED!
            sig_dummy = extract_board_signature(pcb1)
            base_swap_raw = {
                "violations": [
                    {
                        "type": "track_width",
                        "severity": "error",
                        "description": "Track width violation",
                        "items": [{"description": "Track [SIG_A] on F.Cu", "pos": {"x": 10.0, "y": 10.0}}],
                    }
                ],
                "unconnected_items": [
                    {"type": "unconnected_items", "items": [{"description": "Pad 1 [SIG_A] of U1"}, {"description": "Pad 2 [SIG_A] of U2"}]},
                    {"type": "unconnected_items", "items": [{"description": "Pad 2 [SIG_A] of U2"}, {"description": "Pad 3 [SIG_A] of U3"}]},
                ],
                "schematic_parity": [],
            }
            cand_swap_raw = {
                "violations": [
                    {
                        "type": "shorting_items",
                        "severity": "error",
                        "description": "Items shorting two nets (nets SIG_A and GND)",
                        "items": [
                            {"description": "Track [SIG_A] on F.Cu", "pos": {"x": 10.0, "y": 10.0}},
                            {"description": "Pad 1 [GND] of U1 on F.Cu", "pos": {"x": 10.0, "y": 10.0}},
                        ],
                    }
                ],
                "unconnected_items": [base_swap_raw["unconnected_items"][0]],
                "schematic_parity": [],
            }
            base_swap_drc = {
                "ok": True,
                "drc_errors": 1,
                "unconnected_count": 2,
                "error_types": {"track_width": 1},
                "truncation": {"possibly_truncated": False, "capped_types": [], "unconnected_possibly_truncated": False},
                "_raw_drc": base_swap_raw,
            }
            cand_swap_drc = {
                "ok": True,
                "drc_errors": 1,
                "unconnected_count": 1,
                "error_types": {"shorting_items": 1},
                "truncation": {"possibly_truncated": False, "capped_types": [], "unconnected_possibly_truncated": False},
                "_raw_drc": cand_swap_raw,
            }
            ok_swap, rej_swap = _accept_candidate(
                cand_swap_drc, base_swap_drc, sig_dummy, sig_dummy, allow_vippo=False, require_strict_improvement=True
            )
            tests.append({
                "name": "reject_track_width_to_shorting_items_swap",
                "passed": (ok_swap is False and any("shorting_items" in r for r in rej_swap)),
                "reject_reasons": rej_swap,
            })

            # Test 12 (v6.0): Saturated 499->499 clearance while opens 2->1 MUST be REJECTED as unproven!
            v_499 = [
                {
                    "type": "clearance",
                    "severity": "error",
                    "description": "Clearance violation",
                    "items": [{"description": f"Pad {i} [N{i}] of U1 on F.Cu", "pos": {"x": float(i), "y": 1.0}}],
                }
                for i in range(499)
            ]
            base_sat_raw = {"violations": v_499, "unconnected_items": base_swap_raw["unconnected_items"], "schematic_parity": []}
            cand_sat_raw = {"violations": list(v_499), "unconnected_items": [base_swap_raw["unconnected_items"][0]], "schematic_parity": []}
            base_sat_drc = {
                "ok": True,
                "drc_errors": 499,
                "unconnected_count": 2,
                "error_types": {"clearance": 499},
                "truncation": {"possibly_truncated": True, "capped_types": ["clearance"], "unconnected_possibly_truncated": False},
                "_raw_drc": base_sat_raw,
            }
            cand_sat_drc = {
                "ok": True,
                "drc_errors": 499,
                "unconnected_count": 1,
                "error_types": {"clearance": 499},
                "truncation": {"possibly_truncated": True, "capped_types": ["clearance"], "unconnected_possibly_truncated": False},
                "_raw_drc": cand_sat_raw,
            }
            ok_sat, rej_sat = _accept_candidate(
                cand_sat_drc, base_sat_drc, sig_dummy, sig_dummy, allow_vippo=False, require_strict_improvement=True
            )
            tests.append({
                "name": "reject_499_clearance_saturation_unproven",
                "passed": (ok_sat is False and any("saturation" in r.lower() or "unproven" in r.lower() for r in rej_sat)),
                "reject_reasons": rej_sat,
            })

            # Test 13 (v6.0): Partial zone fill (1 of 2 copper zones filled) MUST be caught by refill_and_save_zones!
            t13 = td / "t13"
            t13.mkdir()
            pcb13 = t13 / "two_zones.kicad_pcb"
            pcb13.write_text(
                '(kicad_pcb (version 20241229) (generator "pcbnew")\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" power) (31 "B.Cu" signal))\n'
                '  (net 0 "") (net 1 "SIG_A") (net 2 "GND") (net 3 "VDD")\n'
                '  (footprint "Generic:FP" (layer "F.Cu") (at 10 10)\n'
                '    (property "Reference" "U1")\n'
                '    (pad "1" smd rect (at 0 0) (size 1.0 1.0) (layers "F.Cu") (net 1 "SIG_A"))\n'
                '  )\n'
                '  (segment (start 10 10) (end 20 10) (width 0.25) (layer "F.Cu") (net 1))\n'
                '  (zone (net 2) (net_name "GND") (layer "In1.Cu")\n'
                '    (polygon (pts (xy 0 0) (xy 30 0) (xy 30 20) (xy 0 20)))\n'
                '    (filled_polygon (layer "In1.Cu") (pts (xy 0 0) (xy 30 0) (xy 30 20) (xy 0 20)))\n'
                '  )\n'
                '  (zone (net 3) (net_name "VDD") (layer "In2.Cu")\n'
                '    (polygon (pts (xy 0 0) (xy 30 0) (xy 30 20) (xy 0 20)))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            (t13 / "two_zones.kicad_pro").write_text('{"board":{}}', encoding="utf-8")
            os.environ["PCB_TRACEMAKER_CMD"] = str(mock_tm_ok)
            rc13, rep13 = run_staged_route(pcb13, critical_nets=[], diff_pairs=[], router="tracemaker", max_passes=1, timeout=60)
            s3_13 = rep13.get("stages", {}).get("stage3_zone_refill_save", {})
            tests.append({
                "name": "partial_zone_fill_1_of_2_caught_exit4",
                "passed": (
                    rc13 == EXIT_VALIDATION_INCOMPLETE
                    and s3_13.get("ok") is False
                    and s3_13.get("zone_count") == 2
                    and s3_13.get("filled_zones") == 1
                    and len(s3_13.get("unfilled_zones") or []) == 1
                ),
                "rc": rc13,
            })

            # Test 14 (v6.0): Saturated unconnected_items (>= 499) MUST NOT falsely trigger 2-strike anti-churn!
            mock_kicad_unc499 = bin_dir / "mock_kicad_unc499"
            _write_exec(
                mock_kicad_unc499,
                f"""#!{sys.executable}
import json, sys
from pathlib import Path
args = sys.argv[1:]
if "--help" in args:
    print("Usage: pcb drc [--refill-zones] [--save-board] [--output FILE] INPUT")
    sys.exit(0)
out = Path(args[args.index("--output") + 1])
pcb_p = Path(args[-1])
pcb = pcb_p.read_text(encoding="utf-8")
if "--save-board" in args and "(filled_polygon" not in pcb:
    pcb = pcb.replace(
        "(polygon (pts (xy 0 0) (xy 30 0) (xy 30 20) (xy 0 20)))",
        "(polygon (pts (xy 0 0) (xy 30 0) (xy 30 20) (xy 0 20)))\\n    (filled_polygon (layer \\"In1.Cu\\") (pts (xy 0 0) (xy 30 0) (xy 30 20) (xy 0 20)))"
    )
    pcb_p.write_text(pcb, encoding="utf-8")
items = [
    {{"type": "unconnected_items", "items": [{{"uuid": f"u_{{i}}", "description": f"Pad {{i}} [NET_{{i}}] of U1"}}]}}
    for i in range(499)
]
out.write_text(json.dumps({{"violations": [], "unconnected_items": items, "schematic_parity": []}}), encoding="utf-8")
sys.exit(0)
""",
            )
            t14 = td / "t14"
            t14.mkdir()
            pcb14 = t14 / "sat_unc.kicad_pcb"
            pcb14.write_text(_mini_pcb(), encoding="utf-8")
            (t14 / "sat_unc.kicad_pro").write_text('{"board":{}}', encoding="utf-8")
            os.environ["PCB_KICAD_CLI"] = str(mock_kicad_unc499)
            os.environ["PCB_TRACEMAKER_CMD"] = str(mock_tm_stall)
            original_bytes = pcb14.read_bytes()
            rc14, rep14 = run_staged_route(pcb14, critical_nets=[], diff_pairs=[], router="tracemaker", max_passes=3, timeout=60)
            passes14 = rep14.get("stages", {}).get("stage2_bulk_passes") or []
            tests.append({
                "name": "saturated_unconnected_499_suppresses_two_strike",
                "passed": (
                    rc14 == EXIT_VALIDATION_INCOMPLETE
                    and rep14.get("rolled_back") is True
                    and pcb14.read_bytes() == original_bytes
                    and rep14["stages"]["stage4_audit"]["drc_diff_vs_baseline"]["no_new_violations"] == "unknown"
                    and rep14.get("two_strike_triggered") is False
                    and len(passes14) == 3
                    and all(p.get("two_strike_suppressed_due_to_saturation") is True for p in passes14)
                ),
                "rc": rc14,
            })

            # Test 15 (v6.2): Unified --emc-spec diff-pair diagnostics (same target_gap_mm & min_coupling as emc_si_gate.py)
            dp_gap_pcb = td / "dp_emc_spec.kicad_pcb"
            dp_gap_pcb.write_text(
                _mini_pcb().rstrip()[:-1]
                + '(segment (start 0 4) (end 10 4) (width 0.2) (layer "F.Cu") (net "DP_P"))'
                + '(segment (start 0 4.55) (end 10 4.55) (width 0.2) (layer "F.Cu") (net "DP_N")))',
                encoding="utf-8",
            )
            # Edge gap = 0.55 - 0.20 = 0.35 mm: passes default (max_gap=0.50 -> coupling 1.0),
            # fails with emc_spec target_gap_mm=0.15 (max_gap=0.225 -> coupling 0.0 < 0.60)!
            dp_emc_path = td / "emc_dp.json"
            dp_emc_path.write_text(
                json.dumps({"diff_pairs": [{"p": "DP_P", "n": "DP_N", "target_gap_mm": 0.15, "min_coupling": 0.60}]}),
                encoding="utf-8",
            )
            pcfg, def_mc, sp_pairs, p_err = _load_emc_spec_diff_pair_config(dp_emc_path)
            dp_bm = parse_board(dp_gap_pcb)
            diag_default = _diff_pair_diagnostics(dp_bm, {}, sp_pairs)[0]
            diag_unified = _diff_pair_diagnostics(
                dp_bm, {}, sp_pairs, pair_configs=pcfg, default_min_coupling=def_mc
            )[0]
            tests.append({
                "name": "unified_emc_spec_diff_pair_diagnostics_v62",
                "passed": (
                    p_err is None
                    and diag_default["status"] == "OK"
                    and diag_default["coupled_ratio"] > 0.99
                    and diag_unified["status"] == "DIFF_PAIR_LOW_COUPLING_POST_STAGE1"
                    and diag_unified["coupled_ratio"] == 0.0
                    and diag_unified.get("target_gap_mm") == 0.15
                    and diag_unified.get("min_coupling") == 0.60
                ),
            })

            # Test 16 (v6.2): Zone [GND] anchor @ (0.32, 0.32) expands to actual isolated pad C5.2 + stderr formatter
            gnd_iso_pcb = td / "gnd_zone_iso.kicad_pcb"
            gnd_iso_pcb.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (31 "B.Cu" signal))\n'
                '  (net 0 "") (net 1 "GND") (net 2 "SIG_A")\n'
                '  (zone (net 1) (net_name "GND") (layer "In1.Cu")\n'
                '    (polygon (pts (xy 0 0) (xy 30 0) (xy 30 20) (xy 0 20)))\n'
                '    (filled_polygon (layer "In1.Cu") (pts (xy 0 0) (xy 30 0) (xy 30 20) (xy 0 20)))\n'
                '  )\n'
                '  (footprint "C:0402" (layer "F.Cu") (at 18.5 12.0)\n'
                '    (property "Reference" "C5")\n'
                '    (pad "1" smd rect (at -0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 2 "SIG_A"))\n'
                '    (pad "2" smd rect (at 0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "GND"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            zone_drc = {
                "_raw_drc": {
                    "unconnected_items": [
                        {
                            "items": [
                                {"description": "Zone [GND] on In1.Cu", "pos": {"x": 0.32, "y": 0.32}},
                            ]
                        }
                    ]
                }
            }
            zone_blockers = _unrouted_blockers(gnd_iso_pcb, zone_drc)
            stderr_summary = _format_unrouted_blockers_stderr(zone_blockers, limit=10)
            tests.append({
                "name": "zone_anchor_expands_to_isolated_gnd_pad_v62",
                "passed": (
                    len(zone_blockers) == 1
                    and zone_blockers[0]["ref"] == "C5"
                    and zone_blockers[0]["pin"] == "2"
                    and zone_blockers[0]["is_isolated_gnd_pad"] is True
                    and "C5.2" in stderr_summary
                    and "[isolated_gnd]" in stderr_summary
                ),
                "blockers": zone_blockers,
            })

            # ---- v7.0.0 Algorithm & Orchestrator Self-Tests ----
            os.environ["PCB_KICAD_CLI"] = str(mock_kicad)
            os.environ["PCB_KRT_CMD"] = str(mock_krt_ok)
            os.environ["PCB_TRACEMAKER_CMD"] = str(mock_tm_ok)

            # Test 17 (v7.0): Single-instance flock conflict -> exit 4 ROUTE_ALREADY_RUNNING
            t17 = td / "t17_lock"
            t17.mkdir()
            pcb17 = t17 / "board.kicad_pcb"
            pcb17.write_text(_mini_pcb(routed=True, filled=True), encoding="utf-8")
            (t17 / "board.kicad_pro").write_text('{"board":{}}', encoding="utf-8")
            lock_f17 = (t17 / ".pcb-route.lock").open("a+", encoding="utf-8")
            try:
                fcntl.flock(lock_f17.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                rc17, rep17 = run_staged_route(
                    pcb17, critical_nets=[], diff_pairs=[], router="tracemaker", max_passes=1, timeout=30
                )
            finally:
                fcntl.flock(lock_f17.fileno(), fcntl.LOCK_UN)
                lock_f17.close()
            tests.append({
                "name": "v70_flock_lock_conflict_exit4_route_already_running",
                "passed": (
                    rc17 == EXIT_VALIDATION_INCOMPLETE
                    and rep17.get("status") == "ROUTE_ALREADY_RUNNING"
                    and any(f.get("code") == "ROUTE_ALREADY_RUNNING" for f in (rep17.get("findings") or []))
                ),
                "rc": rc17,
                "status": rep17.get("status"),
            })

            # Test 18 (v7.0): `--layers auto` passes `--no-tracks-on In1.Cu` AND hard-rejects forbidden-layer tracks (`FORBIDDEN_LAYER_TRACKS`)
            mock_tm_forbidden = bin_dir / "mock_tm_forbidden"
            _write_exec(
                mock_tm_forbidden,
                f"""#!{sys.executable}
import sys
from pathlib import Path
args = sys.argv[1:]
if args and args[0] == "return-paths":
    sys.exit(0)
assert "--no-tracks-on" in args and "In1.Cu" in args, f"Expected --no-tracks-on In1.Cu: {{args}}"
in_pcb = Path(args[1])
out_pcb = Path(args[args.index("--output") + 1])
txt = in_pcb.read_text(encoding="utf-8")
# Deliberately violate layer policy by routing on forbidden In1.Cu!
txt = txt.replace('  (zone ', '  (segment (start 10 10) (end 20 10) (width 0.25) (layer "In1.Cu") (net 1))\\n  (zone ')
out_pcb.write_text(txt, encoding="utf-8")
print("800 expansions")
sys.exit(0)
""",
            )
            t18 = td / "t18_layers"
            t18.mkdir()
            pcb18 = t18 / "board.kicad_pcb"
            pcb18.write_text(_mini_pcb(routed=False, filled=False), encoding="utf-8")
            (t18 / "board.kicad_pro").write_text('{"board":{}}', encoding="utf-8")
            os.environ["PCB_TRACEMAKER_CMD"] = str(mock_tm_forbidden)
            rc18, rep18 = run_staged_route(
                pcb18, critical_nets=[], diff_pairs=[], router="tracemaker", max_passes=1, timeout=30, layers="auto"
            )
            pass18 = (rep18.get("stages", {}).get("stage2_bulk_passes") or [{}])[0]
            tests.append({
                "name": "v70_layers_auto_no_tracks_on_and_forbidden_layer_reject",
                "passed": (
                    rep18.get("layer_policy", {}).get("excluded_layers") == ["In1.Cu"]
                    and "--no-tracks-on" in (pass18.get("cmd") or [])
                    and pass18.get("accepted") is False
                    and any("FORBIDDEN_LAYER_TRACKS" in r for r in (pass18.get("reject_reasons") or []))
                ),
                "rc": rc18,
                "reject_reasons": pass18.get("reject_reasons"),
            })

            # Test 19 (v7.0): Stagnation timeout kills stalled backend & escalates across 3-tier ladder (tracemaker -> krt -> freerouting)!
            mock_tm_hang = bin_dir / "mock_tm_hang"
            _write_exec(
                mock_tm_hang,
                f"""#!{sys.executable}
import sys, time
args = sys.argv[1:]
if args and args[0] == "return-paths":
    sys.exit(0)
print("unrouted=5", flush=True)
time.sleep(10.0)
sys.exit(0)
""",
            )
            mock_krt_noop = bin_dir / "mock_krt_noop"
            _write_exec(
                mock_krt_noop,
                f"""#!{sys.executable}
import shutil, sys
args = sys.argv[1:]
if "--help" in args:
    print("usage: route.py [--output OUT] [--escalation {{off,board,fab}}] [--layers ...]")
    sys.exit(0)
assert "--layers" in args, f"Expected --layers passed to KRT: {{args}}"
shutil.copy2(args[0], args[args.index("--output") + 1])
sys.exit(0)
""",
            )
            t19 = td / "t19_stagnation"
            t19.mkdir()
            pcb19 = t19 / "board.kicad_pcb"
            pcb19.write_text(_mini_pcb(routed=False, filled=False), encoding="utf-8")
            (t19 / "board.kicad_pro").write_text('{"board":{}}', encoding="utf-8")
            os.environ["PCB_TRACEMAKER_CMD"] = str(mock_tm_hang)
            os.environ["PCB_KRT_CMD"] = str(mock_krt_noop)
            rc19, rep19 = run_staged_route(
                pcb19,
                critical_nets=[],
                diff_pairs=[],
                router="auto",
                max_passes=3,
                timeout=30,
                stagnation_timeout_s=0.6,
            )
            passes19 = rep19.get("stages", {}).get("stage2_bulk_passes") or []
            tests.append({
                "name": "v70_stagnation_timeout_escalates_to_freerouting",
                "passed": (
                    rc19 == EXIT_PASS
                    and len(passes19) == 3
                    and passes19[0].get("router") == "tracemaker"
                    and passes19[0].get("stagnated") is True
                    and passes19[0].get("escalated_to") == "krt"
                    and passes19[1].get("router") == "krt"
                    and passes19[1].get("escalated_to") == "freerouting"
                    and passes19[2].get("router") == "freerouting"
                    and passes19[2].get("accepted") is True
                ),
                "rc": rc19,
                "routers": [p.get("router") for p in passes19],
            })
            os.environ["PCB_KRT_CMD"] = str(mock_krt_ok)
            os.environ["PCB_TRACEMAKER_CMD"] = str(mock_tm_ok)

            # Test 20 (v7.0): Stage 1.5 coupled diff-pair 3-pad chain + trombone skew + auto-lock + lock_ledger!
            t20 = td / "t20_diff"
            t20.mkdir()
            pcb20 = t20 / "diff_chain.kicad_pcb"
            pcb20.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (31 "B.Cu" signal))\n'
                '  (gr_rect (start 0 0) (end 48 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (net 0 "") (net 1 "DP_P") (net 2 "DP_N") (net 3 "GND")\n'
                '  (footprint "Conn:J" (layer "F.Cu") (at 6 12)\n'
                '    (property "Reference" "J1")\n'
                '    (pad "1" smd rect (at 0 0.35) (size 0.35 0.30) (layers "F.Cu") (net 1 "DP_P"))\n'
                '    (pad "2" smd rect (at 0 -0.35) (size 0.35 0.30) (layers "F.Cu") (net 2 "DP_N"))\n'
                '  )\n'
                '  (footprint "Prot:TVS" (layer "F.Cu") (at 18 12)\n'
                '    (property "Reference" "D1")\n'
                '    (pad "1" smd rect (at 0 0.35) (size 0.35 0.30) (layers "F.Cu") (net 1 "DP_P"))\n'
                '    (pad "2" smd rect (at 0 -0.35) (size 0.35 0.30) (layers "F.Cu") (net 2 "DP_N"))\n'
                '  )\n'
                '  (footprint "Pkg:IC" (layer "F.Cu") (at 36 12)\n'
                '    (property "Reference" "U1")\n'
                '    (pad "1" smd rect (at 1.2 0.35) (size 0.35 0.30) (layers "F.Cu") (net 1 "DP_P"))\n'
                '    (pad "2" smd rect (at 0.0 -0.35) (size 0.35 0.30) (layers "F.Cu") (net 2 "DP_N"))\n'
                '  )\n'
                '  (zone (net 3) (net_name "GND") (layer "In1.Cu")\n'
                '    (polygon (pts (xy 0 0) (xy 30 0) (xy 30 20) (xy 0 20)))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            (t20 / "diff_chain.kicad_pro").write_text('{"board":{}}', encoding="utf-8")
            os.environ["PCB_KRT_CMD"] = str(mock_krt_no_diff)
            rc20, rep20 = run_staged_route(
                pcb20,
                critical_nets=[],
                diff_pairs=[("DP_P", "DP_N")],
                emc_spec={"diff_pairs": [{"p": "DP_P", "n": "DP_N", "target_gap_mm": 0.15, "min_coupling": 0.70, "max_skew_mm": 0.25}]},
                router="tracemaker",
                max_passes=1,
                timeout=30,
            )
            s15_20 = (rep20.get("stages", {}).get("stage1_5_coupled_diff_pairs") or [{}])[0]
            tests.append({
                "name": "v70_stage15_coupled_diff_chain_trombone_and_autolock",
                "passed": (
                    rc20 == EXIT_PASS
                    and s15_20.get("accepted") is True
                    and s15_20.get("locked") is True
                    and s15_20.get("trombone_bumps", 0) >= 1
                    and s15_20.get("skew_mm", 9.9) <= 0.25
                    and len(rep20.get("lock_ledger") or []) == 1
                    and "(locked yes)" in pcb20.read_text(encoding="utf-8")
                ),
                "rc": rc20,
                "stage1_5": {k: s15_20.get(k) for k in ("coupled_ratio", "skew_before_mm", "skew_mm", "trombone_bumps", "locked")},
            })

            # Test 21 (v7.0): `--fanout-only` staggered dogbone fanout (0.5mm QFN) via mirror & atomic promote
            t21 = td / "t21_fanout"
            t21.mkdir()
            pcb21 = t21 / "qfn.kicad_pcb"
            qfn_pads21 = ['    (pad "17" smd rect (at 0 0) (size 2.0 2.0) (layers "F.Cu") (net 1 "GND"))']
            net_d21 = ['  (net 0 "")', '  (net 1 "GND")']
            nid21, pnum21 = 2, 1
            for k in range(4):
                off = -0.75 + k * 0.50
                for px, py, sx, sy in ((off, -2.0, 0.25, 0.65), (off, 2.0, 0.25, 0.65), (-2.0, off, 0.65, 0.25), (2.0, off, 0.65, 0.25)):
                    net_d21.append(f'  (net {nid21} "IO_{pnum21}")')
                    qfn_pads21.append(
                        f'    (pad "{pnum21}" smd rect (at {px:.2f} {py:.2f}) (size {sx:.2f} {sy:.2f}) (layers "F.Cu") (net {nid21} "IO_{pnum21}"))'
                    )
                    nid21 += 1
                    pnum21 += 1
            pcb21.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (31 "B.Cu" signal))\n'
                '  (gr_rect (start 0 0) (end 40 40) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                + "\n".join(net_d21) + "\n"
                '  (footprint "Pkg:QFN16" (layer "F.Cu") (at 20 20)\n'
                '    (property "Reference" "U1")\n'
                + "\n".join(qfn_pads21) + "\n"
                '  )\n'
                '  (zone (net 1) (net_name "GND") (layer "In1.Cu")\n'
                '    (polygon (pts (xy 0 0) (xy 30 0) (xy 30 20) (xy 0 20)))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            (t21 / "qfn.kicad_pro").write_text(
                json.dumps({"board": {"design_settings": {"rules": {"min_clearance": 0.19, "min_track_width": 0.19, "min_via_diameter": 0.50, "min_through_hole_diameter": 0.25}}}}),
                encoding="utf-8",
            )
            rc21, rep21 = run_staged_route(
                pcb21, critical_nets=[], diff_pairs=[], fanout_refs=["U1"], fanout_only=True, timeout=30
            )
            fo21 = rep21.get("stages", {}).get("stage0_5_staggered_fanout", {})
            tests.append({
                "name": "v70_fanout_only_qfn_2oz_staggered_dogbone",
                "passed": (
                    rc21 == EXIT_PASS
                    and fo21.get("accepted") is True
                    and fo21.get("total_pads_fanned_out") == 16
                    and fo21.get("total_vias_added") == 16
                    and "(via " in pcb21.read_text(encoding="utf-8")
                ),
                "rc": rc21,
            })

            # Test 22 (v7.0): `--clean-only` pure-MIT redundant copper cleaner preserves power loops & cleans signal cycle/stub/dead via
            t22 = td / "t22_clean"
            t22.mkdir()
            pcb22 = t22 / "clean.kicad_pcb"
            pcb22.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
                '  (net 0 "") (net 1 "SIG_LOOP") (net 2 "VDD_5V")\n'
                '  (footprint "R:1" (layer "F.Cu") (at 10 10)\n'
                '    (property "Reference" "R1")\n'
                '    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 1 "SIG_LOOP"))\n'
                '    (pad "2" smd rect (at 0 6) (size 0.8 0.8) (layers "F.Cu") (net 2 "VDD_5V"))\n'
                '  )\n'
                '  (footprint "R:2" (layer "F.Cu") (at 20 10)\n'
                '    (property "Reference" "R2")\n'
                '    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 1 "SIG_LOOP"))\n'
                '    (pad "2" smd rect (at 0 6) (size 0.8 0.8) (layers "F.Cu") (net 2 "VDD_5V"))\n'
                '  )\n'
                '  (segment (start 10 10) (end 15 10) (width 0.2) (layer "F.Cu") (net 1))\n'
                '  (segment (start 15 10) (end 20 10) (width 0.2) (layer "F.Cu") (net 1))\n'
                '  (segment (start 10 10) (end 10 5) (width 0.2) (layer "F.Cu") (net 1))\n'
                '  (segment (start 10 5) (end 20 5) (width 0.2) (layer "F.Cu") (net 1))\n'
                '  (segment (start 20 5) (end 20 10) (width 0.2) (layer "F.Cu") (net 1))\n'
                '  (segment (start 20 10) (end 24 10) (width 0.2) (layer "F.Cu") (net 1))\n'
                '  (via (at 24 10) (size 0.5) (drill 0.25) (layers "F.Cu" "B.Cu") (net 1))\n'
                '  (segment (start 10 16) (end 20 16) (width 0.5) (layer "F.Cu") (net 2))\n'
                '  (segment (start 10 16) (end 10 20) (width 0.5) (layer "F.Cu") (net 2))\n'
                '  (segment (start 10 20) (end 20 20) (width 0.5) (layer "F.Cu") (net 2))\n'
                '  (segment (start 20 20) (end 20 16) (width 0.5) (layer "F.Cu") (net 2))\n'
                ')\n',
                encoding="utf-8",
            )
            (t22 / "clean.kicad_pro").write_text('{"board":{}}', encoding="utf-8")
            rc22, rep22 = run_staged_route(pcb22, critical_nets=[], diff_pairs=[], clean_only=True, timeout=30)
            cl22 = rep22.get("stages", {}).get("stage2_5_clean_redundant_copper", {})
            tests.append({
                "name": "v70_clean_only_mit_graph_cleaner_preserves_power",
                "passed": (
                    rc22 == EXIT_PASS
                    and cl22.get("accepted") is True
                    and cl22.get("collinear_merges") == 1
                    and cl22.get("dangling_stubs_removed") == 1
                    and cl22.get("dead_vias_removed") == 1
                    and cl22.get("redundant_cycle_segments_removed") == 3
                    and cl22.get("segments_after") == 5
                ),
                "rc": rc22,
            })

            # Test 23 (v7.0): `--stitch-only` polylabel GND island stitcher respecting galvanic isolation moat
            t23 = td / "t23_stitch"
            t23.mkdir()
            pcb23 = t23 / "islands.kicad_pcb"
            pcb23.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (31 "B.Cu" signal))\n'
                '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (net 0 "") (net 1 "GND")\n'
                '  (zone (net 1) (net_name "GND") (layer "In1.Cu")\n'
                '    (polygon (pts (xy 1 1) (xy 39 1) (xy 39 29) (xy 1 29)))\n'
                '    (filled_polygon (layer "In1.Cu") (pts (xy 1 1) (xy 39 1) (xy 39 29) (xy 1 29)))\n'
                '  )\n'
                '  (zone (net 1) (net_name "GND") (layer "F.Cu")\n'
                '    (polygon (pts (xy 5 5) (xy 13 5) (xy 13 13) (xy 5 13)))\n'
                '    (filled_polygon (layer "F.Cu") (pts (xy 5 5) (xy 13 5) (xy 13 13) (xy 5 13)))\n'
                '  )\n'
                '  (zone (net 1) (net_name "GND") (layer "F.Cu")\n'
                '    (polygon (pts (xy 25 5) (xy 33 5) (xy 33 13) (xy 25 13)))\n'
                '    (filled_polygon (layer "F.Cu") (pts (xy 25 5) (xy 33 5) (xy 33 13) (xy 25 13)))\n'
                '  )\n'
                '  (zone (net 0) (net_name "") (layers "*.Cu")\n'
                '    (keepout (tracks not_allowed) (vias not_allowed) (pads allowed) (copperpour not_allowed) (footprints allowed))\n'
                '    (polygon (pts (xy 24 4) (xy 34 4) (xy 34 14) (xy 24 14)))\n'
                '  )\n'
                '  (footprint "C:1" (layer "F.Cu") (at 9 9)\n'
                '    (property "Reference" "C1")\n'
                '    (pad "1" smd rect (at 0 0) (size 1.0 1.0) (layers "F.Cu") (net 1 "GND"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            (t23 / "islands.kicad_pro").write_text('{"board":{}}', encoding="utf-8")
            rc23, rep23 = run_staged_route(
                pcb23, critical_nets=[], diff_pairs=[], stitch_only=True, stitch_nets=["GND"], timeout=30
            )
            st23 = rep23.get("stages", {}).get("stage3_5_stitch_islands", {})
            tests.append({
                "name": "v70_stitch_only_polylabel_gnd_island_respects_moat",
                "passed": (
                    rc23 == EXIT_PASS
                    and st23.get("accepted") is True
                    and st23.get("islands_stitched") == 1
                    and st23.get("islands_unbridgeable") == 1
                    and st23.get("islands_merged_confirmed") == 1
                    and st23.get("vias_added", 0) >= 1
                ),
                "rc": rc23,
            })

            # Test 24 (v7.0): `--via-bank-net` parallel off-pad via-bank reinforcer through mirror + DRC + promote
            t24 = td / "t24_viabank"
            t24.mkdir()
            pcb24 = t24 / "viabank.kicad_pcb"
            pcb24.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
                '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (net 0 "") (net 1 "VBUS_20V")\n'
                '  (zone (net 1) (net_name "VBUS_20V") (layer "F.Cu")\n'
                '    (polygon (pts (xy 5 5) (xy 20 5) (xy 20 20) (xy 5 20)))\n'
                '    (filled_polygon (layer "F.Cu") (pts (xy 5 5) (xy 20 5) (xy 20 20) (xy 5 20)))\n'
                '  )\n'
                '  (zone (net 1) (net_name "VBUS_20V") (layer "B.Cu")\n'
                '    (polygon (pts (xy 5 5) (xy 20 5) (xy 20 20) (xy 5 20)))\n'
                '    (filled_polygon (layer "B.Cu") (pts (xy 5 5) (xy 20 5) (xy 20 20) (xy 5 20)))\n'
                '  )\n'
                '  (footprint "FET:Q1" (layer "F.Cu") (at 12 12)\n'
                '    (property "Reference" "Q1")\n'
                '    (pad "1" smd rect (at 0 0) (size 2.0 2.0) (layers "F.Cu") (net 1 "VBUS_20V"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            (t24 / "viabank.kicad_pro").write_text('{"board":{}}', encoding="utf-8")
            rc24, rep24 = run_staged_route(
                pcb24,
                critical_nets=[],
                diff_pairs=[],
                via_bank_net="VBUS_20V",
                via_bank_target_a=3.0,
                via_bank_near=(12.0, 12.0),
                via_bank_max_a=1.0,
                timeout=30,
            )
            vb24 = rep24.get("via_bank") or {}
            tests.append({
                "name": "v70_via_bank_parallel_offpad_reinforcer",
                "passed": (
                    rc24 == EXIT_PASS
                    and vb24.get("net") == "VBUS_20V"
                    and vb24.get("vias_added") == 4
                    and (vb24.get("estimated_max_via_a") or 9.9) <= 0.85
                    and pcb24.read_text(encoding="utf-8").count("(via ") == 4
                ),
                "rc": rc24,
                "via_bank": vb24,
            })

            # Test 25 (Phase 7B): Persistent flock file + honest exit 3 on unmet via-bank + exit 4 on missing --via-bank-net + VIPPO A->B move reject + non-empty net_count
            t25 = td / "t25_p7b"
            t25.mkdir()
            pcb25 = t25 / "vb_impossible.kicad_pcb"
            # Tiny 1.0x1.0 overlap cannot hold 20A @ 1A/via -> must return exit 3 and leave live board untouched!
            pcb25_txt = (
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
                '  (gr_rect (start 0 0) (end 10 10) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (net 0 "") (net 1 "VBUS_TIGHT")\n'
                '  (zone (net 1) (net_name "VBUS_TIGHT") (layer "F.Cu")\n'
                '    (polygon (pts (xy 4 4) (xy 6 4) (xy 6 6) (xy 4 6)))\n'
                '    (filled_polygon (layer "F.Cu") (pts (xy 4 4) (xy 6 4) (xy 6 6) (xy 4 6)))\n'
                '  )\n'
                '  (zone (net 1) (net_name "VBUS_TIGHT") (layer "B.Cu")\n'
                '    (polygon (pts (xy 4 4) (xy 6 4) (xy 6 6) (xy 4 6)))\n'
                '    (filled_polygon (layer "B.Cu") (pts (xy 4 4) (xy 6 4) (xy 6 6) (xy 4 6)))\n'
                '  )\n'
                '  (footprint "Q:1" (layer "F.Cu") (at 5 5)\n'
                '    (property "Reference" "Q1")\n'
                '    (pad "1" smd rect (at 0 0) (size 1.8 1.8) (layers "F.Cu") (net 1 "VBUS_TIGHT"))\n'
                '  )\n'
                ')\n'
            )
            pcb25.write_text(pcb25_txt, encoding="utf-8")
            (t25 / "vb_impossible.kicad_pro").write_text('{"board":{}}', encoding="utf-8")
            sha25_before = sha256_file(pcb25)
            rc25_miss, _ = run_staged_route(pcb25, critical_nets=[], diff_pairs=[], via_bank_only=True, timeout=30)
            rc25_fail, rep25_fail = run_staged_route(
                pcb25,
                critical_nets=[],
                diff_pairs=[],
                via_bank_only=True,
                via_bank_net="VBUS_TIGHT",
                via_bank_target_a=200.0,
                via_bank_max_a=1.0,
                timeout=30,
            )
            lock25_persisted = (t25 / ".pcb-route.lock").exists()
            sig25 = extract_board_signature(pcb25)
            # VIPPO pad A -> pad B move check
            p25_a = t25 / "va.kicad_pcb"
            p25_b = t25 / "vb.kicad_pcb"
            base25_ab = (
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
                '  (net 0 "") (net 1 "N1")\n'
                '  (footprint "R:1" (layer "F.Cu") (at 10 10) (property "Reference" "R1") (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "N1")))\n'
                '  (footprint "R:2" (layer "F.Cu") (at 20 10) (property "Reference" "R2") (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "N1")))\n'
            )
            p25_a.write_text(base25_ab + '  (via (at 10 10) (size 0.5) (drill 0.25) (layers "F.Cu" "B.Cu") (net 1))\n)\n', encoding="utf-8")
            p25_b.write_text(base25_ab + '  (via (at 20 10) (size 0.5) (drill 0.25) (layers "F.Cu" "B.Cu") (net 1))\n)\n', encoding="utf-8")
            sig25_a = extract_board_signature(p25_a)
            sig25_b = extract_board_signature(p25_b)
            dummy_clean_drc = {
                "ok": True, "drc_errors": 0, "unconnected_count": 0,
                "violation_fingerprints": [], "truncation": {"possibly_truncated": False, "capped_types": []},
            }
            ok25_move, rej25_move = _accept_candidate(
                dummy_clean_drc, dummy_clean_drc, sig25_a, sig25_b,
                allow_vippo=False, require_strict_improvement=False,
            )
            tests.append({
                "name": "p7b_audit_regressions_lock_persist_viabank_fail_vippo_move_netcount",
                "passed": (
                    rc25_miss == EXIT_VALIDATION_INCOMPLETE
                    and rc25_fail == EXIT_DESIGN_VIOLATION
                    and rep25_fail.get("rolled_back") is True
                    and sha256_file(pcb25) == sha25_before
                    and lock25_persisted
                    and sig25.get("net_count") == 1
                    and ok25_move is False
                    and any("VIPPO_INCREASE" in r for r in rej25_move)
                ),
                "rc_miss": rc25_miss,
                "rc_fail": rc25_fail,
                "lock_persisted": lock25_persisted,
                "net_count": sig25.get("net_count"),
                "vippo_move_rejected": not ok25_move,
            })

            # Test 26 (rc2): Pre-silk warning saturation accept + alternating heartbeat stagnation kill +
            # partial-progress >20% opens escalation (with max_passes=2 decoupled to 3) + VIPPO auto-repair!
            silk_w_199 = [
                {"type": "silk_over_copper", "severity": "warning", "description": "Silk over copper", "items": []}
                for _ in range(199)
            ]
            base_silk_drc = {
                "ok": True,
                "drc_errors": 0,
                "unconnected_count": 2,
                "error_types": {},
                "truncation": {"possibly_truncated": True, "blocking_possibly_truncated": False, "capped_types": ["silk_over_copper"], "blocking_capped_types": [], "unconnected_possibly_truncated": False},
                "_raw_drc": {
                    "violations": silk_w_199,
                    "unconnected_items": [
                        {"type": "unconnected_items", "items": [{"description": "Pad 1 [SIG_A] of U1"}]},
                        {"type": "unconnected_items", "items": [{"description": "Pad 2 [SIG_A] of U2"}]},
                    ],
                    "schematic_parity": [],
                },
            }
            cand_silk_drc = {
                "ok": True,
                "drc_errors": 0,
                "unconnected_count": 1,
                "error_types": {},
                "truncation": {"possibly_truncated": True, "blocking_possibly_truncated": False, "capped_types": ["silk_over_copper"], "blocking_capped_types": [], "unconnected_possibly_truncated": False},
                "_raw_drc": {
                    "violations": silk_w_199,
                    "unconnected_items": [
                        {"type": "unconnected_items", "items": [{"description": "Pad 1 [SIG_A] of U1"}]},
                    ],
                    "schematic_parity": [],
                },
            }
            ok26_silk, rej26_silk = _accept_candidate(
                cand_silk_drc, base_silk_drc, sig_dummy, sig_dummy, allow_vippo=False, require_strict_improvement=True
            )

            # Alternating heartbeat/timestamp + 0 expansions script MUST trigger stagnated=True!
            mock_heartbeat_spin = bin_dir / "mock_heartbeat_spin"
            _write_exec(
                mock_heartbeat_spin,
                f"""#!{sys.executable}
import sys, time
i = 0
while True:
    i += 1
    if i % 2 == 0:
        print(f"[00:{{i:02d}}] searches: 0 ok (0 expansions) elapsed {{i * 0.1:.1f}}s", flush=True)
    else:
        print(f"heartbeat tick {{i * 0.1:.1f}}s waiting...", flush=True)
    time.sleep(0.08)
""",
            )
            rc26_hb, _, _, to26_hb, stag26_hb = run_subprocess_with_stagnation(
                [str(mock_heartbeat_spin)],
                timeout=5,
                stagnation_timeout_s=0.5,
            )

            # Zone fill strip verification
            z_stripped, z_strip_cnt = _strip_zone_filled_polygons(pcb24.read_text(encoding="utf-8"))
            z_strip_ok = (z_strip_cnt == 2) and ("(filled_polygon" not in z_stripped) and (z_stripped.count("(") == z_stripped.count(")"))

            # Partial progress (>20% opens remaining) under --router auto --max-passes 2 still escalates all 3 tiers + VIPPO auto-repair!
            mock_tm_partial = bin_dir / "mock_tm_partial"
            _write_exec(
                mock_tm_partial,
                f"""#!{sys.executable}
import re, sys
from pathlib import Path
args = sys.argv[1:]
if args and args[0] == "return-paths":
    sys.exit(0)
if "--help" in args:
    print("Usage: tracemaker route [--soft-zones] [--keep-vias-off-pads] board")
    sys.exit(0)
in_pcb = Path(args[1])
out_pcb = Path(args[args.index("--output") + 1])
txt = in_pcb.read_text(encoding="utf-8")
assert "(filled_polygon" not in txt, "Pre-filled zone polygons must be stripped before bulk router!"
assert "--soft-zones" in args, f"Expected --soft-zones when supported: {{args}}"
# Route only 1 of 5 opens (leaving 4/5 = 80% > 20%)
txt = re.sub(r"MOCK_UNCONNECTED=[A-Za-z0-9_,/:-]*", "MOCK_UNCONNECTED=N1:1,N2:1,N3:1,N4:1", txt)
out_pcb.write_text(txt, encoding="utf-8")
print("500 expansions")
sys.exit(0)
""",
            )
            mock_krt_vippo = bin_dir / "mock_krt_vippo"
            _write_exec(
                mock_krt_vippo,
                f"""#!{sys.executable}
import re, sys
from pathlib import Path
args = sys.argv[1:]
if "--help" in args:
    print("usage: route.py [--output OUT] [--escalation {{off,board,fab}}] [--layers ...]")
    sys.exit(0)
txt = Path(args[0]).read_text(encoding="utf-8")
# Route all 5 opens, but drop a VIPPO right on top of U1.1 at (10, 10)!
txt = re.sub(r"MOCK_UNCONNECTED=[A-Za-z0-9_,/:-]*", "MOCK_UNCONNECTED=", txt)
txt = txt.replace(
    '  (zone ',
    '  (via (at 10 10) (size 0.5) (drill 0.25) (layers "F.Cu" "B.Cu") (net 1))\\n'
    '  (segment (start 10 10) (end 20 10) (width 0.2) (layer "B.Cu") (net 1))\\n'
    '  (zone '
)
Path(args[args.index("--output") + 1]).write_text(txt, encoding="utf-8")
sys.exit(0)
""",
            )
            t26 = td / "t26_rc2"
            t26.mkdir()
            pcb26 = t26 / "rc2_board.kicad_pcb"
            pcb26.write_text(
                '(kicad_pcb (version 20241229) ; MOCK_UNCONNECTED=N1:1,N2:1,N3:1,N4:1,N5:1\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (31 "B.Cu" signal))\n'
                '  (gr_rect (start 0 0) (end 30 20) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (net 0 "") (net 1 "SIG_A") (net 2 "GND")\n'
                '  (footprint "Generic:FP" (layer "F.Cu") (at 10 10)\n'
                '    (property "Reference" "U1")\n'
                '    (pad "1" smd rect (at 0 0) (size 1.0 1.0) (layers "F.Cu") (net 1 "SIG_A"))\n'
                '  )\n'
                '  (zone (net 2) (net_name "GND") (layer "In1.Cu")\n'
                '    (polygon (pts (xy 0 0) (xy 30 0) (xy 30 20) (xy 0 20)))\n'
                '    (filled_polygon (layer "In1.Cu") (pts (xy 0 0) (xy 30 0) (xy 30 20) (xy 0 20)))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            (t26 / "rc2_board.kicad_pro").write_text('{"board":{}}', encoding="utf-8")
            os.environ["PCB_KICAD_CLI"] = str(mock_kicad)
            os.environ["PCB_TRACEMAKER_CMD"] = str(mock_tm_partial)
            os.environ["PCB_KRT_CMD"] = str(mock_krt_vippo)
            rc26, rep26 = run_staged_route(
                pcb26,
                critical_nets=[],
                diff_pairs=[],
                router="auto",
                max_passes=2,
                timeout=30,
            )
            passes26 = rep26.get("stages", {}).get("stage2_bulk_passes") or []
            p26_krt = passes26[1] if len(passes26) >= 2 else {}
            tests.append({
                "name": "rc2_presilk_accept_heartbeat_stagnation_partial_escalate_vippo_repair",
                "passed": (
                    ok26_silk is True
                    and rc26_hb == 124
                    and to26_hb is True
                    and stag26_hb is True
                    and z_strip_ok is True
                    and rc26 == EXIT_PASS
                    and rep26.get("max_passes") == 3
                    and len(passes26) == 2
                    and passes26[0].get("escalated_to") == "krt"
                    and p26_krt.get("accepted") is True
                    and (p26_krt.get("vippo_repair") or {}).get("vippos_repaired") == 1
                    and (p26_krt.get("vippo_repair") or {}).get("vippos_remaining") == 0
                    and p26_krt.get("vippo_count") == 0
                ),
                "ok26_silk": ok26_silk,
                "stag26_hb": stag26_hb,
                "z_strip_ok": z_strip_ok,
                "rc26": rc26,
                "passes26": [{"router": p.get("router"), "escalated_to": p.get("escalated_to"), "accepted": p.get("accepted"), "vippo_repair": p.get("vippo_repair")} for p in passes26],
            })

            # Test 27 (v7.1.0): --audit-copper + --require-zero-opens (OPENS_BLOCK_EXPORT exit 3) + clean zero-opens pass
            t27 = td / "t27_v71"
            t27.mkdir()
            pcb27_open = t27 / "open_board.kicad_pcb"
            pcb27_open.write_text(
                '(kicad_pcb (version 20241229) ; MOCK_UNCONNECTED=VBUS:1\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
                '  (gr_rect (start 0 0) (end 50 40) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (net 0 "") (net 1 "VBUS") (net 2 "GND")\n'
                '  (segment (start 5 10) (end 20 10) (width 1.0) (layer "F.Cu") (net 1))\n'
                ')\n',
                encoding="utf-8",
            )
            os.environ["PCB_KICAD_CLI"] = str(mock_kicad)
            rc27_open, rep27_open = check_zero_opens_gate(pcb27_open, timeout=30)
            rc27_aud, rep27_aud = run_audit_copper(
                pcb27_open,
                power_nets={"VBUS": 10.0},
                copper_oz=1.0,
                require_zero_opens=True,
                timeout=30,
            )
            pcb27_clean = t27 / "clean_board.kicad_pcb"
            pcb27_clean.write_text(
                '(kicad_pcb (version 20241229) ; MOCK_UNCONNECTED=\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
                '  (gr_rect (start 0 0) (end 50 40) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (net 0 "") (net 1 "VBUS") (net 2 "GND")\n'
                '  (zone (net 1) (net_name "VBUS") (layer "F.Cu")\n'
                '    (polygon (pts (xy 4 4) (xy 25 4) (xy 25 20) (xy 4 20)))\n'
                '    (filled_polygon (layer "F.Cu") (pts (xy 4 4) (xy 25 4) (xy 25 20) (xy 4 20)))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            rc27_clean, rep27_clean = run_audit_copper(
                pcb27_clean,
                power_nets={"VBUS": 10.0},
                copper_oz=1.0,
                require_zero_opens=True,
                timeout=30,
            )
            aud27_codes = {f.get("code") for f in (rep27_aud.get("findings") or [])}
            tests.append({
                "name": "v71_audit_copper_and_opens_block_export_gate",
                "passed": (
                    rc27_open == EXIT_DESIGN_VIOLATION
                    and rep27_open.get("milestone_status") == "BLOCKED_BY_OPENS"
                    and rep27_open.get("export_allowed") is False
                    and any(f.get("code") == "OPENS_BLOCK_EXPORT" for f in (rep27_open.get("findings") or []))
                    and rc27_aud == EXIT_DESIGN_VIOLATION
                    and "POWER_NET_MISSING_POUR" in aud27_codes
                    and "OPENS_BLOCK_EXPORT" in aud27_codes
                    and rc27_clean == EXIT_PASS
                    and rep27_clean.get("export_allowed") is True
                ),
                "rc27_open": rc27_open,
                "rc27_aud": rc27_aud,
                "aud27_codes": sorted(c for c in aud27_codes if c),
                "rc27_clean": rc27_clean,
            })

            # 28 (v7.2.0): Bug B11 SIGTERM process-group child cleanup + `--rip-diff-pairs` parsing & rip/reroute
            ns_rip = parse_args([
                "--pcb", "board.kicad_pcb",
                "--diff-pairs", "DP_P:DP_N",
                "--lock-coupled-diff-pairs",
                "--rip-diff-pairs",
            ])
            # Verify `_kill_process_group` kills BOTH a session-leader child AND its grandchild process!
            gc_pid_file = td / "grandchild.pid"
            child_script = (
                "import os, subprocess, sys, time\n"
                "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
                f"open({str(gc_pid_file)!r}, 'w').write(str(gc.pid))\n"
                "time.sleep(30)\n"
            )
            pg_child = subprocess.Popen(
                [sys.executable, "-c", child_script],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            t_wait = time.monotonic()
            while not gc_pid_file.exists() and time.monotonic() - t_wait < 3.0:
                time.sleep(0.05)
            gc_pid = int(gc_pid_file.read_text(encoding="utf-8").strip()) if gc_pid_file.exists() else -1
            _ACTIVE_CHILD_PROCS.append(pg_child)
            killed_n = _kill_all_active_children()
            try:
                _ACTIVE_CHILD_PROCS.remove(pg_child)
            except ValueError:
                pass
            time.sleep(0.1)
            child_dead = pg_child.poll() is not None
            gc_dead = False
            if gc_pid > 0:
                try:
                    os.kill(gc_pid, 0)
                    gc_dead = False
                except ProcessLookupError:
                    gc_dead = True
                except PermissionError:
                    gc_dead = False

            # End-to-end SIGTERM test: spawn a real child `staged_route.py` with a slow router pass 1,
            # send SIGTERM, verify exit code 143, child killed, lock released, and pass 2 NEVER spawned!
            sig_dir = td / "t28_sigterm"
            sig_dir.mkdir()
            pcb28 = sig_dir / "sig.kicad_pcb"
            pcb28.write_text(_mini_pcb(routed=False, filled=True), encoding="utf-8")
            (sig_dir / "sig.kicad_pro").write_text('{"board":{}}', encoding="utf-8")
            pass_log28 = sig_dir / "passes.log"
            slow_tm28 = td / "slow_tm28.py"
            _write_exec(
                slow_tm28,
                "#!/usr/bin/env python3\n"
                "import sys, time\n"
                f"open({str(pass_log28)!r}, 'a').write('PASS\\n')\n"
                "if '--help' in sys.argv: sys.exit(0)\n"
                "time.sleep(30)\n",
            )
            sig_env = os.environ.copy()
            sig_env["PCB_TRACEMAKER_CMD"] = str(slow_tm28)
            sig_env["PCB_KICAD_CLI"] = str(mock_kicad)
            sig_env["PCB_PYTHON"] = sys.executable
            sig_proc = subprocess.Popen(
                [
                    sys.executable, str(Path(__file__).resolve()),
                    "--pcb", str(pcb28),
                    "--router", "tracemaker",
                    "--max-passes", "3",
                    "--timeout", "30",
                    "--stagnation-timeout-s", "20",
                ],
                env=sig_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            t_wait2 = time.monotonic()
            while not pass_log28.exists() and time.monotonic() - t_wait2 < 5.0:
                time.sleep(0.05)
            time.sleep(0.15)
            sig_proc.send_signal(signal.SIGTERM)
            try:
                sig_proc.communicate(timeout=5.0)
            except subprocess.TimeoutExpired:
                sig_proc.kill()
                sig_proc.communicate()
            sig_rc = int(sig_proc.returncode or 0)
            time.sleep(0.2)
            pass_lines28 = [ln for ln in pass_log28.read_text(encoding="utf-8").splitlines() if ln.strip()] if pass_log28.exists() else []
            # Verify lock was cleanly released after SIGTERM
            lk_ok28, lk_fh28, lk_p28, _ = _acquire_route_lock(sig_dir, pcb28)
            if lk_ok28:
                _release_route_lock(lk_fh28, lk_p28)

            # Verify --rip-diff-pairs rips existing uncoupled tracks and re-routes coupled pair on an already-routed board!
            rip_dir = td / "t28_rip_dp"
            rip_dir.mkdir()
            pcb28_dp = rip_dir / "rip_dp.kicad_pcb"
            pcb28_dp.write_text(
                '(kicad_pcb (version 20241229)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
                '  (gr_rect (start 0 0) (end 45 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
                '  (net 0 "") (net 1 "DP_P") (net 2 "DP_N")\n'
                '  (footprint "Conn:J1" (layer "F.Cu") (at 6 15) (property "Reference" "J1")\n'
                '    (pad "1" smd rect (at 0 -0.5) (size 0.5 0.5) (layers "F.Cu") (net 1 "DP_P"))\n'
                '    (pad "2" smd rect (at 0 0.5) (size 0.5 0.5) (layers "F.Cu") (net 2 "DP_N"))\n'
                '  )\n'
                '  (footprint "Pkg:U1" (layer "F.Cu") (at 34 15) (property "Reference" "U1")\n'
                '    (pad "1" smd rect (at 0 -0.5) (size 0.5 0.5) (layers "F.Cu") (net 1 "DP_P"))\n'
                '    (pad "2" smd rect (at 0 0.5) (size 0.5 0.5) (layers "F.Cu") (net 2 "DP_N"))\n'
                '  )\n'
                '  (segment (start 6 14.5) (end 20 8) (width 0.2) (layer "F.Cu") (net 1) (uuid "rip-old-p1"))\n'
                '  (segment (start 20 8) (end 34 14.5) (width 0.2) (layer "F.Cu") (net 1) (uuid "rip-old-p2"))\n'
                '  (segment (start 6 15.5) (end 20 22) (width 0.2) (layer "F.Cu") (net 2) (uuid "rip-old-n1"))\n'
                '  (segment (start 20 22) (end 34 15.5) (width 0.2) (layer "F.Cu") (net 2) (uuid "rip-old-n2"))\n'
                ')\n',
                encoding="utf-8",
            )
            (rip_dir / "rip_dp.kicad_pro").write_text('{"board":{}}', encoding="utf-8")
            rc28_rip, rep28_rip = run_staged_route(
                pcb28_dp,
                critical_nets=[],
                diff_pairs=[("DP_P", "DP_N")],
                emc_spec={"diff_pairs": [{"p": "DP_P", "n": "DP_N", "target_gap_mm": 0.15, "min_coupling": 0.60, "max_skew_mm": 0.50}]},
                router="tracemaker",
                max_passes=1,
                timeout=30,
                lock_coupled_diff_pairs=True,
                rip_diff_pairs=True,
            )
            s15_28 = (rep28_rip.get("stages", {}).get("stage1_5_coupled_diff_pairs") or [{}])[0]
            pcb28_after = pcb28_dp.read_text(encoding="utf-8")
            tests.append({
                "name": "v72_sigterm_pgid_cleanup_and_rip_diff_pairs",
                "passed": (
                    ns_rip.rip_diff_pairs is True
                    and ns_rip.lock_coupled_diff_pairs is True
                    and killed_n >= 1
                    and child_dead
                    and gc_dead
                    and sig_rc in (143, -15)
                    and 1 <= len(pass_lines28) <= 2  # --help + single pass 1, NEVER escalated to pass 2/3!
                    and lk_ok28 is True
                    and rc28_rip == EXIT_PASS
                    and s15_28.get("ripped_segments") == 4
                    and s15_28.get("accepted") is True
                    and s15_28.get("locked") is True
                    and "rip-old-p1" not in pcb28_after
                    and "(locked yes)" in pcb28_after
                ),
                "killed_n": killed_n,
                "child_dead": child_dead,
                "gc_dead": gc_dead,
                "sig_rc": sig_rc,
                "pass_lines28": len(pass_lines28),
                "lock_released": lk_ok28,
                "rc28_rip": rc28_rip,
                "ripped_segments": s15_28.get("ripped_segments"),
                "s15_accepted": s15_28.get("accepted"),
            })
    except Exception as exc:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "self_test": True,
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "error": f"Uncaught exception in self-test: {type(exc).__name__}: {exc}",
            "tests": tests,
        }
    finally:
        os.environ.clear()
        os.environ.update(orig_env)

    all_passed = all(t["passed"] for t in tests)
    rc_st = EXIT_PASS if all_passed else EXIT_DESIGN_VIOLATION
    passed_cnt = sum(1 for t in tests if t["passed"])
    return rc_st, {
        "status": "PASS" if all_passed else "FAIL",
        "self_test": True,
        "tests_passed": passed_cnt,
        "tests_total": len(tests),
        "summary": {
            "status": "PASS" if all_passed else "FAIL",
            "exit_code": rc_st,
            "tests_passed": passed_cnt,
            "tests_total": len(tests),
        },
        "tests": tests,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Atomic staged KiCad PCB autorouting orchestrator & deterministic copper-repair gate (v7.0.0)."
    )
    p.add_argument("--pcb", type=Path, help="Path to target .kicad_pcb file")
    p.add_argument("--critical-nets", default="", help="Comma-separated critical net names for Stage 1")
    p.add_argument("--diff-pairs", default="", help="Comma-separated pos:neg differential pairs (e.g. USB_P:USB_N)")
    p.add_argument(
        "--emc-spec",
        type=Path,
        default=None,
        help="Optional emc_spec.json to unify diff-pair target_gap_mm and min_coupling with emc_si_gate.py",
    )
    p.add_argument(
        "--layers",
        default="auto",
        help="Allowed signal routing layers: 'auto' (auto-forbid inner plane layers) or CSV like 'F.Cu,B.Cu' (default: auto)",
    )
    p.add_argument(
        "--router",
        choices=["tracemaker", "krt", "freerouting", "auto"],
        default="auto",
        help="Bulk autorouter backend or stagnation-aware ladder (default: auto)",
    )
    p.add_argument(
        "--stagnation-timeout-s",
        type=float,
        default=None,
        help="Kill & escalate active backend if zero progress for this many seconds (default: auto = min(180, max(120, 0.5*timeout)))",
    )
    p.add_argument(
        "--lock-coupled-diff-pairs",
        dest="lock_coupled_diff_pairs",
        action="store_true",
        default=None,
        help="Stamp (locked yes) on verified coupled diff-pair routes & record UUIDs in lock_ledger (default ON when --diff-pairs/--emc-spec set)",
    )
    p.add_argument(
        "--no-lock-coupled-diff-pairs",
        dest="lock_coupled_diff_pairs",
        action="store_false",
        help="Disable automatic locking of verified coupled diff-pair routes",
    )
    p.add_argument(
        "--rip-diff-pairs",
        action="store_true",
        help="Rip existing tracks & vias on declared --diff-pairs nets before Stage 1.5 coupled diff-pair routing",
    )
    p.add_argument("--fanout-refs", default="", help="Comma-separated RefDes list (or 'auto') for staggered dogbone fanout")
    p.add_argument("--fanout-only", action="store_true", help="Run staggered dogbone fanout only in DRC-gated mirror and promote")
    p.add_argument("--clean-redundant-copper", action="store_true", help="Run pure-MIT graph-theoretic redundant copper cleaner after Stage 2")
    p.add_argument("--clean-only", action="store_true", help="Run pure-MIT redundant copper cleaner only in DRC-gated mirror and promote")
    p.add_argument("--auto-stitch-islands", action="store_true", help="Run polylabel isolated GND/plane island auto-stitcher after zone refill")
    p.add_argument("--stitch-only", action="store_true", help="Run polylabel isolated island auto-stitcher only in DRC-gated mirror and promote")
    p.add_argument("--stitch-nets", default="GND,PGND,AGND", help="Comma-separated plane nets to auto-stitch (default: GND,PGND,AGND)")
    p.add_argument("--via-bank-net", default="", help="Run parallel off-pad via-bank reinforcer for specified net")
    p.add_argument("--via-bank-only", action="store_true", help="Run parallel off-pad via-bank reinforcer only in DRC-gated mirror and promote")
    p.add_argument("--via-bank-target-a", type=float, default=2.0, help="Target current in Amps for via-bank reinforcer (default: 2.0)")
    p.add_argument("--via-bank-near", default="", help="Optional target anchor coordinates 'X,Y' in mm for via-bank placement")
    p.add_argument("--via-bank-between", default="", help="Optional pad pair 'REF1.PIN1,REF2.PIN2' to anchor via-bank at bottleneck between pads")
    p.add_argument("--via-bank-max-a", type=float, default=1.0, help="Maximum current per via in Amps for via-bank sizing (default: 1.0)")
    p.add_argument("--audit-copper", action="store_true", help="Run read-only v7.1.0 copper craftsmanship & isolation barrier audit and exit")
    p.add_argument("--power-pour", action="store_true", help="Run v7.1.0 high-current power-pour pre-router & inductor keepout synthesis before bulk routing")
    p.add_argument("--power-pour-only", action="store_true", help="Run v7.1.0 high-current power-pour pre-router & inductor keepouts only (atomic BoardTransaction)")
    p.add_argument("--power-net", action="append", default=[], help="High-current power net spec 'NET:AMPS' (repeatable, e.g. --power-net VBUS:10.0)")
    p.add_argument("--intent", type=Path, default=None, help="Optional design.intent.json path for power-pour / copper audit")
    p.add_argument("--copper-oz", type=float, default=None, help="Outer copper weight in oz (default: intent fab.copper_oz or 1.0)")
    p.add_argument("--temp-rise-c", type=float, default=20.0, help="IPC-2152 temperature rise in C (default: 20.0)")
    p.add_argument("--clearance-mm", type=float, default=0.25, help="Synthesized power-pour clearance in mm (default: 0.25)")
    p.add_argument("--no-inductor-keepouts", action="store_true", help="Skip adding F.Cu signal keepouts under power inductors")
    p.add_argument("--dry-run", action="store_true", help="For --power-pour-only: compute synthesis without mutating the .kicad_pcb")
    p.add_argument("--m3-washer-radius-mm", type=float, default=3.5, help="M3 washer radius in mm for isolation barrier audit (default: 3.5)")
    p.add_argument("--creepage-min-mm", type=float, default=2.5, help="Minimum isolation creepage in mm for copper audit (default: 2.5)")
    p.add_argument("--kelvin-pair", action="append", default=[], help="Explicit Kelvin pair 'NET_P:NET_N' for copper audit (repeatable)")
    p.add_argument("--isolation-domain", action="append", default=[], help="Explicit isolation domain 'NAME:NET1,NET2' for copper audit (repeatable)")
    p.add_argument("--analog-bbox", default="", help="Optional analog region bbox 'XMIN,YMIN,XMAX,YMAX' in mm for copper audit")
    p.add_argument("--strict", action="store_true", help="Treat warning-level copper audit findings (e.g. analog ground voiding) as errors")
    p.add_argument("--require-zero-opens", action="store_true", help="Block export / milestone with OPENS_BLOCK_EXPORT (exit 3) whenever unconnected_count > 0")
    p.add_argument("--check-zero-opens", action="store_true", help="Run read-only zero-opens export block gate (emits OPENS_BLOCK_EXPORT exit 3 if opens > 0)")
    p.add_argument(
        "--max-passes",
        type=int,
        default=None,
        help="Maximum bulk routing passes (default: 3 for --router auto, 2 otherwise)",
    )
    p.add_argument("--timeout", type=int, default=300, help="Per-stage timeout in seconds (default: 300)")
    p.add_argument("--allow-vippo", action="store_true", help="Allow vias on SMD pads (disables default --keep-vias-off-pads)")
    p.add_argument("--router-arg", action="append", default=[], help="Extra flag passed to bulk router (repeatable)")
    p.add_argument("--example-spec", action="store_true", help="Print example CLI and routing intent as JSON")
    p.add_argument("--output-json", "--out", type=Path, help="Optional file path to also save JSON report")
    p.add_argument("--self-test", action="store_true", help="Run built-in adversarial self-tests and exit")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = None
    try:
        args = parse_args(argv)
        if args.example_spec:
            print(json.dumps({
                "cli": "pcb-python scripts/staged_route.py --pcb board.kicad_pcb --critical-nets CLK --diff-pairs DP_P:DP_N --out route.json",
                "critical_nets": ["CLK"], "diff_pairs": ["DP_P:DP_N"],
            }))
            return EXIT_PASS
        if args.self_test:
            rc, report = run_self_test()
        elif not args.pcb:
            report = {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_VALIDATION_INCOMPLETE,
                "error": "--pcb is required unless --self-test is set",
            }
            rc = EXIT_VALIDATION_INCOMPLETE
        elif args.audit_copper:
            ra_mod = _load_route_algorithms()
            kp_list = ra_mod._parse_cli_kelvin_pairs(args.kelvin_pair) if (ra_mod and args.kelvin_pair) else None
            iso_doms = ra_mod._parse_cli_isolation_domains(args.isolation_domain) if (ra_mod and args.isolation_domain) else None
            an_bbox = ra_mod._parse_cli_bbox(args.analog_bbox) if (ra_mod and args.analog_bbox.strip()) else None
            rc, report = run_audit_copper(
                args.pcb,
                power_nets=args.power_net or None,
                isolation_domains=iso_doms,
                kelvin_pairs=kp_list,
                copper_oz=args.copper_oz,
                temp_rise_c=args.temp_rise_c,
                m3_washer_radius_mm=args.m3_washer_radius_mm,
                creepage_min_mm=args.creepage_min_mm,
                intent_path=args.intent,
                analog_region_bbox=an_bbox,
                strict=args.strict,
                require_zero_opens=args.require_zero_opens,
                timeout=args.timeout,
            )
        elif args.power_pour_only:
            ra_mod = _load_route_algorithms()
            if ra_mod is None or not hasattr(ra_mod, "run_power_pour"):
                rc = EXIT_TOOL_MISSING
                report = {"status": "TOOL_MISSING", "error": "route_algorithms.py run_power_pour unavailable"}
            else:
                intent_data, _ = ra_mod._load_design_intent(args.intent, args.pcb)
                eff_oz = float(args.copper_oz) if args.copper_oz is not None else float(ra_mod._extract_intent_copper_oz(intent_data) or 1.0)
                p_nets = ra_mod._parse_power_net_specs(args.power_net) if args.power_net else None
                report = ra_mod.run_power_pour(
                    args.pcb,
                    p_nets,
                    copper_oz=eff_oz,
                    temp_rise_c=args.temp_rise_c,
                    clearance_mm=args.clearance_mm,
                    add_inductor_keepouts=not args.no_inductor_keepouts,
                    dry_run=args.dry_run,
                    intent_path=args.intent,
                )
                rc = int(report.get("exit_code", EXIT_PASS if report.get("ok") else EXIT_VALIDATION_INCOMPLETE))
        elif args.check_zero_opens:
            rc, report = check_zero_opens_gate(args.pcb, timeout=args.timeout)
        else:
            crit = [x.strip() for x in args.critical_nets.split(",") if x.strip()]
            pairs: list[tuple[str, str]] = []
            for item in [x.strip() for x in args.diff_pairs.split(",") if x.strip()]:
                if ":" not in item:
                    raise ValueError(f"Invalid --diff-pairs entry {item!r}; expected 'pos:neg'")
                p_net, n_net = [s.strip() for s in item.split(":", 1)]
                pairs.append((p_net, n_net))
            fo_refs = [x.strip() for x in args.fanout_refs.split(",") if x.strip()]
            st_nets = [x.strip() for x in args.stitch_nets.split(",") if x.strip()]
            vb_near: tuple[float, float] | None = None
            if args.via_bank_near.strip():
                parts = [s.strip() for s in args.via_bank_near.split(",")]
                if len(parts) != 2:
                    raise ValueError(f"Invalid --via-bank-near {args.via_bank_near!r}; expected 'X,Y'")
                vb_near = (float(parts[0]), float(parts[1]))
            vb_between: tuple[str, str] | None = None
            if args.via_bank_between.strip():
                bparts = [s.strip() for s in args.via_bank_between.split(",")]
                if len(bparts) != 2 or not bparts[0] or not bparts[1]:
                    raise ValueError(f"Invalid --via-bank-between {args.via_bank_between!r}; expected 'REF1.PIN1,REF2.PIN2'")
                vb_between = (bparts[0], bparts[1])
            rc, report = run_staged_route(
                args.pcb,
                critical_nets=crit,
                diff_pairs=pairs,
                router=args.router,
                max_passes=args.max_passes,
                timeout=args.timeout,
                keep_vias_off_pads=(not args.allow_vippo),
                allow_vippo=args.allow_vippo,
                router_args=args.router_arg,
                emc_spec=args.emc_spec,
                layers=args.layers,
                stagnation_timeout_s=args.stagnation_timeout_s,
                lock_coupled_diff_pairs=args.lock_coupled_diff_pairs,
                rip_diff_pairs=args.rip_diff_pairs,
                fanout_refs=fo_refs or None,
                fanout_only=args.fanout_only,
                clean_redundant_copper=args.clean_redundant_copper,
                clean_only=args.clean_only,
                auto_stitch_islands=args.auto_stitch_islands,
                stitch_only=args.stitch_only,
                stitch_nets=st_nets or None,
                via_bank_net=args.via_bank_net.strip(),
                via_bank_only=args.via_bank_only,
                via_bank_target_a=args.via_bank_target_a,
                via_bank_near=vb_near,
                via_bank_between=vb_between,
                via_bank_max_a=args.via_bank_max_a,
                require_zero_opens=args.require_zero_opens,
                power_pour=args.power_pour,
                power_nets=args.power_net or None,
                copper_oz=args.copper_oz,
                temp_rise_c=args.temp_rise_c,
                power_pour_clearance_mm=args.clearance_mm,
                add_inductor_keepouts=not args.no_inductor_keepouts,
                intent_path=args.intent,
            )
    except _RouteTerminatedBySignal as exc:
        _kill_all_active_children()
        sig_report = {
            "status": "TERMINATED_BY_SIGNAL",
            "signal": exc.signum,
            "exit_code": exc.exit_code,
            "error": str(exc),
        }
        print(json.dumps(sig_report, indent=2), file=sys.stderr, flush=True)
        return exc.exit_code
    except ImportError as exc:
        rc = EXIT_TOOL_MISSING
        report = {"status": "TOOL_MISSING", "error": str(exc)}
    except SystemExit:
        raise
    except Exception as exc:
        rc = EXIT_VALIDATION_INCOMPLETE
        report = {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "error": f"Uncaught internal error: {type(exc).__name__}: {exc}",
        }

    report["exit_code"] = rc
    report["tool_sha256"] = sha256_file(Path(__file__))
    report.setdefault("findings", [t for t in report.get("tests", []) if not t["passed"]])
    if rc and not report["findings"]:
        report["findings"].append({"code": report["status"], "detail": report.get("error", report["status"])})
    report.setdefault("summary", _build_summary(report, rc))
    out_txt = json.dumps(report, indent=2)
    if args is not None and getattr(args, "output_json", None):
        try:
            args.output_json.parent.mkdir(parents=True, exist_ok=True)
            args.output_json.write_text(out_txt + "\n", encoding="utf-8")
        except OSError as exc:
            if rc not in (EXIT_TOOL_MISSING, EXIT_UNSOUND_TAMPER):
                rc = EXIT_VALIDATION_INCOMPLETE
                report.update(status="VALIDATION_INCOMPLETE", exit_code=rc)
            report["error"] = f"Failed to write report: {exc}"
            report["findings"].append({"code": "REPORT_WRITE_FAILED", "detail": report["error"]})
            out_txt = json.dumps(report, indent=2)
    print(out_txt)
    if rc != EXIT_PASS and not (args is not None and getattr(args, "self_test", False)):
        blockers = (
            report.get("unrouted_blockers")
            or (report.get("congestion_report") or {}).get("unrouted_blockers")
            or []
        )
        if blockers:
            print(_format_unrouted_blockers_stderr(blockers, limit=10), file=sys.stderr, flush=True)
    return rc


if __name__ == "__main__":
    sys.exit(main())

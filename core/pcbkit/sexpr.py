#!/usr/bin/env python3
"""Pure-stdlib fast KiCad 9/10 S-expression parser, tree queries, and canonical writer.

MIT-licensed core module (`core/pcbkit/sexpr.py`).
Supports:
- Fast regex-based tokenization of `.kicad_pcb`, `.kicad_sch`, `.kicad_sym`, `.kicad_mod`, `.kicad_dru`.
- KiCad 9 & 10 `(net <id> "<name>")`, single-arg `(net "<name>")`, and int-only `(net <id>)`.
- Escaped quotes (`\"`, `\\`, `\n`, `\t`, `\r`) and `;` line comments.
- KiCad pad absolute orientation (`float(at[3]) if len(at) >= 4 else 0.0`).
- Deterministic canonical round-trip S-expression serialization.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from typing import Any


class QuotedStr(str):
    """String subclass indicating an S-expression atom was double-quoted."""


# Regex tokenizer:
# 1. Whitespace (skipped)
# 2. Line comment starting with ';' outside strings (skipped)
# 3. Parentheses '(' or ')'
# 4. Double-quoted string with escapes (or unterminated quote detected as error)
# 5. Bare atom (anything except whitespace, parens, double-quote, semicolon)
_TOKEN_RE = re.compile(
    r"""
      (?P<ws>[ \t\r\n]+)
    | (?P<comment>;[^\n]*)
    | (?P<paren>[()])
    | (?P<str>"(?:\\.|[^"\\])*")
    | (?P<badstr>"(?:\\.|[^"\\])*)
    | (?P<atom>[^\s()";]+)
    """,
    re.VERBOSE,
)

_UNESCAPE_MAP = {
    '"': '"',
    "\\": "\\",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}

_UNESCAPE_RE = re.compile(r"\\(.)")
_NEEDS_QUOTE_RE = re.compile(r'[\s()";\\]')


def _unescape(raw_inner: str) -> str:
    if "\\" not in raw_inner:
        return raw_inner
    return _UNESCAPE_RE.sub(lambda m: _UNESCAPE_MAP.get(m.group(1), m.group(1)), raw_inner)


def _escape(val: str) -> str:
    return (
        val.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )


def parse_sexpr_all(text: str, strict: bool = True) -> list[Any]:
    """Parse all top-level S-expressions in `text` into nested Python lists."""
    if not text or not text.strip():
        if strict:
            raise ValueError("Empty S-expression input")
        return []

    stack: list[list[Any]] = [[]]
    pos = 0
    n = len(text)
    for m in _TOKEN_RE.finditer(text):
        if m.start() != pos:
            if strict:
                raise ValueError(f"Unexpected character at offset {pos}: {text[pos:pos + 16]!r}")
        pos = m.end()
        kind = m.lastgroup
        if kind == "ws" or kind == "comment":
            continue
        if kind == "paren":
            tok = m.group(0)
            if tok == "(":
                node: list[Any] = []
                stack[-1].append(node)
                stack.append(node)
            else:
                if len(stack) == 1:
                    if strict:
                        raise ValueError(f"Unexpected closing parenthesis ')' at offset {m.start()}")
                    continue
                stack.pop()
        elif kind == "str":
            raw = m.group(0)
            stack[-1].append(QuotedStr(_unescape(raw[1:-1])))
        elif kind == "badstr":
            if strict:
                raise ValueError(f"Unterminated string literal at offset {m.start()}")
            stack[-1].append(QuotedStr(_unescape(m.group(0)[1:])))
        elif kind == "atom":
            stack[-1].append(m.group(0))

    if len(stack) != 1 and strict:
        raise ValueError(f"Unbalanced S-expression: {len(stack) - 1} unclosed '('")
    if pos != n and strict and text[pos:].strip():
        raise ValueError(f"Trailing unparsed input at offset {pos}")
    return stack[0]


def parse_sexpr(text: str, strict: bool = True) -> list[Any]:
    """Parse a single top-level KiCad S-expression document."""
    forms = parse_sexpr_all(text, strict=strict)
    if not forms:
        if strict:
            raise ValueError("No S-expression root form found")
        return []
    if len(forms) > 1 and strict:
        raise ValueError(f"Expected 1 top-level S-expression, found {len(forms)}")
    root = forms[0]
    if not isinstance(root, list):
        if strict:
            raise ValueError("Top-level S-expression must be a list")
        return [root]
    return root


# ---------------------------------------------------------------------------
# Tree Query Helpers
# ---------------------------------------------------------------------------


def is_node(node: Any, tag: str | None = None) -> bool:
    """Return True if `node` is a non-empty list (optionally matching head `tag`)."""
    if not isinstance(node, list) or not node:
        return False
    if tag is None:
        return True
    return isinstance(node[0], str) and node[0] == tag


def unquote(val: Any) -> str:
    """Convert an atom (QuotedStr, str, int, float) to an unquoted string."""
    if val is None:
        return ""
    if isinstance(val, QuotedStr):
        return str(val)
    if isinstance(val, str):
        if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
            return _unescape(val[1:-1])
        return val
    return str(val)


def atom_str(val: Any, default: str = "") -> str:
    """Safely extract a string atom; returns `default` for lists or None."""
    if val is None or isinstance(val, list):
        return default
    return unquote(val)


def atom_float(val: Any, default: float = 0.0) -> float:
    """Safely parse a float atom."""
    if val is None or isinstance(val, list):
        return default
    try:
        return float(unquote(val))
    except (TypeError, ValueError):
        return default


def atom_int(val: Any, default: int = 0) -> int:
    """Safely parse an integer atom."""
    if val is None or isinstance(val, list):
        return default
    try:
        return int(unquote(val))
    except (TypeError, ValueError):
        try:
            return int(float(unquote(val)))
        except (TypeError, ValueError):
            return default


def find_child(node: Any, tag: str) -> list[Any] | None:
    """Return the first direct child list starting with `tag`, or None."""
    if not isinstance(node, list):
        return None
    for item in node[1:]:
        if isinstance(item, list) and item and item[0] == tag:
            return item
    return None


def find_children(node: Any, tag: str) -> list[list[Any]]:
    """Return all direct child lists starting with `tag`."""
    if not isinstance(node, list):
        return []
    return [item for item in node[1:] if isinstance(item, list) and item and item[0] == tag]


def child_str(node: Any, tag: str, index: int = 1, default: str = "") -> str:
    """Convenience helper: get `atom_str(child[index])` from first child `tag`."""
    c = find_child(node, tag)
    if c is None or len(c) <= index:
        return default
    return atom_str(c[index], default)


def child_float(node: Any, tag: str, index: int = 1, default: float = 0.0) -> float:
    """Convenience helper: get `atom_float(child[index])` from first child `tag`."""
    c = find_child(node, tag)
    if c is None or len(c) <= index:
        return default
    return atom_float(c[index], default)


def parse_net_node(node: list[Any] | None) -> tuple[int | None, str]:
    """Parse KiCad 9 & 10 `(net ...)` nodes uniformly.

    Handles:
      - `(net 5 "VCC_3V3")` -> `(5, "VCC_3V3")`
      - `(net "VCC_3V3")`   -> `(None, "VCC_3V3")`  (KiCad 10 pad/footprint shorthand)
      - `(net 5)`           -> `(5, "")`           (segment/via net id)
      - `None`              -> `(None, "")`
    """
    if not isinstance(node, list) or len(node) < 2 or node[0] != "net":
        return None, ""
    if len(node) >= 3:
        first = node[1]
        second = node[2]
        if not isinstance(first, QuotedStr):
            try:
                return int(str(first)), atom_str(second)
            except ValueError:
                pass
        return None, atom_str(second) or atom_str(first)
    # Single-argument (net X)
    arg = node[1]
    if isinstance(arg, QuotedStr):
        return None, str(arg)
    s = atom_str(arg)
    try:
        return int(s), ""
    except ValueError:
        return None, s


def parse_at_node(at_node: list[Any] | None) -> tuple[float, float, float]:
    """Parse `(at x y [angle] [unlocked])` -> `(x, y, angle_deg)`.

    Returns `angle = float(at[3]) if len(at) >= 4 else 0.0` (safely defaulting
    to 0.0 if token 3 is non-numeric such as `unlocked`).
    """
    if not isinstance(at_node, list) or len(at_node) < 3 or at_node[0] != "at":
        return 0.0, 0.0, 0.0
    x = atom_float(at_node[1], 0.0)
    y = atom_float(at_node[2], 0.0)
    angle = 0.0
    if len(at_node) >= 4:
        try:
            angle = float(unquote(at_node[3]))
        except (TypeError, ValueError):
            angle = 0.0
    return x, y, angle


def pad_abs_angle_deg(pad_node: list[Any]) -> float:
    """Return a KiCad pad's absolute board orientation in degrees.

    In KiCad `.kicad_pcb` files, a pad's `(at x y angle)` already stores the
    absolute rotation in board coordinates (`float(at[3]) if len(at) >= 4 else 0.0`),
    NOT relative to the parent footprint rotation.
    """
    at = find_child(pad_node, "at")
    if at is None:
        return 0.0
    if len(at) >= 4:
        try:
            return float(unquote(at[3]))
        except (TypeError, ValueError):
            return 0.0
    return 0.0


def find_property(node: Any, prop_name: str, default: str = "") -> str:
    """Find a KiCad 8/9/10 `(property "<name>" "<val>")` or legacy `(fp_text <name> "<val>")`."""
    if not isinstance(node, list):
        return default
    target_lower = prop_name.lower()
    for child in find_children(node, "property"):
        if len(child) >= 3 and atom_str(child[1]).lower() == target_lower:
            return atom_str(child[2], default)
    # Legacy KiCad 6/7 fallback for reference/value
    if target_lower in ("reference", "value"):
        for child in find_children(node, "fp_text"):
            if len(child) >= 3 and atom_str(child[1]).lower() == target_lower:
                return atom_str(child[2], default)
    return default


# ---------------------------------------------------------------------------
# Canonical Writer
# ---------------------------------------------------------------------------


def format_atom(atom: Any) -> str:
    """Format a single S-expression atom canonically."""
    if isinstance(atom, QuotedStr):
        return f'"{_escape(str(atom))}"'
    if isinstance(atom, bool):
        return "yes" if atom else "no"
    if isinstance(atom, int):
        return str(atom)
    if isinstance(atom, float):
        # Avoid trailing .0 noise while preserving precision
        s = f"{atom:.6f}".rstrip("0").rstrip(".")
        return "0" if s in ("", "-0") else s
    s = str(atom)
    if s == "" or _NEEDS_QUOTE_RE.search(s):
        return f'"{_escape(s)}"'
    return s


def _is_leaf_list(node: list[Any]) -> bool:
    return all(not isinstance(item, list) for item in node)


def dumps_sexpr(node: Any, indent: str = "\t", _level: int = 0) -> str:
    """Serialize an S-expression tree to deterministic canonical KiCad text."""
    if not isinstance(node, list):
        return format_atom(node)
    if not node:
        return "()"
    if _is_leaf_list(node):
        return "(" + " ".join(format_atom(x) for x in node) + ")"

    # Mixed/nested list: keep leading scalar header atoms on opening line,
    # then format each child list on its own indented line.
    prefix = indent * _level
    child_prefix = indent * (_level + 1)
    header: list[str] = []
    idx = 0
    while idx < len(node) and not isinstance(node[idx], list):
        header.append(format_atom(node[idx]))
        idx += 1

    # Small inline containers (e.g., (pts (xy 0 0) (xy 1 1))) stay compact if short
    if idx < len(node) and all(isinstance(x, list) and _is_leaf_list(x) for x in node[idx:]):
        candidate = "(" + " ".join(
            header + [dumps_sexpr(x, indent=indent, _level=_level + 1) for x in node[idx:]]
        ) + ")"
        if len(candidate) <= 88:
            return candidate

    lines = ["(" + " ".join(header)]
    for item in node[idx:]:
        if isinstance(item, list):
            lines.append(child_prefix + dumps_sexpr(item, indent=indent, _level=_level + 1))
        else:
            lines.append(child_prefix + format_atom(item))
    lines.append(prefix + ")")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Self-Test
# ---------------------------------------------------------------------------


def self_test() -> dict[str, Any]:
    sample = """
    ; Synthetic KiCad 10 board snippet with comments & escaped strings
    (kicad_pcb
      (version 20241229)
      (net 0 "")
      (net 1 "GND")
      (net 2 "VIN_12V")
      (footprint "Resistor_SMD:R_0603"
        (layer "F.Cu")
        (at 10.5 20.25 90)
        (property "Reference" "R1" (at 0 -1.5 0))
        (property "Value" "10k \\"1%\\" \\\\ thin-film" (at 0 1.5 0))
        (pad "1" smd roundrect (at -0.8 0 270) (size 0.9 0.95) (layers "F.Cu" "F.Paste" "F.Mask") (net 2 "VIN_12V"))
        (pad "2" smd roundrect (at 0.8 0) (size 0.9 0.95) (layers "F.Cu" "F.Paste" "F.Mask") (net "GND"))
      )
      (segment (start 10.5 20.25) (end 15.0 20.25) (width 0.25) (layer "F.Cu") (net 2))
    )
    """
    tree = parse_sexpr(sample)
    assert is_node(tree, "kicad_pcb")
    assert child_str(tree, "version") == "20241229"

    fp = find_child(tree, "footprint")
    assert fp is not None
    assert find_property(fp, "Reference") == "R1"
    assert find_property(fp, "Value") == '10k "1%" \\ thin-film'
    assert parse_at_node(find_child(fp, "at")) == (10.5, 20.25, 90.0)

    pads = find_children(fp, "pad")
    assert len(pads) == 2
    assert pad_abs_angle_deg(pads[0]) == 270.0
    assert pad_abs_angle_deg(pads[1]) == 0.0
    assert parse_net_node(find_child(pads[0], "net")) == (2, "VIN_12V")
    assert parse_net_node(find_child(pads[1], "net")) == (None, "GND")

    seg = find_child(tree, "segment")
    assert parse_net_node(find_child(seg, "net")) == (2, "")

    # Round-trip test
    dumped = dumps_sexpr(tree)
    tree2 = parse_sexpr(dumped)
    assert tree2 == tree, "Round-trip parse mismatch"

    # Strict error detection tests
    for bad in ["(kicad_pcb (unclosed", '(kicad_pcb "unterminated)', "(a b))", "   ; comment only"]:
        try:
            parse_sexpr(bad, strict=True)
            raise AssertionError(f"Expected ValueError for bad input: {bad!r}")
        except ValueError:
            pass

    return {
        "module": "core.pcbkit.sexpr",
        "self_test": "PASS",
        "checks": [
            "parse_comments_and_escapes",
            "kicad9_10_net_forms",
            "pad_abs_orientation",
            "round_trip_canonical_writer",
            "strict_malformed_rejection",
        ],
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="KiCad 9/10 pure-stdlib S-expression parser & writer")
    ap.add_argument("--self-test", action="store_true", help="Run built-in unit self-test")
    ap.add_argument("--parse", type=str, help="Parse a KiCad S-expression file and print root summary")
    args = ap.parse_args()
    if args.self_test:
        res = self_test()
        print(json.dumps(res, indent=2))
        sys.exit(0)
    if args.parse:
        with open(args.parse, "r", encoding="utf-8") as fh:
            tree = parse_sexpr(fh.read())
        print(json.dumps({"root": atom_str(tree[0]) if tree else "", "child_count": max(0, len(tree) - 1)}, indent=2))
        sys.exit(0)
    ap.print_help()


if __name__ == "__main__":
    main()

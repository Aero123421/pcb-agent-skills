"""pcbkit v7.2.0 — Pure-stdlib MIT core library for pcb-agent-skills.

MIT Core Cleanliness Guarantee:
- All modules in `core/pcbkit` import ONLY Python standard library modules.
- No GPL/LGPL C-extensions (`pcbnew`, `OCP`, `shapely`) are ever imported
  anywhere in `core/pcbkit` (the isolated KiCad SWIG worker helper lives
  outside the MIT core in `adapters/kicad_edit_safe.py`).
"""

from __future__ import annotations

from .transaction import BoardTransaction

__version__ = "7.2.0"

__all__ = [
    "__version__",
    "sexpr",
    "report",
    "ledger",
    "design_ir",
    "kicad_cache",
    "transaction",
    "intent",
    "verify_runner",
    "BoardTransaction",
]

#!/usr/bin/env python3
"""Verbatim datasheet fact extractor with page citations and fail-closed CANNOT_VERIFY gate.

Extracts hardware-critical parameters from PDF datasheets (via `pdftotext -layout`) or cached
text extracts, attaching exact page numbers, line numbers, and verbatim quotes to every fact.

Anti-hallucination / anti-reward-hacking rules:
  - Never guesses missing specifications: ungrounded facts emit `status: "CANNOT_VERIFY"`.
  - Bare section headings (e.g. "4. Absolute Maximum Ratings") WITHOUT quantitative values +
    engineering units or a structured pin-table row are REJECTED and cannot satisfy `VERIFIED`.
  - Image-only/scanned PDFs or unreadable sources fail closed with `CANNOT_VERIFY` (exit 4).

Semantic exit codes:
    0 = VERIFIED (all required facts grounded with verbatim quantitative/pin-table quotes)
    1 = TOOL_MISSING_FAIL_CLOSED (`pdftotext` missing when reading a PDF)
    4 = VALIDATION_INCOMPLETE (one or more required facts CANNOT_VERIFY under --strict, or unreadable PDF)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


EXIT_VERIFIED = 0
EXIT_TOOL_MISSING = 1
EXIT_INCOMPLETE = 4

# A quantitative engineering value + unit, ratio, or explicit numeric limit
QUANTITATIVE_VALUE_RE = re.compile(
    r"(?:"
    r"[+-]?\d+(?:\.\d+)?\s*(?:"
    r"kV|mV|uV|µV|V(?:rms|pk|dc|ac)?|"
    r"mA|uA|µA|nA|A(?:rms|pk|dc)?|"
    r"mW|uW|µW|W|"
    r"°C/W|C/W|K/W|°C|K\b|"
    r"MΩ|kΩ|mΩ|Ω|MOhm|kOhm|mOhm|Ohm|"
    r"GHz|MHz|kHz|Hz|"
    r"ms|us|µs|ns|ps|s\b|"
    r"ns/V|V/us|V/µs|V/ns|V/ms|"
    r"uF|µF|nF|pF|mF|F\b|"
    r"uH|µH|nH|mH|H\b|"
    r"mm|mil|um|µm|cm|"
    r"dBm|dBc|dB|ppm|%"
    r")\b"
    r"|\b\d+(?:\.\d+)?\s*[*×x]\s*V(?:DD|CC|IN|IO|BAT|BUS)\b"
    r"|(?:<=|>=|±|<|>|=)\s*[+-]?\d+(?:\.\d+)?\s*(?:V|mV|A|mA|uA|µA|W|mW|°C|C|ns|us|µs|ms|MHz|kHz|Hz|%|mm|Ω|Ohm)"
    r")",
    re.IGNORECASE,
)

# Page footer / header noise detector (blocks e.g. "GENERIC-IC ... 1 of 18 ... June 2017" from matching pin tables!)
PAGE_FOOTER_NOISE_RE = re.compile(
    r"(?:"
    r"\b\d{1,3}\s+of\s+\d{1,3}\b"
    r"|\bpage\s+\d{1,3}\b"
    r"|©|\bcopyright\b"
    r"|\b(?:january|february|march|april|may|june|july|august|september|october|november|december)\s+(?:19|20)\d\d\b"
    r"|\brev(?:ision)?\.?\s+(?:[0-9][a-z0-9.\-]*|[a-z])\b"
    r"|\bwww\.[a-z0-9.\-]+"
    r")",
    re.IGNORECASE,
)

NON_PIN_NAME_STOPWORDS = {
    "OF", "PAGE", "REV", "TO", "IN", "ON", "AT", "BY", "FOR", "THE", "AND", "OR",
    "JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC",
    "JUNE", "JULY", "MARCH", "APRIL", "TABLE", "FIGURE", "SECTION", "NOTE", "NOTES",
    "TYP", "MIN", "MAX", "NOM", "PIN", "PINS", "NAME", "TYPE", "DESCRIPTION", "FUNCTION",
}

# Structured pin-table row: single-column OR multi-column pdftotext -layout pin tables
PIN_TABLE_SINGLE_RE = re.compile(
    r"^\s*(?:Pin\s*)?(\d{1,3}|[A-Z]\d{1,2})\s+([A-Z0-9_/+\-#~]{2,20})\s+(?:I/O|IO|IN|OUT|I|O|P|S|PWR|POWER|GND|GROUND|AI|AO|BI|NC|OD|PP|DI|DO)\b",
    re.IGNORECASE,
)
PIN_TABLE_COLON_RE = re.compile(
    r"^\s*Pin\s+(\d{1,3})\s*[:\-]\s*([A-Z0-9_/+\-#~]{2,20})\b",
    re.IGNORECASE,
)
PIN_TABLE_MULTI_RE = re.compile(
    r"(?:^|\s)(\d{1,3})\s+([A-Z][A-Z0-9_/+\-#~]{1,16})\s+(\d{1,3})\s+([A-Z][A-Z0-9_/+\-#~]{1,16})(?:\s|$)",
    re.IGNORECASE,
)

PIN_TABLE_ROW_RE = re.compile(
    r"(?:"
    r"^\s*(?:Pin\s*)?(?:\d{1,3}|[A-Z]\d{1,2})\s+[A-Z0-9_/+\-#~]{2,20}\s+(?:I/O|IO|IN|OUT|I|O|P|S|PWR|POWER|GND|GROUND|AI|AO|BI|NC|OD|PP|DI|DO)\b"
    r"|^\s*Pin\s+\d{1,3}\s*[:\-]\s*[A-Z0-9_/+\-#~]{2,20}"
    r"|(?:^|\s)\d{1,3}\s+[A-Z][A-Z0-9_/+\-#~]{1,16}\s+\d{1,3}\s+[A-Z][A-Z0-9_/+\-#~]{1,16}(?:\s|$)"
    r")",
    re.IGNORECASE,
)


def _extract_pin_numbers_from_row(line: str) -> list[str]:
    """Return extracted pin numbers from a validated pin-table row, or [] if line is footer/prose noise."""
    if PAGE_FOOTER_NOISE_RE.search(line):
        return []
    m = PIN_TABLE_SINGLE_RE.search(line)
    if m:
        pnum, pname = m.group(1).upper(), m.group(2).upper()
        if pname not in NON_PIN_NAME_STOPWORDS and not re.fullmatch(r"\d+", pname):
            return [pnum]
    m = PIN_TABLE_COLON_RE.search(line)
    if m:
        pnum, pname = m.group(1).upper(), m.group(2).upper()
        if pname not in NON_PIN_NAME_STOPWORDS and not re.fullmatch(r"\d+", pname):
            return [pnum]
    m = PIN_TABLE_MULTI_RE.search(line)
    if m:
        p1, n1, p2, n2 = m.group(1).upper(), m.group(2).upper(), m.group(3).upper(), m.group(4).upper()
        if (
            n1 not in NON_PIN_NAME_STOPWORDS
            and n2 not in NON_PIN_NAME_STOPWORDS
            and not re.fullmatch(r"\d+", n1)
            and not re.fullmatch(r"\d+", n2)
        ):
            return [p1, p2]
    return []

# Bare heading detector (section titles without quantitative data)
BARE_HEADING_RE = re.compile(
    r"^\s*(?:(?:section|chapter|table|page)\s+\d+(?:\.\d+)*\s*[:.\-]?\s*|\d+(?:\.\d+)*\.?\s+)?"
    r"[A-Za-z][A-Za-z0-9 /&()\-]{2,80}\s*$",
    re.IGNORECASE,
)

DEFAULT_FACT_PATTERNS: dict[str, dict[str, Any]] = {
    "abs_max_ratings": {
        "description": "Absolute maximum voltage, current, power, and junction temperature limits",
        "require_quantitative": True,
        "patterns": [
            r"absolute\s+maximum\s+rating",
            r"abs\.?\s*max",
            r"(?:supply|input|drain|collector|pin)\s+voltage",
            r"junction\s+temperature",
            r"\b(?:Tj|T_J|V_?DD|V_?CC|V_?IN|I_?MAX|I_?OL|I_?OH)\b",
        ],
    },
    "operating_conditions": {
        "description": "Recommended operating supply voltage, current, and ambient temperature ranges",
        "require_quantitative": True,
        "patterns": [
            r"recommended\s+operating",
            r"operating\s+(?:supply|voltage|temperature|range|current)",
            r"quiescent\s+current|supply\s+current",
        ],
    },
    "logic_thresholds": {
        "description": "Digital/control input-output thresholds (V_IH, V_IL, V_OH, V_OL, hysteresis, enable threshold)",
        "require_quantitative": True,
        "patterns": [
            r"\bV[_\s]?(?:IH|IL|OH|OL|T\+|T-|IT\+|IT-|EN|UVLO|REF)\b",
            r"(?:high|low)[- ]level\s+(?:input|output)\s+voltage",
            r"(?:rising|falling|positive[- ]going|negative[- ]going)\s+threshold",
            r"hysteresis",
        ],
    },
    "timing_slew_limits": {
        "description": "Input transition slew limits, propagation delay, setup/hold, or switching frequency",
        "require_quantitative": True,
        "patterns": [
            r"ns/V|V/us|V/µs|(?:Δt/Δv|dt/dv)",
            r"(?:rise|fall|propagation|turn[- ]on|turn[- ]off|dead|startup|reset)\s+(?:time|delay|rate)",
            r"switching\s+frequency|slew\s+rate|clock\s+frequency",
        ],
    },
    "power_sequencing_reset": {
        "description": "Power-on reset, enable/sequencing timing, UVLO, or startup transient constraints",
        "require_quantitative": True,
        "patterns": [
            r"(?:startup|boot|power[- ]on|reset|enable|sequencing).{0,50}(?:delay|time|glitch|pulse|threshold|ms|us|µs|V)",
            r"under[- ]voltage\s+lockout|\bUVLO\b|\bPOR\b",
            r"soft[- ]start",
        ],
    },
    "pin_configuration": {
        "description": "Package pin numbering, pin names, and electrical I/O types (requires >=2 pin-table rows)",
        "require_quantitative": True,
        "allow_pin_table": True,
        "min_matches": 2,
        "patterns": [
            r"^\s*(?:Pin\s*)?(?:\d{1,3}|[A-Z]\d{1,2})\s+[A-Z0-9_/+\-]{2,20}\s+(?:I/O|IO|IN|OUT|I|O|P|S|PWR|POWER|GND|GROUND|AI|AO|BI|NC|OD|PP|DI|DO)\b",
            r"^\s*Pin\s+\d{1,3}\s*[:\-]\s*[A-Z0-9_/+\-]{2,20}",
            r"\b\d{1,3}\s+[A-Z][A-Z0-9_/+\-]{1,16}\s+\d{1,3}\s+[A-Z][A-Z0-9_/+\-]{1,16}\b",
            r"exposed\s+(?:thermal\s+)?pad",
        ],
    },
    "thermal_resistance": {
        "description": "Thermal resistance (R_thetaJA, R_thetaJC, Psi_JT) and max junction temperature",
        "require_quantitative": True,
        "patterns": [
            r"(?:R[_\s]?(?:θ|theta)?JA|R[_\s]?(?:θ|theta)?JC|R[_\s]?(?:θ|theta)?JB|Ψ[_\s]?JT|Psi[_\s]?JT)",
            r"thermal\s+resistance",
            r"°C/W|C/W|K/W",
        ],
    },
}


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def extract_text_from_source(path: Path) -> tuple[int, str | None, str]:
    """Return (rc, text, source_type). Fails closed if pdftotext missing for PDF."""
    if not path.is_file():
        return EXIT_INCOMPLETE, None, f"Input file not found: {path}"
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        pdftotext = shutil.which("pdftotext")
        if not pdftotext:
            return EXIT_TOOL_MISSING, None, "pdftotext not found in PATH (install poppler-utils)"
        try:
            proc = subprocess.run(
                [pdftotext, "-layout", str(path), "-"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
                timeout=120,
            )
        except subprocess.TimeoutExpired:
            return EXIT_INCOMPLETE, None, "pdftotext timed out after 120s"
        if proc.returncode != 0:
            return EXIT_INCOMPLETE, None, f"pdftotext failed: {(proc.stderr or '').strip()}"
        text = proc.stdout
        non_ws = len(re.sub(r"\s+", "", text))
        if non_ws < 100:
            return (
                EXIT_INCOMPLETE,
                "",
                f"CANNOT VERIFY: PDF appears scanned/image-only ({non_ws} non-whitespace chars extracted)",
            )
        return EXIT_VERIFIED, text, "pdf_pdftotext_layout"

    text = path.read_text(encoding="utf-8", errors="replace")
    non_ws = len(re.sub(r"\s+", "", text))
    if non_ws < 20:
        return EXIT_INCOMPLETE, "", "CANNOT VERIFY: text source is empty or unreadable"
    return EXIT_VERIFIED, text, "text_cache"


def index_pages_and_lines(text: str) -> list[tuple[int, int, str]]:
    """Split text on form-feed page breaks into [(page_num_1based, global_line_1based, line_str)]."""
    pages = text.split("\f")
    indexed: list[tuple[int, int, str]] = []
    global_line = 0
    for page_idx, page_body in enumerate(pages, start=1):
        for raw_line in page_body.splitlines():
            global_line += 1
            cleaned = raw_line.rstrip()
            if cleaned.strip():
                indexed.append((page_idx, global_line, cleaned))
    return indexed


def _is_grounded_evidence_line(line: str, require_quantitative: bool, allow_pin_table: bool) -> bool:
    if not require_quantitative:
        return True
    if allow_pin_table:
        if _extract_pin_numbers_from_row(line):
            return True
        # Exposed pad mention with explicit dimension (e.g. "Exposed pad 2.0 mm x 2.0 mm")
        if re.search(r"exposed\s+(?:thermal\s+)?pad", line, re.IGNORECASE) and QUANTITATIVE_VALUE_RE.search(line):
            return True
        return False
    if QUANTITATIVE_VALUE_RE.search(line):
        return True
    if BARE_HEADING_RE.match(line):
        return False
    return False


def extract_facts(
    source_path: Path,
    part: str | None = None,
    required_keys: list[str] | None = None,
    custom_spec: dict[str, dict[str, Any]] | None = None,
    max_matches_per_fact: int = 8,
    strict: bool = False,
) -> tuple[int, dict[str, Any]]:
    rc, text, src_info = extract_text_from_source(source_path)
    if rc == EXIT_TOOL_MISSING:
        return EXIT_TOOL_MISSING, {
            "status": "TOOL_MISSING_FAIL_CLOSED",
            "source": str(source_path),
            "error": src_info,
        }

    fact_defs = dict(DEFAULT_FACT_PATTERNS)
    if custom_spec:
        fact_defs.update(custom_spec)

    req_list = required_keys if required_keys else list(fact_defs.keys())

    if text is None or text == "":
        facts_out = {
            key: {
                "status": "CANNOT_VERIFY",
                "description": fact_defs.get(key, {}).get("description", ""),
                "reason": src_info,
                "matches": [],
            }
            for key in fact_defs
        }
        return EXIT_INCOMPLETE, {
            "status": "CANNOT_VERIFY",
            "part": part or source_path.stem,
            "source": str(source_path),
            "source_sha256": _sha256_file(source_path) if source_path.is_file() else None,
            "reason": src_info,
            "missing_required_facts": req_list,
            "facts": facts_out,
        }

    indexed = index_pages_and_lines(text)
    total_pages = max((p for p, _, _ in indexed), default=1)
    facts_out: dict[str, Any] = {}

    for key, fdef in fact_defs.items():
        try:
            compiled = [re.compile(pat, re.IGNORECASE) for pat in fdef.get("patterns", [])]
        except re.error as exc:
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "error": f"Invalid custom regex pattern in fact '{key}': {exc}",
            }
        req_quant = bool(fdef.get("require_quantitative", True))
        allow_pin = bool(fdef.get("allow_pin_table", False))
        matches: list[dict[str, Any]] = []
        distinct_pins: set[str] = set()
        rejected_headings: list[dict[str, Any]] = []
        seen_lines: set[int] = set()

        THERMAL_UNIT_RE = re.compile(r"(?:°\s*C|C|K)\s*/\s*W\b", re.IGNORECASE)
        THERMAL_NUM_RE = re.compile(r"(?<![A-Za-z0-9_])\d+(?:\.\d+)?(?![A-Za-z0-9_])")
        THERMAL_PARAM_RE = re.compile(
            r"(?:R[_\s]?(?:θ|theta|Θ)?J[ABC]|Ψ[_\s]?J[TB]|Psi[_\s]?J[TB]|junction[- ]to[- ](?:ambient|case|board))",
            re.IGNORECASE,
        )

        for idx, (page_num, line_num, line_text) in enumerate(indexed):
            if line_num in seen_lines:
                continue
            if any(rx.search(line_text) for rx in compiled):
                seen_lines.add(line_num)
                if _is_grounded_evidence_line(line_text, req_quant, allow_pin):
                    row_pins = _extract_pin_numbers_from_row(line_text) if allow_pin else []
                    distinct_pins.update(row_pins)
                    matches.append(
                        {
                            "page": page_num,
                            "line": line_num,
                            "quote": line_text.strip()[:240],
                        }
                    )
                    if len(matches) >= max_matches_per_fact:
                        break
                elif key == "thermal_resistance" and not BARE_HEADING_RE.match(line_text):
                    # Multi-line table support for R_thetaJA / R_thetaJC spanning adjacent lines on the same page
                    # Case A: param/description on line i, value + °C/W (or number) on line i+1/i+2
                    # Case B: column header with °C/W on lines i-3..i-1, param + numeric value on line i
                    joined_quote = None
                    if THERMAL_PARAM_RE.search(line_text):
                        for off in (1, 2):
                            if idx + off < len(indexed):
                                p2, l2, t2 = indexed[idx + off]
                                if p2 == page_num and not PAGE_FOOTER_NOISE_RE.search(t2):
                                    combined = f"{line_text.strip()} | {t2.strip()}"
                                    if QUANTITATIVE_VALUE_RE.search(combined) and THERMAL_UNIT_RE.search(combined):
                                        joined_quote = combined[:240]
                                        seen_lines.add(l2)
                                        break
                        if joined_quote is None and THERMAL_NUM_RE.search(line_text):
                            for off in (1, 2, 3):
                                if idx - off >= 0:
                                    p0, _, t0 = indexed[idx - off]
                                    if p0 == page_num and THERMAL_UNIT_RE.search(t0):
                                        joined_quote = f"{t0.strip()} | {line_text.strip()}"[:240]
                                        break
                    if joined_quote is not None:
                        matches.append(
                            {
                                "page": page_num,
                                "line": line_num,
                                "quote": joined_quote,
                                "multiline": True,
                            }
                        )
                        if len(matches) >= max_matches_per_fact:
                            break
                    elif len(rejected_headings) < 4:
                        rejected_headings.append(
                            {
                                "page": page_num,
                                "line": line_num,
                                "quote": line_text.strip()[:160],
                                "reason": "Matched keyword/heading or page footer without quantitative value+unit or valid pin-table row",
                            }
                        )
                elif len(rejected_headings) < 4:
                    rejected_headings.append(
                        {
                            "page": page_num,
                            "line": line_num,
                            "quote": line_text.strip()[:160],
                            "reason": "Matched keyword/heading or page footer without quantitative value+unit or valid pin-table row",
                        }
                    )

        min_req_matches = int(fdef.get("min_matches", 1))
        enough_evidence = (len(matches) >= min_req_matches) and (
            not allow_pin or len(distinct_pins) >= min_req_matches
        )
        if enough_evidence:
            facts_out[key] = {
                "status": "VERIFIED",
                "description": fdef.get("description", ""),
                "match_count": len(matches),
                **({"distinct_pins_found": sorted(distinct_pins)} if allow_pin else {}),
                "matches": matches,
            }
        elif len(matches) > 0:
            facts_out[key] = {
                "status": "PARTIAL",
                "description": fdef.get("description", ""),
                "reason": (
                    f"Only {len(distinct_pins) if allow_pin else len(matches)} verified "
                    f"{'distinct pin(s)' if allow_pin else 'match(es)'} found for '{key}' "
                    f"(requires >= {min_req_matches} for full verification; cross-check against official table/figure)."
                ),
                "match_count": len(matches),
                **({"distinct_pins_found": sorted(distinct_pins)} if allow_pin else {}),
                "matches": matches,
            }
        else:
            reason = (
                f"Only heading/non-quantitative text matched '{key}' in {source_path.name}; "
                "quantitative specification value+unit or pin table required."
                if rejected_headings
                else f"No verbatim match found for '{key}' in {source_path.name}; do NOT guess."
            )
            facts_out[key] = {
                "status": "CANNOT_VERIFY",
                "description": fdef.get("description", ""),
                "reason": reason,
                "match_count": 0,
                "matches": [],
                "rejected_heading_matches": rejected_headings,
            }

    missing_required = [
        k for k in req_list if k not in facts_out or facts_out[k]["status"] != "VERIFIED"
    ]
    overall_status = "VERIFIED" if not missing_required else "CANNOT_VERIFY"
    exit_code = EXIT_INCOMPLETE if (strict and missing_required) else EXIT_VERIFIED

    return exit_code, {
        "status": overall_status,
        "strict": strict,
        "part": part or source_path.stem,
        "source": str(source_path),
        "source_type": src_info,
        "source_sha256": _sha256_file(source_path),
        "pages_indexed": total_pages,
        "required_facts": req_list,
        "missing_required_facts": missing_required,
        "facts": facts_out,
    }


def run_self_test() -> int:
    with tempfile.TemporaryDirectory(prefix="ds_facts_test_") as td:
        root = Path(td)
        complete_txt = root / "generic_ic_excerpt.txt"
        complete_txt.write_text(
            (
                "Page 1: Absolute Maximum Ratings\n"
                "Supply voltage VDD: -0.3 V to 3.6 V; Junction temperature Tj max = 125 °C\n"
                "Recommended operating voltage range: 2.7 V to 3.6 V, ambient -40 °C to +85 °C\n"
                "Thermal resistance R_thetaJA = 42 °C/W on 4-layer JEDEC PCB\n"
                "\f"
                "Page 2: Pin Configuration and Electrical Characteristics\n"
                "1   VDD    PWR   Main supply input\n"
                "2   EN     IN    Active-high enable\n"
                "High-level input voltage V_IH = 0.7 * VDD; Low-level input voltage V_IL = 0.3 * VDD\n"
                "Maximum input transition rise/fall rate dt/dv <= 10 ns/V at 3.3 V\n"
                "\f"
                "Page 3: Power-On Reset and Sequencing\n"
                "Power-on reset delay time = 15 ms after VDD crosses UVLO threshold 2.55 V.\n"
            ),
            encoding="utf-8",
        )

        # Heading-only document MUST NOT be verified!
        heading_only_txt = root / "heading_only.txt"
        heading_only_txt.write_text(
            (
                "1. Absolute Maximum Ratings\n"
                "2. Recommended Operating Conditions\n"
                "3. Thermal Resistance\n"
                "4. Pin Configuration\n"
                "See table below for details.\n"
            ),
            encoding="utf-8",
        )

        partial_txt = root / "partial_excerpt.txt"
        partial_txt.write_text(
            "Supply voltage VDD max = 5.5 V\nThermal resistance R_thetaJA = 85 °C/W\n",
            encoding="utf-8",
        )

        empty_txt = root / "scanned_empty.txt"
        empty_txt.write_text("   \n\n  ", encoding="utf-8")

        rc_full, out_full = extract_facts(complete_txt, part="GENERIC-IC-1", strict=True)
        rc_head, out_head = extract_facts(
            heading_only_txt,
            part="HEADING-ONLY",
            required_keys=["abs_max_ratings", "thermal_resistance"],
            strict=True,
        )
        rc_part, out_part = extract_facts(
            partial_txt,
            part="PARTIAL-TEST",
            required_keys=["abs_max_ratings", "power_sequencing_reset"],
            strict=True,
        )
        rc_empty, out_empty = extract_facts(empty_txt, part="SCANNED-TEST", strict=True)

        # Multi-line thermal resistance table (R_thetaJA label on line 1, value+°C/W on line 2; and header-unit table)
        multiline_th_txt = root / "multiline_thermal.txt"
        multiline_th_txt.write_text(
            (
                "Thermal Information\n"
                "Symbol   Parameter                                   QFN-24   Unit\n"
                "R_thetaJA  Junction-to-ambient thermal resistance\n"
                "                                                     46.5     °C/W\n"
                "R_thetaJC  Junction-to-case thermal resistance       18.2\n"
            ),
            encoding="utf-8",
        )
        rc_ml, out_ml = extract_facts(
            multiline_th_txt,
            part="ML-THERMAL-TEST",
            required_keys=["thermal_resistance"],
            strict=True,
        )

        p3_quotes = out_full["facts"]["power_sequencing_reset"]["matches"]
        ok = (
            rc_full == EXIT_VERIFIED
            and out_full["status"] == "VERIFIED"
            and len(p3_quotes) >= 1
            and p3_quotes[0]["page"] == 3
            and rc_head == EXIT_INCOMPLETE
            and out_head["facts"]["abs_max_ratings"]["status"] == "CANNOT_VERIFY"
            and len(out_head["facts"]["abs_max_ratings"]["rejected_heading_matches"]) >= 1
            and rc_part == EXIT_INCOMPLETE
            and "power_sequencing_reset" in out_part["missing_required_facts"]
            and rc_empty == EXIT_INCOMPLETE
            and out_empty["status"] == "CANNOT_VERIFY"
            and rc_ml == EXIT_VERIFIED
            and out_ml["facts"]["thermal_resistance"]["status"] == "VERIFIED"
        )
        print(
            json.dumps(
                {
                    "self_test": "PASS" if ok else "FAIL",
                    "complete_case": {
                        "exit_code": rc_full,
                        "status": out_full["status"],
                        "pages_indexed": out_full["pages_indexed"],
                        "sequencing_page": p3_quotes[0]["page"] if p3_quotes else None,
                    },
                    "heading_only_rejected_case": {
                        "exit_code": rc_head,
                        "status": out_head["status"],
                        "missing_required_facts": out_head["missing_required_facts"],
                    },
                    "missing_fact_strict_case": {
                        "exit_code": rc_part,
                        "missing_required_facts": out_part["missing_required_facts"],
                    },
                    "empty_source_strict_case": {
                        "exit_code": rc_empty,
                        "status": out_empty["status"],
                    },
                    "multiline_thermal_case": {
                        "exit_code": rc_ml,
                        "status": out_ml["status"],
                        "match_count": out_ml["facts"]["thermal_resistance"]["match_count"],
                    },
                },
                indent=2,
            )
        )
        return 0 if ok else EXIT_INCOMPLETE


def _main_inner() -> int:
    parser = argparse.ArgumentParser(
        description="Extract page-cited quantitative verbatim datasheet facts with fail-closed CANNOT_VERIFY gate."
    )
    parser.add_argument("--input", type=Path, help="Path to datasheet PDF or pdftotext cache .txt")
    parser.add_argument("--part", help="Component MPN / identifier")
    parser.add_argument(
        "--require",
        help="Comma-separated required fact keys (default: all built-in + custom keys)",
    )
    parser.add_argument(
        "--spec",
        type=Path,
        help="Optional JSON file defining custom {fact_key: {description, patterns: [...]}}",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit 4 (VALIDATION_INCOMPLETE) if any required fact is CANNOT_VERIFY",
    )
    parser.add_argument("--out", type=Path, help="Optional output file path for datasheet_facts.json")
    parser.add_argument("--self-test", action="store_true", help="Run built-in grounding & heading-rejection self-tests")
    args = parser.parse_args()

    if args.self_test:
        return run_self_test()

    if not args.input:
        parser.error("--input is required unless --self-test is specified")

    custom_spec = None
    if args.spec:
        try:
            custom_spec = json.loads(args.spec.read_text(encoding="utf-8"))
        except Exception as exc:
            print(json.dumps({"status": "VALIDATION_INCOMPLETE", "error": f"Invalid --spec JSON: {exc}"}))
            return EXIT_INCOMPLETE

    req_keys = [k.strip() for k in args.require.split(",") if k.strip()] if args.require else None
    rc, result = extract_facts(
        source_path=args.input,
        part=args.part,
        required_keys=req_keys,
        custom_spec=custom_spec,
        strict=args.strict,
    )
    payload = json.dumps(result, indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(payload + "\n", encoding="utf-8")
    print(payload)
    return rc


def main() -> int:
    try:
        return _main_inner()
    except SystemExit:
        raise
    except Exception as exc:
        print(json.dumps({"status": "ERROR", "exit_code": EXIT_INCOMPLETE, "error": f"{type(exc).__name__}: {exc}"}))
        return EXIT_INCOMPLETE


if __name__ == "__main__":
    sys.exit(main())

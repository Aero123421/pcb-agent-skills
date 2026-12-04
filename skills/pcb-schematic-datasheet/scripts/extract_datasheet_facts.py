#!/usr/bin/env python3
"""Verbatim datasheet fact extractor with L1-L6 extraction ladder, visual attestation, and fail-closed gates.

Extracts hardware-critical parameters from PDF datasheets or cached text extracts, attaching exact
page numbers, line numbers, and verbatim quotes to every fact.

v7.0.0 L1-L6 Extraction Ladder:
  - L1: `pdftotext` raw text
  - L2: `pdftotext -layout` layout-preserving text
  - L3: `pdftotext -bbox-layout` XML word-coordinate table reconstruction (Y-row & X-column clustering)
  - L4: Geometric pinout diagram reconstruction (pairs standalone pin numbers with adjacent pin names)
  - L5: `--symbol-file` + `--symbol-name` `symbol_text_concordance` (>=80% concordance + matching pin count)
  - L6: `--render-unresolved-pages <dir>` visual evidence packet via `pdftoppm -png -r 150`
        (`EVIDENCE_PACKET_READY`, `blocking_scope: "part"`, `continue: true`, `DO_NOT_ABORT_DESIGN`)
  - `--attest <pinmap.json> --page <N>`: deterministic visual transcription verifier
        (2 independent sources -> `VERIFIED_BY_TRANSCRIPTION` exit 0; 1 source -> `PARTIAL_SINGLE_SOURCE`;
         SHA-256 mismatch -> exit 5 `UNSOUND_TAMPER`; pin mismatch -> exit 3 `DESIGN_VIOLATION`).

Anti-hallucination / anti-reward-hacking rules:
  - Never guesses missing specifications: ungrounded facts emit `status: "CANNOT_VERIFY"`.
  - Bare section headings WITHOUT quantitative values + engineering units or a structured pin-table row
    are REJECTED and cannot satisfy `VERIFIED`.
  - Page footers, EC channel/bank rows, Recommended Operating Tj rows are strictly rejected.

Semantic exit codes:
    0 = VERIFIED / VERIFIED_BY_TRANSCRIPTION (or EVIDENCE_PACKET_READY / PARTIAL_SINGLE_SOURCE under --tool-mode)
    1 = TOOL_MISSING_FAIL_CLOSED (`pdftotext` or `pdftoppm` missing when needed)
    3 = DESIGN_VIOLATION (attestation pin count/contiguity/symbol mismatch)
    4 = VALIDATION_INCOMPLETE (required facts CANNOT_VERIFY under --strict, or unreadable PDF)
    5 = UNSOUND_TAMPER (attestation pdf_sha256 / png_sha256 mismatch)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import unicodedata
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any


def _report_json(report: dict[str, Any], exit_code: int) -> str:
    """Serialize a CLI report, preserving the gate's native result fields."""
    report = dict(report)
    report["tool_sha256"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    report["exit_code"] = exit_code
    report.setdefault("status", report.get("self_test", "ERROR" if exit_code else "PASS"))
    facts = report.get("facts", {})
    findings = report.setdefault(
        "findings",
        [
            {"fact": key, "status": facts.get(key, {}).get("status", "CANNOT_VERIFY")}
            for key in report.get("missing_required_facts", [])
        ],
    )
    if not findings and (exit_code or report.get("error")):
        findings = [
            {
                "code": report.get("reason", report.get("code", report["status"])),
                "detail": report.get("error") or report.get("detail") or report["status"],
            }
        ]
        report["findings"] = findings
    report.setdefault("summary", {"finding_count": len(findings)})
    return json.dumps(report, indent=2)


EXIT_VERIFIED = 0
EXIT_TOOL_MISSING = 1
EXIT_DESIGN_VIOLATION = 3
EXIT_INCOMPLETE = 4
EXIT_UNSOUND_TAMPER = 5

EXAMPLE_SPEC = r"""{
  "_example_template": true,
  "settling_time": {
    "description": "Output settling time",
    "patterns": ["settling\\s+time"],
    "require_quantitative": true
  }
}"""


def _has_example_template_flag(obj: Any) -> bool:
    if isinstance(obj, dict):
        if obj.get("_example_template") is True:
            return True
        return any(_has_example_template_flag(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_has_example_template_flag(v) for v in obj)
    return False


# A quantitative engineering value + unit, ratio, or explicit numeric limit
QUANTITATIVE_VALUE_RE = re.compile(
    r"(?:"
    r"[+-]?\d+(?:\.\d+)?\s*(?:"
    r"kV(?:rms|pk|dc|ac)?|mV|uV|µV|μV|V(?:rms|pk|dc|ac)?|"
    r"mA|uA|µA|μA|nA|A(?:rms|pk|dc)?|"
    r"mW|uW|µW|μW|W|"
    r"°C/W|C/W|K/W|°C|K\b|"
    r"MΩ|kΩ|mΩ|Ω|MOhm|kOhm|mOhm|Ohm|"
    r"GHz|MHz|kHz|Hz|"
    r"ms|us|µs|μs|ns|ps|s\b|"
    r"ns/V|V/us|V/µs|V/μs|V/ns|V/ms|"
    r"uF|µF|μF|nF|pF|mF|F\b|"
    r"uH|µH|μH|nH|mH|H\b|"
    r"mm|mil|um|µm|μm|cm|in\b|"
    r"dBm|dBc|dB|ppm|%"
    r")\b"
    r"|\b\d+(?:\.\d+)?\s*[*×x]\s*V(?:DD|CC|IN|IO|BAT|BUS)\b"
    r"|(?:<=|>=|±|<|>|=)\s*[+-]?\d+(?:\.\d+)?\s*(?:k?V(?:rms|ac|dc)?|mV|A|mA|uA|µA|μA|W|mW|°C|C|ns|us|µs|μs|ms|MHz|kHz|Hz|%|mm|Ω|Ohm)"
    r")",
    re.IGNORECASE,
)

# Page footer / header noise detector
PAGE_FOOTER_NOISE_RE = re.compile(
    r"(?:"
    r"\b\d{1,3}\s+of\s+\d{1,3}\b"
    r"|\b\d{1,3}\s*/\s*\d{1,3}\s*$"
    r"|\bpage\s+\d{1,3}\b"
    r"|©|\bcopyright\b"
    r"|\b(?:january|february|march|april|may|june|july|august|september|october|november|december)\s+(?:19|20)\d\d\b"
    r"|\brev(?:ision)?\.?\s+(?:[0-9][a-z0-9.\-]*|[a-z])\b"
    r"|\bwww\.[a-z0-9.\-]+"
    r"|\bsubmit\s+document\s+feedback\b"
    r"|\bproduct\s+folder\s+links\b"
    r"|\ball\s+rights\s+reserved\b"
    r"|\bdocument\s+number\b"
    r")",
    re.IGNORECASE,
)

FOOTER_METADATA_WORD_RE = re.compile(
    r"\b(?:ORDER|STATUS|ISSUE|DATE|COPYRIGHT|CONFIDENTIAL|PRELIMINARY|PROPRIETARY|"
    r"DISCLAIMER|SHEET|DRAWN|APPROVED|CHECKED|DOCUMENT|LITERATURE|PAGE|WWW)\b",
    re.IGNORECASE,
)

NON_PIN_NAME_STOPWORDS = {
    "OF", "PAGE", "REV", "TO", "IN", "ON", "AT", "BY", "FOR", "THE", "AND", "OR",
    "JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC",
    "JUNE", "JULY", "MARCH", "APRIL", "TABLE", "FIGURE", "SECTION", "CHAPTER", "APPENDIX",
    "NOTE", "NOTES", "TYP", "MIN", "MAX", "NOM", "PIN", "PINS", "NAME", "NAMES", "TYPE",
    "DESCRIPTION", "DESCRIPTIONS", "FUNCTION", "FUNCTIONS", "TERMINAL", "TERMINALS",
    "SIGNAL", "SIGNALS", "NUMBER", "NO",
    "ORDER", "ORDERING", "STATUS", "ISSUE", "DATE", "SHEET", "DOC", "DOCUMENT",
    "DRAWN", "CHECKED", "APPROVED", "RELEASE", "VERSION", "REVISION", "TITLE",
    "FEEDBACK", "SUBMIT", "PRODUCT", "FOLDER", "LINKS", "CONFIDENTIAL", "PRELIMINARY",
    "COPYRIGHT", "NOTICE", "DISCLAIMER", "MARKING", "PACKAGE", "PACKAGING",
    "CHANNEL", "CHANNELS", "BANK", "BANKS", "STAGE", "STEP", "LEVEL", "GRADE",
    "CLASS", "GROUP", "OPTION", "VARIANT", "CASE", "ITEM", "ITEMS", "ROW", "COL",
    "COLUMN", "UNIT", "UNITS", "SYMBOL", "PARAMETER", "CONDITION", "CONDITIONS",
    "LIMIT", "LIMITS", "TEST", "SPEC", "VALUE", "VALUES", "RATING", "RATINGS",
    "DEVICE", "DEVICES", "SERIES", "FAMILY", "FEATURE", "FEATURES", "APPLICATION",
    "OVERVIEW", "SUMMARY", "GENERAL", "ELECTRICAL", "THERMAL", "MECHANICAL",
    "ABSOLUTE", "MAXIMUM", "RECOMMENDED", "OPERATING", "TYPICAL", "CHARACTERISTICS",
    "DIAGRAM", "SCHEMATIC", "LAYOUT", "CIRCUIT", "REFERENCE", "DESIGN", "BOARD",
    "TOP", "BOTTOM", "VIEW", "SIDE", "MM", "MIL", "UM", "CM", "HZ", "KHZ", "MHZ", "GHZ",
    "MV", "MA", "UA", "UF", "NF", "PF", "OHM", "KW", "MW", "VRMS", "KV",
}

TOC_DOT_LEADER_RE = re.compile(r"(?:\.{3,}|(?:\.\s){3,})")
PIN_SECTION_HEADING_RE = re.compile(
    r"\b(?:pin\s+(?:configuration|functions?|descriptions?|assignments?|list|definitions?|out|table)|"
    r"pinout|terminal\s+(?:functions?|configuration|assignments?|descriptions?)|"
    r"ball\s+assignments?|signal\s+descriptions?)\b",
    re.IGNORECASE,
)
NON_PIN_SECTION_HEADING_RE = re.compile(
    r"\b(?:absolute\s+maximum|recommended\s+operating|electrical\s+characteristics|"
    r"thermal\s+information|typical\s+characteristics|esd\s+ratings|handling\s+ratings|"
    r"typical\s+application|application\s+and\s+implementation|application\s+information|"
    r"detailed\s+description|feature\s+description|layout\s+guidelines|layout\s+example|"
    r"mechanical,\s+packaging|ordering\s+information|package\s+information|"
    r"device\s+and\s+documentation\s+support|revision\s+history)\b",
    re.IGNORECASE,
)

PIN_NUMBER = r"(\d{1,3}|[A-Z]\d{1,2})"
PIN_NAME = r"((?=[A-Z0-9_/+\-#~]*[A-Z])[A-Z0-9_/+\-#~]{1,24})"
PIN_TYPE_STRICT = (
    r"(?:I/O|INPUT/OUTPUT|INPUT|Input|OUTPUT|Output|ANALOG|Analog|DIGITAL|Digital|"
    r"IO|IN|OUT|I|O|P|S|PWR|POWER|Power|GND|GROUND|Ground|AI|AO|BI|NC|OD|PP|DI|DO)(?=\s|$)"
)
PIN_TYPE_TABLE = (
    r"(?:I/O|INPUT/OUTPUT|INPUT|Input|OUTPUT|Output|ANALOG|Analog|DIGITAL|Digital|"
    r"IO|IN|OUT|I|O|P|S|PWR|POWER|Power|GND|GROUND|Ground|AI|AO|BI|NC|OD|PP|DI|DO|[–—\-])(?=\s|$)"
)
PIN_TABLE_SINGLE_RE = re.compile(rf"^\s*(?:Pin\s*)?{PIN_NUMBER}\s+{PIN_NAME}\s+{PIN_TYPE_STRICT}")
PIN_TABLE_SINGLE_IN_TABLE_RE = re.compile(rf"^\s*(?:Pin\s*)?{PIN_NUMBER}\s+{PIN_NAME}\s+{PIN_TYPE_TABLE}")
PIN_TABLE_NAME_FIRST_RE = re.compile(rf"^\s*{PIN_NAME}\s+{PIN_NUMBER}\s+{PIN_TYPE_TABLE}")
PIN_TABLE_COLON_RE = re.compile(rf"^\s*Pin\s+{PIN_NUMBER}\s*[:\-]\s*{PIN_NAME}(?=\s|$)")
PIN_TABLE_MULTI_RE = re.compile(
    r"^\s*(\d{1,3})\s+([A-Z][A-Z0-9_/+\-#~]{1,16})\s+(\d{1,3})\s+([A-Z][A-Z0-9_/+\-#~]{1,16})(?=\s|$)",
)

PIN_NUMBER_HEADING = r"(?:PIN|TERMINAL)(?:\s+(?:NO\.?|NUMBER)|\s*#)?"
PIN_NAME_HEADING = r"(?:(?:PIN|TERMINAL|SIGNAL)\s+)?NAME"
PIN_HEADER_RE = re.compile(
    rf"^\s*(?:{PIN_NUMBER_HEADING}\s+{PIN_NAME_HEADING}|{PIN_NAME_HEADING}\s+{PIN_NUMBER_HEADING})"
    r"(?:\s+(?:TYPE|I/O|DESCRIPTION|FUNCTION).*)?\s*$",
    re.I,
)
PIN_PAIR_RE = re.compile(rf"^\s*{PIN_NUMBER}\s+{PIN_NAME}\s*$")
REFDES_PAIR_RE = re.compile(r"^[CRLDFQUJ]\d{1,3}$")
TITLE_PROSE_RE = re.compile(r"^[A-Z][a-z]{2,}$")

UNIT_AFTER_NUM_RE = re.compile(
    r"^(?:mm|mil|um|µm|μm|cm|in|m?V(?:rms|pk|pp|dc|ac)?|kV(?:rms|pk|pp|dc|ac)?|m?A|uA|µA|μA|nA|"
    r"m?W|kW|°C|C/W|K/W|Hz|kHz|MHz|GHz|ns|us|µs|μs|ms|s|mF|uF|µF|μF|nF|pF|uH|µH|μH|nH|mH|"
    r"Ω|Ω|kΩ|MΩ|GΩ|k?Ohm|MOhm|dB|ppm|%|of|bits?|pins?|leads?)$",
    re.IGNORECASE,
)
HYPHEN_UNIT_AFTER_NUM_RE = re.compile(
    r"^\s*[-–—]\s*(?:nF|pF|uF|µF|μF|mF|F|nH|uH|µH|μH|mH|H|kΩ|MΩ|GΩ|Ω|Ω|k?Ohm|MOhm|"
    r"GHz|MHz|kHz|Hz|kV|mV|V(?:rms|pk|pp|dc|ac)?|mA|uA|µA|μA|nA|A|mm|cm|mil|um|µm|μm|"
    r"mW|kW|W|ns|us|µs|μs|ms|s|dB|ppm|bits?|pins?|leads?)\b",
    re.IGNORECASE,
)
FIG_TABLE_PREFIX_RE = re.compile(r"(?:Figure|Fig\.?|Table|Section|Equation|Eq\.?)\s+\d+\s*[-–—]\s*$", re.IGNORECASE)
PKG_PIN_COUNT_RE = re.compile(
    r"(?:"
    r"\b(\d{1,3})\s*[-]?\s*(?:pin|lead|terminal|ball|pad)s?\b"
    r"(?!\s+(?:configuration|configurations|function|functions|assignment|assignments|"
    r"description|descriptions|definition|definitions|table|list|diagram|out|"
    r"information|details|summary|layout|map|mapping|numbering)\b)"
    r"|\b(?:LQFP|TQFP|QFP|QFN|VQFN|UFQFN|WQFN|DFN|UDFN|WSON|USON|SOIC|SOP|SSOP|TSSOP|MSOP|DIP|PDIP|BGA|FBGA|TFBGA|UFBGA|WLCSP|PLCC|SOT-?23|SOT-?223)[-\s]?(\d{1,3})\b"
    r")",
    re.IGNORECASE,
)

BOM_REFDES_TOKEN_RE = re.compile(r"^(?:[CRLUJDQF]|FB|TP)\d{1,3}$", re.IGNORECASE)
REG_BIT_TOKEN_RE = re.compile(r"^(?:BIT\d+|REG\d+|RSVD\d*|RESERVED|BOM|QTY|REFDES|ITEM)$", re.IGNORECASE)
ATTEST_PIN_NAME_RE = re.compile(r"^(?=.{1,32}$)[A-Za-z0-9_/+\-#~.()\[\]{}]+(?: [A-Za-z0-9_/+\-#~.()\[\]{}]+)*$")
ISOLATION_VOLTAGE_RE = re.compile(
    r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(k)?V\s*_?(rms|ac|dc|pk|peak|iotm|iorm)?(?![A-Za-z0-9])(?!\s*/)",
    re.IGNORECASE,
)


def _is_valid_pin_name(raw_name: str, *, in_pin_section: bool) -> bool:
    up = raw_name.strip().upper()
    if not up or up in NON_PIN_NAME_STOPWORDS or re.fullmatch(r"\d+", up):
        return False
    if TITLE_PROSE_RE.fullmatch(raw_name.strip()):
        return False
    if len(up) == 1 and not in_pin_section:
        return False
    if not re.search(r"[A-Z]", up):
        return False
    return True


def _is_valid_pin_number(raw_num: str, *, in_pin_section: bool) -> bool:
    up = raw_num.strip().upper()
    if up.isdecimal():
        val = int(up)
        return 1 <= val <= 512
    # Alphanumeric BGA ball IDs (e.g. A1, C4) only accepted inside an explicit pin table
    return in_pin_section and bool(re.fullmatch(r"[A-Z]{1,2}\d{1,2}", up))


def _is_footer_line(
    line: str, *, page_line_num: int = 0, page_total_lines: int = 0, blank_gap_before: int = 0
) -> bool:
    if PAGE_FOOTER_NOISE_RE.search(line):
        return True
    meta_hits = {w.upper() for w in FOOTER_METADATA_WORD_RE.findall(line)}
    if len(meta_hits) >= 2 and len(line.strip()) <= 80:
        return True
    if page_total_lines >= 20 and page_line_num >= int(0.85 * page_total_lines):
        if meta_hits or blank_gap_before >= 12:
            return True
    return False


def _extract_pin_numbers_from_row(line: str, *, in_pin_section: bool = False) -> list[str]:
    """Return extracted pin numbers from a validated pin-table row, or [] if line is footer/prose noise."""
    if _is_footer_line(line):
        return []
    single_rx = PIN_TABLE_SINGLE_IN_TABLE_RE if in_pin_section else PIN_TABLE_SINGLE_RE
    m = single_rx.search(line)
    if m:
        pnum, pname = m.group(1).upper(), m.group(2)
        if not (REFDES_PAIR_RE.fullmatch(pnum) and REFDES_PAIR_RE.fullmatch(pname.upper())):
            if _is_valid_pin_number(pnum, in_pin_section=in_pin_section) and _is_valid_pin_name(
                pname, in_pin_section=in_pin_section
            ):
                return [pnum]
    if in_pin_section:
        m = PIN_TABLE_NAME_FIRST_RE.match(line)
        if m:
            pname, pnum = m.group(1), m.group(2).upper()
            if not (REFDES_PAIR_RE.fullmatch(pnum) and REFDES_PAIR_RE.fullmatch(pname.upper())):
                if _is_valid_pin_number(pnum, in_pin_section=True) and _is_valid_pin_name(
                    pname, in_pin_section=True
                ):
                    return [pnum]
    m = PIN_TABLE_COLON_RE.search(line)
    if m:
        pnum, pname = m.group(1).upper(), m.group(2)
        if _is_valid_pin_number(pnum, in_pin_section=in_pin_section) and _is_valid_pin_name(
            pname, in_pin_section=in_pin_section
        ):
            return [pnum]
    if in_pin_section:
        m = PIN_TABLE_MULTI_RE.search(line)
        if m:
            p1, n1, p2, n2 = m.group(1).upper(), m.group(2), m.group(3).upper(), m.group(4)
            if (
                _is_valid_pin_number(p1, in_pin_section=True)
                and _is_valid_pin_number(p2, in_pin_section=True)
                and _is_valid_pin_name(n1, in_pin_section=True)
                and _is_valid_pin_name(n2, in_pin_section=True)
                and len(n1) >= 2
                and len(n2) >= 2
            ):
                return [p1, p2]
    return []


BARE_HEADING_RE = re.compile(
    r"^\s*(?:(?:section|chapter|table|page)\s+\d+(?:\.\d+)*\s*[:.\-]?\s*|\d+(?:\.\d+)*\.?\s+)?"
    r"[A-Za-z][A-Za-z0-9 /&()\-]{2,80}\s*$",
    re.IGNORECASE,
)

THERMAL_PARAM_RE = re.compile(
    r"(?:\bR[_\s]?(?:θ|theta)?J[ABC](?:\([a-z]+\))?\b|(?:θ|theta)[_\s]?J[ABC](?:\([a-z]+\))?\b|"
    r"(?:Ψ|Psi)[_\s]?J[TB]\b|junction[- ]to[- ](?:ambient|case|board)\b)",
    re.I,
)
THERMAL_UNIT_RE = re.compile(r"(?:°\s*C|C|K)\s*/\s*W\b", re.I)
THERMAL_VALUE_RE = re.compile(r"(?<![\w.-])\d+(?:\.\d+)?\s*" + THERMAL_UNIT_RE.pattern, re.I)
THERMAL_TABLE_NUMBER_RE = re.compile(r"(?:^|\s)\d+(?:\.\d+)?\s*$")
THERMAL_ROW_WITH_NA_RE = re.compile(
    r"(?<![\w.-])\d+(?:\.\d+)?\s+(?:N/A|NA|-|–|—)\s+" + THERMAL_UNIT_RE.pattern, re.I
)
THERMAL_HEADING_RE = re.compile(r"\bthermal\s+(?:information|characteristics|resistance|metrics)\b", re.I)

ABS_MAX_HEADING_RE = re.compile(
    r"\b(?:absolute\s+(?:maximum\s+)?ratings?|maximum\s+ratings?|limiting\s+values?)\b",
    re.I,
)
OTHER_RATINGS_HEADING_RE = re.compile(
    r"\b(?:recommended\s+operating|operating\s+conditions|electrical\s+characteristics|"
    r"thermal\s+information|typical\s+characteristics|esd\s+ratings|handling\s+ratings|"
    r"pin\s+configuration|pin\s+functions|typical\s+application|application\s+information|"
    r"ordering\s+information|package\s+information|revision\s+history)\b",
    re.I,
)
ABS_MAX_INLINE_RE = re.compile(r"\babs(?:olute)?\.?\s*max(?:imum)?\b", re.I)
ABS_MAX_REJECT_RE = re.compile(r"\b(?:typ(?:ical(?:ly)?)?|for\s+example|recommended)\b", re.I)
RATING_LABEL_RE = re.compile(
    r"(?:supply voltage|(?:drain|gate)[- ]to[- ]source voltage|storage temperature|"
    r"(?:operating|maximum) junction|junction temperature)",
    re.I,
)

RATING_ROW_RE = re.compile(r"^\s*(?:[a-z0-9_()+-]+\s+)?" + RATING_LABEL_RE.pattern + r"\b", re.I)

DEFAULT_FACT_PATTERNS: dict[str, dict[str, Any]] = {
    "abs_max_ratings": {
        "description": "Absolute maximum voltage, current, power, and junction temperature limits",
        "require_quantitative": True,
        "patterns": [
            r"absolute\s+(?:maximum\s+)?rating",
            r"limiting\s+values?",
            r"abs\.?\s*max",
            r"(?:supply|input|drain|collector|pin|peak\s+pulse)\s+voltage",
            RATING_LABEL_RE.pattern,
            r"\b(?:Tj|T_J|Tstg|V_?DD|V_?CC|V_?IN|V_?PP|I_?MAX|I_?OL|I_?OH)\b",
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
            r"ns/V|V/us|V/µs|V/μs|(?:Δt/Δv|dt/dv)",
            r"(?:rise|fall|propagation|turn[- ]on|turn[- ]off|dead|startup|reset)\s+(?:time|delay|rate)",
            r"switching\s+frequency|slew\s+rate|clock\s+frequency",
        ],
    },
    "power_sequencing_reset": {
        "description": "Power-on reset, enable/sequencing timing, UVLO, or startup transient constraints",
        "require_quantitative": True,
        "patterns": [
            r"(?:startup|boot|power[- ]on|reset|enable|sequencing).{0,50}(?:delay|time|glitch|pulse|threshold|ms|us|µs|μs|V)",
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
            PIN_TABLE_SINGLE_RE.pattern,
            PIN_TABLE_NAME_FIRST_RE.pattern,
            PIN_TABLE_COLON_RE.pattern,
            PIN_TABLE_MULTI_RE.pattern,
            r"exposed\s+(?:thermal\s+)?pad",
        ],
    },
    "thermal_resistance": {
        "description": "Thermal resistance (R_thetaJA, R_thetaJC, Psi_JT) and max junction temperature",
        "require_quantitative": True,
        "patterns": [
            THERMAL_PARAM_RE.pattern,
            r"thermal\s+(?:resistance|information)",
            THERMAL_UNIT_RE.pattern,
        ],
    },
}

# v7.0.0 optional mechanical connector & isolation facts (always scanned when present; required only when listed in --require)
OPTIONAL_FACT_PATTERNS: dict[str, dict[str, Any]] = {
    "recommended_pcb_thickness_mm": {
        "description": "Connector recommended PCB thickness range (mm)",
        "require_quantitative": True,
        "patterns": [
            r"recommended\s+(?:pcb|p\.?c\.?b\.?|board)\s+thickness",
            r"(?:pcb|p\.?c\.?b\.?|board)\s+thickness",
        ],
    },
    "tht_tail_length_mm": {
        "description": "Through-hole connector solder tail / lead length (mm)",
        "require_quantitative": True,
        "patterns": [
            r"(?:solder\s+)?tail\s+length",
            r"(?:through[- ]hole|tht|dip|post|pc\s+tail)\s+(?:tail\s+|pin\s+|lead\s+)?length",
            r"solder\s+pin\s+length",
        ],
    },
    "isolation_withstand_vrms": {
        "description": "Galvanic isolation withstand voltage rating (Vrms)",
        "require_quantitative": True,
        "patterns": [
            r"(?:isolation|withstand(?:ing)?|dielectric\s+withstand(?:ing)?)\s+voltage",
            r"\bV[_\s]?ISO\b",
            r"(?:reinforced|basic|galvanic)\s+isolation",
        ],
    },
}


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Minimal self-contained KiCad S-expression parser for L5 & --attest
# ---------------------------------------------------------------------------

def _parse_sexpr(text: str) -> list[Any]:
    tokens: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c in " \t\r\n":
            i += 1
        elif c in "()":
            tokens.append(c)
            i += 1
        elif c == '"':
            j = i + 1
            buf = []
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
            if tok.startswith('"') and tok.endswith('"') and len(tok) >= 2:
                stack[-1].append(tok[1:-1])
            else:
                stack[-1].append(tok)
    return root


def _collect_symbol_pins(sym_node: list[Any]) -> dict[str, str]:
    pins: dict[str, str] = {}
    stack = list(sym_node[2:])
    while stack:
        item = stack.pop()
        if not isinstance(item, list) or not item:
            continue
        head = item[0]
        if head == "pin":
            pnum = ""
            pname = ""
            for child in item[1:]:
                if isinstance(child, list) and len(child) >= 2:
                    if child[0] == "number":
                        pnum = str(child[1]).strip()
                    elif child[0] == "name":
                        pname = str(child[1]).strip()
            if pnum:
                pins[pnum] = pname
        elif head == "symbol":
            stack.extend(item[2:])
    return pins


def _extract_symbol_pin_map_local(sym_file: Path, symbol_name: str) -> tuple[dict[str, str] | None, str | None]:
    if not sym_file.is_file():
        return None, f"Symbol file not found: {sym_file}"
    try:
        tree = _parse_sexpr(sym_file.read_text(encoding="utf-8", errors="replace"))
    except Exception as exc:
        return None, f"Failed to parse symbol file {sym_file}: {exc}"

    sym_nodes: dict[str, list[Any]] = {}
    extends_map: dict[str, str] = {}
    for top in tree:
        if not isinstance(top, list) or not top or top[0] != "kicad_symbol_lib":
            continue
        for child in top[1:]:
            if isinstance(child, list) and len(child) >= 2 and child[0] == "symbol":
                sname = str(child[1])
                sym_nodes[sname] = child
                for sub in child[2:]:
                    if isinstance(sub, list) and len(sub) >= 2 and sub[0] == "extends":
                        extends_map[sname] = str(sub[1])

    target = symbol_name
    if target not in sym_nodes and ":" in target:
        short = target.split(":", 1)[1]
        if short in sym_nodes:
            target = short
    if target not in sym_nodes:
        for k in sym_nodes:
            if k.endswith(":" + target):
                target = k
                break
    if target not in sym_nodes:
        return None, f"Symbol '{symbol_name}' not found in {sym_file}"

    visited: set[str] = set()
    cur: str | None = target
    chain: list[str] = []
    while cur is not None:
        if cur in visited:
            return None, f"Cyclic (extends ...) chain for '{symbol_name}'"
        visited.add(cur)
        if cur not in sym_nodes:
            return None, f"Parent symbol '{cur}' not found in {sym_file}"
        chain.append(cur)
        cur = extends_map.get(cur)

    pins: dict[str, str] = {}
    for sname in reversed(chain):
        pins.update(_collect_symbol_pins(sym_nodes[sname]))
    return pins, None


def _canonical_pin_tokens(raw: str) -> set[str]:
    """Canonicalize pin name tokens while strictly preserving polarity (+/-) and numeric boundaries."""
    s = raw.strip().upper()
    if not s:
        return set()
    s = re.sub(r"~\{([^}]+)\}", r"~\1", s)
    parts = [p.strip() for p in re.split(r"[/,;\s]+", s) if p.strip()]
    out: set[str] = set()
    for p in ([s] if len(parts) > 1 else []) + parts:
        cleaned = re.sub(r"[^A-Z0-9_+\-#~]", "", p)
        if not cleaned:
            continue
        out.add(cleaned)
        if cleaned.startswith("~") and len(cleaned) > 1:
            base = cleaned[1:]
            out.update({f"{base}_N", f"{base}#", f"N{base}", base})
        elif cleaned.endswith("#") and len(cleaned) > 1:
            base = cleaned[:-1]
            out.update({f"{base}_N", f"~{base}", f"N{base}", base})
        elif cleaned.endswith("_N") and len(cleaned) > 2:
            base = cleaned[:-2]
            out.update({f"~{base}", f"{base}#", f"N{base}", base})
    return out


_UNICODE_DASH_TRANS = str.maketrans({
    "\u2010": "-",
    "\u2011": "-",
    "\u2012": "-",
    "\u2013": "-",
    "\u2014": "-",
    "\u2015": "-",
    "\u2212": "-",
})


def _normalize_dashes(text: str) -> str:
    return text.translate(_UNICODE_DASH_TRANS)


def _canonical_strict_tokens(raw: str) -> set[str]:
    """Strict pin token matching for symbol vs attestation (never strips active-low polarity or merges +/-)."""
    s = _normalize_dashes(raw.strip()).upper()
    if not s:
        return set()
    s = re.sub(r"~\{([^}]+)\}", r"~\1", s)
    # Split on multi-function separators (/, ;, ,) while preserving single internal spaces (e.g. "OUT A", "-IN A")
    parts = [p.strip() for p in re.split(r"[/,;]+", s) if p.strip()]
    out: set[str] = set()
    for p in ([s] if len(parts) > 1 else []) + parts:
        p_sp = re.sub(r"\s+", " ", p).strip()
        cleaned_sp = re.sub(r"[^A-Z0-9_+\-#~ ]", "", p_sp).strip()
        cleaned_sp = re.sub(r"\s+", " ", cleaned_sp)
        cleaned = cleaned_sp.replace(" ", "")
        if not cleaned:
            continue
        out.add(cleaned)
        if " " in cleaned_sp:
            out.add(cleaned_sp)
        if cleaned.startswith("~") and len(cleaned) > 1:
            base = cleaned[1:]
            out.update({f"{base}_N", f"{base}#"})
        elif cleaned.endswith("#") and len(cleaned) > 1:
            base = cleaned[:-1]
            out.update({f"{base}_N", f"~{base}"})
        elif cleaned.endswith("_N") and len(cleaned) > 2:
            base = cleaned[:-2]
            out.update({f"~{base}", f"{base}#"})
    return out


# ---------------------------------------------------------------------------
# L1 / L2 text extraction
# ---------------------------------------------------------------------------

def extract_text_from_source(path: Path, *, layout: bool = True) -> tuple[int, str | None, str]:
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
                [pdftotext, *(["-layout"] if layout else []), str(path), "-"],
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
        text = unicodedata.normalize("NFKC", proc.stdout)
        non_ws = len(re.sub(r"\s+", "", text))
        if non_ws < 100:
            return (
                EXIT_INCOMPLETE,
                "",
                f"CANNOT VERIFY: PDF appears scanned/image-only ({non_ws} non-whitespace chars extracted)",
            )
        return EXIT_VERIFIED, text, "pdf_pdftotext_layout" if layout else "pdf_pdftotext"

    text = unicodedata.normalize("NFKC", path.read_text(encoding="utf-8", errors="replace"))
    non_ws = len(re.sub(r"\s+", "", text))
    if non_ws < 20:
        return EXIT_INCOMPLETE, "", "CANNOT VERIFY: text source is empty or unreadable"
    return EXIT_VERIFIED, text, "text_cache"


def _extract_single_pdf_page_text(path: Path, page: int) -> tuple[int, str, str]:
    """Extract text for a single 1-based page from PDF or text cache."""
    if not path.is_file():
        return EXIT_INCOMPLETE, "", f"Input file not found: {path}"
    if path.suffix.lower() == ".pdf":
        pdftotext = shutil.which("pdftotext")
        if not pdftotext:
            return EXIT_TOOL_MISSING, "", "pdftotext not found in PATH"
        try:
            proc = subprocess.run(
                [pdftotext, "-layout", "-f", str(page), "-l", str(page), str(path), "-"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
        except subprocess.TimeoutExpired:
            return EXIT_INCOMPLETE, "", "pdftotext timed out"
        if proc.returncode != 0:
            return EXIT_INCOMPLETE, "", f"pdftotext failed: {(proc.stderr or '').strip()}"
        return EXIT_VERIFIED, unicodedata.normalize("NFKC", proc.stdout), "pdf_page_text"
    raw = unicodedata.normalize("NFKC", path.read_text(encoding="utf-8", errors="replace"))
    pages = raw.split("\f")
    if 1 <= page <= len(pages):
        return EXIT_VERIFIED, pages[page - 1], "text_cache_page"
    return EXIT_INCOMPLETE, "", f"Page {page} out of range (1..{len(pages)})"


# ---------------------------------------------------------------------------
# L3: pdftotext -bbox-layout XML word-coordinate table reconstruction
# ---------------------------------------------------------------------------

def _extract_bbox_pages(pdf_path: Path) -> tuple[int, list[dict[str, Any]], str]:
    """Run `pdftotext -bbox-layout` and parse per-page word bounding boxes."""
    pdftotext = shutil.which("pdftotext")
    if not pdftotext:
        return EXIT_TOOL_MISSING, [], "pdftotext not found in PATH"
    try:
        proc = subprocess.run(
            [pdftotext, "-bbox-layout", str(pdf_path), "-"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
    except subprocess.TimeoutExpired:
        return EXIT_INCOMPLETE, [], "pdftotext -bbox-layout timed out"
    if proc.returncode != 0:
        return EXIT_INCOMPLETE, [], f"pdftotext -bbox-layout failed: {(proc.stderr or '').strip()}"
    return EXIT_VERIFIED, _parse_bbox_xml(proc.stdout), "pdf_bbox_layout"


def _parse_bbox_xml(xml_text: str) -> list[dict[str, Any]]:
    """Parse Poppler `-bbox-layout` XHTML into [{page, width, height, words: [...]}]."""
    doc_start = xml_text.find("<doc")
    doc_end = xml_text.rfind("</doc>")
    if doc_start == -1 or doc_end == -1:
        return []
    snippet = xml_text[doc_start : doc_end + len("</doc>")]
    try:
        root = ET.fromstring(snippet)
    except ET.ParseError:
        return []

    pages: list[dict[str, Any]] = []
    page_num = 0
    for elem in root.iter():
        tag = elem.tag.rsplit("}", 1)[-1]
        if tag != "page":
            continue
        page_num += 1
        try:
            width = float(elem.attrib.get("width", "612"))
            height = float(elem.attrib.get("height", "792"))
        except ValueError:
            width, height = 612.0, 792.0
        words: list[dict[str, Any]] = []
        for sub in elem.iter():
            if sub.tag.rsplit("}", 1)[-1] != "word":
                continue
            txt = unicodedata.normalize("NFKC", (sub.text or "")).strip()
            if not txt:
                continue
            try:
                xmin = float(sub.attrib["xMin"])
                ymin = float(sub.attrib["yMin"])
                xmax = float(sub.attrib["xMax"])
                ymax = float(sub.attrib["yMax"])
            except (KeyError, ValueError):
                continue
            words.append(
                {
                    "text": txt,
                    "xMin": xmin,
                    "yMin": ymin,
                    "xMax": xmax,
                    "yMax": ymax,
                    "xc": 0.5 * (xmin + xmax),
                    "yc": 0.5 * (ymin + ymax),
                    "w": max(0.5, xmax - xmin),
                    "h": max(1.0, ymax - ymin),
                }
            )
        pages.append({"page": page_num, "width": width, "height": height, "words": words})
    return pages


def _group_bbox_words_into_rows(words: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Cluster words by Y-center tolerance and split each row into X-column cells."""
    if not words:
        return []
    med_h = statistics.median(w["h"] for w in words)
    y_tol = max(2.5, 0.45 * med_h)
    col_gap = max(8.0, 1.15 * med_h)

    ordered = sorted(words, key=lambda w: (w["yc"], w["xMin"]))
    raw_rows: list[list[dict[str, Any]]] = []
    row_ycs: list[float] = []

    for w in ordered:
        if raw_rows and abs(w["yc"] - row_ycs[-1]) <= y_tol:
            raw_rows[-1].append(w)
            row_ycs[-1] = sum(item["yc"] for item in raw_rows[-1]) / len(raw_rows[-1])
        else:
            raw_rows.append([w])
            row_ycs.append(w["yc"])

    rows_out: list[dict[str, Any]] = []
    for r_words, r_yc in zip(raw_rows, row_ycs):
        r_words.sort(key=lambda w: w["xMin"])
        cells: list[dict[str, Any]] = []
        cur_words = [r_words[0]]
        for w in r_words[1:]:
            if (w["xMin"] - cur_words[-1]["xMax"]) > col_gap:
                cells.append(
                    {
                        "xMin": cur_words[0]["xMin"],
                        "xMax": cur_words[-1]["xMax"],
                        "xc": 0.5 * (cur_words[0]["xMin"] + cur_words[-1]["xMax"]),
                        "text": " ".join(cw["text"] for cw in cur_words),
                    }
                )
                cur_words = [w]
            else:
                cur_words.append(w)
        cells.append(
            {
                "xMin": cur_words[0]["xMin"],
                "xMax": cur_words[-1]["xMax"],
                "xc": 0.5 * (cur_words[0]["xMin"] + cur_words[-1]["xMax"]),
                "text": " ".join(cw["text"] for cw in cur_words),
            }
        )
        rows_out.append(
            {
                "yc": r_yc,
                "med_h": med_h,
                "cells": cells,
                "line": "   ".join(c["text"] for c in cells),
            }
        )
    return rows_out


def _reconstruct_bbox_text_and_pin_tables(
    bbox_pages: list[dict[str, Any]], max_matches: int = 8
) -> tuple[str, dict[str, str], list[dict[str, Any]], bool]:
    """Reconstruct L3 page text AND extract structured X-column pin-table rows.

    Returns (reconstructed_text, extracted_pin_map, pin_matches, multi_package_ambiguous).
    """
    page_texts: list[str] = []
    extracted_pin_map: dict[str, str] = {}
    pin_matches: list[dict[str, Any]] = []
    multi_package_ambiguous = False

    explicit_pin_col_hdr_re = re.compile(
        r"^(?:pin(?:\s*(?:no\.?|number|#))?|terminal(?:\s*(?:no\.?|#))?|ball|lqfp\d*|qfn\d*|soic\d*|tssop\d*|dfn\d*|bga\d*)$",
        re.IGNORECASE,
    )
    no_col_hdr_re = re.compile(r"^no\.?$", re.IGNORECASE)
    name_col_hdr_re = re.compile(
        r"^(?:(?:pin|terminal|signal)\s+name|name|signal|pin\s+function)$",
        re.IGNORECASE,
    )

    in_pin_section = False
    pin_section_last_page = -1

    for bp in bbox_pages:
        pnum = bp["page"]
        page_h = bp["height"]
        rows = _group_bbox_words_into_rows(bp["words"])
        if in_pin_section and (pnum - pin_section_last_page > 6):
            in_pin_section = False

        lines_for_page: list[str] = []
        prev_yc: float | None = None
        active_pin_xs: list[float] = []
        active_name_xs: list[float] = []

        for r_idx, row in enumerate(rows, start=1):
            yc = row["yc"]
            med_h = row["med_h"]
            line = row["line"]
            if prev_yc is not None and (yc - prev_yc) > 2.2 * med_h:
                blank_count = min(20, int((yc - prev_yc) / max(med_h, 1.0)) - 1)
                lines_for_page.extend([""] * max(1, blank_count))
            prev_yc = yc
            lines_for_page.append(line)

            stripped = line.strip()
            if yc > 0.90 * page_h or _is_footer_line(line, page_line_num=r_idx, page_total_lines=len(rows)):
                active_pin_xs = []
                active_name_xs = []
                continue
            if TOC_DOT_LEADER_RE.search(stripped):
                continue

            is_heading_like = len(stripped) <= 100 and not stripped.startswith("(")
            if is_heading_like and PIN_SECTION_HEADING_RE.search(stripped):
                in_pin_section = True
                pin_section_last_page = pnum
                active_pin_xs = []
                active_name_xs = []
                continue
            if is_heading_like and NON_PIN_SECTION_HEADING_RE.search(stripped):
                in_pin_section = False
                active_pin_xs = []
                active_name_xs = []
                continue

            # Detect structured pin-table header columns by X coordinate.
            # Bare "No." column is ONLY accepted after an explicit pin-section heading.
            cells = row["cells"]
            hdr_pin_xs: list[float] = []
            hdr_name_xs: list[float] = []
            for c in cells:
                ct = c["text"].strip()
                if explicit_pin_col_hdr_re.fullmatch(ct):
                    hdr_pin_xs.append(c["xc"])
                elif in_pin_section and no_col_hdr_re.fullmatch(ct):
                    hdr_pin_xs.append(c["xc"])
                elif name_col_hdr_re.fullmatch(ct):
                    hdr_name_xs.append(c["xc"])
            if hdr_pin_xs and hdr_name_xs:
                in_pin_section = True
                pin_section_last_page = pnum
                if len(hdr_pin_xs) > len(hdr_name_xs):
                    multi_package_ambiguous = True
                active_pin_xs = hdr_pin_xs
                active_name_xs = hdr_name_xs
                continue

            # Extract pin rows using detected column X clusters
            if in_pin_section and active_pin_xs and active_name_xs:
                # Pair each (pin_col_x, nearest name_col_x) to support 1-up and 2-up multi-column tables
                col_tol = max(35.0, 0.08 * bp["width"])
                for p_col_x in active_pin_xs:
                    # Pick nearest name column to this pin column
                    n_col_x = min(active_name_xs, key=lambda nx: abs(nx - p_col_x))
                    p_cell = min(
                        (c for c in cells if abs(c["xc"] - p_col_x) <= col_tol),
                        key=lambda c: abs(c["xc"] - p_col_x),
                        default=None,
                    )
                    n_cell = min(
                        (c for c in cells if abs(c["xc"] - n_col_x) <= col_tol and c is not p_cell),
                        key=lambda c: abs(c["xc"] - n_col_x),
                        default=None,
                    )
                    if p_cell is None or n_cell is None:
                        continue
                    raw_pnum = p_cell["text"].strip().split()[0]
                    raw_pname = n_cell["text"].strip().split()[0]
                    if (
                        _is_valid_pin_number(raw_pnum, in_pin_section=True)
                        and _is_valid_pin_name(raw_pname, in_pin_section=True)
                        and not REG_BIT_TOKEN_RE.fullmatch(raw_pname)
                        and not (REFDES_PAIR_RE.fullmatch(raw_pnum.upper()) and REFDES_PAIR_RE.fullmatch(raw_pname.upper()))
                    ):
                        norm_pin = str(int(raw_pnum)) if raw_pnum.isdecimal() else raw_pnum.upper()
                        if norm_pin not in extracted_pin_map:
                            extracted_pin_map[norm_pin] = raw_pname
                            pin_section_last_page = pnum
                            if len(pin_matches) < max_matches:
                                pin_matches.append(
                                    {
                                        "page": pnum,
                                        "line": r_idx,
                                        "quote": f"{norm_pin}   {raw_pname}   ({stripped[:120]})",
                                        "method": "bbox_column_table",
                                    }
                                )

        page_texts.append("\n".join(lines_for_page))

    # Reject BOM-like tables where >=50% of extracted "pin names" are passive/component RefDes (C1, R1, L1, ...)
    if extracted_pin_map:
        refdes_hits = sum(1 for nm in extracted_pin_map.values() if BOM_REFDES_TOKEN_RE.fullmatch(nm))
        if refdes_hits / len(extracted_pin_map) >= 0.50:
            extracted_pin_map = {}
            pin_matches = []
            multi_package_ambiguous = False

    return "\f".join(page_texts), extracted_pin_map, pin_matches, multi_package_ambiguous


# ---------------------------------------------------------------------------
# L4: Geometric pinout diagram reconstruction
# ---------------------------------------------------------------------------

PINOUT_DIAGRAM_HINT_RE = re.compile(
    r"\b(?:pinout|pin\s+configuration|pin\s+assignment|top\s+view|bottom\s+view|"
    r"lqfp|tqfp|qfn|vqfn|ufqfn|dfn|soic|tssop|ssop|msop|sot-?23|dip|bga|wlcsp)\b",
    re.IGNORECASE,
)


def _extract_l4_geometric_pinout(
    bbox_pages: list[dict[str, Any]], max_matches: int = 8
) -> dict[str, Any] | None:
    """Reconstruct pinout mappings from geometric package diagrams on pinout pages."""
    best_result: dict[str, Any] | None = None
    best_count = 0

    for bp in bbox_pages:
        pnum = bp["page"]
        page_w = bp["width"]
        page_h = bp["height"]
        words = bp["words"]
        if len(words) < 6:
            continue

        rows = _group_bbox_words_into_rows(words)
        toc_lines = sum(1 for r in rows if TOC_DOT_LEADER_RE.search(r["line"]))
        if toc_lines >= 3:
            continue

        page_text = "\n".join(r["line"] for r in rows)
        has_hint = bool(PINOUT_DIAGRAM_HINT_RE.search(page_text))
        if not has_hint:
            continue
        if re.search(
            r"\b(?:register\s+map|bit\s+field|reset\s+value|bill\s+of\s+materials|reference\s+designator)\b",
            page_text,
            re.IGNORECASE,
        ) and not re.search(r"\b(?:pinout|top\s+view|bottom\s+view|pin\s+configuration)\b", page_text, re.IGNORECASE):
            continue

        # Filter body words (exclude top/bottom header/footer bands)
        body_words = [
            w for w in words if (0.06 * page_h) <= w["yc"] <= (0.90 * page_h)
        ]
        if len(body_words) < 6:
            continue
        med_h = statistics.median(w["h"] for w in body_words)

        # Exclude words on footer-like rows
        footer_ycs = [r["yc"] for r in rows if _is_footer_line(r["line"])]
        body_words = [
            w for w in body_words if not any(abs(w["yc"] - fyc) <= max(4.0, 0.6 * med_h) for fyc in footer_ycs)
        ]

        # Identify standalone integer pin-number tokens (exclude numbers next to engineering units)
        pin_num_tokens: list[dict[str, Any]] = []
        pin_name_tokens: list[dict[str, Any]] = []
        for w in body_words:
            txt = w["text"].strip()
            if re.fullmatch(r"\d{1,3}", txt) and 1 <= int(txt) <= 256:
                # Reject if immediately followed on same Y row by a unit word ("1.6 mm", "5 V", "1 of 18")
                has_unit_neighbor = any(
                    other is not w
                    and abs(other["yc"] - w["yc"]) <= max(4.0, 0.6 * med_h)
                    and 0.0 <= (other["xMin"] - w["xMax"]) <= max(14.0, 1.8 * med_h)
                    and UNIT_AFTER_NUM_RE.fullmatch(other["text"].strip())
                    for other in body_words
                )
                if not has_unit_neighbor:
                    pin_num_tokens.append(w)
            elif (
                len(txt) <= 24
                and txt == txt.upper()
                and re.fullmatch(r"[A-Z0-9_/+\-#~]+", txt)
                and _is_valid_pin_name(txt, in_pin_section=True)
                and not BOM_REFDES_TOKEN_RE.fullmatch(txt)
                and not REG_BIT_TOKEN_RE.fullmatch(txt)
            ):
                pin_name_tokens.append(w)

        if len(pin_num_tokens) < 2 or len(pin_name_tokens) < 2:
            continue

        paired: dict[str, tuple[str, float, float]] = {}

        # 1. Vertical package sides (Left / Right columns of pin numbers)
        v_tol_x = max(10.0, 1.4 * med_h)
        v_clusters: list[list[dict[str, Any]]] = []
        for tok in sorted(pin_num_tokens, key=lambda t: (t["xc"], t["yc"])):
            placed = False
            for cl in v_clusters:
                cl_xc = sum(t["xc"] for t in cl) / len(cl)
                if abs(tok["xc"] - cl_xc) <= v_tol_x:
                    cl.append(tok)
                    placed = True
                    break
            if not placed:
                v_clusters.append([tok])

        used_v_ids: set[int] = set()
        for cl in v_clusters:
            if len(cl) < 2:
                continue
            cl.sort(key=lambda t: t["yc"])
            # Require distinct Y rows
            distinct_y = [cl[0]]
            for t in cl[1:]:
                if abs(t["yc"] - distinct_y[-1]["yc"]) > max(3.0, 0.5 * med_h):
                    distinct_y.append(t)
            if len(distinct_y) < 2:
                continue

            # Try pairing left-side names vs right-side names; choose the side with more matches
            side_matches: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {"left": [], "right": []}
            for ptok in distinct_y:
                best_l: tuple[float, dict[str, Any]] | None = None
                best_r: tuple[float, dict[str, Any]] | None = None
                for ntok in pin_name_tokens:
                    if abs(ntok["yc"] - ptok["yc"]) > max(6.5, 0.85 * med_h):
                        continue
                    gap_l = ptok["xMin"] - ntok["xMax"]
                    gap_r = ntok["xMin"] - ptok["xMax"]
                    if 0.5 <= gap_l <= 140.0:
                        if best_l is None or gap_l < best_l[0]:
                            best_l = (gap_l, ntok)
                    if 0.5 <= gap_r <= 140.0:
                        if best_r is None or gap_r < best_r[0]:
                            best_r = (gap_r, ntok)
                if best_l is not None:
                    side_matches["left"].append((ptok, best_l[1]))
                if best_r is not None:
                    side_matches["right"].append((ptok, best_r[1]))

            chosen_side = "left" if len(side_matches["left"]) >= len(side_matches["right"]) else "right"
            if len(side_matches[chosen_side]) >= 2:
                for ptok, ntok in side_matches[chosen_side]:
                    p_str = str(int(ptok["text"]))
                    if p_str not in paired:
                        paired[p_str] = (ntok["text"], ptok["xc"], ptok["yc"])
                        used_v_ids.add(id(ptok))

        # 2. Horizontal package sides (Top / Bottom rows of pin numbers)
        rem_num_tokens = [t for t in pin_num_tokens if id(t) not in used_v_ids]
        h_tol_y = max(10.0, 1.4 * med_h)
        h_clusters: list[list[dict[str, Any]]] = []
        for tok in sorted(rem_num_tokens, key=lambda t: (t["yc"], t["xc"])):
            placed = False
            for cl in h_clusters:
                cl_yc = sum(t["yc"] for t in cl) / len(cl)
                if abs(tok["yc"] - cl_yc) <= h_tol_y:
                    cl.append(tok)
                    placed = True
                    break
            if not placed:
                h_clusters.append([tok])

        for cl in h_clusters:
            if len(cl) < 2:
                continue
            cl.sort(key=lambda t: t["xc"])
            distinct_x = [cl[0]]
            for t in cl[1:]:
                if abs(t["xc"] - distinct_x[-1]["xc"]) > max(4.0, 0.5 * med_h):
                    distinct_x.append(t)
            if len(distinct_x) < 2:
                continue

            side_matches_h: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {"above": [], "below": []}
            for ptok in distinct_x:
                best_a: tuple[float, dict[str, Any]] | None = None
                best_b: tuple[float, dict[str, Any]] | None = None
                for ntok in pin_name_tokens:
                    if abs(ntok["xc"] - ptok["xc"]) > max(14.0, 1.8 * max(ptok["w"], ntok["w"])):
                        continue
                    gap_a = ptok["yMin"] - ntok["yMax"]
                    gap_b = ntok["yMin"] - ptok["yMax"]
                    if 0.5 <= gap_a <= 140.0:
                        if best_a is None or gap_a < best_a[0]:
                            best_a = (gap_a, ntok)
                    if 0.5 <= gap_b <= 140.0:
                        if best_b is None or gap_b < best_b[0]:
                            best_b = (gap_b, ntok)
                if best_a is not None:
                    side_matches_h["above"].append((ptok, best_a[1]))
                if best_b is not None:
                    side_matches_h["below"].append((ptok, best_b[1]))

            chosen_h = "above" if len(side_matches_h["above"]) >= len(side_matches_h["below"]) else "below"
            if len(side_matches_h[chosen_h]) >= 2:
                for ptok, ntok in side_matches_h[chosen_h]:
                    p_str = str(int(ptok["text"]))
                    if p_str not in paired:
                        paired[p_str] = (ntok["text"], ptok["xc"], ptok["yc"])

        if len(paired) >= 4 and has_hint:
            int_keys = sorted(int(k) for k in paired)
            if int_keys == list(range(1, len(int_keys) + 1)):
                if len(paired) > best_count:
                    best_count = len(paired)
                    pin_map = {str(k): paired[str(k)][0] for k in int_keys}
                    matches = [
                        {
                            "page": pnum,
                            "line": 0,
                            "quote": f"Pin {k}: {paired[str(k)][0]} (diagram @ x={paired[str(k)][1]:.1f}, y={paired[str(k)][2]:.1f})",
                            "method": "geometric_pinout_diagram",
                        }
                        for k in int_keys[:max_matches]
                    ]
                    best_result = {
                        "status": "VERIFIED",
                        "description": DEFAULT_FACT_PATTERNS["pin_configuration"]["description"],
                        "method": "geometric_pinout_diagram",
                        "extraction_level": "L4_geometric_pinout",
                        "source_type": "pdf_bbox_geometric_pinout",
                        "match_count": len(matches),
                        "distinct_pins_found": sorted(pin_map.keys()),
                        "pin_map": pin_map,
                        "matches": matches,
                    }

    return best_result


# ---------------------------------------------------------------------------
# L5: symbol_text_concordance
# ---------------------------------------------------------------------------

def _extract_declared_pin_counts(text: str) -> set[int]:
    counts: set[int] = set()
    for m in PKG_PIN_COUNT_RE.finditer(text):
        raw = m.group(1) or m.group(2)
        if raw and raw.isdecimal():
            val = int(raw)
            if 2 <= val <= 512:
                counts.add(val)
    return counts


def _find_token_spans(line: str, tok: str) -> list[tuple[int, int]]:
    """Find boundary-safe character spans of a pin name token in a single line (dash- & space-aware)."""
    if not tok:
        return []
    norm_line = _normalize_dashes(line)
    ntok = _normalize_dashes(tok)

    def _compile_tok(pat_body: str, first_ch: str, last_ch: str) -> re.Pattern[str]:
        left_b = r"(?<![A-Za-z0-9_])" if re.match(r"[A-Za-z0-9_]", first_ch) else r"(?<![A-Za-z0-9_+\-])"
        right_b = r"(?![A-Za-z0-9_])" if re.match(r"[A-Za-z0-9_]", last_ch) else r"(?![A-Za-z0-9_+\-])"
        return re.compile(rf"{left_b}{pat_body}{right_b}", re.IGNORECASE)

    if " " in ntok:
        parts = [re.escape(p) for p in ntok.split() if p]
        if not parts:
            return []
        pat = _compile_tok(r"\s+".join(parts), ntok[0], ntok[-1])
        return [(m.start(), m.end()) for m in pat.finditer(norm_line)]

    if re.search(r"[A-Za-z0-9]", ntok):
        pat = _compile_tok(re.escape(ntok), ntok[0], ntok[-1])
    else:
        pat = re.compile(rf"(?<!\S){re.escape(ntok)}(?!\S)")
    hits = [(m.start(), m.end()) for m in pat.finditer(norm_line)]
    if hits:
        return hits

    # Fallback: match space-collapsed channel pin names (e.g. "OUTA" -> "OUT A", "-INA" -> "-IN A", "GND1" -> "GND 1")
    m_ch = re.fullmatch(r"([+\-~]?[A-Z]{2,}[A-Z0-9_]*)([A-Z]|\d)", ntok)
    if m_ch:
        pat_sp = _compile_tok(rf"{re.escape(m_ch.group(1))}\s+{re.escape(m_ch.group(2))}", ntok[0], ntok[-1])
        return [(m.start(), m.end()) for m in pat_sp.finditer(norm_line)]
    return []


def _find_pin_number_spans(
    line: str, valid_pnums: set[str], pin_name_tokens: set[str] | None = None
) -> list[tuple[str, int, int]]:
    """Find standalone pin-number occurrences on a line (ignoring decimals, Figure/Table refs, and unit values like '3 V' or '47-nF')."""
    hits: list[tuple[str, int, int]] = []
    known_names = pin_name_tokens or set()
    for pnum in valid_pnums:
        pat = re.compile(rf"(?<![A-Za-z0-9_.]){re.escape(pnum)}(?![A-Za-z0-9_.])", re.IGNORECASE)
        for m in pat.finditer(line):
            before = line[: m.start()]
            if FIG_TABLE_PREFIX_RE.search(before):
                continue
            tail_raw = line[m.end() :]
            if HYPHEN_UNIT_AFTER_NUM_RE.match(tail_raw):
                continue
            after = tail_raw.lstrip()
            first_after = after.split()[0].rstrip(",.;:)") if after else ""
            if (
                first_after
                and first_after.upper() not in known_names
                and UNIT_AFTER_NUM_RE.fullmatch(first_after)
            ):
                continue
            hits.append((pnum.upper(), m.start(), m.end()))
    hits.sort(key=lambda t: (t[1], -(t[2] - t[1])))
    return hits


PACKAGE_BLOCK_BOUNDARY_RE = re.compile(
    r"^\s*(?:Figure\s+\d+|Table\s+\d+|Pin\s+Functions\b|Pin\s+Configuration\b|Terminal\s+Functions\b|Package\s+Pinout\b)",
    re.IGNORECASE,
)


def _scan_same_line_pin_bindings(
    lines: list[tuple[int, int, str]],
    pin_map: dict[str, str],
    valid_pnums: set[str],
    name_tokens_by_pnum: dict[str, list[str]],
    pnums_by_canonical_name: dict[str, set[str]],
) -> tuple[set[str], list[dict[str, Any]], dict[str, tuple[int, int, str]]]:
    bound_pins: set[str] = set()
    citations_by_pnum: dict[str, tuple[int, int, str]] = {}
    contradiction_pairs: dict[tuple[str, str], dict[str, Any]] = {}

    all_known_name_toks = set(pnums_by_canonical_name.keys())
    for p_idx, l_idx, line in lines:
        num_spans = _find_pin_number_spans(line, valid_pnums, all_known_name_toks)
        if not num_spans:
            continue

        raw_name_hits: list[tuple[int, int, str]] = []
        seen_toks: set[str] = set()
        for toks in name_tokens_by_pnum.values():
            for tok in toks:
                if tok in seen_toks:
                    continue
                seen_toks.add(tok)
                for ns, ne in _find_token_spans(line, tok):
                    raw_name_hits.append((ns, ne, tok))

        if not raw_name_hits:
            continue

        for up, toks in name_tokens_by_pnum.items():
            my_num_spans = [(s, e) for pn, s, e in num_spans if pn == up]
            if not my_num_spans:
                continue
            matched_on_line = False
            for ns, ne, tok in raw_name_hits:
                if tok not in toks:
                    continue
                n_mid = 0.5 * (ns + ne)
                nearest_pn = min(num_spans, key=lambda t: abs(0.5 * (t[1] + t[2]) - n_mid))[0]
                if nearest_pn == up:
                    matched_on_line = True
                    bound_pins.add(up)
                    citations_by_pnum.setdefault(up, (p_idx, l_idx, line))
                    break

            if not matched_on_line:
                for ns, ne, tok in raw_name_hits:
                    if tok in toks:
                        continue
                    owners = pnums_by_canonical_name.get(tok, set())
                    if not owners or up in owners:
                        continue
                    n_mid = 0.5 * (ns + ne)
                    nearest_pn = min(num_spans, key=lambda t: abs(0.5 * (t[1] + t[2]) - n_mid))[0]
                    if nearest_pn == up:
                        key = (up, tok)
                        if key not in contradiction_pairs:
                            contradiction_pairs[key] = {
                                "pin": up,
                                "attested": pin_map.get(up, ""),
                                "pdf_token": tok,
                                "page": p_idx,
                                "line": l_idx,
                                "quote": line.strip()[:160],
                            }
                        break

    contradictions = [c for (p, _), c in contradiction_pairs.items() if p not in bound_pins]
    return bound_pins, contradictions, citations_by_pnum


def _analyze_same_line_pin_bindings(
    clean_lines: list[tuple[int, int, str]],
    pin_map: dict[str, str],
) -> tuple[set[str], list[dict[str, Any]], dict[str, tuple[int, int, str]]]:
    """Check same-line (pin_num, pin_name) bindings and detect swapped-pin contradictions.

    When a page contains multiple distinct package pinout blocks (e.g. 5-pin SOT-23 + 8-pin SOIC
    on the same page), selects a self-consistent package block that cleanly binds >=75% of
    attested pins with zero internal contradictions rather than falsely rejecting against a sibling package.
    Returns (bound_pin_nums, contradictions, citations_by_pnum).
    """
    valid_pnums = {k.strip().upper() for k in pin_map if k.strip()}
    name_tokens_by_pnum: dict[str, list[str]] = {}
    for pnum, pname in pin_map.items():
        up = pnum.strip().upper()
        nm = pname.strip()
        if not nm or nm == "~":
            continue
        toks = sorted(_canonical_strict_tokens(nm), key=len, reverse=True)
        if not toks:
            toks = [nm]
        name_tokens_by_pnum[up] = toks

    pnums_by_canonical_name: dict[str, set[str]] = {}
    for up, toks in name_tokens_by_pnum.items():
        for t in toks:
            pnums_by_canonical_name.setdefault(t, set()).add(up)

    bound_pins, contradictions, citations_by_pnum = _scan_same_line_pin_bindings(
        clean_lines, pin_map, valid_pnums, name_tokens_by_pnum, pnums_by_canonical_name
    )
    if not contradictions or not name_tokens_by_pnum:
        return bound_pins, contradictions, citations_by_pnum

    # Segment lines into logical package/pinout blocks to avoid cross-package false contradictions
    blocks: list[list[tuple[int, int, str]]] = []
    cur_block: list[tuple[int, int, str]] = []
    for item in clean_lines:
        if cur_block and PACKAGE_BLOCK_BOUNDARY_RE.match(item[2]):
            blocks.append(cur_block)
            cur_block = [item]
        else:
            cur_block.append(item)
    if cur_block:
        blocks.append(cur_block)

    if len(blocks) >= 2:
        min_consistent_bound = max(2, int(math.ceil(0.75 * len(name_tokens_by_pnum))))
        candidate_slices: list[list[tuple[int, int, str]]] = list(blocks)
        for i in range(len(blocks) - 1):
            candidate_slices.append(blocks[i] + blocks[i + 1])

        best_match: tuple[set[str], dict[str, tuple[int, int, str]]] | None = None
        for bslice in candidate_slices:
            b_bound, b_contra, b_cites = _scan_same_line_pin_bindings(
                bslice, pin_map, valid_pnums, name_tokens_by_pnum, pnums_by_canonical_name
            )
            if not b_contra and len(b_bound) >= min_consistent_bound:
                if best_match is None or len(b_bound) > len(best_match[0]):
                    best_match = (b_bound, b_cites)
        if best_match is not None:
            return best_match[0], [], best_match[1]

    return bound_pins, contradictions, citations_by_pnum


def _check_symbol_text_concordance(
    text: str,
    symbol_file: Path,
    symbol_name: str,
    max_matches: int = 8,
) -> tuple[dict[str, Any] | None, str | None]:
    """L5: Check symbol-vs-text concordance.

    Returns VERIFIED ONLY when the datasheet text itself independently binds >=80% of
    (pin_num, pin_name) pairs on the same line without contradictions. Prose-only name
    concordance without pin-number bindings is strictly capped at PARTIAL (without
    copying the user's symbol into pin_map) to prevent circular self-verification.
    """
    sym_pins, err = _extract_symbol_pin_map_local(symbol_file, symbol_name)
    if err or not sym_pins:
        return None, err or f"No pins found in symbol '{symbol_name}'"

    indexed = _index_pages_with_layout(text)
    clean_lines: list[tuple[int, int, str]] = []
    for pnum, lnum, ltxt, pl, pt, bg in indexed:
        if not _is_footer_line(ltxt, page_line_num=pl, page_total_lines=pt, blank_gap_before=bg):
            clean_lines.append((pnum, lnum, ltxt))
    clean_corpus = "\n".join(ln for _, _, ln in clean_lines)
    if not clean_corpus.strip():
        return None, "Empty non-footer text corpus for symbol concordance"

    n_sym = len(sym_pins)
    declared_counts = _extract_declared_pin_counts(clean_corpus)
    has_ep = any(
        any(tok in ("EP", "EPAD", "PAD", "TAB", "THERMAL", "THERMAL_PAD") for tok in _canonical_pin_tokens(nm))
        for nm in sym_pins.values()
    )

    if declared_counts:
        pin_count_ok = (n_sym in declared_counts) or (has_ep and (n_sym - 1) in declared_counts)
    else:
        num_hits = sum(
            1
            for pnum in sym_pins
            if re.search(rf"(?<![A-Za-z0-9_.]){re.escape(pnum)}(?![A-Za-z0-9_.])", clean_corpus, re.I)
        )
        pin_count_ok = (n_sym >= 2) and (num_hits / n_sym >= 0.80)

    named_items = [
        (pnum, pname)
        for pnum, pname in sym_pins.items()
        if pname.strip() and pname.strip() != "~"
    ]
    if len(named_items) < 2:
        return None, f"Symbol '{symbol_name}' has fewer than 2 named pins"

    # Check independent same-line (pin_num, pin_name) bindings in datasheet text
    bound_pins, contradictions, bound_cites = _analyze_same_line_pin_bindings(clean_lines, sym_pins)
    bound_ratio = len(bound_pins) / len(named_items)

    matched_pins: list[str] = []
    unmatched_pins: list[str] = []
    citations: list[dict[str, Any]] = []
    seen_cite_lines: set[int] = set()

    for pnum, pname in sorted(named_items, key=lambda kv: (0, int(kv[0])) if kv[0].isdecimal() else (1, kv[0])):
        toks = [t for t in _canonical_pin_tokens(pname) if len(t) >= 2 or t in ("A", "B", "C", "D", "E", "G", "S", "K")]
        found_line: tuple[int, int, str] | None = bound_cites.get(pnum.strip().upper())
        if found_line is None:
            for tok in sorted(toks, key=len, reverse=True):
                pat = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(tok)}(?![A-Za-z0-9_])", re.I)
                if pat.search(clean_corpus):
                    for cp, cl, ct in clean_lines:
                        if pat.search(ct):
                            found_line = (cp, cl, ct)
                            break
                    if found_line is not None:
                        break
        if found_line is not None:
            matched_pins.append(pnum)
            if len(citations) < max_matches and found_line[1] not in seen_cite_lines:
                seen_cite_lines.add(found_line[1])
                citations.append(
                    {
                        "page": found_line[0],
                        "line": found_line[1],
                        "quote": found_line[2].strip()[:180],
                        "matched_pin": f"{pnum}:{pname}",
                    }
                )
        else:
            unmatched_pins.append(f"{pnum}:{pname}")

    ratio = len(matched_pins) / len(named_items)
    if bound_ratio >= 0.80 and pin_count_ok and not contradictions:
        return {
            "status": "VERIFIED",
            "description": DEFAULT_FACT_PATTERNS["pin_configuration"]["description"],
            "method": "symbol_text_concordance",
            "extraction_level": "L5_symbol_text_concordance",
            "source_type": "symbol_text_concordance",
            "concordance_ratio": round(ratio, 4),
            "pin_binding_ratio": round(bound_ratio, 4),
            "matched_named_pins": len(matched_pins),
            "bound_named_pins": len(bound_pins),
            "total_named_pins": len(named_items),
            "symbol_pin_count": n_sym,
            "symbol_file": str(symbol_file),
            "symbol_name": symbol_name,
            "declared_pin_counts_in_text": sorted(declared_counts),
            "distinct_pins_found": sorted(sym_pins.keys()),
            "pin_map": sym_pins,
            "match_count": len(citations),
            "matches": citations,
        }, None

    if ratio >= 0.80 and pin_count_ok:
        return {
            "status": "PARTIAL",
            "description": DEFAULT_FACT_PATTERNS["pin_configuration"]["description"],
            "method": "symbol_text_concordance",
            "extraction_level": "L5_symbol_text_concordance",
            "source_type": "symbol_text_concordance",
            "concordance_ratio": round(ratio, 4),
            "pin_binding_ratio": round(bound_ratio, 4),
            "matched_named_pins": len(matched_pins),
            "bound_named_pins": len(bound_pins),
            "total_named_pins": len(named_items),
            "symbol_pin_count": n_sym,
            "symbol_file": str(symbol_file),
            "symbol_name": symbol_name,
            "declared_pin_counts_in_text": sorted(declared_counts),
            "reason": (
                "Pin names appear in prose without independent same-line (pin_num, pin_name) bindings "
                f"(pin_binding_ratio={bound_ratio:.2f}, contradictions={len(contradictions)}); "
                "capped at PARTIAL to prevent circular symbol self-verification. "
                "Use L6 --render-unresolved-pages + --attest or verify against a pin table."
            ),
            "match_count": len(citations),
            "matches": citations,
        }, None

    return None, (
        f"symbol_text_concordance below threshold: ratio={ratio:.2f} (need >=0.80), "
        f"pin_binding_ratio={bound_ratio:.2f}, "
        f"pin_count_ok={pin_count_ok} (symbol={n_sym}, declared={sorted(declared_counts)}), "
        f"unmatched={unmatched_pins[:6]}"
    )


# ---------------------------------------------------------------------------
# L6: Visual evidence packet renderer via pdftoppm -png -r 150
# ---------------------------------------------------------------------------

def _pdf_page_count(pdf_path: Path) -> int:
    pdfinfo = shutil.which("pdfinfo")
    if pdfinfo:
        try:
            proc = subprocess.run(
                [pdfinfo, str(pdf_path)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
                timeout=20,
            )
            if proc.returncode == 0:
                m = re.search(r"^Pages:\s*(\d+)", proc.stdout, re.M)
                if m:
                    return max(1, int(m.group(1)))
        except Exception:
            pass
    try:
        raw = pdf_path.read_bytes()
        hits = len(re.findall(rb"/Type\s*/Page\b", raw))
        return max(1, hits)
    except OSError:
        return 1


def _select_candidate_pages_for_unresolved(
    pdf_path: Path, text: str | None, unresolved_facts: list[str], max_pages: int = 4
) -> list[int]:
    """Select up to `max_pages` highest-value candidate pages for visual inspection."""
    total_pages = _pdf_page_count(pdf_path)
    if not text or not text.strip():
        return list(range(1, min(max_pages, total_pages) + 1))

    kw_map: dict[str, list[str]] = {
        "pin_configuration": ["pinout", "pin configuration", "pin assignment", "pin function", "top view", "terminal", "ball", "lqfp", "qfn", "soic", "package"],
        "thermal_resistance": ["thermal", "theta", "junction-to-ambient", "c/w", "k/w"],
        "abs_max_ratings": ["absolute maximum", "absolute ratings", "limiting values", "storage temperature", "junction temperature"],
        "operating_conditions": ["recommended operating", "supply voltage", "operating temperature"],
        "logic_thresholds": ["threshold", "hysteresis", "vih", "vil", "voh", "vol"],
        "timing_slew_limits": ["timing", "propagation", "slew", "rise time", "switching frequency"],
        "power_sequencing_reset": ["power-on", "reset", "uvlo", "sequencing", "startup"],
        "recommended_pcb_thickness_mm": ["pcb thickness", "board thickness", "recommended pcb"],
        "tht_tail_length_mm": ["tail length", "solder tail", "through-hole", "dimensions"],
        "isolation_withstand_vrms": ["isolation", "withstand", "dielectric", "vrms", "viso"],
    }
    keywords: list[str] = []
    for key in unresolved_facts:
        keywords.extend(kw_map.get(key, [key.replace("_", " ")]))
    if not keywords:
        keywords = ["pin", "package", "ratings", "thermal"]

    pages = text.split("\f")
    scored: list[tuple[float, int]] = []
    for p_idx, body in enumerate(pages, start=1):
        low = body.lower()
        score = 0.0
        for kw in keywords:
            if kw in low:
                score += 2.0
        toc_lines = sum(1 for ln in body.splitlines() if TOC_DOT_LEADER_RE.search(ln))
        if toc_lines >= 3:
            score -= 5.0
        if score > 0:
            scored.append((score, p_idx))

    scored.sort(key=lambda item: (-item[0], item[1]))
    chosen = [p for _, p in scored[:max_pages]]
    if not chosen:
        chosen = list(range(1, min(max_pages, total_pages) + 1))
    return sorted(set(chosen))


def _render_unresolved_evidence_packet(
    pdf_path: Path,
    render_dir: Path,
    text: str | None,
    unresolved_facts: list[str],
    max_pages: int = 4,
) -> tuple[int, list[dict[str, Any]], str | None]:
    """L6: Render up to 4 candidate pages via `pdftoppm -png -r 150` and compute SHA-256 per PNG."""
    pdftoppm = shutil.which("pdftoppm")
    if not pdftoppm:
        return EXIT_TOOL_MISSING, [], "pdftoppm not found in PATH (install poppler-utils)"
    render_dir.mkdir(parents=True, exist_ok=True)
    pages = _select_candidate_pages_for_unresolved(pdf_path, text, unresolved_facts, max_pages=max_pages)
    rendered: list[dict[str, Any]] = []
    safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", pdf_path.stem)[:48] or "datasheet"

    for p in pages:
        prefix = render_dir / f"{safe_stem}_p{p}"
        try:
            proc = subprocess.run(
                [pdftoppm, "-png", "-r", "150", "-f", str(p), "-l", str(p), str(pdf_path), str(prefix)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
        except subprocess.TimeoutExpired:
            return EXIT_INCOMPLETE, rendered, f"pdftoppm timed out rendering page {p}"
        if proc.returncode != 0:
            return EXIT_INCOMPLETE, rendered, f"pdftoppm failed on page {p}: {(proc.stderr or '').strip()}"
        candidates = sorted(render_dir.glob(f"{safe_stem}_p{p}*.png"))
        if not candidates:
            continue
        raw_png = candidates[0]
        final_png = render_dir / f"{safe_stem}_page_{p}.png"
        if raw_png != final_png:
            raw_png.replace(final_png)
        rendered.append(
            {
                "page": p,
                "png_path": str(final_png),
                "png_sha256": _sha256_file(final_png),
            }
        )
    return EXIT_VERIFIED, rendered, None


# ---------------------------------------------------------------------------
# Mechanical connector & isolation numeric value parsers
# ---------------------------------------------------------------------------

def _parse_isolation_voltage_in_text(text: str) -> dict[str, Any] | None:
    """Parse galvanic isolation withstand voltage (>=100 V, excluding slew rates like kV/us)."""
    for vm in ISOLATION_VOLTAGE_RE.finditer(text):
        val = float(vm.group(1))
        if vm.group(2):
            val *= 1000.0
        if val < 100.0:
            continue
        unit_kind = (vm.group(3) or "rms").lower()
        if unit_kind in ("pk", "peak", "iotm", "iorm"):
            return {
                "parsed_value_vpk": round(val, 2),
                "parsed_value_vrms": round(val / math.sqrt(2.0), 2),
            }
        if unit_kind == "dc":
            return {
                "parsed_value_vdc": round(val, 2),
                "parsed_value_vrms": round(val / math.sqrt(2.0), 2),
            }
        return {"parsed_value_vrms": round(val, 2)}
    return None


def _parse_optional_fact_numeric(key: str, matches: list[dict[str, Any]]) -> dict[str, Any]:
    """Parse structured numeric values from verified mechanical/isolation quotes."""
    if not matches:
        return {}
    if key == "recommended_pcb_thickness_mm":
        for m in matches:
            q = m.get("quote", "")
            # Range e.g. "0.8 mm to 1.6 mm" or "1.2 - 2.0 mm"
            rm = re.search(
                r"(\d+(?:\.\d+)?)\s*(?:mm)?\s*(?:to|–|—|-|~)\s*(\d+(?:\.\d+)?)\s*mm\b",
                q,
                re.I,
            )
            if rm:
                lo, hi = float(rm.group(1)), float(rm.group(2))
                if 0.1 <= lo <= hi <= 10.0:
                    return {"parsed_range_mm": [lo, hi]}
            sm = re.search(r"(\d+(?:\.\d+)?)\s*mm\b", q, re.I)
            if sm:
                val = float(sm.group(1))
                if 0.1 <= val <= 10.0:
                    return {"parsed_value_mm": val}
    elif key == "tht_tail_length_mm":
        for m in matches:
            q = m.get("quote", "")
            sm = re.search(r"(\d+(?:\.\d+)?)\s*mm\b", q, re.I)
            if sm:
                val = float(sm.group(1))
                if 0.2 <= val <= 30.0:
                    return {"parsed_value_mm": val}
    elif key == "isolation_withstand_vrms":
        for m in matches:
            parsed = _parse_isolation_voltage_in_text(m.get("quote", ""))
            if parsed is not None:
                return parsed
    return {}


# ---------------------------------------------------------------------------
# Indexing & core fact scanner
# ---------------------------------------------------------------------------

def index_pages_and_lines(text: str) -> list[tuple[int, int, str]]:
    """Split text on form-feed page breaks into [(page_num_1based, global_line_1based, line_str)]."""
    return [(p, gl, ln) for p, gl, ln, _, _, _ in _index_pages_with_layout(text)]


def _index_pages_with_layout(text: str) -> list[tuple[int, int, str, int, int, int]]:
    """Split text on form-feed breaks into (page_num, global_line, line, page_line, page_total, blank_gap_before)."""
    pages = text.split("\f")
    indexed: list[tuple[int, int, str, int, int, int]] = []
    global_line = 0
    for page_idx, page_body in enumerate(pages, start=1):
        raw_lines = page_body.splitlines()
        page_total = len(raw_lines)
        blanks = 0
        for page_line_num, raw_line in enumerate(raw_lines, start=1):
            global_line += 1
            cleaned = raw_line.rstrip()
            if cleaned.strip():
                indexed.append((page_idx, global_line, cleaned, page_line_num, page_total, blanks))
                blanks = 0
            else:
                blanks += 1
    return indexed


def _is_grounded_evidence_line(line: str, require_quantitative: bool, allow_pin_table: bool) -> bool:
    if allow_pin_table:
        if re.search(r"exposed\s+(?:thermal\s+)?pad", line, re.IGNORECASE) and QUANTITATIVE_VALUE_RE.search(line):
            return True
        return False
    if not require_quantitative or QUANTITATIVE_VALUE_RE.search(line):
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
    symbol_file: Path | None = None,
    symbol_name: str | None = None,
    render_unresolved_dir: Path | None = None,
    tool_mode: bool = False,
) -> tuple[int, dict[str, Any]]:
    fact_defs = dict(DEFAULT_FACT_PATTERNS)
    if custom_spec:
        if not isinstance(custom_spec, dict):
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "code": "INVALID_CUSTOM_SPEC",
                "error": "--spec must contain a JSON object.",
            }
        builtin_keys = set(DEFAULT_FACT_PATTERNS.keys()) | set(OPTIONAL_FACT_PATTERNS.keys())
        collisions = sorted(k for k in custom_spec if k in builtin_keys)
        if collisions:
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "code": "SPEC_BUILTIN_KEY_COLLISION",
                "reason": "SPEC_BUILTIN_KEY_COLLISION",
                "colliding_keys": collisions,
                "error": f"Custom --spec cannot override built-in fact key(s): {collisions}.",
            }
        fact_defs.update(custom_spec)

    # Check optional sibling .source.json provenance for text caches (tamper check)
    is_pdf = source_path.suffix.lower() == ".pdf"
    text_provenance_verified: bool | None = None
    if not is_pdf and source_path.is_file():
        src_meta_path = Path(f"{source_path}.source.json")
        if src_meta_path.is_file():
            try:
                src_meta = json.loads(src_meta_path.read_text(encoding="utf-8"))
                expected_sha = str(src_meta.get("sha256") or src_meta.get("text_sha256") or src_meta.get("pdf_sha256") or "").strip().lower()
                actual_sha = _sha256_file(source_path).lower()
                if expected_sha and expected_sha != actual_sha:
                    return EXIT_UNSOUND_TAMPER, {
                        "status": "UNSOUND_TAMPER",
                        "code": "SOURCE_SHA256_MISMATCH",
                        "source": str(source_path),
                        "expected_sha256": expected_sha,
                        "actual_sha256": actual_sha,
                        "error": f"Text source {source_path.name} SHA-256 disagrees with {src_meta_path.name}.",
                    }
                text_provenance_verified = bool(expected_sha)
            except Exception:
                text_provenance_verified = False
        else:
            text_provenance_verified = False

    # Include optional mechanical/isolation keys when explicitly required, and always scan them opportunistically
    explicit_req_set = set(required_keys or [])
    for opt_k, opt_def in OPTIONAL_FACT_PATTERNS.items():
        if opt_k in explicit_req_set and opt_k not in fact_defs:
            fact_defs[opt_k] = opt_def

    req_list = required_keys or [k for k in fact_defs if k != "_example_template"]
    all_scan_defs = dict(fact_defs)
    for opt_k, opt_def in OPTIONAL_FACT_PATTERNS.items():
        all_scan_defs.setdefault(opt_k, opt_def)

    # L1: raw text
    rc, text, src_info = extract_text_from_source(source_path, layout=False)
    if rc == EXIT_TOOL_MISSING:
        return rc, {"status": "TOOL_MISSING_FAIL_CLOSED", "source": str(source_path), "error": src_info}

    def scan(content: str, mode: str, level: str) -> tuple[int, dict[str, Any]]:
        r_code, rep = _scan_facts(
            source_path, part, all_scan_defs, req_list, max_matches_per_fact, strict, content, mode, level
        )
        # Keep opportunistic optional facts only if verified or explicitly requested
        if "facts" in rep:
            for opt_k in OPTIONAL_FACT_PATTERNS:
                if opt_k not in fact_defs and opt_k in rep["facts"]:
                    if rep["facts"][opt_k].get("status") != "VERIFIED":
                        rep["facts"].pop(opt_k, None)
                    else:
                        rep["facts"][opt_k].update(_parse_optional_fact_numeric(opt_k, rep["facts"][opt_k].get("matches", [])))
                elif opt_k in rep["facts"] and rep["facts"][opt_k].get("status") == "VERIFIED":
                    rep["facts"][opt_k].update(_parse_optional_fact_numeric(opt_k, rep["facts"][opt_k].get("matches", [])))
        return r_code, rep

    rank = {"CANNOT_VERIFY": 0, "PARTIAL": 1, "VERIFIED": 2}
    l1_level = "L1_pdftotext_raw" if source_path.suffix.lower() == ".pdf" else "L1_text_cache"
    result = scan(text, src_info, l1_level) if text else None
    if result and "facts" not in result[1]:
        return result

    report: dict[str, Any] | None = result[1] if result is not None else None
    best_text_for_l5_l6: str | None = text if text else None

    def _merge_candidate_report(base_rep: dict[str, Any], cand_rep: dict[str, Any]) -> None:
        for key, candidate in cand_rep["facts"].items():
            previous = base_rep["facts"].get(key)
            if previous is None:
                base_rep["facts"][key] = candidate
                continue
            stronger_ratings = (
                key == "abs_max_ratings"
                and candidate["status"] == previous["status"]
                and candidate.get("in_ratings_table")
                and not previous.get("in_ratings_table")
            )
            if rank[candidate["status"]] > rank[previous["status"]] or stronger_ratings:
                base_rep["facts"][key] = candidate
        modes = {fact["source_type"] for fact in base_rep["facts"].values() if fact.get("matches")}
        if modes:
            base_rep["source_type"] = modes.pop() if len(modes) == 1 else "pdf_pdftotext_mixed"
        base_rep["pages_indexed"] = max(base_rep.get("pages_indexed", 1), cand_rep.get("pages_indexed", 1))

    is_pdf = source_path.suffix.lower() == ".pdf"

    # L2: pdftotext -layout
    if is_pdf and (report is None or any(report["facts"].get(k, {}).get("status") != "VERIFIED" for k in req_list)):
        _, layout_text, layout_info = extract_text_from_source(source_path, layout=True)
        if layout_text:
            best_text_for_l5_l6 = layout_text
        if layout_text and layout_text != text:
            layout_result = scan(layout_text, layout_info, "L2_pdftotext_layout")
            if "facts" not in layout_result[1]:
                return layout_result
            if report is None:
                report = layout_result[1]
            else:
                _merge_candidate_report(report, layout_result[1])
        elif report is None:
            src_info = layout_info

    # L3 & L4: pdftotext -bbox-layout XML table reconstruction + geometric pinout diagram
    bbox_pages: list[dict[str, Any]] = []
    if is_pdf and (report is None or any(report["facts"].get(k, {}).get("status") != "VERIFIED" for k in req_list)):
        b_rc, bbox_pages, _ = _extract_bbox_pages(source_path)
        if b_rc == EXIT_VERIFIED and bbox_pages:
            l3_text, l3_pin_map, l3_pin_matches, l3_multi_pkg = _reconstruct_bbox_text_and_pin_tables(
                bbox_pages, max_matches=max_matches_per_fact
            )
            if l3_text.strip():
                if not best_text_for_l5_l6:
                    best_text_for_l5_l6 = l3_text
                l3_result = scan(l3_text, "pdf_bbox_layout", "L3_bbox_layout")
                if "facts" in l3_result[1]:
                    if report is None:
                        report = l3_result[1]
                    else:
                        _merge_candidate_report(report, l3_result[1])
            # Upgrade pin_configuration via L3 X-column structured pin table if needed
            if (
                report is not None
                and len(l3_pin_map) >= 2
                and report["facts"].get("pin_configuration", {}).get("status") != "VERIFIED"
            ):
                if l3_multi_pkg:
                    report["facts"]["pin_configuration"] = {
                        "status": "PARTIAL",
                        "description": DEFAULT_FACT_PATTERNS["pin_configuration"]["description"],
                        "method": "bbox_table_reconstruction",
                        "extraction_level": "L3_bbox_layout",
                        "source_type": "pdf_bbox_layout",
                        "multi_package_ambiguous": True,
                        "reason": (
                            "Multiple package pin columns detected in bbox table without package disambiguation; "
                            "capped at PARTIAL (verify exact package via L6 + --attest)."
                        ),
                        "match_count": len(l3_pin_matches),
                        "matches": l3_pin_matches,
                    }
                else:
                    report["facts"]["pin_configuration"] = {
                        "status": "VERIFIED",
                        "description": DEFAULT_FACT_PATTERNS["pin_configuration"]["description"],
                        "method": "bbox_table_reconstruction",
                        "extraction_level": "L3_bbox_layout",
                        "source_type": "pdf_bbox_layout",
                        "match_count": len(l3_pin_matches),
                        "distinct_pins_found": sorted(l3_pin_map.keys()),
                        "pin_map": l3_pin_map,
                        "matches": l3_pin_matches,
                    }

            # L4: Geometric pinout diagram reconstruction if pin_configuration STILL unresolved
            if report is not None and report["facts"].get("pin_configuration", {}).get("status") != "VERIFIED":
                l4_pin_fact = _extract_l4_geometric_pinout(bbox_pages, max_matches=max_matches_per_fact)
                if l4_pin_fact is not None:
                    report["facts"]["pin_configuration"] = l4_pin_fact
            elif report is None:
                l4_pin_fact = _extract_l4_geometric_pinout(bbox_pages, max_matches=max_matches_per_fact)
                if l4_pin_fact is not None:
                    facts_init = {
                        key: {
                            "status": "CANNOT_VERIFY",
                            "description": fact_defs.get(key, {}).get("description", ""),
                            "reason": src_info,
                            "matches": [],
                        }
                        for key in fact_defs
                        if key != "_example_template"
                    }
                    facts_init["pin_configuration"] = l4_pin_fact
                    report = {
                        "strict": strict,
                        "part": part or source_path.stem,
                        "source": str(source_path),
                        "source_type": "pdf_bbox_geometric_pinout",
                        "source_sha256": _sha256_file(source_path),
                        "pages_indexed": len(bbox_pages),
                        "required_facts": req_list,
                        "facts": facts_init,
                    }

    # Build fallback empty report if PDF was scanned/image-only
    if report is None:
        facts_out = {
            key: {
                "status": "CANNOT_VERIFY",
                "description": fact_defs.get(key, {}).get("description", ""),
                "reason": src_info,
                "matches": [],
            }
            for key in fact_defs
            if key != "_example_template"
        }
        report = {
            "strict": strict,
            "part": part or source_path.stem,
            "source": str(source_path),
            "source_type": "pdf_scanned_unreadable" if is_pdf else "text_unreadable",
            "source_sha256": _sha256_file(source_path) if source_path.is_file() else None,
            "pages_indexed": _pdf_page_count(source_path) if (is_pdf and source_path.is_file()) else 0,
            "reason": src_info,
            "required_facts": req_list,
            "missing_required_facts": req_list,
            "facts": facts_out,
        }

    # L5: symbol_text_concordance when --symbol-file + --symbol-name provided and pin_configuration not yet VERIFIED
    if (
        symbol_file is not None
        and symbol_name
        and best_text_for_l5_l6
        and report["facts"].get("pin_configuration", {}).get("status") != "VERIFIED"
    ):
        l5_fact, l5_note = _check_symbol_text_concordance(
            best_text_for_l5_l6, symbol_file, symbol_name, max_matches=max_matches_per_fact
        )
        if l5_fact is not None:
            report["facts"]["pin_configuration"] = l5_fact
        elif l5_note:
            report.setdefault("l5_concordance_note", l5_note)

    # Stamp text provenance metadata when input is a text cache
    if not is_pdf:
        report["source_provenance_verified"] = bool(text_provenance_verified)
        if not text_provenance_verified:
            report.setdefault(
                "provenance_note",
                "Input is a raw text cache without a SHA-verified sibling .source.json; prefer original PDF for release signoff.",
            )

    # Finalize missing list
    final_rc, report = _fact_result(report, req_list, strict)

    # L6: Visual evidence packet for unresolved PDF pages
    if (
        render_unresolved_dir is not None
        and is_pdf
        and source_path.is_file()
        and report.get("missing_required_facts")
    ):
        p_rc, rendered_pages, p_err = _render_unresolved_evidence_packet(
            source_path,
            render_unresolved_dir,
            best_text_for_l5_l6,
            report["missing_required_facts"],
            max_pages=4,
        )
        if p_rc == EXIT_TOOL_MISSING:
            return EXIT_TOOL_MISSING, {
                "status": "TOOL_MISSING_FAIL_CLOSED",
                "source": str(source_path),
                "error": p_err,
            }
        if rendered_pages:
            report["status"] = "EVIDENCE_PACKET_READY"
            report["extraction_level"] = "L6_visual_evidence_packet"
            report["rendered_pages"] = rendered_pages
            report["blocking_scope"] = "part"
            report["continue"] = True
            if "pin_configuration" in report.get("missing_required_facts", []):
                report["agent_directive"] = (
                    "DO_NOT_ABORT_DESIGN: inspect rendered_pages PNGs and run --attest <pinmap.json> --page <N> "
                    "specifically to attest pin_configuration pinouts visually (--attest verifies pin_configuration only) "
                    "while continuing other parts."
                )
            else:
                report["agent_directive"] = (
                    "DO_NOT_ABORT_DESIGN: inspect rendered_pages PNGs to read the unresolved non-pin datasheet "
                    "specifications directly (--attest verifies pin_configuration pinouts only) while continuing other parts."
                )
            if tool_mode:
                final_rc = EXIT_VERIFIED
            elif strict:
                final_rc = EXIT_INCOMPLETE
            else:
                final_rc = EXIT_VERIFIED

    # Preserve fail-closed exit 4 on completely unreadable/empty input when no L6 tool-mode packet was created
    if report.get("source_type") in ("pdf_scanned_unreadable", "text_unreadable") and report.get("status") == "CANNOT_VERIFY":
        final_rc = EXIT_INCOMPLETE

    return final_rc, report


def _scan_facts(
    source_path: Path,
    part: str | None,
    fact_defs: dict[str, dict[str, Any]],
    req_list: list[str],
    max_matches_per_fact: int,
    strict: bool,
    text: str,
    src_info: str,
    extraction_level: str = "L1_pdftotext_raw",
) -> tuple[int, dict[str, Any]]:
    indexed_layout = _index_pages_with_layout(text)
    total_pages = max((p for p, _, _, _, _, _ in indexed_layout), default=1)
    facts_out: dict[str, Any] = {}

    for key, fdef in fact_defs.items():
        if key == "_example_template":
            continue
        try:
            compiled = [re.compile(pat, re.IGNORECASE) for pat in fdef.get("patterns", [])]
        except re.error as exc:
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "error": f"Invalid custom regex pattern in fact '{key}': {exc}",
            }
        req_quant = key in DEFAULT_FACT_PATTERNS or key in OPTIONAL_FACT_PATTERNS or bool(fdef.get("require_quantitative", True))
        allow_pin = key == "pin_configuration" or bool(fdef.get("allow_pin_table", False))
        matches: list[dict[str, Any]] = []
        distinct_pins: set[str] = set()
        rejected_headings: list[dict[str, Any]] = []
        seen_lines: set[int] = set()

        pin_table_page: int | None = None
        in_pin_section = False
        pin_section_last_page = -1
        in_abs_max_section = False
        in_other_ratings_section = False
        abs_max_page: int | None = None
        in_thermal_section = False
        has_table_match = False
        for idx, (page_num, line_num, line_text, page_line_num, page_total_lines, blank_gap) in enumerate(indexed_layout):
            stripped = line_text.strip()
            is_toc = TOC_DOT_LEADER_RE.search(stripped) is not None
            is_heading_like = (not is_toc) and len(stripped) <= 100 and not stripped.startswith("(")
            if _is_footer_line(
                line_text,
                page_line_num=page_line_num,
                page_total_lines=page_total_lines,
                blank_gap_before=blank_gap,
            ):
                if is_heading_like and re.match(r"^page\s+\d{1,3}\s*:", stripped, re.I):
                    if key == "abs_max_ratings" and ABS_MAX_HEADING_RE.search(stripped) and not ABS_MAX_REJECT_RE.search(stripped):
                        in_abs_max_section = True
                        in_other_ratings_section = False
                        abs_max_page = page_num
                    if allow_pin and PIN_SECTION_HEADING_RE.search(stripped):
                        in_pin_section = True
                        pin_section_last_page = page_num
                pin_table_page = None
                continue
            if line_num in seen_lines:
                continue

            if key == "abs_max_ratings" and is_heading_like:
                if ABS_MAX_HEADING_RE.search(stripped) and not ABS_MAX_REJECT_RE.search(stripped):
                    in_abs_max_section = True
                    in_other_ratings_section = False
                    abs_max_page = page_num
                elif OTHER_RATINGS_HEADING_RE.search(stripped):
                    in_abs_max_section = False
                    in_other_ratings_section = True
                    abs_max_page = None

            if key == "thermal_resistance" and is_heading_like:
                if THERMAL_HEADING_RE.search(stripped):
                    in_thermal_section = True
                elif OTHER_RATINGS_HEADING_RE.search(stripped) and not THERMAL_HEADING_RE.search(stripped):
                    in_thermal_section = False

            row_pins: list[str] = []
            if allow_pin:
                if in_pin_section and (page_num - pin_section_last_page > 6):
                    in_pin_section = False
                if is_heading_like and PIN_SECTION_HEADING_RE.search(stripped):
                    in_pin_section = True
                    pin_section_last_page = page_num
                    pin_table_page = None
                    continue
                if PIN_HEADER_RE.match(line_text):
                    in_pin_section = True
                    pin_section_last_page = page_num
                    pin_table_page = page_num
                    continue
                if is_heading_like and NON_PIN_SECTION_HEADING_RE.search(stripped):
                    in_pin_section = False
                    pin_table_page = None
                    continue
                if blank_gap >= 15:
                    pin_table_page = None
                pair = PIN_PAIR_RE.fullmatch(line_text) if page_num == pin_table_page else None
                if pair and _is_valid_pin_name(pair[2], in_pin_section=True):
                    row_pins = [pair[1].upper()]
                    pin_section_last_page = page_num
                else:
                    pin_table_page = None
                    row_pins = _extract_pin_numbers_from_row(line_text, in_pin_section=in_pin_section)
                    if row_pins:
                        pin_section_last_page = page_num

            if (key == "pin_configuration" and row_pins) or any(rx.search(line_text) for rx in compiled):
                seen_lines.add(line_num)
                if key == "thermal_resistance":
                    has_param = THERMAL_PARAM_RE.search(line_text) is not None
                    grounded = bool(
                        (THERMAL_VALUE_RE.search(line_text) is not None and (has_param or in_thermal_section))
                        or (has_param and THERMAL_ROW_WITH_NA_RE.search(line_text) is not None)
                    )
                elif key == "abs_max_ratings":
                    explicit_inline = (
                        ABS_MAX_INLINE_RE.search(line_text) is not None
                        and not in_other_ratings_section
                        and not BARE_HEADING_RE.match(line_text)
                    )
                    is_roc_or_typ = ABS_MAX_REJECT_RE.search(line_text) is not None
                    has_quant = QUANTITATIVE_VALUE_RE.search(line_text) is not None
                    is_thermal_res_only = (
                        THERMAL_UNIT_RE.search(line_text) is not None
                        and re.search(
                            r"[+-]?\d+(?:\.\d+)?\s*(?:kV|mV|V|mA|A|mW|W|°\s*C|K)\b(?!\s*/)", line_text, re.I
                        )
                        is None
                    )
                    grounded = bool(
                        (in_abs_max_section or explicit_inline)
                        and not is_roc_or_typ
                        and has_quant
                        and not is_thermal_res_only
                    )
                elif key == "isolation_withstand_vrms":
                    grounded = _parse_isolation_voltage_in_text(line_text) is not None
                else:
                    grounded = bool(row_pins) or _is_grounded_evidence_line(line_text, req_quant, allow_pin)
                if grounded:
                    pins = {str(int(pin)) if pin.isdecimal() else pin for pin in row_pins}
                    if pins and pins <= distinct_pins:
                        continue
                    distinct_pins.update(pins)
                    has_table_match |= key == "abs_max_ratings" and (in_abs_max_section or abs_max_page == page_num)
                    matches.append(
                        {
                            "page": page_num,
                            "line": line_num,
                            "quote": line_text.strip(),
                        }
                    )
                    if len(matches) >= max_matches_per_fact:
                        break
                elif key == "thermal_resistance":
                    joined_quote = None
                    if THERMAL_PARAM_RE.search(line_text):
                        for off in (1, 2):
                            if idx + off < len(indexed_layout):
                                p2, l2, t2, pl2, pt2, bg2 = indexed_layout[idx + off]
                                if p2 == page_num and not _is_footer_line(
                                    t2, page_line_num=pl2, page_total_lines=pt2, blank_gap_before=bg2
                                ):
                                    combined = f"{line_text.strip()} | {t2.strip()}"
                                    if THERMAL_VALUE_RE.match(t2.strip()):
                                        joined_quote = combined
                                        seen_lines.add(l2)
                                        break
                        if joined_quote is None and THERMAL_TABLE_NUMBER_RE.search(line_text):
                            for off in (1, 2, 3):
                                if idx - off >= 0:
                                    p0, _, t0, pl0, pt0, bg0 = indexed_layout[idx - off]
                                    if (
                                        p0 == page_num
                                        and not _is_footer_line(
                                            t0, page_line_num=pl0, page_total_lines=pt0, blank_gap_before=bg0
                                        )
                                        and THERMAL_UNIT_RE.search(t0)
                                    ):
                                        joined_quote = f"{t0.strip()} | {line_text.strip()}"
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
        if allow_pin:
            min_req_matches = max(2, min_req_matches)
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

        if has_table_match:
            facts_out[key]["in_ratings_table"] = True
        facts_out[key]["source_type"] = src_info
        facts_out[key]["extraction_level"] = extraction_level

    return _fact_result(
        {
            "strict": strict,
            "part": part or source_path.stem,
            "source": str(source_path),
            "source_type": src_info,
            "source_sha256": _sha256_file(source_path),
            "pages_indexed": total_pages,
            "required_facts": req_list,
            "facts": facts_out,
        },
        req_list,
        strict,
    )


def _fact_result(report: dict[str, Any], required: list[str], strict: bool) -> tuple[int, dict[str, Any]]:
    facts = report["facts"]
    missing = [k for k in required if k not in facts or facts[k]["status"] != "VERIFIED"]
    report["missing_required_facts"] = missing
    report["status"] = "CANNOT_VERIFY" if missing else "VERIFIED"
    return (EXIT_INCOMPLETE if strict and missing else EXIT_VERIFIED), report


# ---------------------------------------------------------------------------
# --attest <pinmap.json> --page <N> deterministic verifier
# ---------------------------------------------------------------------------

def _rerender_single_page_png_sha256(pdf_path: Path, page: int) -> tuple[str | None, str | None]:
    """Re-render a single 1-based PDF page via pdftoppm -png -r 150 and return (sha256, error)."""
    pdftoppm = shutil.which("pdftoppm")
    if not pdftoppm:
        return None, "pdftoppm not found in PATH"
    with tempfile.TemporaryDirectory(prefix="attest_rerender_") as td:
        prefix = Path(td) / "page"
        try:
            proc = subprocess.run(
                [pdftoppm, "-png", "-r", "150", "-f", str(page), "-l", str(page), str(pdf_path), str(prefix)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
        except subprocess.TimeoutExpired:
            return None, f"pdftoppm timed out re-rendering page {page}"
        if proc.returncode != 0:
            return None, f"pdftoppm failed re-rendering page {page}: {(proc.stderr or '').strip()}"
        pngs = sorted(Path(td).glob("page*.png"))
        if not pngs:
            return None, f"pdftoppm produced no PNG output for page {page}"
        return _sha256_file(pngs[0]), None


def _parse_page_spec(raw_page: Any) -> list[int] | None:
    """Parse single page (10), comma list ('10,11' or [10, 11]), or range ('10-11') into sorted positive ints."""
    if raw_page is None or isinstance(raw_page, bool):
        return None
    if isinstance(raw_page, int):
        return [raw_page] if raw_page >= 1 else None
    if isinstance(raw_page, list):
        out: list[int] = []
        for item in raw_page:
            sub = _parse_page_spec(item)
            if not sub:
                return None
            out.extend(sub)
        uniq = sorted(set(out))
        return uniq if (uniq and len(uniq) <= 20) else None
    if isinstance(raw_page, str):
        s = raw_page.strip()
        if not s:
            return None
        out = []
        for part in s.split(","):
            tok = part.strip()
            if not tok:
                return None
            m_rng = re.fullmatch(r"(\d+)\s*-\s*(\d+)", tok)
            if m_rng:
                a, b = int(m_rng.group(1)), int(m_rng.group(2))
                if a < 1 or b < a or (b - a) > 20:
                    return None
                out.extend(range(a, b + 1))
            elif tok.isdecimal():
                val = int(tok)
                if val < 1:
                    return None
                out.append(val)
            else:
                return None
        uniq = sorted(set(out))
        return uniq if (uniq and len(uniq) <= 20) else None
    return None


def verify_attestation(
    source_path: Path,
    attest_path: Path,
    page: int | str | list[int] | None = None,
    *,
    part: str | None = None,
    symbol_file: Path | None = None,
    symbol_name: str | None = None,
    strict: bool = False,
    tool_mode: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Verify a visually transcribed pinout JSON against PDF/PNG hashes, contiguity, text layer, and symbol."""
    if not source_path.is_file():
        return EXIT_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "code": "MISSING_SOURCE_FILE",
            "error": f"Input source file not found: {source_path}",
        }
    if not attest_path.is_file():
        return EXIT_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "code": "MISSING_ATTEST_FILE",
            "error": f"Attestation file not found: {attest_path}",
        }
    try:
        attest_raw = attest_path.read_bytes()
        attest_sha256 = hashlib.sha256(attest_raw).hexdigest()
        attest_data = json.loads(attest_raw.decode("utf-8"))
    except Exception as exc:
        return EXIT_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "code": "INVALID_ATTEST_JSON",
            "error": f"Failed to parse attestation JSON: {exc}",
        }
    if not isinstance(attest_data, dict):
        return EXIT_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "code": "INVALID_ATTEST_JSON",
            "error": "Attestation JSON must be an object.",
        }

    raw_page_spec = page if page is not None else (
        attest_data.get("pages") if attest_data.get("pages") is not None else attest_data.get("page")
    )
    target_pages = _parse_page_spec(raw_page_spec)
    if not target_pages:
        return EXIT_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "code": "MISSING_OR_INVALID_PAGE",
            "error": "Attestation requires --page/--pages <N|N,M|N-M> (positive integer(s)) or 'page'/'pages' in pinmap JSON.",
        }
    target_page = target_pages[0]

    is_pdf = source_path.suffix.lower() == ".pdf"
    if is_pdf:
        num_pages = _pdf_page_count(source_path)
    else:
        raw_txt = unicodedata.normalize("NFKC", source_path.read_text(encoding="utf-8", errors="replace"))
        num_pages = max(1, len(raw_txt.split("\f")))
    out_of_range = [p for p in target_pages if p > num_pages]
    if out_of_range:
        return EXIT_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "code": "PAGE_OUT_OF_RANGE",
            "reason": "PAGE_OUT_OF_RANGE",
            "part": part or source_path.stem,
            "source": str(source_path),
            "page": target_page,
            "pages": target_pages,
            "num_pages": num_pages,
            "error": f"Requested attestation page(s) {out_of_range} out of range (1..{num_pages}) for {source_path.name}.",
        }

    actual_pdf_sha256 = _sha256_file(source_path)
    claimed_pdf_sha = attest_data.get("pdf_sha256")
    pdf_sha_matched = False
    if claimed_pdf_sha is not None:
        if str(claimed_pdf_sha).strip().lower() != actual_pdf_sha256.lower():
            return EXIT_UNSOUND_TAMPER, {
                "status": "UNSOUND_TAMPER",
                "code": "PDF_SHA256_MISMATCH",
                "reason": "PDF_SHA256_MISMATCH",
                "part": part or source_path.stem,
                "source": str(source_path),
                "page": target_page,
                "expected_pdf_sha256": actual_pdf_sha256,
                "claimed_pdf_sha256": str(claimed_pdf_sha),
                "attest_sha256": attest_sha256,
                "error": (
                    f"Tamper/provenance mismatch: attestation pdf_sha256={claimed_pdf_sha!r} "
                    f"does not match {source_path.name} ({actual_pdf_sha256})."
                ),
            }
        pdf_sha_matched = True

    claimed_png_sha = attest_data.get("png_sha256")
    raw_png_path = attest_data.get("png_path")
    png_verified: bool | None = None
    png_page_render_verified = False
    if claimed_png_sha is not None and raw_png_path:
        png_p = Path(str(raw_png_path))
        if not png_p.is_absolute():
            png_p = attest_path.parent / png_p
        if not png_p.is_file():
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "code": "MISSING_PNG_FILE",
                "error": f"Attestation png_path not found: {png_p}",
            }
        actual_png_sha = _sha256_file(png_p)
        if str(claimed_png_sha).strip().lower() != actual_png_sha.lower():
            return EXIT_UNSOUND_TAMPER, {
                "status": "UNSOUND_TAMPER",
                "code": "PNG_SHA256_MISMATCH",
                "reason": "PNG_SHA256_MISMATCH",
                "part": part or source_path.stem,
                "source": str(source_path),
                "page": target_page,
                "expected_png_sha256": actual_png_sha,
                "claimed_png_sha256": str(claimed_png_sha),
                "attest_sha256": attest_sha256,
                "error": f"PNG SHA-256 mismatch for {png_p.name}: expected {actual_png_sha}, got {claimed_png_sha}.",
            }
        png_verified = True
        if is_pdf:
            rerender_shas: list[str] = []
            for tp in target_pages:
                rsha, _ = _rerender_single_page_png_sha256(source_path, tp)
                if rsha is not None:
                    rerender_shas.append(rsha)
                    if rsha.lower() == actual_png_sha.lower():
                        png_page_render_verified = True
                        break
            if rerender_shas and not png_page_render_verified:
                return EXIT_UNSOUND_TAMPER, {
                    "status": "UNSOUND_TAMPER",
                    "code": "PNG_PAGE_RENDER_MISMATCH",
                    "reason": "PNG_PAGE_RENDER_MISMATCH",
                    "part": part or source_path.stem,
                    "source": str(source_path),
                    "page": target_page,
                    "pages": target_pages,
                    "expected_png_sha256": rerender_shas[0],
                    "claimed_png_sha256": actual_png_sha,
                    "attest_sha256": attest_sha256,
                    "error": (
                        f"PNG {png_p.name} does not match re-rendered page(s) {target_pages} of {source_path.name}."
                    ),
                }
    elif claimed_png_sha is not None and is_pdf:
        rerender_shas = []
        for tp in target_pages:
            rsha, _ = _rerender_single_page_png_sha256(source_path, tp)
            if rsha is not None:
                rerender_shas.append(rsha)
                if str(claimed_png_sha).strip().lower() == rsha.lower():
                    png_verified = True
                    png_page_render_verified = True
                    break
        if rerender_shas and not png_page_render_verified:
            return EXIT_UNSOUND_TAMPER, {
                "status": "UNSOUND_TAMPER",
                "code": "PNG_SHA256_MISMATCH",
                "reason": "PNG_SHA256_MISMATCH",
                "part": part or source_path.stem,
                "source": str(source_path),
                "page": target_page,
                "pages": target_pages,
                "expected_png_sha256": rerender_shas[0],
                "claimed_png_sha256": str(claimed_png_sha),
                "attest_sha256": attest_sha256,
                "error": f"Claimed png_sha256 does not match re-rendered page(s) {target_pages} of {source_path.name}.",
            }

    # Normalize pin map
    raw_pins = attest_data.get("pins")
    pin_map: dict[str, str] = {}
    if isinstance(raw_pins, dict):
        for k, v in raw_pins.items():
            ks = str(k).strip().upper()
            vs = str(v).strip()
            if ks:
                pin_map[ks] = vs
    elif isinstance(raw_pins, list):
        for item in raw_pins:
            if isinstance(item, dict) and item.get("pin") is not None:
                ks = str(item["pin"]).strip().upper()
                vs = str(item.get("name") or "").strip()
                if ks:
                    pin_map[ks] = vs
    else:
        return EXIT_DESIGN_VIOLATION, {
            "status": "DESIGN_VIOLATION",
            "code": "ATTEST_MISSING_PINS",
            "error": "Attestation JSON must contain a 'pins' dict or list of {pin, name}.",
        }

    if len(pin_map) < 2:
        return EXIT_DESIGN_VIOLATION, {
            "status": "DESIGN_VIOLATION",
            "code": "ATTEST_INSUFFICIENT_PINS",
            "pin_count": len(pin_map),
            "error": f"Attestation must contain at least 2 pins, got {len(pin_map)}.",
        }

    # Pin name sanity (allows valid short names like IN, ON, NO, TEST, +, -, ~, #, / and single internal spaces like "OUT A", "-IN A")
    bad_names = [
        {"pin": k, "name": v}
        for k, v in pin_map.items()
        if not v or re.sub(r"\s+", "", v).isdigit() or not ATTEST_PIN_NAME_RE.fullmatch(v)
    ]
    if bad_names:
        return EXIT_DESIGN_VIOLATION, {
            "status": "DESIGN_VIOLATION",
            "code": "ATTEST_INVALID_PIN_NAME",
            "invalid_pins": bad_names[:10],
            "error": f"Attestation contains invalid pin names: {bad_names[:5]}",
        }

    # Expected pin count check
    exp_cnt = attest_data.get("expected_pin_count")
    if exp_cnt is not None:
        if not isinstance(exp_cnt, int) or isinstance(exp_cnt, bool) or exp_cnt < 2:
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "code": "INVALID_EXPECTED_PIN_COUNT",
                "error": f"Invalid expected_pin_count={exp_cnt!r}",
            }
        if len(pin_map) != exp_cnt:
            return EXIT_DESIGN_VIOLATION, {
                "status": "DESIGN_VIOLATION",
                "code": "ATTEST_PIN_COUNT_MISMATCH",
                "expected_pin_count": exp_cnt,
                "actual_pin_count": len(pin_map),
                "error": f"Attested pin count {len(pin_map)} != expected_pin_count {exp_cnt}.",
            }

    # Parse optional explicit omitted_pins for packages with intentional missing pin numbers (e.g., 1-5, 7, 8)
    raw_omitted = attest_data.get("omitted_pins", [])
    omitted_nums: set[int] = set()
    if raw_omitted is not None:
        if not isinstance(raw_omitted, list):
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "code": "INVALID_OMITTED_PINS",
                "error": f"omitted_pins must be a list of positive pin integers, got {raw_omitted!r}.",
            }
        for item in raw_omitted:
            if isinstance(item, bool):
                return EXIT_INCOMPLETE, {
                    "status": "VALIDATION_INCOMPLETE",
                    "code": "INVALID_OMITTED_PINS",
                    "error": f"Invalid omitted_pins entry: {item!r}",
                }
            if isinstance(item, int) and item >= 1:
                omitted_nums.add(item)
            elif isinstance(item, str) and item.strip().isdecimal() and int(item.strip()) >= 1:
                omitted_nums.add(int(item.strip()))
            else:
                return EXIT_INCOMPLETE, {
                    "status": "VALIDATION_INCOMPLETE",
                    "code": "INVALID_OMITTED_PINS",
                    "error": f"Invalid omitted_pins entry: {item!r}",
                }

    # Contiguous pin numbering check for numeric pinouts (ignoring optional exposed pad token & explicit omitted_pins)
    ep_tokens = {"EP", "EPAD", "PAD", "TAB", "0"}
    non_ep_keys = [k for k in pin_map if k not in ep_tokens]
    if non_ep_keys and all(k.isdecimal() for k in non_ep_keys):
        nums = sorted(int(k) for k in non_ep_keys)
        overlap = sorted(set(nums) & omitted_nums)
        if overlap:
            return EXIT_DESIGN_VIOLATION, {
                "status": "DESIGN_VIOLATION",
                "code": "ATTEST_OMITTED_PIN_CONFLICT",
                "conflicting_pins": overlap,
                "error": f"Pin(s) {overlap} appear in both 'pins' and 'omitted_pins'.",
            }
        combined = sorted(set(nums) | omitted_nums)
        expected_seq = list(range(1, max(combined) + 1))
        if combined != expected_seq:
            missing_nums = sorted(set(expected_seq) - set(combined))
            return EXIT_DESIGN_VIOLATION, {
                "status": "DESIGN_VIOLATION",
                "code": "ATTEST_NON_CONTIGUOUS_PINS",
                "pins_found": nums,
                "omitted_pins": sorted(omitted_nums),
                "missing_pin_numbers": missing_nums[:20],
                "error": (
                    f"Attested numeric pin numbering is not contiguous 1..{max(combined)} "
                    f"(missing={missing_nums[:10]}; declare intentional gaps via omitted_pins)."
                ),
            }

    # Independent Source A: Page text-layer SAME-LINE (pin_num, pin_name) binding & contradiction check across target_pages
    clean_page_lines: list[tuple[int, int, str]] = []
    page_non_ws = 0
    for tp in target_pages:
        p_rc, page_text, _ = _extract_single_pdf_page_text(source_path, tp)
        if p_rc == EXIT_TOOL_MISSING:
            return EXIT_TOOL_MISSING, {"status": "TOOL_MISSING_FAIL_CLOSED", "error": "pdftotext not found in PATH"}
        if p_rc != EXIT_VERIFIED:
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "code": "PAGE_EXTRACT_FAILED",
                "page": tp,
                "pages": target_pages,
                "error": f"Failed to extract page {tp} from {source_path.name}.",
            }
        page_non_ws += len(re.sub(r"\s+", "", page_text))
        indexed_p = _index_pages_with_layout(page_text)
        clean_page_lines.extend(
            (tp, ln, lt)
            for _, ln, lt, pl, pt, bg in indexed_p
            if not _is_footer_line(lt, page_line_num=pl, page_total_lines=pt, blank_gap_before=bg)
        )

    text_corroborated = False
    text_concordance_ratio: float | None = None
    if page_non_ws >= 10:
        named_att = [(k, v) for k, v in pin_map.items() if v and v != "~"]
        bound_pins, contradictions, _ = _analyze_same_line_pin_bindings(clean_page_lines, pin_map)
        if contradictions:
            return EXIT_DESIGN_VIOLATION, {
                "status": "DESIGN_VIOLATION",
                "code": "ATTEST_PDF_PIN_MISMATCH",
                "reason": "ATTEST_PDF_PIN_MISMATCH",
                "part": part or source_path.stem,
                "source": str(source_path),
                "page": target_page,
                "pages": target_pages,
                "mismatches": contradictions[:12],
                "error": (
                    f"Attested pin assignments contradict page(s) {target_pages} of {source_path.name}: "
                    f"{contradictions[:4]}"
                ),
            }
        text_concordance_ratio = round(len(bound_pins) / max(1, len(named_att)), 4)
        if pdf_sha_matched and len(named_att) >= 2 and text_concordance_ratio >= 0.80:
            text_corroborated = True

    # Independent Source B: Optional official symbol concordance
    symbol_corroborated = False
    if symbol_file is not None and symbol_name:
        sym_pins, serr = _extract_symbol_pin_map_local(symbol_file, symbol_name)
        if serr or sym_pins is None:
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "code": "SYMBOL_PARSE_ERROR",
                "error": serr or f"Failed to parse symbol '{symbol_name}'",
            }
        norm_sym = {k.strip().upper(): v.strip() for k, v in sym_pins.items()}
        if len(norm_sym) != len(pin_map):
            return EXIT_DESIGN_VIOLATION, {
                "status": "DESIGN_VIOLATION",
                "code": "ATTEST_SYMBOL_PIN_COUNT_MISMATCH",
                "attested_pin_count": len(pin_map),
                "symbol_pin_count": len(norm_sym),
                "error": f"Attested pin count ({len(pin_map)}) disagrees with symbol '{symbol_name}' ({len(norm_sym)}).",
            }
        mismatches = []
        for pnum, att_name in pin_map.items():
            sym_nm = norm_sym.get(pnum)
            if sym_nm is None or not (_canonical_strict_tokens(att_name) & _canonical_strict_tokens(sym_nm)):
                mismatches.append({"pin": pnum, "attested": att_name, "symbol": sym_nm})
        if mismatches:
            return EXIT_DESIGN_VIOLATION, {
                "status": "DESIGN_VIOLATION",
                "code": "ATTEST_SYMBOL_PIN_MISMATCH",
                "mismatches": mismatches[:12],
                "error": f"Attested pins disagree with symbol '{symbol_name}': {mismatches[:4]}",
            }
        symbol_corroborated = True

    # Start independent_sources empty: never credit unverified self-declaration!
    independent_sources: list[str] = []
    if png_page_render_verified and pdf_sha_matched:
        independent_sources.append("visual_png_verified")
    if text_corroborated and pdf_sha_matched:
        independent_sources.append("pdf_page_text_concordance")
    if symbol_corroborated:
        independent_sources.append("official_symbol_concordance")

    base_report: dict[str, Any] = {
        "part": part or source_path.stem,
        "source": str(source_path),
        "source_sha256": actual_pdf_sha256,
        "pdf_sha256": actual_pdf_sha256,
        "attest_file": str(attest_path),
        "attest_sha256": attest_sha256,
        "page": target_page,
        "pages": target_pages,
        "num_pages": num_pages,
        "png_sha256_verified": png_verified,
        "png_page_render_verified": png_page_render_verified,
        "pin_count": len(pin_map),
        "omitted_pins": sorted(omitted_nums),
        "distinct_pins_found": sorted(pin_map.keys()),
        "pin_map": pin_map,
        "text_concordance_ratio": text_concordance_ratio,
        "corroborating_sources": independent_sources,
        "independent_source_count": len(independent_sources),
        "continue": True,
    }
    if not pdf_sha_matched:
        base_report["warning"] = "pdf_sha256 omitted in pinmap JSON; PDF/PNG corroboration sources cannot be credited."

    if len(independent_sources) >= 2:
        base_report["status"] = "VERIFIED_BY_TRANSCRIPTION"
        base_report["blocking_scope"] = "none"
        return EXIT_VERIFIED, base_report

    base_report["status"] = "PARTIAL_SINGLE_SOURCE"
    base_report["code"] = "PARTIAL_SINGLE_SOURCE"
    base_report["blocking_scope"] = "part"
    base_report["detail"] = (
        f"Only {len(independent_sources)} independent corroborating source(s) verified ({independent_sources}); "
        "require >=2 independent sources among matching pdf_sha256 + same-line page text bindings, "
        "re-rendered page PNG SHA-256 match, and official symbol concordance for VERIFIED_BY_TRANSCRIPTION."
    )
    rc = EXIT_VERIFIED if tool_mode else (EXIT_INCOMPLETE if strict else EXIT_VERIFIED)
    return rc, base_report


# ---------------------------------------------------------------------------
# Synthetic PDF builder for self-tests (pure stdlib)
# ---------------------------------------------------------------------------

def _build_minimal_pdf(stream_cmds: list[str]) -> bytes:
    sbytes = ("\n".join(stream_cmds) + "\n").encode("latin-1")
    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n",
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>\nendobj\n",
        f"5 0 obj\n<< /Length {len(sbytes)} >>\nstream\n".encode("ascii") + sbytes + b"endstream\nendobj\n",
    ]
    buf = bytearray(b"%PDF-1.4\n")
    offs = [0]
    for o in objs:
        offs.append(len(buf))
        buf.extend(o)
    xp = len(buf)
    buf.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offs[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xp}\n%%EOF\n".encode("ascii"))
    return bytes(buf)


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

        pin_table = root / "pin_table.txt"
        pin_table.write_text("Pin number   Signal name\n1   VDD\n2   SENSE\n", encoding="utf-8")
        rc_pins, pin_report = extract_facts(pin_table, required_keys=["pin_configuration"], strict=True)
        pin_table.write_text(
            "01  VDD  POWER\n1  VDD  POWER\n2  EN  INPUT  Page 12 of 18\n", encoding="utf-8"
        )
        rc_repeat, repeated = extract_facts(pin_table, required_keys=["pin_configuration"], strict=True)
        thermal_table = root / "thermal_table.txt"
        thermal_table.write_text(
            "Thermal Information\nSymbol   Unit K/W\nθJC     12.5\n"
            "RθJC(top)  Junction-to-case thermal resistance   23.8   N/A   °C/W\n"
            "Absolute Maximum Ratings\nStorage Temperature -65 °C to 150 °C\n",
            encoding="utf-8",
        )
        rc_units, out_units = extract_facts(
            thermal_table, required_keys=["thermal_resistance", "abs_max_ratings"], strict=True
        )
        thermal_table.write_text(
            "Thermal Information 5 V\n1. Operating Junction\nθJA\f56 K/W  Page 3 of 5\n",
            encoding="utf-8",
        )
        rc_noise, noise = extract_facts(
            thermal_table, required_keys=["thermal_resistance", "abs_max_ratings"], strict=True
        )

        footer_joined = root / "footer_joined.txt"
        footer_joined.write_text(
            "Pin configuration\n" + ("\n" * 30) + "1 ORDER     2 STATUS\n3 ISSUE     4 DATE\n",
            encoding="utf-8",
        )
        rc_footer_join, _ = extract_facts(footer_joined, required_keys=["pin_configuration"], strict=True)

        ec_prose = root / "ec_prose.txt"
        ec_prose.write_text(
            "Electrical Characteristics\n"
            "Channel 1 input offset voltage 0.5 mV\n"
            "Channel 2 input offset voltage 0.5 mV\n",
            encoding="utf-8",
        )
        rc_channel, _ = extract_facts(ec_prose, required_keys=["pin_configuration"], strict=True)

        bank_prose = root / "bank_prose.txt"
        bank_prose.write_text(
            "Recommended Operating Conditions\n"
            "Bank 0 I/O supply voltage 1.8 V to 3.3 V\n"
            "Bank 1 I/O supply voltage 1.8 V to 3.3 V\n",
            encoding="utf-8",
        )
        rc_bank, _ = extract_facts(bank_prose, required_keys=["pin_configuration"], strict=True)

        mode_prose = root / "mode_prose.txt"
        mode_prose.write_text(
            "Detailed Description\n"
            "Mode 1 in active regulation draws 2 mA\n"
            "Mode 2 in sleep state draws 10 uA\n"
            "C1 C2 GND SW VOUT\n",
            encoding="utf-8",
        )
        rc_mode_refdes, _ = extract_facts(mode_prose, required_keys=["pin_configuration"], strict=True)

        roc_only = root / "roc_only.txt"
        roc_only.write_text(
            "Recommended Operating Conditions\n"
            "VCC Supply voltage 1.65 5.5 V\n"
            "Recommended operating junction temperature -40 °C to 125 °C\n",
            encoding="utf-8",
        )
        rc_roc_absmax, _ = extract_facts(roc_only, required_keys=["abs_max_ratings"], strict=True)

        multi_col_pins = root / "multi_col_pins.txt"
        multi_col_pins.write_text(
            "4 Pin Configuration and Functions\n"
            "1   VIN      2   GND\n"
            "3   EN       4   FB\n",
            encoding="utf-8",
        )
        rc_multicol, out_multicol = extract_facts(multi_col_pins, required_keys=["pin_configuration"], strict=True)

        name_first_pins = root / "name_first_pins.txt"
        name_first_pins.write_text(
            "Table 4-1. Pin Functions\n"
            "NAME   NO.   TYPE   DESCRIPTION\n"
            "GND    1     –      Ground pin\n"
            "SW     2     O      Switch node\n"
            "VIN    3     –      Input supply\n"
            "FB     4     I      Feedback input\n",
            encoding="utf-8",
        )
        rc_namefirst, out_namefirst = extract_facts(name_first_pins, required_keys=["pin_configuration"], strict=True)

        nfkc_txt = root / "nfkc_degc.txt"
        nfkc_txt.write_text(
            "Thermal Information\n"
            "R\u03b8JA = 52.3 \u2103/W\n"
            "Recommended Operating Conditions\n"
            "Quiescent supply current = 12 \u00b5A\n"
            "Power-on reset delay time = 25 \u00b5s\n",
            encoding="utf-8",
        )
        rc_nfkc, out_nfkc = extract_facts(
            nfkc_txt,
            required_keys=["thermal_resistance", "operating_conditions", "power_sequencing_reset"],
            strict=True,
        )

        example_poisoned = _has_example_template_flag(json.loads(EXAMPLE_SPEC))

        # --- v7.0.0 Self-Tests ---
        # v7-1: L3 bbox-layout XML word-coordinate multi-column pin table reconstruction
        l3_xml = (
            '<doc><page width="612" height="792">'
            '<word xMin="50" yMin="60" xMax="140" yMax="70">Pin Configuration</word>'
            '<word xMin="50" yMin="90" xMax="80" yMax="100">QFN16</word>'
            '<word xMin="140" yMin="90" xMax="185" yMax="100">Pin Name</word>'
            '<word xMin="260" yMin="90" xMax="310" yMax="100">Description</word>'
            '<word xMin="50" yMin="110" xMax="58" yMax="120">1</word>'
            '<word xMin="140" yMin="110" xMax="170" yMax="120">VDD</word>'
            '<word xMin="260" yMin="110" xMax="340" yMax="120">Supply input</word>'
            '<word xMin="50" yMin="130" xMax="58" yMax="140">2</word>'
            '<word xMin="140" yMin="130" xMax="170" yMax="140">GND</word>'
            '<word xMin="260" yMin="130" xMax="340" yMax="140">Ground reference</word>'
            '<word xMin="50" yMin="150" xMax="58" yMax="160">3</word>'
            '<word xMin="140" yMin="150" xMax="175" yMax="160">SWDIO</word>'
            '<word xMin="260" yMin="150" xMax="340" yMax="160">Debug data</word>'
            '</page></doc>'
        )
        l3_pages = _parse_bbox_xml(l3_xml)
        _, l3_pmap, _, l3_multi_pkg = _reconstruct_bbox_text_and_pin_tables(l3_pages)
        # Reject BOM table with bare "No." outside a pin section
        l3_bom_xml = (
            '<doc><page width="612" height="792">'
            '<word xMin="50" yMin="60" xMax="140" yMax="70">Bill of Materials</word>'
            '<word xMin="50" yMin="90" xMax="70" yMax="100">No.</word>'
            '<word xMin="140" yMin="90" xMax="170" yMax="100">Name</word>'
            '<word xMin="50" yMin="110" xMax="58" yMax="120">1</word>'
            '<word xMin="140" yMin="110" xMax="155" yMax="120">C1</word>'
            '<word xMin="50" yMin="130" xMax="58" yMax="140">2</word>'
            '<word xMin="140" yMin="130" xMax="155" yMax="140">R1</word>'
            '<word xMin="50" yMin="150" xMax="58" yMax="160">3</word>'
            '<word xMin="140" yMin="150" xMax="155" yMax="160">L1</word>'
            '</page></doc>'
        )
        _, l3_bom_pmap, _, _ = _reconstruct_bbox_text_and_pin_tables(_parse_bbox_xml(l3_bom_xml))
        # Multi-package columns without disambiguation -> flagged ambiguous
        l3_mp_xml = (
            '<doc><page width="612" height="792">'
            '<word xMin="50" yMin="60" xMax="140" yMax="70">Pin Configuration</word>'
            '<word xMin="50" yMin="90" xMax="85" yMax="100">LQFP48</word>'
            '<word xMin="120" yMin="90" xMax="155" yMax="100">QFN48</word>'
            '<word xMin="220" yMin="90" xMax="265" yMax="100">Pin Name</word>'
            '<word xMin="50" yMin="110" xMax="58" yMax="120">1</word>'
            '<word xMin="120" yMin="110" xMax="128" yMax="120">2</word>'
            '<word xMin="220" yMin="110" xMax="250" yMax="120">VDD</word>'
            '<word xMin="50" yMin="130" xMax="58" yMax="140">2</word>'
            '<word xMin="120" yMin="130" xMax="128" yMax="140">3</word>'
            '<word xMin="220" yMin="130" xMax="250" yMax="140">GND</word>'
            '</page></doc>'
        )
        _, _, _, l3_mp_ambig = _reconstruct_bbox_text_and_pin_tables(_parse_bbox_xml(l3_mp_xml))
        v7_l3_ok = (
            l3_pmap == {"1": "VDD", "2": "GND", "3": "SWDIO"}
            and not l3_multi_pkg
            and not l3_bom_pmap
            and l3_mp_ambig
        )

        # v7-2: L4 geometric pinout diagram reconstruction (+ reject register/BOM tables)
        l4_xml = (
            '<doc><page width="612" height="792">'
            '<word xMin="220" yMin="80" xMax="320" yMax="92">Pinout Top View</word>'
            '<word xMin="120" yMin="140" xMax="150" yMax="150">VDD</word>'
            '<word xMin="170" yMin="140" xMax="178" yMax="150">1</word>'
            '<word xMin="120" yMin="165" xMax="150" yMax="175">GND</word>'
            '<word xMin="170" yMin="165" xMax="178" yMax="175">2</word>'
            '<word xMin="300" yMin="165" xMax="308" yMax="175">3</word>'
            '<word xMin="325" yMin="165" xMax="360" yMax="175">VOUT</word>'
            '<word xMin="300" yMin="140" xMax="308" yMax="150">4</word>'
            '<word xMin="325" yMin="140" xMax="350" yMax="150">EN</word>'
            '</page></doc>'
        )
        l4_fact = _extract_l4_geometric_pinout(_parse_bbox_xml(l4_xml))
        l4_reg_xml = (
            '<doc><page width="612" height="792">'
            '<word xMin="50" yMin="80" xMax="160" yMax="92">Register Map</word>'
            '<word xMin="120" yMin="140" xMax="150" yMax="150">YEN</word>'
            '<word xMin="170" yMin="140" xMax="178" yMax="150">1</word>'
            '<word xMin="120" yMin="165" xMax="150" yMax="175">ZEN</word>'
            '<word xMin="170" yMin="165" xMax="178" yMax="175">2</word>'
            '<word xMin="120" yMin="190" xMax="150" yMax="200">XEN</word>'
            '<word xMin="170" yMin="190" xMax="178" yMax="200">3</word>'
            '<word xMin="120" yMin="215" xMax="150" yMax="225">BIT0</word>'
            '<word xMin="170" yMin="215" xMax="178" yMax="225">4</word>'
            '</page></doc>'
        )
        l4_reg_fact = _extract_l4_geometric_pinout(_parse_bbox_xml(l4_reg_xml))
        v7_l4_ok = (
            l4_fact is not None
            and l4_fact["status"] == "VERIFIED"
            and l4_fact["pin_map"] == {"1": "VDD", "2": "GND", "3": "VOUT", "4": "EN"}
            and l4_reg_fact is None
        )

        # v7-3: L5 symbol_text_concordance (prose-only MUST cap at PARTIAL without pin_map; heading "5 Pin Configuration" not 5-pin)
        sym_l5 = root / "l5.kicad_sym"
        sym_l5.write_text(
            '(kicad_symbol_lib (version 20241209)\n'
            '  (symbol "GenericQuad"\n'
            '    (symbol "GenericQuad_1_1"\n'
            '      (pin power_in line (at 0 0 0) (length 2.54) (name "VDD") (number "1"))\n'
            '      (pin power_in line (at 0 -2.54 0) (length 2.54) (name "GND") (number "2"))\n'
            '      (pin input line (at 0 -5.08 0) (length 2.54) (name "SDA") (number "3"))\n'
            '      (pin input line (at 0 -7.62 0) (length 2.54) (name "SCL") (number "4"))\n'
            '    )\n'
            '  )\n'
            ')\n',
            encoding="utf-8",
        )
        l5_prose_txt = root / "l5_prose.txt"
        l5_prose_txt.write_text(
            "5 Pin Configuration\n"
            "4-pin DFN-4 sensor overview.\n"
            "Connect VDD to 3.3 V supply and GND to ground.\n"
            "Communicates over SDA and SCL serial interface.\n",
            encoding="utf-8",
        )
        rc_l5_prose, out_l5_prose = extract_facts(
            l5_prose_txt,
            required_keys=["pin_configuration"],
            strict=True,
            symbol_file=sym_l5,
            symbol_name="GenericQuad",
        )
        l5_bound_txt = root / "l5_bound.txt"
        l5_bound_txt.write_text(
            "4-pin DFN-4 sensor summary.\n"
            "Terminal 1 connects to VDD.\n"
            "Terminal 2 connects to GND.\n"
            "Terminal 3 connects to SDA.\n"
            "Terminal 4 connects to SCL.\n",
            encoding="utf-8",
        )
        rc_l5_bound, out_l5_bound = extract_facts(
            l5_bound_txt,
            required_keys=["pin_configuration"],
            strict=True,
            symbol_file=sym_l5,
            symbol_name="GenericQuad",
        )
        pkg_cnt_check = 5 not in _extract_declared_pin_counts("5 Pin Configuration\n4-pin DFN-4")
        v7_l5_ok = (
            rc_l5_prose == EXIT_INCOMPLETE
            and out_l5_prose["facts"]["pin_configuration"].get("status") == "PARTIAL"
            and "pin_map" not in out_l5_prose["facts"]["pin_configuration"]
            and rc_l5_bound == EXIT_VERIFIED
            and out_l5_bound["facts"]["pin_configuration"].get("method") == "symbol_text_concordance"
            and pkg_cnt_check
        )

        # v7-4: L6 visual evidence packet generation (scanned/unresolved PDF -> pdftoppm PNG + EVIDENCE_PACKET_READY)
        scanned_pdf = root / "scanned_no_pins.pdf"
        scanned_pdf.write_bytes(_build_minimal_pdf(["BT", "/F1 12 Tf", "1 0 0 1 50 720 Tm (Image Diagram) Tj", "ET"]))
        render_dir = root / "evidence_pngs"
        if shutil.which("pdftoppm") and shutil.which("pdftotext"):
            rc_l6_tool, out_l6_tool = extract_facts(
                scanned_pdf,
                required_keys=["pin_configuration"],
                strict=True,
                render_unresolved_dir=render_dir,
                tool_mode=True,
            )
            rc_l6_strict, _ = extract_facts(
                scanned_pdf,
                required_keys=["pin_configuration"],
                strict=True,
                render_unresolved_dir=render_dir,
                tool_mode=False,
            )
            rpages = out_l6_tool.get("rendered_pages", [])
            v7_l6_ok = (
                rc_l6_tool == EXIT_VERIFIED
                and rc_l6_strict == EXIT_INCOMPLETE
                and out_l6_tool.get("status") == "EVIDENCE_PACKET_READY"
                and out_l6_tool.get("blocking_scope") == "part"
                and out_l6_tool.get("continue") is True
                and "DO_NOT_ABORT_DESIGN" in str(out_l6_tool.get("agent_directive", ""))
                and len(rpages) >= 1
                and Path(rpages[0]["png_path"]).is_file()
                and len(rpages[0]["png_sha256"]) == 64
            )
        else:
            v7_l6_ok = True

        # v7-5: --attest verification (2-source PASS, swapped pins exit 3, page 99 exit 4, symbol-only PARTIAL, tamper exit 5, short names + omitted_pins)
        att_src = root / "att_src.txt"
        att_src.write_text(
            "Pinout Overview\n1   VDD\n2   GND\n3   SDA\n4   SCL\n",
            encoding="utf-8",
        )
        att_sha = _sha256_file(att_src)
        att_ok_file = root / "att_ok.json"
        att_ok_file.write_text(
            json.dumps({"pdf_sha256": att_sha, "page": 1, "expected_pin_count": 4, "pins": {"1": "VDD", "2": "GND", "3": "SDA", "4": "SCL"}}),
            encoding="utf-8",
        )
        rc_att_ok, out_att_ok = verify_attestation(
            att_src, att_ok_file, page=1, symbol_file=sym_l5, symbol_name="GenericQuad", strict=True
        )

        # Swapped pins 1=SCL..4=VDD against 1=VDD..4=SCL -> MUST fail exit 3!
        att_swap_file = root / "att_swap.json"
        att_swap_file.write_text(
            json.dumps({"pdf_sha256": att_sha, "page": 1, "pins": {"1": "SCL", "2": "SDA", "3": "GND", "4": "VDD"}}),
            encoding="utf-8",
        )
        rc_att_swap, out_att_swap = verify_attestation(att_src, att_swap_file, page=1, strict=True)

        # Nonexistent page 99 -> MUST fail exit 4 PAGE_OUT_OF_RANGE!
        rc_att_p99, out_att_p99 = verify_attestation(
            att_src, att_ok_file, page=99, symbol_file=sym_l5, symbol_name="GenericQuad", strict=True
        )

        # Symbol-only on unrelated page text -> MUST cap at PARTIAL_SINGLE_SOURCE (exit 4 under --strict)!
        att_unrel_src = root / "att_unrel.txt"
        att_unrel_src.write_text("Unrelated overview without pin numbers.\n", encoding="utf-8")
        att_unrel_file = root / "att_unrel.json"
        att_unrel_file.write_text(
            json.dumps({"pdf_sha256": _sha256_file(att_unrel_src), "page": 1, "pins": {"1": "VDD", "2": "GND", "3": "SDA", "4": "SCL"}}),
            encoding="utf-8",
        )
        rc_att_symonly, out_att_symonly = verify_attestation(
            att_unrel_src, att_unrel_file, page=1, symbol_file=sym_l5, symbol_name="GenericQuad", strict=True
        )

        att_tamper_file = root / "att_tamper.json"
        att_tamper_file.write_text(
            json.dumps({"pdf_sha256": "0" * 64, "page": 1, "pins": {"1": "VDD", "2": "GND"}}),
            encoding="utf-8",
        )
        rc_att_tamper, out_att_tamper = verify_attestation(att_src, att_tamper_file, page=1, strict=True)

        att_gap_file = root / "att_gap.json"
        att_gap_file.write_text(
            json.dumps({"pdf_sha256": att_sha, "page": 1, "pins": {"1": "VDD", "2": "GND", "4": "SCL"}}),
            encoding="utf-8",
        )
        rc_att_gap, out_att_gap = verify_attestation(att_src, att_gap_file, page=1, strict=True)

        # Short pin names (IN, ON, +, -) + explicit omitted_pins=[3] accepted cleanly
        att_short_src = root / "att_short.txt"
        att_short_src.write_text("1 IN\n2 ON\n4 +\n5 -\n", encoding="utf-8")
        att_short_file = root / "att_short.json"
        att_short_file.write_text(
            json.dumps({"pdf_sha256": _sha256_file(att_short_src), "page": 1, "omitted_pins": [3], "pins": {"1": "IN", "2": "ON", "4": "+", "5": "-"}}),
            encoding="utf-8",
        )
        rc_att_short, out_att_short = verify_attestation(att_short_src, att_short_file, page=1, strict=False)

        att_single_src = root / "att_empty_page.txt"
        att_single_src.write_text("  ", encoding="utf-8")
        att_single_file = root / "att_single.json"
        att_single_file.write_text(
            json.dumps({"pdf_sha256": _sha256_file(att_single_src), "page": 1, "pins": {"1": "VDD", "2": "GND"}}),
            encoding="utf-8",
        )
        rc_att_single_strict, out_att_single = verify_attestation(att_single_src, att_single_file, page=1, strict=True)
        rc_att_single_tool, _ = verify_attestation(att_single_src, att_single_file, page=1, strict=True, tool_mode=True)

        v7_attest_ok = (
            rc_att_ok == EXIT_VERIFIED
            and out_att_ok.get("status") == "VERIFIED_BY_TRANSCRIPTION"
            and rc_att_swap == EXIT_DESIGN_VIOLATION
            and out_att_swap.get("code") == "ATTEST_PDF_PIN_MISMATCH"
            and rc_att_p99 == EXIT_INCOMPLETE
            and out_att_p99.get("code") == "PAGE_OUT_OF_RANGE"
            and rc_att_symonly == EXIT_INCOMPLETE
            and out_att_symonly.get("status") == "PARTIAL_SINGLE_SOURCE"
            and rc_att_tamper == EXIT_UNSOUND_TAMPER
            and out_att_tamper.get("status") == "UNSOUND_TAMPER"
            and rc_att_gap == EXIT_DESIGN_VIOLATION
            and out_att_gap.get("code") == "ATTEST_NON_CONTIGUOUS_PINS"
            and rc_att_short == EXIT_VERIFIED
            and out_att_short.get("text_concordance_ratio") == 1.0
            and rc_att_single_strict == EXIT_INCOMPLETE
            and out_att_single.get("status") == "PARTIAL_SINGLE_SOURCE"
            and rc_att_single_tool == EXIT_VERIFIED
        )

        # v7-6: Mechanical connector & isolation facts extraction (+ reject CMTI kV/us, <100V, convert Vpeak, reject --spec builtin collision)
        mech_iso_txt = root / "conn_iso.txt"
        mech_iso_txt.write_text(
            "Mechanical Specifications\n"
            "Recommended PCB thickness: 1.2 mm to 1.6 mm\n"
            "Through-hole solder tail length: 2.3 mm\n"
            "Safety Ratings\n"
            "Isolation withstand voltage V_ISO = 2.5 kVrms for 1 minute\n",
            encoding="utf-8",
        )
        rc_mi, out_mi = extract_facts(
            mech_iso_txt,
            required_keys=["recommended_pcb_thickness_mm", "tht_tail_length_mm", "isolation_withstand_vrms"],
            strict=True,
        )
        cmti_txt = root / "cmti_only.txt"
        cmti_txt.write_text(
            "Reinforced isolation CMTI = 100 kV/us minimum.\n"
            "Galvanic isolation logic supply = 3.3 V.\n",
            encoding="utf-8",
        )
        rc_cmti, _ = extract_facts(cmti_txt, required_keys=["isolation_withstand_vrms"], strict=True)
        vpk_parsed = _parse_isolation_voltage_in_text("Isolation withstand voltage 5000 Vpeak")
        rc_coll, out_coll = extract_facts(
            mech_iso_txt,
            custom_spec={"isolation_withstand_vrms": {"patterns": ["HBM"]}},
            strict=True,
        )
        v7_mech_iso_ok = (
            rc_mi == EXIT_VERIFIED
            and out_mi["facts"]["recommended_pcb_thickness_mm"].get("parsed_range_mm") == [1.2, 1.6]
            and out_mi["facts"]["tht_tail_length_mm"].get("parsed_value_mm") == 2.3
            and out_mi["facts"]["isolation_withstand_vrms"].get("parsed_value_vrms") == 2500.0
            and rc_cmti == EXIT_INCOMPLETE
            and vpk_parsed is not None
            and abs(vpk_parsed.get("parsed_value_vrms", 0.0) - 3535.53) < 0.05
            and rc_coll == EXIT_INCOMPLETE
            and out_coll.get("code") == "SPEC_BUILTIN_KEY_COLLISION"
        )

        p3_quotes = out_full["facts"]["power_sequencing_reset"]["matches"]
        ok = (
            rc_pins == EXIT_VERIFIED
            and pin_report["facts"]["pin_configuration"]["distinct_pins_found"] == ["1", "2"]
            and rc_repeat == EXIT_INCOMPLETE
            and repeated["facts"]["pin_configuration"]["status"] == "PARTIAL"
            and rc_units == EXIT_VERIFIED
            and out_units["facts"]["thermal_resistance"]["match_count"] >= 2
            and rc_nfkc == EXIT_VERIFIED
            and out_nfkc["facts"]["thermal_resistance"]["status"] == "VERIFIED"
            and rc_noise == EXIT_INCOMPLETE
            and len(noise["missing_required_facts"]) == 2
            and rc_footer_join == EXIT_INCOMPLETE
            and rc_channel == EXIT_INCOMPLETE
            and rc_bank == EXIT_INCOMPLETE
            and rc_mode_refdes == EXIT_INCOMPLETE
            and rc_roc_absmax == EXIT_INCOMPLETE
            and rc_multicol == EXIT_VERIFIED
            and out_multicol["facts"]["pin_configuration"]["distinct_pins_found"] == ["1", "2", "3", "4"]
            and rc_namefirst == EXIT_VERIFIED
            and out_namefirst["facts"]["pin_configuration"]["distinct_pins_found"] == ["1", "2", "3", "4"]
            and example_poisoned
            and rc_full == EXIT_VERIFIED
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
            and v7_l3_ok
            and v7_l4_ok
            and v7_l5_ok
            and v7_l6_ok
            and v7_attest_ok
            and v7_mech_iso_ok
        )
        print(
            _report_json(
                {
                    "self_test": "PASS" if ok else "FAIL",
                    "two_column_pin_table_rc": rc_pins,
                    "repeated_pin_and_footer_rc": rc_repeat,
                    "thermal_and_storage_synonyms_rc": rc_units,
                    "unit_and_heading_noise_rc": rc_noise,
                    "footer_joined_order_status_rc": rc_footer_join,
                    "ec_channel_offset_rc": rc_channel,
                    "fpga_bank_io_rc": rc_bank,
                    "prose_mode_and_refdes_rc": rc_mode_refdes,
                    "roc_abs_max_rejected_rc": rc_roc_absmax,
                    "real_multicol_pin_table_rc": rc_multicol,
                    "real_name_first_pin_table_rc": rc_namefirst,
                    "example_spec_poisoned": example_poisoned,
                    "v7_l3_bbox_table_ok": v7_l3_ok,
                    "v7_l4_geometric_pinout_ok": v7_l4_ok,
                    "v7_l5_symbol_concordance_ok": v7_l5_ok,
                    "v7_l6_visual_packet_ok": v7_l6_ok,
                    "v7_attest_ok": v7_attest_ok,
                    "v7_mech_iso_facts_ok": v7_mech_iso_ok,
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
                0 if ok else EXIT_INCOMPLETE,
            )
        )
        return 0 if ok else EXIT_INCOMPLETE


def _main_inner() -> int:
    parser = argparse.ArgumentParser(
        description="Extract page-cited quantitative verbatim datasheet facts with L1-L6 ladder and --attest verification."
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
        "--symbol-file",
        type=Path,
        help="Optional official .kicad_sym file for L5 symbol_text_concordance or --attest corroboration",
    )
    parser.add_argument(
        "--symbol-name",
        help="Symbol name within --symbol-file for L5 concordance or --attest corroboration",
    )
    parser.add_argument(
        "--render-unresolved-pages",
        nargs="?",
        const=Path("verify/datasheet_pages"),
        default=None,
        type=Path,
        help="L6: render up to 4 candidate PDF pages as PNGs into this directory (default: verify/datasheet_pages) when required facts remain unresolved",
    )
    parser.add_argument(
        "--tool-mode",
        action="store_true",
        help="Return exit 0 when L6 EVIDENCE_PACKET_READY or single-source attestation is emitted (non-blocking part flow)",
    )
    parser.add_argument(
        "--attest",
        type=Path,
        help="Path to visually transcribed pinmap JSON to verify deterministically against --input",
    )
    parser.add_argument(
        "--page",
        "--pages",
        dest="page",
        type=str,
        help="1-based PDF page number or multi-page spec (e.g. 10, 10,11, or 10-11) for --attest verification",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit 4 (VALIDATION_INCOMPLETE) if any required fact is CANNOT_VERIFY",
    )
    parser.add_argument("--out", type=Path, help="Optional output file path for datasheet_facts.json")
    parser.add_argument("--example-spec", action="store_true", help="Print a template custom --spec JSON and exit")
    parser.add_argument("--self-test", action="store_true", help="Run built-in grounding, ladder & attestation self-tests")
    args = parser.parse_args()

    if args.example_spec:
        print(EXAMPLE_SPEC)
        return 0

    if args.self_test:
        return run_self_test()

    if not args.input:
        parser.error("--input is required unless --self-test is specified")

    if args.attest:
        rc, result = verify_attestation(
            source_path=args.input,
            attest_path=args.attest,
            page=args.page,
            part=args.part,
            symbol_file=args.symbol_file,
            symbol_name=args.symbol_name,
            strict=args.strict,
            tool_mode=args.tool_mode,
        )
        payload = _report_json(result, rc)
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(payload + "\n", encoding="utf-8")
        print(payload)
        return rc

    custom_spec = None
    spec_sha256: str | None = None
    if args.spec:
        try:
            spec_raw = args.spec.read_bytes()
            spec_sha256 = hashlib.sha256(spec_raw).hexdigest()
            custom_spec = json.loads(spec_raw.decode("utf-8"))
        except Exception as exc:
            payload = _report_json(
                {"status": "VALIDATION_INCOMPLETE", "error": f"Invalid --spec JSON: {exc}"}, EXIT_INCOMPLETE
            )
            if args.out:
                args.out.parent.mkdir(parents=True, exist_ok=True)
                args.out.write_text(payload + "\n", encoding="utf-8")
            print(payload)
            return EXIT_INCOMPLETE
        if _has_example_template_flag(custom_spec):
            payload = _report_json(
                {
                    "status": "VALIDATION_INCOMPLETE",
                    "reason": "EXAMPLE_SPEC_UNMODIFIED",
                    "code": "EXAMPLE_SPEC_UNMODIFIED",
                    "spec_sha256": spec_sha256,
                    "error": "Unmodified --example-spec template detected ('_example_template': true). Customize for your design and remove '_example_template'.",
                },
                EXIT_INCOMPLETE,
            )
            if args.out:
                args.out.parent.mkdir(parents=True, exist_ok=True)
                args.out.write_text(payload + "\n", encoding="utf-8")
            print(payload)
            return EXIT_INCOMPLETE

    req_keys = [k.strip() for k in args.require.split(",") if k.strip()] if args.require else None
    rc, result = extract_facts(
        source_path=args.input,
        part=args.part,
        required_keys=req_keys,
        custom_spec=custom_spec,
        strict=args.strict,
        symbol_file=args.symbol_file,
        symbol_name=args.symbol_name,
        render_unresolved_dir=args.render_unresolved_pages,
        tool_mode=args.tool_mode,
    )
    if spec_sha256 is not None:
        result["spec_sha256"] = spec_sha256
    payload = _report_json(result, rc)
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
        print(
            _report_json(
                {"status": "ERROR", "exit_code": EXIT_INCOMPLETE, "error": f"{type(exc).__name__}: {exc}"},
                EXIT_INCOMPLETE,
            )
        )
        return EXIT_INCOMPLETE


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Verbatim datasheet fact extractor with page citations and fail-closed CANNOT_VERIFY gate.

Extracts hardware-critical parameters from PDF datasheets (via pdftotext with a layout-preserving table fallback) or cached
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
import unicodedata
from pathlib import Path
from typing import Any


def _report_json(report: dict[str, Any], exit_code: int) -> str:
    """Serialize a CLI report, preserving the gate's native result fields."""
    report = dict(report)
    report["tool_sha256"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    report["exit_code"] = exit_code
    report.setdefault("status", report.get("self_test", "ERROR" if exit_code else "PASS"))
    facts = report.get("facts", {})
    findings = report.setdefault("findings", [
        {"fact": key, "status": facts.get(key, {}).get("status", "CANNOT_VERIFY")}
        for key in report.get("missing_required_facts", [])
    ])
    if not findings and (exit_code or report.get("error")):
        findings = [{
            "code": report.get("reason", report.get("code", report["status"])),
            "detail": report.get("error") or report.get("detail") or report["status"],
        }]
        report["findings"] = findings
    report.setdefault("summary", {"finding_count": len(findings)})
    return json.dumps(report, indent=2)


EXIT_VERIFIED = 0
EXIT_TOOL_MISSING = 1
EXIT_INCOMPLETE = 4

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
    r"kV|mV|uV|µV|μV|V(?:rms|pk|dc|ac)?|"
    r"mA|uA|µA|μA|nA|A(?:rms|pk|dc)?|"
    r"mW|uW|µW|μW|W|"
    r"°C/W|C/W|K/W|°C|K\b|"
    r"MΩ|kΩ|mΩ|Ω|MOhm|kOhm|mOhm|Ohm|"
    r"GHz|MHz|kHz|Hz|"
    r"ms|us|µs|μs|ns|ps|s\b|"
    r"ns/V|V/us|V/µs|V/μs|V/ns|V/ms|"
    r"uF|µF|μF|nF|pF|mF|F\b|"
    r"uH|µH|μH|nH|mH|H\b|"
    r"mm|mil|um|µm|μm|cm|"
    r"dBm|dBc|dB|ppm|%"
    r")\b"
    r"|\b\d+(?:\.\d+)?\s*[*×x]\s*V(?:DD|CC|IN|IO|BAT|BUS)\b"
    r"|(?:<=|>=|±|<|>|=)\s*[+-]?\d+(?:\.\d+)?\s*(?:V|mV|A|mA|uA|µA|μA|W|mW|°C|C|ns|us|µs|μs|ms|MHz|kHz|Hz|%|mm|Ω|Ohm)"
    r")",
    re.IGNORECASE,
)

# Page footer / header noise detector (blocks e.g. "GENERIC-IC ... 1 of 18 ... June 2017" and
# layout-joined footer columns like "1 ORDER   2 STATUS" / "3 ISSUE   4 DATE" from matching pin tables!)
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
    # Footer / title-block / EC-table metadata words that must never certify pin tables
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
}

# Pin section & non-pin section heading detectors (exclude TOC dot leaders)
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

# Structured pin-table row: single-column OR multi-column pdftotext -layout pin tables
PIN_NUMBER = r"(\d{1,3}|[A-Z]\d{1,2})"
PIN_NAME = r"((?=[A-Z0-9_/+\-#~]*[A-Z])[A-Z0-9_/+\-#~]{1,20})"
# Strictly reject lowercase prose words ("in", "out", "input") as pin-type tokens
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


def _is_valid_pin_name(raw_name: str, *, in_pin_section: bool) -> bool:
    up = raw_name.upper()
    if up in NON_PIN_NAME_STOPWORDS or re.fullmatch(r"\d+", up):
        return False
    if TITLE_PROSE_RE.fullmatch(raw_name):
        return False
    if len(up) == 1 and not in_pin_section:
        return False
    return True


def _is_valid_pin_number(raw_num: str, *, in_pin_section: bool) -> bool:
    up = raw_num.upper()
    if up.isdecimal():
        return True
    # Alphanumeric BGA ball IDs (e.g. A1, C4) only accepted inside an explicit pin table
    return in_pin_section


def _is_footer_line(line: str, *, page_line_num: int = 0, page_total_lines: int = 0, blank_gap_before: int = 0) -> bool:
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
        # Reject schematic refdes sequences like "C1 C2 GND SW VOUT"
        if not (REFDES_PAIR_RE.fullmatch(pnum) and REFDES_PAIR_RE.fullmatch(pname.upper())):
            if _is_valid_pin_number(pnum, in_pin_section=in_pin_section) and _is_valid_pin_name(pname, in_pin_section=in_pin_section):
                return [pnum]
    # Name-first rows (NAME PIN TYPE) strictly require pin-table section context!
    if in_pin_section:
        m = PIN_TABLE_NAME_FIRST_RE.match(line)
        if m:
            pname, pnum = m.group(1), m.group(2).upper()
            if not (REFDES_PAIR_RE.fullmatch(pnum) and REFDES_PAIR_RE.fullmatch(pname.upper())):
                if _is_valid_pin_number(pnum, in_pin_section=True) and _is_valid_pin_name(pname, in_pin_section=True):
                    return [pnum]
    m = PIN_TABLE_COLON_RE.search(line)
    if m:
        pnum, pname = m.group(1).upper(), m.group(2)
        if _is_valid_pin_number(pnum, in_pin_section=in_pin_section) and _is_valid_pin_name(pname, in_pin_section=in_pin_section):
            return [pnum]
    # Multi-column pin rows (1 VIN   2 GND) strictly require pin-table section context!
    if in_pin_section:
        m = PIN_TABLE_MULTI_RE.search(line)
        if m:
            p1, n1, p2, n2 = m.group(1).upper(), m.group(2), m.group(3).upper(), m.group(4)
            if (
                _is_valid_pin_name(n1, in_pin_section=True)
                and _is_valid_pin_name(n2, in_pin_section=True)
                and len(n1) >= 2
                and len(n2) >= 2
            ):
                return [p1, p2]
    return []

# Bare heading detector (section titles without quantitative data)
BARE_HEADING_RE = re.compile(
    r"^\s*(?:(?:section|chapter|table|page)\s+\d+(?:\.\d+)*\s*[:.\-]?\s*|\d+(?:\.\d+)*\.?\s+)?"
    r"[A-Za-z][A-Za-z0-9 /&()\-]{2,80}\s*$",
    re.IGNORECASE,
)

THERMAL_PARAM_RE = re.compile(
    r"(?:\bR[_\s]?(?:θ|theta)?J[ABC](?:\([a-z]+\))?\b|(?:θ|theta)[_\s]?J[ABC](?:\([a-z]+\))?\b|"
    r"(?:Ψ|Psi)[_\s]?J[TB]\b|junction[- ]to[- ](?:ambient|case|board)\b)", re.I,
)
THERMAL_UNIT_RE = re.compile(r"(?:°\s*C|C|K)\s*/\s*W\b", re.I)
THERMAL_VALUE_RE = re.compile(r"(?<![\w.-])\d+(?:\.\d+)?\s*" + THERMAL_UNIT_RE.pattern, re.I)
THERMAL_TABLE_NUMBER_RE = re.compile(r"(?:^|\s)\d+(?:\.\d+)?\s*$")
THERMAL_ROW_WITH_NA_RE = re.compile(r"(?<![\w.-])\d+(?:\.\d+)?\s+(?:N/A|NA|-|–|—)\s+" + THERMAL_UNIT_RE.pattern, re.I)
THERMAL_HEADING_RE = re.compile(r"\bthermal\s+(?:information|characteristics|resistance|metrics)\b", re.I)

ABS_MAX_HEADING_RE = re.compile(r"\b(?:absolute\s+maximum\s+ratings?|limiting\s+values)\b", re.I)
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
    r"(?:operating|maximum) junction|junction temperature)", re.I,
)


RATING_ROW_RE = re.compile(r"^\s*(?:[a-z0-9_()+-]+\s+)?" + RATING_LABEL_RE.pattern + r"\b", re.I)


DEFAULT_FACT_PATTERNS: dict[str, dict[str, Any]] = {
    "abs_max_ratings": {
        "description": "Absolute maximum voltage, current, power, and junction temperature limits",
        "require_quantitative": True,
        "patterns": [
            r"absolute\s+maximum\s+rating",
            r"abs\.?\s*max",
            r"(?:supply|input|drain|collector|pin)\s+voltage",
            RATING_LABEL_RE.pattern,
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


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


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
        # Exposed pad mention with explicit dimension (e.g. "Exposed pad 2.0 mm x 2.0 mm")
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
) -> tuple[int, dict[str, Any]]:
    fact_defs = dict(DEFAULT_FACT_PATTERNS)
    if custom_spec:
        fact_defs.update(custom_spec)
    req_list = required_keys or list(fact_defs)
    rc, text, src_info = extract_text_from_source(source_path, layout=False)
    if rc == EXIT_TOOL_MISSING:
        return rc, {"status": "TOOL_MISSING_FAIL_CLOSED", "source": str(source_path), "error": src_info}

    def scan(content: str, mode: str) -> tuple[int, dict[str, Any]]:
        return _scan_facts(source_path, part, fact_defs, req_list, max_matches_per_fact, strict, content, mode)

    result = scan(text, src_info) if text else None
    if result and "facts" not in result[1]:
        return result
    if source_path.suffix.lower() == ".pdf" and (
        result is None or any(f["status"] != "VERIFIED" for f in result[1]["facts"].values())
    ):
        _, layout_text, layout_info = extract_text_from_source(source_path, layout=True)
        if layout_text and layout_text != text:
            layout_result = scan(layout_text, layout_info)
            if result is None or "facts" not in layout_result[1]:
                return layout_result
            report = result[1]
            # Keep each fact and its citations in one coordinate system. Never pool pin rows across passes.
            rank = {"CANNOT_VERIFY": 0, "PARTIAL": 1, "VERIFIED": 2}
            for key, candidate in layout_result[1]["facts"].items():
                previous = report["facts"][key]
                stronger_ratings = (
                    key == "abs_max_ratings" and candidate["status"] == previous["status"]
                    and candidate.get("in_ratings_table") and not previous.get("in_ratings_table")
                )
                if rank[candidate["status"]] > rank[previous["status"]] or stronger_ratings:
                    report["facts"][key] = candidate
            modes = {fact["source_type"] for fact in report["facts"].values() if fact["matches"]}
            if modes:
                report["source_type"] = modes.pop() if len(modes) == 1 else "pdf_pdftotext_mixed"
            report["pages_indexed"] = max(report["pages_indexed"], layout_result[1]["pages_indexed"])
            return _fact_result(report, req_list, strict)
        if result is None:
            src_info = layout_info
    if result is not None:
        return result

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


def _scan_facts(
    source_path: Path, part: str | None, fact_defs: dict[str, dict[str, Any]], req_list: list[str],
    max_matches_per_fact: int, strict: bool, text: str, src_info: str,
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
        req_quant = key in DEFAULT_FACT_PATTERNS or bool(fdef.get("require_quantitative", True))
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
                # Allow text-cache synthetic page-prefixed section headers ("Page 1: Absolute Maximum Ratings")
                # to update section state without ever accepting the line itself as evidence.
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
                # Large vertical gap (>= 15 blank lines) on the same page before a non-table footer breaks bare-pair mode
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
                    # Strictly require Absolute Maximum section context (or explicit inline "abs max" outside
                    # Recommended Operating / EC sections) and reject Recommended / typical rows!
                    explicit_inline = (
                        ABS_MAX_INLINE_RE.search(line_text) is not None
                        and not in_other_ratings_section
                        and not BARE_HEADING_RE.match(line_text)
                    )
                    is_roc_or_typ = ABS_MAX_REJECT_RE.search(line_text) is not None
                    has_quant = QUANTITATIVE_VALUE_RE.search(line_text) is not None
                    is_thermal_res_only = (
                        THERMAL_UNIT_RE.search(line_text) is not None
                        and re.search(r"[+-]?\d+(?:\.\d+)?\s*(?:kV|mV|V|mA|A|mW|W|°\s*C|K)\b(?!\s*/)", line_text, re.I) is None
                    )
                    grounded = bool(
                        (in_abs_max_section or explicit_inline)
                        and not is_roc_or_typ
                        and has_quant
                        and not is_thermal_res_only
                    )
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
                    # Multi-line table support for R_thetaJA / R_thetaJC spanning adjacent lines on the same page
                    # Case A: param/description on line i, value + °C/W (or number) on line i+1/i+2
                    # Case B: column header with °C/W on lines i-3..i-1, param + numeric value on line i
                    joined_quote = None
                    if THERMAL_PARAM_RE.search(line_text):
                        for off in (1, 2):
                            if idx + off < len(indexed_layout):
                                p2, l2, t2, pl2, pt2, bg2 = indexed_layout[idx + off]
                                if p2 == page_num and not _is_footer_line(t2, page_line_num=pl2, page_total_lines=pt2, blank_gap_before=bg2):
                                    combined = f"{line_text.strip()} | {t2.strip()}"
                                    if THERMAL_VALUE_RE.match(t2.strip()):
                                        joined_quote = combined
                                        seen_lines.add(l2)
                                        break
                        if joined_quote is None and THERMAL_TABLE_NUMBER_RE.search(line_text):
                            for off in (1, 2, 3):
                                if idx - off >= 0:
                                    p0, _, t0, pl0, pt0, bg0 = indexed_layout[idx - off]
                                    if p0 == page_num and not _is_footer_line(t0, page_line_num=pl0, page_total_lines=pt0, blank_gap_before=bg0) and THERMAL_UNIT_RE.search(t0):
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

    return _fact_result({
        "strict": strict,
        "part": part or source_path.stem,
        "source": str(source_path),
        "source_type": src_info,
        "source_sha256": _sha256_file(source_path),
        "pages_indexed": total_pages,
        "required_facts": req_list,
        "facts": facts_out,
    }, req_list, strict)


def _fact_result(report: dict[str, Any], required: list[str], strict: bool) -> tuple[int, dict[str, Any]]:
    facts = report["facts"]
    missing = [k for k in required if k not in facts or facts[k]["status"] != "VERIFIED"]
    report["missing_required_facts"] = missing
    report["status"] = "CANNOT_VERIFY" if missing else "VERIFIED"
    return (EXIT_INCOMPLETE if strict and missing else EXIT_VERIFIED), report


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
        rc_units, out_units = extract_facts(thermal_table, required_keys=["thermal_resistance", "abs_max_ratings"], strict=True)
        thermal_table.write_text(
            "Thermal Information 5 V\n1. Operating Junction\nθJA\f56 K/W  Page 3 of 5\n",
            encoding="utf-8",
        )
        rc_noise, noise = extract_facts(thermal_table, required_keys=["thermal_resistance", "abs_max_ratings"], strict=True)

        # Adversarial P0/P1 regression cases:
        # 1. Footer-joined "1 ORDER   2 STATUS" / "3 ISSUE   4 DATE" even under "Pin configuration" heading -> exit 4!
        footer_joined = root / "footer_joined.txt"
        footer_joined.write_text(
            "Pin configuration\n" + ("\n" * 30) + "1 ORDER     2 STATUS\n3 ISSUE     4 DATE\n",
            encoding="utf-8",
        )
        rc_footer_join, _ = extract_facts(footer_joined, required_keys=["pin_configuration"], strict=True)

        # 2. EC table / FPGA / prose rows ("Channel 1/2 input offset", "Bank 0/1 I/O supply", "Mode 1/2 in ...", "C1 C2 GND") -> exit 4!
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

        # 3. Recommended Operating Conditions row MUST NEVER certify abs_max_ratings -> exit 4!
        roc_only = root / "roc_only.txt"
        roc_only.write_text(
            "Recommended Operating Conditions\n"
            "VCC Supply voltage 1.65 5.5 V\n"
            "Recommended operating junction temperature -40 °C to 125 °C\n",
            encoding="utf-8",
        )
        rc_roc_absmax, _ = extract_facts(roc_only, required_keys=["abs_max_ratings"], strict=True)

        # 4. Real multi-column pin table & name-first pin table with dash power types MUST PASS!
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

        # 5. Unicode U+2103 (℃/W) NFKC normalization + micro-sign (µs/µA) recovery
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

        # 6. Unmodified example spec poison guard check
        example_poisoned = _has_example_template_flag(json.loads(EXAMPLE_SPEC))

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
    parser.add_argument("--example-spec", action="store_true", help="Print a template custom --spec JSON and exit")
    parser.add_argument("--self-test", action="store_true", help="Run built-in grounding & heading-rejection self-tests")
    args = parser.parse_args()

    if args.example_spec:
        print(EXAMPLE_SPEC)
        return 0

    if args.self_test:
        return run_self_test()

    if not args.input:
        parser.error("--input is required unless --self-test is specified")

    custom_spec = None
    spec_sha256: str | None = None
    if args.spec:
        try:
            spec_raw = args.spec.read_bytes()
            spec_sha256 = hashlib.sha256(spec_raw).hexdigest()
            custom_spec = json.loads(spec_raw.decode("utf-8"))
        except Exception as exc:
            payload = _report_json({"status": "VALIDATION_INCOMPLETE", "error": f"Invalid --spec JSON: {exc}"}, EXIT_INCOMPLETE)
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
        print(_report_json({"status": "ERROR", "exit_code": EXIT_INCOMPLETE, "error": f"{type(exc).__name__}: {exc}"}, EXIT_INCOMPLETE))
        return EXIT_INCOMPLETE


if __name__ == "__main__":
    sys.exit(main())

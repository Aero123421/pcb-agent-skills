#!/usr/bin/env python3
"""Verbatim datasheet fact extractor with page citations and fail-closed CANNOT_VERIFY gate.

Extracts hardware-critical parameters from PDF datasheets (via `pdftotext -layout`) or cached
text extracts, attaching exact page numbers, line numbers, and verbatim quotes to every fact.
Never guesses missing specifications: any ungrounded item is emitted as `status: "CANNOT_VERIFY"`.

Semantic exit codes:
    0 = VERIFIED (all required facts grounded with verbatim quotes)
    1 = TOOL_MISSING_FAIL_CLOSED (`pdftotext` missing when reading a PDF)
    4 = VALIDATION_INCOMPLETE (one or more required facts CANNOT_VERIFY under --strict, or scanned PDF)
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

DEFAULT_FACT_PATTERNS: dict[str, dict[str, Any]] = {
    "abs_max_ratings": {
        "description": "Absolute maximum voltage, current, and junction temperature limits",
        "patterns": [
            r"absolute\s+maximum\s+rating",
            r"abs\.?\s*max",
            r"supply\s+voltage.*(?:max|V\b)",
            r"junction\s+temperature.*(?:°C|C\b)",
            r"I[_\s]?OL\b.*mA",
        ],
    },
    "logic_thresholds": {
        "description": "Digital input/output voltage thresholds (V_IH, V_IL, V_OH, V_OL, Schmitt V_T+/V_T-)",
        "patterns": [
            r"\bV[_\s]?(?:IH|IL|OH|OL|T\+|T-|IT\+|IT-)\b",
            r"high[- ]level\s+input\s+voltage",
            r"low[- ]level\s+input\s+voltage",
            r"positive[- ]going\s+(?:input\s+)?threshold",
            r"hysteresis",
        ],
    },
    "slew_rate_limit": {
        "description": "Maximum input transition rise/fall rate (dt/dv, ns/V)",
        "patterns": [
            r"ns/V",
            r"(?:Δt/Δv|dt/dv)",
            r"input\s+transition\s+(?:rise|fall|rate|time)",
            r"slew\s+rate",
        ],
    },
    "startup_glitch": {
        "description": "Power-on / reset pin glitches or transient output pulses during boot",
        "patterns": [
            r"(?:startup|boot|power[- ]on|reset).{0,40}glitch",
            r"glitch.{0,40}(?:us|µs|ms|low|high|pulse)",
            r"active[- ]low\s+(?:startup\s+)?pulse",
        ],
    },
    "adc_forbidden_band": {
        "description": "ADC input voltage restrictions during power-up / CHIP_PU startup window",
        "patterns": [
            r"ADC.{0,60}(?:startup|CHIP_PU|power[- ]up|1\.4\s*V|2\.0\s*V|forbidden)",
            r"CHIP_PU.{0,60}(?:0\.75|5\s*ms|ADC|voltage)",
        ],
    },
    "strapping_pins": {
        "description": "MCU boot/strapping pin definitions and default internal pull states",
        "patterns": [
            r"strapping\s+pin",
            r"\b(?:GPIO0|GPIO3|GPIO45|GPIO46|BOOT0|MTDO|MTCK)\b.{0,40}(?:boot|strap|pull|VDD_SPI|download)",
            r"download\s+mode",
        ],
    },
    "thermal_resistance": {
        "description": "Thermal resistance (R_thetaJA, R_thetaJC, Psi_JT) and max junction temp",
        "patterns": [
            r"(?:R[_\s]?(?:θ|theta)?JA|R[_\s]?(?:θ|theta)?JC|Ψ[_\s]?JT|Psi[_\s]?JT)",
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
        proc = subprocess.run(
            [pdftotext, "-layout", str(path), "-"],
            capture_output=True,
            text=True,
            check=False,
        )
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
        compiled = [re.compile(pat, re.IGNORECASE) for pat in fdef.get("patterns", [])]
        matches: list[dict[str, Any]] = []
        seen_lines: set[int] = set()
        for page_num, line_num, line_text in indexed:
            if line_num in seen_lines:
                continue
            if any(rx.search(line_text) for rx in compiled):
                seen_lines.add(line_num)
                matches.append(
                    {
                        "page": page_num,
                        "line": line_num,
                        "quote": line_text.strip()[:240],
                    }
                )
                if len(matches) >= max_matches_per_fact:
                    break

        if matches:
            facts_out[key] = {
                "status": "VERIFIED",
                "description": fdef.get("description", ""),
                "match_count": len(matches),
                "matches": matches,
            }
        else:
            facts_out[key] = {
                "status": "CANNOT_VERIFY",
                "description": fdef.get("description", ""),
                "reason": f"No verbatim match found for '{key}' in {source_path.name}; do NOT guess.",
                "match_count": 0,
                "matches": [],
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
        complete_txt = root / "ESP32_S3_excerpt.txt"
        complete_txt.write_text(
            (
                "Page 1: Absolute Maximum Ratings\n"
                "Supply voltage VDD: -0.3 V to 3.6 V (Abs Max); Junction temperature Tj max = 125 °C\n"
                "Thermal resistance R_thetaJA = 35 °C/W on 4-layer JEDEC PCB\n"
                "\f"
                "Page 2: Electrical Characteristics & Strapping Pins\n"
                "High-level input voltage V_IH = 0.75 * VDD; Low-level input voltage V_IL = 0.25 * VDD\n"
                "Maximum input transition rise/fall rate dt/dv <= 8 ns/V at 3.3 V\n"
                "Strapping pins: GPIO0 internal pull-up (boot mode), GPIO45 VDD_SPI voltage\n"
                "\f"
                "Page 3: Startup & ADC Constraints\n"
                "GPIO1 and GPIO4 exhibit a ~60 us active-low startup glitch during reset release.\n"
                "ADC input voltage must remain <= 1.4 V or > 2.0 V for 5 ms after CHIP_PU reaches 0.75 * VDD.\n"
            ),
            encoding="utf-8",
        )

        partial_txt = root / "partial_excerpt.txt"
        partial_txt.write_text(
            "Absolute Maximum Ratings: VDD max 3.6 V\nThermal resistance R_thetaJA = 85 °C/W\n",
            encoding="utf-8",
        )

        empty_txt = root / "scanned_empty.txt"
        empty_txt.write_text("   \n\n  ", encoding="utf-8")

        rc_full, out_full = extract_facts(complete_txt, part="ESP32-S3-TEST", strict=True)
        rc_part, out_part = extract_facts(
            partial_txt,
            part="PARTIAL-TEST",
            required_keys=["abs_max_ratings", "startup_glitch", "adc_forbidden_band"],
            strict=True,
        )
        rc_empty, out_empty = extract_facts(empty_txt, part="SCANNED-TEST", strict=True)

        p3_quotes = out_full["facts"]["startup_glitch"]["matches"]
        ok = (
            rc_full == EXIT_VERIFIED
            and out_full["status"] == "VERIFIED"
            and len(p3_quotes) >= 1
            and p3_quotes[0]["page"] == 3
            and rc_part == EXIT_INCOMPLETE
            and out_part["facts"]["startup_glitch"]["status"] == "CANNOT_VERIFY"
            and "startup_glitch" in out_part["missing_required_facts"]
            and rc_empty == EXIT_INCOMPLETE
            and out_empty["status"] == "CANNOT_VERIFY"
        )
        print(
            json.dumps(
                {
                    "self_test": "PASS" if ok else "FAIL",
                    "complete_case": {
                        "exit_code": rc_full,
                        "status": out_full["status"],
                        "pages_indexed": out_full["pages_indexed"],
                        "startup_glitch_page": p3_quotes[0]["page"] if p3_quotes else None,
                    },
                    "missing_fact_strict_case": {
                        "exit_code": rc_part,
                        "status": out_part["status"],
                        "missing_required_facts": out_part["missing_required_facts"],
                    },
                    "empty_source_strict_case": {
                        "exit_code": rc_empty,
                        "status": out_empty["status"],
                    },
                },
                indent=2,
            )
        )
        return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Extract page-cited verbatim datasheet facts with fail-closed CANNOT_VERIFY gate."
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
    parser.add_argument("--self-test", action="store_true", help="Run built-in grounding & CANNOT_VERIFY self-tests")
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


if __name__ == "__main__":
    sys.exit(main())

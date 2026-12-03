#!/usr/bin/env python3
"""Bounded-timeout datasheet PDF fetcher with magic-byte verification and per-MPN retry budget.

Downloads component datasheets from one or more mirror URLs with strict wall-clock deadlines,
automatic HTTP/1.1 fallback on HTTP/2 stream errors, `%PDF-` magic-byte and size validation
(rejecting HTML 403/CAPTCHA error pages as `NOT_A_VALID_PDF`), and sibling `<pdf>.source.json`
provenance records.

Tracks cumulative failures per MPN in `--retry-state <json>`. After 3 failures for a given MPN,
emits `FETCH_BUDGET_EXHAUSTED` with `blocking_scope: "part"` and `continue: true` so automated
design flows defer only that part rather than aborting the entire board.

Semantic exit codes:
    0 = PASS (valid PDF fetched, verified, and `<pdf>.source.json` written)
    4 = VALIDATION_INCOMPLETE (fetch failed, timed out, invalid PDF, or retry budget exhausted)
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import http.client
import http.server
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


EXIT_PASS = 0
EXIT_VALIDATION_INCOMPLETE = 4

DEFAULT_CONNECT_TIMEOUT = 5.0
DEFAULT_TIMEOUT = 20.0
DEFAULT_TOTAL_BUDGET = 60.0
DEFAULT_MAX_BYTES = 50 * 1024 * 1024  # 50 MiB
DEFAULT_MAX_RETRIES_PER_MPN = 3

GENERIC_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

LCSC_CODE_RE = re.compile(r"^C\d{4,10}$", re.IGNORECASE)
LCSC_URL_CODE_RE = re.compile(r"(?:productCode=|[_/\-])(C\d{4,10})(?:[.\-_/?&#]|$)", re.IGNORECASE)
LCSC_EMBEDDED_PDF_RE = re.compile(
    r"https?://(?:datasheet\.lcsc\.com/datasheet/pdf/[A-Za-z0-9._/%-]+?\.pdf(?:\?[^\"'\s<>\\]*)?"
    r"|wmsc\.lcsc\.com/[^\"'\s<>\\]+?\.pdf(?:\?[^\"'\s<>\\]*)?)",
    re.IGNORECASE,
)


def _is_lcsc_host(url: str) -> bool:
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return host == "lcsc.com" or host.endswith(".lcsc.com") or host == "jlcpcb.com" or host.endswith(".jlcpcb.com")


def _extract_lcsc_code_from_url(url: str) -> str | None:
    if not _is_lcsc_host(url):
        return None
    m = LCSC_URL_CODE_RE.search(url)
    return m.group(1).upper() if m else None


def _build_request_headers(url: str, *, accept: str = "application/pdf,application/octet-stream;q=0.9,*/*;q=0.8") -> dict[str, str]:
    """Build modern browser-compatible headers including appropriate Referer for distributor/vendor CDNs."""
    headers: dict[str, str] = {
        "User-Agent": GENERIC_USER_AGENT,
        "Accept": accept,
        "Accept-Language": "en-US,en;q=0.9",
    }
    try:
        parsed = urllib.parse.urlparse(url)
        host = (parsed.hostname or "").lower()
        scheme = (parsed.scheme or "").lower()
    except Exception:
        host, scheme = "", ""
    if host.endswith(".lcsc.com") or host == "lcsc.com":
        headers["Referer"] = "https://www.lcsc.com/"
    elif host.endswith(".jlcpcb.com") or host == "jlcpcb.com":
        headers["Referer"] = "https://jlcpcb.com/"
    elif scheme in ("http", "https") and host and host not in ("127.0.0.1", "localhost", "::1"):
        headers["Referer"] = f"{scheme}://{parsed.netloc}/"
    return headers


def _extract_pdf_urls_from_html(body: bytes) -> list[str]:
    if not body:
        return []
    text = body[:131072].decode("utf-8", errors="ignore").replace("\\/", "/").replace("\\u002F", "/")
    found: list[str] = []
    seen: set[str] = set()
    for m in LCSC_EMBEDDED_PDF_RE.finditer(text):
        cand = m.group(0).strip().rstrip("\\")
        ok_s, _ = _validate_url_scheme(cand)
        if ok_s and cand not in seen:
            seen.add(cand)
            found.append(cand)
    # Prefer datasheet.lcsc.com direct PDF CDN first
    found.sort(key=lambda u: (0 if "datasheet.lcsc.com" in u.lower() else 1, u))
    return found


def _resolve_lcsc_code_to_urls(
    lcsc_code: str,
    connect_timeout: float,
    deadline: float,
) -> list[str]:
    """Resolve an LCSC part code (e.g. C165948) via public product detail JSON API to raw PDF URL(s)."""
    code = lcsc_code.strip().upper()
    if not LCSC_CODE_RE.fullmatch(code):
        return []
    candidates: list[str] = []
    seen: set[str] = set()

    def _add(u: Any) -> None:
        if not isinstance(u, str):
            return
        s = u.strip()
        if not s:
            return
        ok_s, _ = _validate_url_scheme(s)
        if ok_s and s not in seen:
            seen.add(s)
            candidates.append(s)

    # 1. LCSC product detail JSON API (returns direct datasheet.lcsc.com/datasheet/pdf/<hash>.pdf)
    rem = deadline - time.monotonic()
    if rem > 0.5:
        detail_url = f"https://wmsc.lcsc.com/ftps/wm/product/detail?productCode={urllib.parse.quote(code)}"
        req = urllib.request.Request(
            detail_url,
            headers=_build_request_headers(detail_url, accept="application/json,text/plain,*/*"),
        )
        try:
            with urllib.request.urlopen(req, timeout=max(0.5, min(connect_timeout, rem, 8.0))) as resp:
                raw = resp.read(262144)
            payload = json.loads(raw.decode("utf-8", errors="replace"))
            if isinstance(payload, dict):
                res = payload.get("result") if isinstance(payload.get("result"), dict) else payload.get("data")
                if isinstance(res, dict):
                    _add(res.get("pdfUrl"))
                    _add(res.get("dataManualUrl"))
        except Exception:
            pass

    # 2. JLCPCB component catalog API fallback if no direct datasheet.lcsc.com URL yet
    has_direct = any("datasheet.lcsc.com" in u.lower() for u in candidates)
    rem = deadline - time.monotonic()
    if not has_direct and rem > 0.5:
        jlc_url = "https://jlcpcb.com/api/overseas-pcb-order/v1/shoppingCart/smtGood/selectSmtComponentList"
        body = json.dumps({"currentPage": 1, "pageSize": 5, "keyword": code, "searchType": 2}).encode("utf-8")
        hdrs = _build_request_headers(jlc_url, accept="application/json,text/plain,*/*")
        hdrs["Content-Type"] = "application/json"
        req = urllib.request.Request(jlc_url, data=body, headers=hdrs, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=max(0.5, min(connect_timeout, rem, 8.0))) as resp:
                raw = resp.read(262144)
            payload = json.loads(raw.decode("utf-8", errors="replace"))
            items = (((payload or {}).get("data") or {}).get("componentPageInfo") or {}).get("list") or []
            for it in items:
                if isinstance(it, dict) and str(it.get("componentCode") or "").upper() == code:
                    _add(it.get("dataManualUrl"))
                    break
        except Exception:
            pass

    candidates.sort(key=lambda u: (0 if "datasheet.lcsc.com" in u.lower() else 1, 0 if "wmsc.lcsc.com" in u.lower() else 1))
    return candidates

HTTP2_ERROR_CODES = {16, 92}  # CURLE_HTTP2, CURLE_HTTP2_STREAM
HTTP2_ERROR_RE = re.compile(
    r"HTTP/2|PROTOCOL_ERROR|INTERNAL_ERROR|STREAM_ERROR|ENHANCE_YOUR_CALM|FRAME_SIZE_ERROR",
    re.IGNORECASE,
)

HTML_OR_BLOCK_RE = re.compile(
    r"(?:<!doctype\s+html|<html\b|<head\b|<body\b|captcha|access\s+denied|forbidden|cloudflare|verify\s+you\s+are\s+human)",
    re.IGNORECASE,
)

EXAMPLE_SPEC = r"""{
  "_example_template": true,
  "mpn": "GENERIC-IC-100",
  "urls": [
    "https://example.org/datasheets/generic-ic-100.pdf"
  ],
  "out": "datasheets/generic-ic-100.pdf",
  "connect_timeout": 5,
  "timeout": 20,
  "total_budget": 60
}"""


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _report_json(report: dict[str, Any], exit_code: int) -> str:
    """Serialize a CLI report with standard gate provenance fields."""
    report = dict(report)
    report["tool_sha256"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    report["exit_code"] = exit_code
    report.setdefault("status", report.get("self_test", "ERROR" if exit_code else "PASS"))
    findings = report.setdefault("findings", [])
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


def _emit_report(report: dict[str, Any], report_out: Path | None, exit_code: int) -> None:
    payload = _report_json(report, exit_code)
    if report_out is not None:
        report_out.parent.mkdir(parents=True, exist_ok=True)
        report_out.write_text(payload + "\n", encoding="utf-8")
    print(payload)


def _validate_url_scheme(url: str) -> tuple[bool, str]:
    """Allow only http:// and https:// URLs with a non-empty host."""
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception as exc:
        return False, f"Malformed URL {url!r}: {exc}"
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return False, f"Unsupported URL scheme {scheme or '<none>'!r} in {url!r}; only http:// and https:// are permitted."
    if not parsed.netloc:
        return False, f"URL {url!r} is missing a network host."
    return True, "OK"


def _parse_last_http_headers(raw_headers: str) -> dict[str, str]:
    """Parse the final HTTP response header block from curl --dump-header output."""
    blocks = re.split(r"\r?\n\r?\n", raw_headers.strip())
    last_block = ""
    for blk in blocks:
        if blk.strip().upper().startswith("HTTP/"):
            last_block = blk
    headers: dict[str, str] = {}
    for line in last_block.splitlines()[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return headers


def _validate_pdf_bytes(
    data: bytes, max_bytes: int, expected_length: int | None = None
) -> tuple[bool, str, str]:
    """Validate PDF magic bytes, Content-Length completeness, %%EOF trailer, and size."""
    if not data:
        return False, "NOT_A_VALID_PDF", "Response body is empty (0 bytes)."
    if len(data) > max_bytes:
        return False, "PDF_SIZE_LIMIT_EXCEEDED", f"Payload size {len(data)} bytes exceeds max_bytes={max_bytes}."
    head = data[:1024]
    if not head.lstrip().startswith(b"%PDF-"):
        snippet = head[:240].decode("utf-8", errors="replace").strip()
        snippet_one_line = re.sub(r"\s+", " ", snippet)[:180]
        if HTML_OR_BLOCK_RE.search(snippet):
            return (
                False,
                "NOT_A_VALID_PDF",
                f"Received HTML/403/anti-bot page instead of PDF (snippet: {snippet_one_line!r}).",
            )
        return (
            False,
            "NOT_A_VALID_PDF",
            f"Missing %PDF- magic header (first bytes: {head[:16]!r}).",
        )
    if expected_length is not None and len(data) != expected_length:
        return (
            False,
            "FETCH_TRUNCATED",
            f"Downloaded {len(data)} bytes but Content-Length declared {expected_length} bytes.",
        )
    tail = data[-2048:]
    if len(data) < 32 or b"%%EOF" not in tail:
        return (
            False,
            "FETCH_TRUNCATED",
            f"PDF payload appears truncated or stubbed (size={len(data)} bytes, missing trailing %%EOF marker within last 2048 bytes).",
        )
    return True, "OK", "Valid %PDF- header and %%EOF trailer verified."


def _is_http2_error(rc: int | None, stderr_text: str) -> bool:
    if rc in HTTP2_ERROR_CODES:
        return True
    return bool(HTTP2_ERROR_RE.search(stderr_text or ""))


def _fetch_via_urllib(
    url: str,
    connect_timeout: float,
    attempt_deadline: float,
    max_bytes: int,
) -> dict[str, Any]:
    """Download URL via stdlib urllib with strict wall-clock deadline and size cap."""
    ok_scheme, scheme_detail = _validate_url_scheme(url)
    if not ok_scheme:
        return {
            "ok": False,
            "backend": "urllib",
            "url": url,
            "final_url": url,
            "http_status": None,
            "code": "UNSUPPORTED_URL_SCHEME",
            "detail": scheme_detail,
            "elapsed_s": 0.0,
            "data": b"",
        }

    t0 = time.monotonic()
    remaining = attempt_deadline - t0
    if remaining <= 0:
        return {
            "ok": False,
            "backend": "urllib",
            "url": url,
            "final_url": url,
            "http_status": None,
            "code": "FETCH_TIMEOUT",
            "detail": "Wall-clock budget exhausted before starting urllib request.",
            "elapsed_s": 0.0,
            "data": b"",
        }

    req = urllib.request.Request(
        url,
        headers=_build_request_headers(url),
    )
    open_timeout = max(0.2, min(connect_timeout, remaining))
    http_status: int | None = None
    final_url: str = url
    expected_length: int | None = None
    buf = bytearray()

    try:
        with urllib.request.urlopen(req, timeout=open_timeout) as resp:
            http_status = getattr(resp, "status", None) or resp.getcode()
            final_url = resp.geturl() or url
            ok_final, final_detail = _validate_url_scheme(final_url)
            if not ok_final:
                return {
                    "ok": False,
                    "backend": "urllib",
                    "url": url,
                    "final_url": final_url,
                    "http_status": http_status,
                    "code": "UNSUPPORTED_URL_SCHEME",
                    "detail": f"Redirected to disallowed URL scheme: {final_detail}",
                    "elapsed_s": round(time.monotonic() - t0, 3),
                    "data": b"",
                }
            if resp.headers:
                ce = (resp.headers.get("Content-Encoding") or "").strip().lower()
                cl = (resp.headers.get("Content-Length") or "").strip()
                if (not ce or ce == "identity") and cl.isdigit():
                    expected_length = int(cl)
            raw_sock = getattr(getattr(resp, "fp", None), "raw", None)
            sock = getattr(raw_sock, "_sock", None)
            while True:
                rem = attempt_deadline - time.monotonic()
                if rem <= 0:
                    return {
                        "ok": False,
                        "backend": "urllib",
                        "url": url,
                        "final_url": final_url,
                        "http_status": http_status,
                        "code": "FETCH_TIMEOUT",
                        "detail": f"Download exceeded deadline ({time.monotonic() - t0:.2f}s).",
                        "elapsed_s": round(time.monotonic() - t0, 3),
                        "data": b"",
                    }
                if sock is not None:
                    try:
                        sock.settimeout(max(0.1, rem))
                    except OSError:
                        pass
                chunk = resp.read(65536)
                if not chunk:
                    break
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    return {
                        "ok": False,
                        "backend": "urllib",
                        "url": url,
                        "final_url": final_url,
                        "http_status": http_status,
                        "code": "PDF_SIZE_LIMIT_EXCEEDED",
                        "detail": f"Stream exceeded max_bytes={max_bytes} bytes.",
                        "elapsed_s": round(time.monotonic() - t0, 3),
                        "data": b"",
                    }
    except http.client.IncompleteRead as exc:
        return {
            "ok": False,
            "backend": "urllib",
            "url": url,
            "final_url": final_url,
            "http_status": http_status,
            "code": "FETCH_TRUNCATED",
            "detail": f"Incomplete HTTP response body ({len(exc.partial)} bytes read, {exc.expected} bytes expected remaining).",
            "elapsed_s": round(time.monotonic() - t0, 3),
            "data": b"",
        }
    except urllib.error.HTTPError as exc:
        http_status = exc.code
        final_url = exc.geturl() or url
        body = b""
        try:
            body = exc.read(4096)
        except Exception:
            pass
        snippet = re.sub(r"\s+", " ", body[:240].decode("utf-8", errors="replace")).strip()[:180]
        content_type = str(exc.headers.get("Content-Type", "") if exc.headers else "")
        is_html_fake = (
            http_status == 403
            or "html" in content_type.lower()
            or bool(HTML_OR_BLOCK_RE.search(snippet))
        )
        code = "NOT_A_VALID_PDF" if is_html_fake else f"HTTP_{http_status}"
        return {
            "ok": False,
            "backend": "urllib",
            "url": url,
            "final_url": final_url,
            "http_status": http_status,
            "code": code,
            "detail": f"HTTP {http_status} from {url} (content-type={content_type or 'unknown'}, snippet={snippet!r}).",
            "elapsed_s": round(time.monotonic() - t0, 3),
            "data": b"",
        }
    except (socket.timeout, TimeoutError) as exc:
        return {
            "ok": False,
            "backend": "urllib",
            "url": url,
            "final_url": final_url,
            "http_status": http_status,
            "code": "FETCH_TIMEOUT",
            "detail": f"Request timed out after {time.monotonic() - t0:.2f}s: {exc}",
            "elapsed_s": round(time.monotonic() - t0, 3),
            "data": b"",
        }
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, (socket.timeout, TimeoutError)) or "timed out" in str(reason).lower():
            code = "FETCH_TIMEOUT"
        else:
            code = "FETCH_NETWORK_ERROR"
        return {
            "ok": False,
            "backend": "urllib",
            "url": url,
            "final_url": final_url,
            "http_status": http_status,
            "code": code,
            "detail": f"URLError fetching {url}: {reason}",
            "elapsed_s": round(time.monotonic() - t0, 3),
            "data": b"",
        }
    except OSError as exc:
        return {
            "ok": False,
            "backend": "urllib",
            "url": url,
            "final_url": final_url,
            "http_status": http_status,
            "code": "FETCH_NETWORK_ERROR",
            "detail": f"OS error fetching {url}: {exc}",
            "elapsed_s": round(time.monotonic() - t0, 3),
            "data": b"",
        }

    data = bytes(buf)
    valid, vcode, vdetail = _validate_pdf_bytes(data, max_bytes, expected_length=expected_length)
    if not valid:
        embedded_urls = _extract_pdf_urls_from_html(data) if (_is_lcsc_host(final_url) or _is_lcsc_host(url)) else []
        return {
            "ok": False,
            "backend": "urllib",
            "url": url,
            "final_url": final_url,
            "http_status": http_status,
            "code": vcode,
            "detail": vdetail,
            "elapsed_s": round(time.monotonic() - t0, 3),
            "data": b"",
            **({"embedded_pdf_urls": embedded_urls} if embedded_urls else {}),
        }
    return {
        "ok": True,
        "backend": "urllib",
        "url": url,
        "final_url": final_url,
        "http_status": http_status or 200,
        "code": "OK",
        "detail": vdetail,
        "elapsed_s": round(time.monotonic() - t0, 3),
        "data": data,
    }


def _fetch_via_curl(
    url: str,
    connect_timeout: float,
    attempt_deadline: float,
    max_bytes: int,
    *,
    force_http11: bool = False,
) -> dict[str, Any]:
    """Download URL via curl with strict timeouts and optional --http1.1."""
    ok_scheme, scheme_detail = _validate_url_scheme(url)
    if not ok_scheme:
        return {
            "ok": False,
            "backend": "curl_http11" if force_http11 else "curl",
            "url": url,
            "final_url": url,
            "http_status": None,
            "code": "UNSUPPORTED_URL_SCHEME",
            "detail": scheme_detail,
            "elapsed_s": 0.0,
            "data": b"",
        }

    curl_bin = shutil.which("curl")
    if not curl_bin:
        return {
            "ok": False,
            "backend": "curl",
            "url": url,
            "final_url": url,
            "http_status": None,
            "code": "CURL_NOT_AVAILABLE",
            "detail": "curl binary not found in PATH.",
            "elapsed_s": 0.0,
            "data": b"",
        }
    t0 = time.monotonic()
    remaining = attempt_deadline - t0
    if remaining <= 0:
        return {
            "ok": False,
            "backend": "curl",
            "url": url,
            "final_url": url,
            "http_status": None,
            "code": "FETCH_TIMEOUT",
            "detail": "Wall-clock budget exhausted before starting curl.",
            "elapsed_s": 0.0,
            "data": b"",
        }
    max_time = max(1.0, remaining)
    c_timeout = max(0.5, min(connect_timeout, max_time))

    with tempfile.NamedTemporaryFile(prefix="fetch_ds_", suffix=".part", delete=False) as tf:
        tmp_path = Path(tf.name)
    with tempfile.NamedTemporaryFile(prefix="fetch_ds_", suffix=".hdr", delete=False) as hf:
        hdr_path = Path(hf.name)
    try:
        req_headers = _build_request_headers(url)
        cmd = [
            curl_bin,
            "--silent",
            "--show-error",
            "--proto",
            "=http,https",
            "--proto-redir",
            "=http,https",
            "--location",
            "--max-redirs",
            "5",
            "--connect-timeout",
            f"{c_timeout:.2f}",
            "--max-time",
            f"{max_time:.2f}",
            "--max-filesize",
            str(max_bytes),
            "--user-agent",
            req_headers["User-Agent"],
            "--header",
            f"Accept: {req_headers['Accept']}",
            "--header",
            f"Accept-Language: {req_headers['Accept-Language']}",
            "--dump-header",
            str(hdr_path),
            "--output",
            str(tmp_path),
            "--write-out",
            "%{http_code}\n%{url_effective}",
        ]
        if "Referer" in req_headers:
            cmd.extend(["--header", f"Referer: {req_headers['Referer']}"])
        if force_http11:
            cmd.append("--http1.1")
        cmd.append(url)

        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
                timeout=max_time + 1.5,
            )
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "backend": "curl_http11" if force_http11 else "curl",
                "url": url,
                "final_url": url,
                "http_status": None,
                "code": "FETCH_TIMEOUT",
                "detail": f"curl killed after wall-clock timeout ({time.monotonic() - t0:.2f}s).",
                "elapsed_s": round(time.monotonic() - t0, 3),
                "data": b"",
            }

        http_status: int | None = None
        final_url: str = url
        out_lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
        if out_lines and out_lines[0].isdigit() and int(out_lines[0]) > 0:
            http_status = int(out_lines[0])
        if len(out_lines) >= 2 and out_lines[1]:
            final_url = out_lines[1]
        stderr_txt = (proc.stderr or "").strip()

        if proc.returncode != 0:
            if not force_http11 and _is_http2_error(proc.returncode, stderr_txt):
                retry_res = _fetch_via_curl(
                    url,
                    connect_timeout=connect_timeout,
                    attempt_deadline=attempt_deadline,
                    max_bytes=max_bytes,
                    force_http11=True,
                )
                retry_res["http11_retry"] = True
                return retry_res
            if proc.returncode == 28:
                code = "FETCH_TIMEOUT"
            elif proc.returncode == 63:
                code = "PDF_SIZE_LIMIT_EXCEEDED"
            elif proc.returncode == 18:
                code = "FETCH_TRUNCATED"
            elif proc.returncode == 1:
                code = "UNSUPPORTED_URL_SCHEME" if "protocol" in stderr_txt.lower() else "FETCH_NETWORK_ERROR"
            else:
                code = "FETCH_NETWORK_ERROR"
            return {
                "ok": False,
                "backend": "curl_http11" if force_http11 else "curl",
                "url": url,
                "final_url": final_url,
                "http_status": http_status,
                "code": code,
                "detail": f"curl rc={proc.returncode}: {stderr_txt[:220]}",
                "elapsed_s": round(time.monotonic() - t0, 3),
                "data": b"",
            }

        ok_final, final_detail = _validate_url_scheme(final_url)
        if not ok_final:
            return {
                "ok": False,
                "backend": "curl_http11" if force_http11 else "curl",
                "url": url,
                "final_url": final_url,
                "http_status": http_status,
                "code": "UNSUPPORTED_URL_SCHEME",
                "detail": f"Redirected to disallowed URL scheme: {final_detail}",
                "elapsed_s": round(time.monotonic() - t0, 3),
                "data": b"",
            }

        data = tmp_path.read_bytes() if tmp_path.is_file() else b""
        if http_status is not None and http_status >= 400:
            snippet = re.sub(r"\s+", " ", data[:240].decode("utf-8", errors="replace")).strip()[:180]
            is_html_fake = http_status == 403 or bool(HTML_OR_BLOCK_RE.search(snippet)) or not data.lstrip().startswith(b"%PDF-")
            return {
                "ok": False,
                "backend": "curl_http11" if force_http11 else "curl",
                "url": url,
                "final_url": final_url,
                "http_status": http_status,
                "code": "NOT_A_VALID_PDF" if is_html_fake else f"HTTP_{http_status}",
                "detail": f"HTTP {http_status} from {url} (snippet={snippet!r}).",
                "elapsed_s": round(time.monotonic() - t0, 3),
                "data": b"",
            }

        expected_length: int | None = None
        if hdr_path.is_file():
            try:
                hdrs = _parse_last_http_headers(hdr_path.read_text(encoding="latin-1", errors="replace"))
                ce = hdrs.get("content-encoding", "").lower()
                cl = hdrs.get("content-length", "")
                if (not ce or ce == "identity") and cl.isdigit():
                    expected_length = int(cl)
            except OSError:
                pass

        valid, vcode, vdetail = _validate_pdf_bytes(data, max_bytes, expected_length=expected_length)
        if not valid:
            embedded_urls = _extract_pdf_urls_from_html(data) if (_is_lcsc_host(final_url) or _is_lcsc_host(url)) else []
            return {
                "ok": False,
                "backend": "curl_http11" if force_http11 else "curl",
                "url": url,
                "final_url": final_url,
                "http_status": http_status,
                "code": vcode,
                "detail": vdetail,
                "elapsed_s": round(time.monotonic() - t0, 3),
                "data": b"",
                **({"embedded_pdf_urls": embedded_urls} if embedded_urls else {}),
            }
        return {
            "ok": True,
            "backend": "curl_http11" if force_http11 else "curl",
            "url": url,
            "final_url": final_url,
            "http_status": http_status or 200,
            "code": "OK",
            "detail": vdetail,
            "elapsed_s": round(time.monotonic() - t0, 3),
            "data": data,
        }
    finally:
        for p in (tmp_path, hdr_path):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass


def _load_retry_state(path: Path | None) -> dict[str, Any]:
    if path is None or not path.is_file():
        return {"mpns": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("mpns"), dict):
            return data
    except Exception:
        pass
    return {"mpns": {}}


def _save_retry_state(path: Path | None, state: dict[str, Any]) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _next_actions_for_failure(mpn: str | None, last_code: str, exhausted: bool) -> list[str]:
    label = mpn or "this part"
    actions = [
        f"Try an alternate datasheet mirror URL (manufacturer product page, distributor PDF mirror, or local archive) for {label}.",
        f"If {label} datasheet remains unreachable, select an equivalent pin/package-compatible alternate MPN with an accessible datasheet.",
        f"Defer only {label} (blocking_scope='part') and CONTINUE designing all other parts/subsystems on the board — DO NOT abort the board.",
    ]
    if last_code == "NOT_A_VALID_PDF":
        actions.insert(
            0,
            f"URL returned HTML/403/anti-bot content instead of a PDF for {label}; use a direct manufacturer PDF link or alternate distributor mirror.",
        )
    if exhausted:
        actions.insert(
            0,
            f"Retry budget exhausted for {label}; stop retrying the same URLs and switch mirror/part or defer part-scoped verification.",
        )
    return actions


def fetch_datasheet(
    urls: list[str],
    out_path: Path,
    *,
    mpn: str | None = None,
    lcsc: str | None = None,
    connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
    timeout: float = DEFAULT_TIMEOUT,
    total_budget: float = DEFAULT_TOTAL_BUDGET,
    retry_state_path: Path | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_retries_per_mpn: int = DEFAULT_MAX_RETRIES_PER_MPN,
    no_curl: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Fetch a datasheet PDF from candidate mirror URLs (or --lcsc code) with hard deadlines & retry budget."""
    wall_start = time.monotonic()
    wall_deadline = wall_start + max(0.5, float(total_budget))

    clean_urls = [u.strip() for u in urls if u and u.strip()]
    lcsc_code_clean: str | None = None
    if lcsc and lcsc.strip():
        lcsc_code_clean = lcsc.strip().upper()
        if not LCSC_CODE_RE.fullmatch(lcsc_code_clean):
            return EXIT_VALIDATION_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "code": "INVALID_LCSC_CODE",
                "mpn": mpn or lcsc_code_clean,
                "lcsc": lcsc_code_clean,
                "blocking_scope": "part",
                "continue": True,
                "error": f"Invalid --lcsc code {lcsc!r}; expected format C<digits> (e.g. C165948).",
                "next_actions": _next_actions_for_failure(mpn or lcsc_code_clean, "INVALID_LCSC_CODE", False),
            }
        resolved_lcsc_urls = _resolve_lcsc_code_to_urls(
            lcsc_code_clean,
            connect_timeout=connect_timeout,
            deadline=min(wall_deadline, time.monotonic() + max(1.0, float(timeout))),
        )
        for ru in resolved_lcsc_urls:
            if ru not in clean_urls:
                clean_urls.append(ru)
        if not mpn:
            mpn = lcsc_code_clean

    if not clean_urls:
        err_msg = (
            f"Could not resolve a datasheet PDF URL for LCSC code {lcsc_code_clean}."
            if lcsc_code_clean
            else "At least one --url or --lcsc is required."
        )
        code_err = "LCSC_DATASHEET_NOT_FOUND" if lcsc_code_clean else "NO_URLS_PROVIDED"
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "code": code_err,
            "mpn": mpn,
            **({"lcsc": lcsc_code_clean} if lcsc_code_clean else {}),
            "blocking_scope": "part",
            "continue": True,
            "error": err_msg,
            "next_actions": _next_actions_for_failure(mpn, code_err, False),
        }

    bad_schemes: list[dict[str, str]] = []
    for u in clean_urls:
        ok_s, det_s = _validate_url_scheme(u)
        if not ok_s:
            bad_schemes.append({"url": u, "detail": det_s})
    if bad_schemes:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "UNSUPPORTED_URL_SCHEME",
            "code": "UNSUPPORTED_URL_SCHEME",
            "reason": "UNSUPPORTED_URL_SCHEME",
            "mpn": mpn,
            "blocking_scope": "part",
            "continue": True,
            "unsupported_urls": bad_schemes,
            "error": bad_schemes[0]["detail"],
            "next_actions": _next_actions_for_failure(mpn, "UNSUPPORTED_URL_SCHEME", False),
            "attempts": [],
        }

    mpn_key = (mpn or clean_urls[0]).strip().upper()
    state = _load_retry_state(retry_state_path)
    mpn_rec = state.setdefault("mpns", {}).setdefault(
        mpn_key,
        {"failures": 0, "urls_tried": [], "last_error": None, "last_utc": None},
    )
    prior_failures = int(mpn_rec.get("failures", 0))
    tried_set = set(mpn_rec.get("urls_tried", []))
    untried_urls = [u for u in clean_urls if u not in tried_set]

    if prior_failures >= max_retries_per_mpn and not untried_urls:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "FETCH_BUDGET_EXHAUSTED",
            "code": "FETCH_BUDGET_EXHAUSTED",
            "reason": "FETCH_BUDGET_EXHAUSTED",
            "mpn": mpn,
            "failures": prior_failures,
            "max_retries": max_retries_per_mpn,
            "blocking_scope": "part",
            "continue": True,
            "error": (
                f"Fetch retry budget exhausted for {mpn or mpn_key} "
                f"({prior_failures}/{max_retries_per_mpn} failures) and all provided URL(s) were already tried."
            ),
            "next_actions": _next_actions_for_failure(mpn, str(mpn_rec.get("last_error") or ""), True),
            "attempts": [],
        }

    urls_to_try = list(untried_urls if (prior_failures >= max_retries_per_mpn and untried_urls) else clean_urls)
    seen_queued_urls: set[str] = set(urls_to_try)
    resolved_codes_done: set[str] = set()
    if lcsc_code_clean:
        resolved_codes_done.add(lcsc_code_clean)

    attempts: list[dict[str, Any]] = []
    use_curl_for_https = (not no_curl) and (shutil.which("curl") is not None)

    url_idx = 0
    while url_idx < len(urls_to_try):
        url = urls_to_try[url_idx]
        url_idx += 1
        rem_total = wall_deadline - time.monotonic()
        if rem_total <= 0:
            attempts.append(
                {
                    "url": url,
                    "ok": False,
                    "code": "TOTAL_BUDGET_EXHAUSTED",
                    "detail": f"Total wall-clock budget ({total_budget}s) exhausted.",
                    "elapsed_s": 0.0,
                }
            )
            break

        attempt_deadline = min(wall_deadline, time.monotonic() + max(0.5, float(timeout)))
        if url.lower().startswith("https://") and use_curl_for_https:
            res = _fetch_via_curl(
                url,
                connect_timeout=connect_timeout,
                attempt_deadline=attempt_deadline,
                max_bytes=max_bytes,
            )
            # If curl failed with a network error (not invalid PDF or timeout) and budget remains, try urllib fallback
            if (
                not res["ok"]
                and res["code"] == "FETCH_NETWORK_ERROR"
                and (attempt_deadline - time.monotonic()) > 1.0
            ):
                fb = _fetch_via_urllib(
                    url,
                    connect_timeout=connect_timeout,
                    attempt_deadline=attempt_deadline,
                    max_bytes=max_bytes,
                )
                if fb["ok"]:
                    res = fb
        else:
            res = _fetch_via_urllib(
                url,
                connect_timeout=connect_timeout,
                attempt_deadline=attempt_deadline,
                max_bytes=max_bytes,
            )

        attempt_summary = {
            "url": url,
            "final_url": res.get("final_url") or url,
            "backend": res.get("backend"),
            "ok": bool(res.get("ok")),
            "http_status": res.get("http_status"),
            "code": res.get("code"),
            "detail": res.get("detail"),
            "elapsed_s": res.get("elapsed_s"),
            **({"http11_retry": True} if res.get("http11_retry") else {}),
        }
        attempts.append(attempt_summary)

        if not res["ok"] and (_is_lcsc_host(url) or _is_lcsc_host(str(res.get("final_url") or ""))):
            # Automatic fallback for LCSC HTML viewer pages or wmsc 403s -> resolve raw datasheet.lcsc.com PDF URL
            extra_cands: list[str] = list(res.get("embedded_pdf_urls") or [])
            url_lcsc_code = _extract_lcsc_code_from_url(str(res.get("final_url") or url)) or _extract_lcsc_code_from_url(url)
            if url_lcsc_code and url_lcsc_code not in resolved_codes_done and (wall_deadline - time.monotonic()) > 1.0:
                resolved_codes_done.add(url_lcsc_code)
                extra_cands.extend(
                    _resolve_lcsc_code_to_urls(
                        url_lcsc_code,
                        connect_timeout=connect_timeout,
                        deadline=min(wall_deadline, time.monotonic() + max(1.0, float(timeout))),
                    )
                )
            for cand in extra_cands:
                if cand not in seen_queued_urls:
                    ok_cs, _ = _validate_url_scheme(cand)
                    if ok_cs:
                        seen_queued_urls.add(cand)
                        urls_to_try.insert(url_idx, cand)

        if res["ok"]:
            pdf_bytes: bytes = res["data"]
            pdf_sha256 = hashlib.sha256(pdf_bytes).hexdigest()
            fetched_utc = _utc_now_iso()
            final_url = res.get("final_url") or url

            out_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_out = out_path.with_suffix(out_path.suffix + ".tmp")
            tmp_out.write_bytes(pdf_bytes)
            os.replace(tmp_out, out_path)

            source_meta: dict[str, Any] = {
                "url": url,
                "final_url": final_url,
                "http_status": res.get("http_status") or 200,
                "pdf_sha256": pdf_sha256,
                "bytes": len(pdf_bytes),
                "fetched_utc": fetched_utc,
            }
            if mpn:
                source_meta["mpn"] = mpn
            source_json_path = Path(f"{out_path}.source.json")
            source_json_path.write_text(json.dumps(source_meta, indent=2) + "\n", encoding="utf-8")

            mpn_rec["failures"] = 0
            mpn_rec["last_error"] = None
            mpn_rec["last_utc"] = fetched_utc
            mpn_rec["last_url"] = url
            mpn_rec["final_url"] = final_url
            mpn_rec["pdf_sha256"] = pdf_sha256
            _save_retry_state(retry_state_path, state)

            return EXIT_PASS, {
                "status": "PASS",
                "mpn": mpn,
                "out": str(out_path),
                "source_json": str(source_json_path),
                "url": url,
                "final_url": final_url,
                "http_status": source_meta["http_status"],
                "pdf_sha256": pdf_sha256,
                "bytes": len(pdf_bytes),
                "fetched_utc": fetched_utc,
                "elapsed_s": round(time.monotonic() - wall_start, 3),
                "blocking_scope": "none",
                "continue": True,
                "attempts": attempts,
            }

    # All candidate URLs failed in this invocation: increment failure count by 1 per invocation
    new_failures = prior_failures + 1
    last_attempt = attempts[-1] if attempts else {"code": "FETCH_FAILED", "detail": "All URLs failed."}
    last_code = str(last_attempt.get("code") or "FETCH_FAILED")

    mpn_rec["failures"] = new_failures
    mpn_rec["last_error"] = last_code
    mpn_rec["last_utc"] = _utc_now_iso()
    tried = list(mpn_rec.get("urls_tried", []))
    for u in urls_to_try:
        if u not in tried:
            tried.append(u)
    mpn_rec["urls_tried"] = tried[-50:]
    _save_retry_state(retry_state_path, state)

    exhausted = new_failures >= max_retries_per_mpn
    status_code = "FETCH_BUDGET_EXHAUSTED" if exhausted else last_code
    findings = [
        {
            "code": status_code,
            "mpn": mpn,
            "detail": (
                f"Retry budget exhausted ({new_failures}/{max_retries_per_mpn} failures; last={last_code}): "
                f"{last_attempt.get('detail')}"
                if exhausted
                else f"Fetch failed ({last_code}): {last_attempt.get('detail')}"
            ),
        }
    ]
    if exhausted and last_code != "FETCH_BUDGET_EXHAUSTED":
        findings.append(
            {
                "code": last_code,
                "mpn": mpn,
                "detail": str(last_attempt.get("detail") or ""),
            }
        )

    return EXIT_VALIDATION_INCOMPLETE, {
        "status": status_code,
        "code": status_code,
        "reason": status_code,
        "last_error_code": last_code,
        "mpn": mpn,
        "failures": new_failures,
        "max_retries": max_retries_per_mpn,
        "elapsed_s": round(time.monotonic() - wall_start, 3),
        "blocking_scope": "part",
        "continue": True,
        "error": findings[0]["detail"],
        "next_actions": _next_actions_for_failure(mpn, last_code, exhausted),
        "attempts": attempts,
        "findings": findings,
    }


def run_self_test(report_out: Path | None = None) -> int:
    """Self-test using a local ThreadingHTTPServer testing valid PDF, stall kill, 403 HTML reject, & retry budget."""
    stop_stall = threading.Event()
    valid_pdf_bytes = (
        b"%PDF-1.7\n"
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
        b"2 0 obj\n<< /Type /Pages /Kids [] /Count 0 >>\nendobj\n"
        b"%%EOF\n"
    )
    fake_html_403 = (
        b"<!DOCTYPE html><html><head><title>403 Forbidden</title></head>"
        b"<body><h1>Access Denied</h1><p>Please complete CAPTCHA verification.</p></body></html>"
    )

    class _TestHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path == "/valid.pdf":
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Length", str(len(valid_pdf_bytes)))
                self.end_headers()
                self.wfile.write(valid_pdf_bytes)
            elif self.path == "/stall.pdf":
                # Accept socket and stall indefinitely until server shuts down
                stop_stall.wait(timeout=30.0)
            elif self.path == "/fake403.pdf":
                self.send_response(403)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(fake_html_403)))
                self.end_headers()
                self.wfile.write(fake_html_403)
            elif self.path == "/fake200_html.pdf":
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(fake_html_403)))
                self.end_headers()
                self.wfile.write(fake_html_403)
            elif self.path == "/truncated.pdf":
                partial = valid_pdf_bytes[:40]
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Length", str(len(valid_pdf_bytes)))
                self.end_headers()
                self.wfile.write(partial)
            elif self.path == "/stub.pdf":
                stub = b"%PDF-1.4\n"
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Length", str(len(stub)))
                self.end_headers()
                self.wfile.write(stub)
            elif self.path == "/redir.pdf":
                self.send_response(302)
                self.send_header("Location", "/valid.pdf")
                self.end_headers()
            else:
                self.send_response(404)
                self.end_headers()

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _TestHandler)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    try:
        with tempfile.TemporaryDirectory(prefix="fetch_ds_selftest_") as td:
            root = Path(td)
            base = f"http://127.0.0.1:{port}"

            # (a) Valid %PDF-1.7 fetch + sibling .source.json
            out_valid = root / "part_a.pdf"
            rc_valid, rep_valid = fetch_datasheet(
                [f"{base}/valid.pdf"],
                out_valid,
                mpn="GEN-IC-A",
                connect_timeout=2.0,
                timeout=5.0,
                total_budget=10.0,
            )
            src_json_path = Path(f"{out_valid}.source.json")
            src_meta = json.loads(src_json_path.read_text(encoding="utf-8")) if src_json_path.is_file() else {}
            expected_sha = hashlib.sha256(valid_pdf_bytes).hexdigest()
            case_a_ok = (
                rc_valid == EXIT_PASS
                and out_valid.is_file()
                and out_valid.read_bytes() == valid_pdf_bytes
                and src_json_path.is_file()
                and src_meta.get("url") == f"{base}/valid.pdf"
                and src_meta.get("http_status") == 200
                and src_meta.get("pdf_sha256") == expected_sha
                and src_meta.get("bytes") == len(valid_pdf_bytes)
                and bool(src_meta.get("fetched_utc"))
            )

            # (b) Stalled server killed within timeout + 2s
            out_stall = root / "stall.pdf"
            t_stall = time.monotonic()
            rc_stall, rep_stall = fetch_datasheet(
                [f"{base}/stall.pdf"],
                out_stall,
                mpn="GEN-IC-STALL",
                connect_timeout=1.0,
                timeout=1.5,
                total_budget=4.0,
            )
            dt_stall = time.monotonic() - t_stall
            case_b_ok = (
                rc_stall == EXIT_VALIDATION_INCOMPLETE
                and dt_stall <= 1.5 + 2.0
                and not out_stall.exists()
                and rep_stall.get("code") == "FETCH_TIMEOUT"
            )

            # (c) HTML 403 fake PDF rejected as NOT_A_VALID_PDF (plus HTTP 200 HTML reject)
            out_403 = root / "fake403.pdf"
            rc_403, rep_403 = fetch_datasheet(
                [f"{base}/fake403.pdf"],
                out_403,
                mpn="GEN-IC-403",
                connect_timeout=2.0,
                timeout=5.0,
                total_budget=10.0,
            )
            out_200_html = root / "fake200.pdf"
            rc_200_html, rep_200_html = fetch_datasheet(
                [f"{base}/fake200_html.pdf"],
                out_200_html,
                mpn="GEN-IC-200HTML",
                connect_timeout=2.0,
                timeout=5.0,
                total_budget=10.0,
            )
            case_c_ok = (
                rc_403 == EXIT_VALIDATION_INCOMPLETE
                and rep_403.get("code") == "NOT_A_VALID_PDF"
                and not out_403.exists()
                and rc_200_html == EXIT_VALIDATION_INCOMPLETE
                and rep_200_html.get("code") == "NOT_A_VALID_PDF"
                and not out_200_html.exists()
            )

            # (d) Fallback mirror succeeds after first mirror returns 403 HTML
            out_fb = root / "fallback.pdf"
            rc_fb, rep_fb = fetch_datasheet(
                [f"{base}/fake403.pdf", f"{base}/valid.pdf"],
                out_fb,
                mpn="GEN-IC-FB",
                connect_timeout=2.0,
                timeout=5.0,
                total_budget=10.0,
            )
            case_d_ok = (
                rc_fb == EXIT_PASS
                and out_fb.is_file()
                and len(rep_fb.get("attempts", [])) == 2
            )

            # (e) Retry budget exhaustion after 3 failures emits FETCH_BUDGET_EXHAUSTED + blocking_scope='part' + continue=True
            retry_file = root / "retry_state.json"
            rep_r3: dict[str, Any] = {}
            rc_r3 = 0
            for _ in range(3):
                rc_r3, rep_r3 = fetch_datasheet(
                    [f"{base}/fake403.pdf"],
                    root / "exhaust.pdf",
                    mpn="GEN-IC-RETRY",
                    connect_timeout=2.0,
                    timeout=5.0,
                    total_budget=10.0,
                    retry_state_path=retry_file,
                )
            case_e_ok = (
                rc_r3 == EXIT_VALIDATION_INCOMPLETE
                and rep_r3.get("code") == "FETCH_BUDGET_EXHAUSTED"
                and rep_r3.get("blocking_scope") == "part"
                and rep_r3.get("continue") is True
                and isinstance(rep_r3.get("next_actions"), list)
                and len(rep_r3["next_actions"]) >= 2
            )

            # (f) HTTP/2 error detector unit check
            case_f_ok = _is_http2_error(92, "") and _is_http2_error(16, "") and _is_http2_error(1, "HTTP/2 stream 1 was not closed cleanly: PROTOCOL_ERROR") and not _is_http2_error(28, "Operation timed out")

            # (g) Reject non-HTTP(S) schemes (file://, data:) as UNSUPPORTED_URL_SCHEME (exit 4)
            rc_file, rep_file = fetch_datasheet([f"file://{out_valid}"], root / "file_scheme.pdf", mpn="GEN-SCHEME-1")
            rc_data, rep_data = fetch_datasheet(["data:application/pdf,%PDF-1.4%25%25EOF"], root / "data_scheme.pdf", mpn="GEN-SCHEME-2")
            case_g_ok = (
                rc_file == EXIT_VALIDATION_INCOMPLETE
                and rep_file.get("code") == "UNSUPPORTED_URL_SCHEME"
                and rc_data == EXIT_VALIDATION_INCOMPLETE
                and rep_data.get("code") == "UNSUPPORTED_URL_SCHEME"
            )

            # (h) Truncated PDF (Content-Length mismatch & missing %%EOF stub) -> FETCH_TRUNCATED (exit 4)
            rc_trunc, rep_trunc = fetch_datasheet([f"{base}/truncated.pdf"], root / "trunc.pdf", mpn="GEN-TRUNC")
            rc_stub, rep_stub = fetch_datasheet([f"{base}/stub.pdf"], root / "stub.pdf", mpn="GEN-STUB")
            case_h_ok = (
                rc_trunc == EXIT_VALIDATION_INCOMPLETE
                and rep_trunc.get("code") == "FETCH_TRUNCATED"
                and not (root / "trunc.pdf").exists()
                and rc_stub == EXIT_VALIDATION_INCOMPLETE
                and rep_stub.get("code") == "FETCH_TRUNCATED"
                and not (root / "stub.pdf").exists()
            )

            # (i) Redirect records final_url in .source.json + 3 failed mirrors count as 1 invocation & untried mirror recovers after budget exhaustion
            out_redir = root / "redir.pdf"
            rc_redir, rep_redir = fetch_datasheet([f"{base}/redir.pdf"], out_redir, mpn="GEN-REDIR")
            redir_meta = json.loads(Path(f"{out_redir}.source.json").read_text(encoding="utf-8")) if Path(f"{out_redir}.source.json").is_file() else {}
            multi_retry = root / "multi_retry.json"
            rc_m1, rep_m1 = fetch_datasheet(
                [f"{base}/fake403.pdf", f"{base}/fake200_html.pdf", f"{base}/stub.pdf"],
                root / "multi.pdf",
                mpn="GEN-MULTI",
                retry_state_path=multi_retry,
            )
            # After 3 failures on retry_file, an untried mirror URL must still be attempted and succeed
            out_recover = root / "recover.pdf"
            rc_rec, _ = fetch_datasheet(
                [f"{base}/valid.pdf"],
                out_recover,
                mpn="GEN-IC-RETRY",
                retry_state_path=retry_file,
            )
            case_i_ok = (
                rc_redir == EXIT_PASS
                and redir_meta.get("url") == f"{base}/redir.pdf"
                and redir_meta.get("final_url") == f"{base}/valid.pdf"
                and rep_redir.get("final_url") == f"{base}/valid.pdf"
                and rc_m1 == EXIT_VALIDATION_INCOMPLETE
                and rep_m1.get("failures") == 1
                and rep_m1.get("code") != "FETCH_BUDGET_EXHAUSTED"
                and rc_rec == EXIT_PASS
                and out_recover.is_file()
            )

            ok = case_a_ok and case_b_ok and case_c_ok and case_d_ok and case_e_ok and case_f_ok and case_g_ok and case_h_ok and case_i_ok
            _emit_report(
                {
                    "self_test": "PASS" if ok else "FAIL",
                    "valid_pdf_case_ok": case_a_ok,
                    "stall_timeout_case_ok": case_b_ok,
                    "stall_elapsed_s": round(dt_stall, 3),
                    "html_403_rejected_case_ok": case_c_ok,
                    "fallback_mirror_case_ok": case_d_ok,
                    "retry_budget_exhausted_case_ok": case_e_ok,
                    "http2_error_detector_ok": case_f_ok,
                    "unsupported_scheme_rejected_ok": case_g_ok,
                    "truncated_pdf_rejected_ok": case_h_ok,
                    "final_url_and_retry_budget_ok": case_i_ok,
                },
                report_out,
                EXIT_PASS if ok else EXIT_VALIDATION_INCOMPLETE,
            )
            return EXIT_PASS if ok else EXIT_VALIDATION_INCOMPLETE
    finally:
        stop_stall.set()
        server.shutdown()
        server.server_close()


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Fetch datasheet PDFs with hard deadlines, HTTP/1.1 fallback, %PDF- validation, and per-MPN retry budget."
    )
    parser.add_argument("--url", action="append", default=[], help="Candidate datasheet URL (repeatable for fallback mirrors)")
    parser.add_argument("--lcsc", help="Optional LCSC/JLCPCB part code (e.g. C165948) to resolve directly to its raw datasheet PDF URL")
    parser.add_argument("--mpn", help="Component MPN / identifier for provenance and per-MPN retry tracking")
    parser.add_argument("--out", type=Path, help="Destination path for verified PDF")
    parser.add_argument("--connect-timeout", type=float, default=DEFAULT_CONNECT_TIMEOUT, help="Per-request connect timeout seconds (default: 5)")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="Per-attempt wall-clock timeout seconds (default: 20)")
    parser.add_argument("--total-budget", type=float, default=DEFAULT_TOTAL_BUDGET, help="Total wall-clock budget seconds across all mirrors (default: 60)")
    parser.add_argument("--retry-state", type=Path, help="Optional JSON file tracking per-MPN retry counts across invocations")
    parser.add_argument("--report-out", type=Path, help="Optional path to write JSON fetch report")
    parser.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES, help="Maximum PDF payload size in bytes (default: 52428800)")
    parser.add_argument("--max-retries", type=int, default=DEFAULT_MAX_RETRIES_PER_MPN, help="Failures per MPN before emitting FETCH_BUDGET_EXHAUSTED (default: 3)")
    parser.add_argument("--no-curl", action="store_true", help="Disable curl backend and use pure stdlib urllib only")
    parser.add_argument("--example-spec", action="store_true", help="Print a template JSON configuration and exit")
    parser.add_argument("--self-test", action="store_true", help="Run local http.server self-tests (valid PDF, stall timeout, HTML 403 reject, retry budget)")
    return parser.parse_args()


def _main_inner(args: argparse.Namespace) -> int:
    if args.example_spec:
        print(EXAMPLE_SPEC)
        return 0
    if args.self_test:
        return run_self_test(args.report_out)
    if not args.out:
        _emit_report(
            {
                "status": "VALIDATION_INCOMPLETE",
                "code": "MISSING_OUT_PATH",
                "blocking_scope": "part",
                "continue": True,
                "error": "--out <pdf_path> is required unless --self-test or --example-spec is specified.",
            },
            args.report_out,
            EXIT_VALIDATION_INCOMPLETE,
        )
        return EXIT_VALIDATION_INCOMPLETE

    rc, report = fetch_datasheet(
        urls=args.url,
        out_path=args.out,
        mpn=args.mpn,
        lcsc=args.lcsc,
        connect_timeout=args.connect_timeout,
        timeout=args.timeout,
        total_budget=args.total_budget,
        retry_state_path=args.retry_state,
        max_bytes=args.max_bytes,
        max_retries_per_mpn=args.max_retries,
        no_curl=args.no_curl,
    )
    _emit_report(report, args.report_out, rc)
    return rc


def main() -> int:
    args = _parse_args()
    try:
        return _main_inner(args)
    except SystemExit:
        raise
    except Exception as exc:
        _emit_report(
            {
                "status": "ERROR",
                "code": "UNEXPECTED_ERROR",
                "blocking_scope": "part",
                "continue": True,
                "error": f"{type(exc).__name__}: {exc}",
            },
            args.report_out,
            EXIT_VALIDATION_INCOMPLETE,
        )
        return EXIT_VALIDATION_INCOMPLETE


if __name__ == "__main__":
    sys.exit(main())

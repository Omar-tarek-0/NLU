#!/usr/bin/env python3
import argparse
import json
import sys
import time
import ssl
import socket
from dataclasses import dataclass, asdict
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlsplit, urljoin
import http.client


@dataclass
class RunResult:
    run_index: int
    status_code: Optional[int]
    final_url: Optional[str]
    ttfb_headers_ms: Optional[float]
    ttfb_body_ms: Optional[float]
    error: Optional[str]


@dataclass
class SummaryStats:
    count: int
    min_ms: Optional[float]
    max_ms: Optional[float]
    avg_ms: Optional[float]
    p50_ms: Optional[float]
    p90_ms: Optional[float]
    p95_ms: Optional[float]
    p99_ms: Optional[float]


def calculate_stats(values_ms: List[float]) -> SummaryStats:
    if not values_ms:
        return SummaryStats(0, None, None, None, None, None, None, None)

    sorted_vals = sorted(values_ms)

    def percentile(p: float) -> float:
        if not sorted_vals:
            return float("nan")
        k = (len(sorted_vals) - 1) * (p / 100.0)
        f = int(k)
        c = min(f + 1, len(sorted_vals) - 1)
        if f == c:
            return sorted_vals[f]
        d0 = sorted_vals[f] * (c - k)
        d1 = sorted_vals[c] * (k - f)
        return d0 + d1

    return SummaryStats(
        count=len(sorted_vals),
        min_ms=sorted_vals[0],
        max_ms=sorted_vals[-1],
        avg_ms=sum(sorted_vals) / len(sorted_vals),
        p50_ms=percentile(50),
        p90_ms=percentile(90),
        p95_ms=percentile(95),
        p99_ms=percentile(99),
    )


def parse_header(header: str) -> Tuple[str, str]:
    if ":" not in header:
        raise ValueError("Header must be in 'Name: Value' format")
    name, value = header.split(":", 1)
    return name.strip(), value.strip()


def _build_connection(
    scheme: str,
    host: str,
    port: Optional[int],
    timeout: float,
    verify_ssl: bool,
) -> http.client.HTTPConnection:
    if scheme == "http":
        return http.client.HTTPConnection(host, port=port or 80, timeout=timeout)
    if scheme == "https":
        if verify_ssl:
            context = ssl.create_default_context()
        else:
            context = ssl._create_unverified_context()
        return http.client.HTTPSConnection(
            host, port=port or 443, timeout=timeout, context=context
        )
    raise ValueError(f"Unsupported URL scheme: {scheme}")


REDIRECT_STATUSES = {301, 302, 303, 307, 308}


def _single_request(
    method: str,
    url: str,
    headers: Dict[str, str],
    timeout: float,
    verify_ssl: bool,
) -> Tuple[int, Dict[str, str], float, Optional[float]]:
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    host = parts.hostname
    port = parts.port
    if not host:
        raise ValueError("URL must include a hostname")

    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"

    conn = _build_connection(scheme, host, port, timeout, verify_ssl)

    # Merge default headers
    req_headers = {
        "User-Agent": "frt-cli/1.0",
        "Accept": "*/*",
        # Avoid transparent decompression variability
        "Accept-Encoding": "identity",
    }
    req_headers.update(headers)

    start = time.perf_counter()
    conn.request(method.upper(), path, headers=req_headers)

    # getresponse reads status line and headers
    response = conn.getresponse()
    ttfb_headers_ms = (time.perf_counter() - start) * 1000.0

    # Attempt to read first body byte
    ttfb_body_ms: Optional[float] = None
    try:
        first = response.read(1)
        if first:
            ttfb_body_ms = (time.perf_counter() - start) * 1000.0
    finally:
        try:
            response.close()
        finally:
            conn.close()

    # Normalize headers to lowercase keys
    resp_headers = {k.lower(): v for k, v in response.headers.items()}

    return response.status, resp_headers, ttfb_headers_ms, ttfb_body_ms


def measure_ttfb(
    method: str,
    url: str,
    headers: Optional[Dict[str, str]],
    timeout: float,
    verify_ssl: bool,
    follow_redirects: bool,
    max_redirects: int = 10,
) -> Tuple[Optional[int], Optional[str], Optional[float], Optional[float]]:
    current_method = method.upper()
    current_url = url

    for _ in range(max_redirects + 1):
        try:
            status, resp_headers, ttfb_headers_ms, ttfb_body_ms = _single_request(
                current_method, current_url, headers or {}, timeout, verify_ssl
            )
        except (socket.timeout, TimeoutError) as exc:
            return None, None, None, None
        except Exception as exc:
            return None, None, None, None

        # If not following redirects, return immediately
        if not follow_redirects:
            return status, current_url, ttfb_headers_ms, ttfb_body_ms

        # Handle redirects
        if status in REDIRECT_STATUSES:
            location = resp_headers.get("location")
            if not location:
                return status, current_url, ttfb_headers_ms, ttfb_body_ms
            next_url = urljoin(current_url, location)
            if status == 303 or (status in (301, 302) and current_method != "GET"):
                current_method = "GET"
            current_url = next_url
            # Loop to next request; we only report timings for the final hop
            continue

        return status, current_url, ttfb_headers_ms, ttfb_body_ms

    # Max redirects exceeded; return last seen values (none since we only track final)
    return None, current_url, None, None


def run_once(
    run_index: int,
    method: str,
    url: str,
    headers: Optional[Dict[str, str]],
    timeout: float,
    verify_ssl: bool,
    follow_redirects: bool,
) -> RunResult:
    try:
        status_code, final_url, ttfb_headers_ms, ttfb_body_ms = measure_ttfb(
            method, url, headers, timeout, verify_ssl, follow_redirects
        )
        return RunResult(
            run_index=run_index,
            status_code=status_code,
            final_url=final_url,
            ttfb_headers_ms=ttfb_headers_ms,
            ttfb_body_ms=ttfb_body_ms,
            error=None if status_code is not None else "http_error",
        )
    except Exception as exc:
        return RunResult(
            run_index=run_index,
            status_code=None,
            final_url=None,
            ttfb_headers_ms=None,
            ttfb_body_ms=None,
            error=str(exc),
        )


def format_ms(value: Optional[float]) -> str:
    return f"{value:.2f} ms" if value is not None else "-"


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Measure First Response Time (TTFB) for a URL using streaming HTTP requests."
        )
    )
    parser.add_argument("url", help="Target URL, e.g., https://example.com")
    parser.add_argument(
        "-X",
        "--method",
        default="GET",
        help="HTTP method to use (default: GET)",
    )
    parser.add_argument(
        "-n",
        "--runs",
        type=int,
        default=3,
        help="Number of runs to perform (default: 3)",
    )
    parser.add_argument(
        "-H",
        "--header",
        action="append",
        default=[],
        help="Add request header, e.g., -H 'User-Agent: frt-cli' (repeatable)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="Request timeout in seconds (default: 30)",
    )
    parser.add_argument(
        "--no-verify-ssl",
        action="store_true",
        help="Disable SSL certificate verification",
    )
    parser.add_argument(
        "--no-follow-redirects",
        action="store_true",
        help="Do not follow HTTP redirects",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print results as JSON only",
    )

    args = parser.parse_args(argv)

    # Parse headers into a dict
    extra_headers: Dict[str, str] = {}
    try:
        for h in args.header:
            name, value = parse_header(h)
            extra_headers[name] = value
    except ValueError as ve:
        print(f"Invalid header: {ve}", file=sys.stderr)
        return 2

    verify_ssl = not args.no_verify_ssl
    follow_redirects = not args.no_follow_redirects

    results: List[RunResult] = []

    for i in range(1, args.runs + 1):
        result = run_once(
            i,
            args.method,
            args.url,
            extra_headers,
            args.timeout,
            verify_ssl,
            follow_redirects,
        )
        results.append(result)

    # Prepare stats for headers and body TTFB.
    header_times = [r.ttfb_headers_ms for r in results if r.ttfb_headers_ms is not None]
    body_times = [r.ttfb_body_ms for r in results if r.ttfb_body_ms is not None]

    headers_stats = calculate_stats(header_times)
    body_stats = calculate_stats(body_times)

    if args.json:
        payload = {
            "url": args.url,
            "method": args.method,
            "verify_ssl": verify_ssl,
            "follow_redirects": follow_redirects,
            "runs": [asdict(r) for r in results],
            "stats": {
                "ttfb_headers_ms": asdict(headers_stats),
                "ttfb_body_ms": asdict(body_stats),
            },
        }
        print(json.dumps(payload, indent=2))
        return 0

    # Human-readable output
    print(f"Target: {args.url}  Method: {args.method}")
    print(
        f"Verify SSL: {verify_ssl}  Follow redirects: {follow_redirects}  Runs: {args.runs}"
    )
    print("")
    for r in results:
        status = r.status_code if r.status_code is not None else "-"
        print(
            f"Run {r.run_index:>2}: status={status}  "
            f"TTFB(headers)={format_ms(r.ttfb_headers_ms)}  "
            f"TTFB(body)={format_ms(r.ttfb_body_ms)}"
        )
        if r.error:
            print(f"         error={r.error}")

    def print_stats(label: str, s: SummaryStats) -> None:
        if s.count == 0:
            print(f"{label}: no data")
            return
        print(
            f"{label}: count={s.count} min={s.min_ms:.2f} ms  avg={s.avg_ms:.2f} ms  "
            f"p50={s.p50_ms:.2f} ms  p90={s.p90_ms:.2f} ms  p95={s.p95_ms:.2f} ms  p99={s.p99_ms:.2f} ms  "
            f"max={s.max_ms:.2f} ms"
        )

    print("")
    print_stats("TTFB(headers)", headers_stats)
    print_stats("TTFB(body)", body_stats)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

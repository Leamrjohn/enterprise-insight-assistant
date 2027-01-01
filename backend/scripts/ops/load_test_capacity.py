"""Concurrent HTTP capacity load test script (stdlib only).

Supports read-only GET targets (e.g. /health/ready or list endpoints), guarded
POST targets (requires --allow-write and --payload-file), and an offline --mock
mode for deterministic unit testing and report verification.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import math
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


@dataclass(frozen=True)
class SampleResult:
    status_code: int | None
    latency_ms: float
    error: str | None = None


def percentile(values: list[float], pct: float) -> float:
    """Linear-interpolated percentile for a non-empty list of floats."""
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = (len(ordered) - 1) * pct
    low = math.floor(rank)
    high = math.ceil(rank)
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def _bucket_for_status(code: int | None) -> str:
    if code is None:
        return "network_error"
    if code == 429:
        return "429"
    if 200 <= code < 300:
        return "2xx"
    if 300 <= code < 400:
        return "3xx"
    if 400 <= code < 500:
        return "4xx"
    if 500 <= code < 600:
        return "5xx"
    return "other"


def summarize_results(
    results: list[SampleResult],
    *,
    concurrency: int,
    elapsed_seconds: float,
    mode: str,
    target_url: str,
    method: str,
) -> dict[str, Any]:
    latencies = [r.latency_ms for r in results]
    total = len(results)
    exact_codes: Counter[str] = Counter()
    buckets: Counter[str] = Counter()
    error_count = 0

    for item in results:
        key = str(item.status_code) if item.status_code is not None else "error"
        exact_codes[key] += 1
        bucket = _bucket_for_status(item.status_code)
        buckets[bucket] += 1
        if item.status_code is None or item.status_code >= 400:
            error_count += 1

    safe_elapsed = max(elapsed_seconds, 1e-9)
    return {
        "schema_version": "capacity-load-test/v1",
        "mode": mode,
        "target_url": target_url,
        "method": method,
        "concurrency": concurrency,
        "total_requests": total,
        "elapsed_seconds": round(elapsed_seconds, 4),
        "rps": round(total / safe_elapsed, 2),
        "error_count": error_count,
        "error_rate": round(error_count / total, 4) if total else 0.0,
        "status_codes": dict(sorted(exact_codes.items())),
        "status_buckets": dict(sorted(buckets.items())),
        "latency_ms": {
            "min": round(min(latencies), 2) if latencies else 0.0,
            "avg": round(sum(latencies) / total, 2) if total else 0.0,
            "p50": round(percentile(latencies, 0.50), 2),
            "p95": round(percentile(latencies, 0.95), 2),
            "p99": round(percentile(latencies, 0.99), 2),
            "max": round(max(latencies), 2) if latencies else 0.0,
        },
    }


def _mock_request(index: int, concurrency: int) -> SampleResult:
    """Deterministic offline sample generator exercising 2xx/429/5xx paths."""
    base_latency = 12.0 + (index % max(concurrency, 1)) * 3.5 + (index % 7) * 2.0
    if index % 20 == 19:
        return SampleResult(status_code=503, latency_ms=base_latency + 40.0)
    if index % 10 == 9:
        return SampleResult(status_code=429, latency_ms=base_latency + 8.0)
    return SampleResult(status_code=200, latency_ms=base_latency)


def _live_request(
    url: str,
    method: str,
    timeout: float,
    headers: dict[str, str],
    body: bytes | None,
) -> SampleResult:
    req = Request(url, data=body, headers=headers, method=method)
    started = time.perf_counter()
    try:
        with urlopen(req, timeout=timeout) as resp:
            resp.read()
            raw_status = getattr(resp, "status", None)
            code = int(raw_status if raw_status is not None else resp.getcode())
            return SampleResult(
                status_code=code, latency_ms=(time.perf_counter() - started) * 1000.0
            )
    except HTTPError as exc:
        return SampleResult(
            status_code=exc.code,
            latency_ms=(time.perf_counter() - started) * 1000.0,
            error=str(exc.reason),
        )
    except (URLError, TimeoutError, OSError) as exc:
        return SampleResult(
            status_code=None,
            latency_ms=(time.perf_counter() - started) * 1000.0,
            error=str(exc),
        )


def run_load_test(
    *,
    url: str,
    method: str = "GET",
    concurrency: int = 10,
    total_requests: int = 50,
    timeout: float = 5.0,
    bearer_token: str | None = None,
    payload: bytes | None = None,
    allow_write: bool = False,
    mock: bool = False,
) -> dict[str, Any]:
    """Run a concurrent load test and return a structured summary dict."""
    upper_method = method.upper()
    if upper_method not in {"GET", "POST"}:
        raise ValueError(f"Unsupported HTTP method: {method}")
    if concurrency < 1:
        raise ValueError("concurrency must be >= 1")
    if total_requests < 1:
        raise ValueError("total_requests must be >= 1")
    if upper_method == "POST" and not allow_write:
        raise ValueError(
            "POST load test requires explicit --allow-write to prevent accidental writes."
        )

    headers: dict[str, str] = {"Accept": "application/json"}
    if bearer_token:
        headers["Authorization"] = f"Bearer {bearer_token}"
    if upper_method == "POST":
        headers["Content-Type"] = "application/json"

    started = time.perf_counter()
    if mock:
        results = [_mock_request(i, concurrency) for i in range(total_requests)]
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
            futures = [
                pool.submit(_live_request, url, upper_method, timeout, headers, payload)
                for _ in range(total_requests)
            ]
            results = [future.result() for future in futures]
    elapsed = time.perf_counter() - started

    return summarize_results(
        results,
        concurrency=concurrency,
        elapsed_seconds=elapsed,
        mode="mock" if mock else "live",
        target_url=url,
        method=upper_method,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Concurrent HTTP capacity load test.")
    parser.add_argument("--url", default="http://127.0.0.1:8000/health/ready")
    parser.add_argument("--method", choices=("GET", "POST"), default="GET")
    parser.add_argument("--concurrency", type=int, default=10)
    parser.add_argument("--requests", type=int, default=50)
    parser.add_argument("--timeout", type=float, default=5.0)
    parser.add_argument("--bearer-token", default=None)
    parser.add_argument("--payload-file", type=Path, default=None)
    parser.add_argument("--allow-write", action="store_true")
    parser.add_argument("--mock", action="store_true")
    parser.add_argument("--json-output", type=Path, default=None)
    args = parser.parse_args(argv)

    payload: bytes | None = None
    if args.payload_file is not None:
        payload = args.payload_file.read_bytes()

    report = run_load_test(
        url=args.url,
        method=args.method,
        concurrency=args.concurrency,
        total_requests=args.requests,
        timeout=args.timeout,
        bearer_token=args.bearer_token,
        payload=payload,
        allow_write=bool(args.allow_write),
        mock=bool(args.mock),
    )
    rendered = json.dumps(report, indent=2, ensure_ascii=False)
    if args.json_output is not None:
        args.json_output.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

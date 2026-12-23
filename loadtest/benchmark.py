"""Async load-testing & benchmark script for LLM Gateway.

Usage:
    python loadtest/benchmark.py --requests 100 --concurrency 20 \
        --api-key lgw_live_platform_demo_key_001 \
        --model openai:openai/gpt-oss-20b
"""

import argparse
import asyncio
import math
import statistics
import time
from collections import Counter

import httpx

SAMPLE_PROMPTS = [
    "Explain circuit breakers in microservices in one sentence.",
    "What is Redis Lua scripting used for in one sentence?",
    "Why use PostgreSQL async drivers with FastAPI?",
    "Summarize token-bucket rate limiting in one sentence.",
]


def percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    idx = max(0, min(len(sorted_values) - 1, math.ceil((pct / 100.0) * len(sorted_values)) - 1))
    return sorted_values[idx]


async def run_benchmark(
    base_url: str,
    api_key: str,
    model: str,
    total_requests: int,
    concurrency: int,
    bypass_cache: bool,
) -> None:
    sem = asyncio.Semaphore(concurrency)
    latencies_ms: list[float] = []
    status_counts: Counter[int] = Counter()
    cache_counts: Counter[str] = Counter()
    errors = 0

    headers = {"Authorization": f"Bearer {api_key}"}
    if bypass_cache:
        headers["X-Cache-Bypass"] = "true"

    async def worker(i: int, client: httpx.AsyncClient) -> None:
        nonlocal errors
        prompt = SAMPLE_PROMPTS[i % len(SAMPLE_PROMPTS)]
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.1,
        }
        async with sem:
            t0 = time.perf_counter()
            try:
                resp = await client.post(
                    f"{base_url.rstrip('/')}/v1/chat/completions",
                    json=payload,
                    headers=headers,
                )
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                latencies_ms.append(elapsed_ms)
                status_counts[resp.status_code] += 1
                cache_hdr = resp.headers.get("X-Gateway-Cache", "NONE")
                cache_counts[cache_hdr] += 1
            except Exception:
                errors += 1

    wall_start = time.perf_counter()
    async with httpx.AsyncClient(timeout=30.0) as client:
        await asyncio.gather(*(worker(i, client) for i in range(total_requests)))
    wall_elapsed = time.perf_counter() - wall_start

    latencies_ms.sort()
    rps = total_requests / wall_elapsed if wall_elapsed > 0 else 0.0
    hits = cache_counts.get("HIT-EXACT", 0) + cache_counts.get("HIT-SEMANTIC", 0)
    hit_rate = (hits / max(1, status_counts.get(200, 0))) * 100.0

    print("\n=== LLM Gateway Benchmark Summary ===")
    print(f"| Metric | Value |")
    print(f"| --- | --- |")
    print(f"| Total Requests | {total_requests} (concurrency={concurrency}) |")
    print(f"| Total Time | {wall_elapsed:.2f} s |")
    print(f"| Throughput | {rps:.2f} req/s |")
    print(f"| HTTP Statuses | {dict(status_counts)} (network errors: {errors}) |")
    print(f"| Cache Hit Ratio | {hit_rate:.1f}% ({dict(cache_counts)}) |")
    print(f"| Latency p50 | {percentile(latencies_ms, 50):.2f} ms |")
    print(f"| Latency p95 | {percentile(latencies_ms, 95):.2f} ms |")
    print(f"| Latency p99 | {percentile(latencies_ms, 99):.2f} ms |")
    if latencies_ms:
        print(f"| Latency Mean | {statistics.mean(latencies_ms):.2f} ms |")


def main() -> None:
    parser = argparse.ArgumentParser(description="Async load benchmark for LLM Gateway")
    parser.add_argument("--url", default="http://localhost:8000", help="Gateway base URL")
    parser.add_argument("--api-key", default="lgw_live_platform_demo_key_001")
    parser.add_argument("--model", default="openai:openai/gpt-oss-20b")
    parser.add_argument("--requests", type=int, default=60)
    parser.add_argument("--concurrency", type=int, default=15)
    parser.add_argument("--bypass-cache", action="store_true")
    args = parser.parse_args()

    asyncio.run(
        run_benchmark(
            base_url=args.url,
            api_key=args.api_key,
            model=args.model,
            total_requests=args.requests,
            concurrency=args.concurrency,
            bypass_cache=args.bypass_cache,
        )
    )


if __name__ == "__main__":
    main()

"""Fires many requests at the gateway at the same time and prints what came back.

    python scripts/load_test.py --key gw_xxx --requests 100 --concurrency 50

Use it to check that the rate limit is enforced correctly under concurrency:
with a limit of 20, exactly 20 requests should get 200 and the rest 429.
"""
import argparse
import asyncio
import statistics
import time
from collections import Counter

import httpx


async def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--gateway", default="http://localhost:8000")
    p.add_argument("--path", default="/api/products/101")
    p.add_argument("--key", required=True)
    p.add_argument("--requests", type=int, default=100)
    p.add_argument("--concurrency", type=int, default=50)
    args = p.parse_args()

    sem = asyncio.Semaphore(args.concurrency)
    codes: Counter = Counter()
    latencies: list[float] = []

    async def one(client: httpx.AsyncClient) -> None:
        async with sem:
            t = time.perf_counter()
            try:
                r = await client.get(args.path, headers={"X-API-Key": args.key})
                codes[r.status_code] += 1
            except httpx.HTTPError:
                codes["error"] += 1
            latencies.append((time.perf_counter() - t) * 1000)

    start = time.perf_counter()
    async with httpx.AsyncClient(base_url=args.gateway, timeout=30) as client:
        await asyncio.gather(*[one(client) for _ in range(args.requests)])
    elapsed = time.perf_counter() - start

    latencies.sort()
    print(f"{args.requests} requests, concurrency {args.concurrency}, {elapsed:.2f}s ({args.requests / elapsed:.0f} req/s)")
    print("status codes:", dict(sorted(codes.items(), key=lambda kv: str(kv[0]))))
    print(
        f"latency ms: avg {statistics.mean(latencies):.1f}  "
        f"p50 {latencies[len(latencies) // 2]:.1f}  "
        f"p95 {latencies[int(len(latencies) * 0.95) - 1]:.1f}  max {latencies[-1]:.1f}"
    )


if __name__ == "__main__":
    asyncio.run(main())

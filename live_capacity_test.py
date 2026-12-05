"""Automated capacity test against live NovaMart via Locust /swarm and Prometheus."""

import asyncio
import csv
import json
import math
import time
from pathlib import Path
from typing import Any, Dict, List

import httpx

from backend.collector.config import collector_config
from backend.collector.prometheus_client import PrometheusClient

STEPS = [5, 15, 30, 60, 100]
SETTLE_SECONDS = 20
MEASURE_SECONDS = 60
LOCUST_URL = "http://localhost:8090"

# Container CPU core limits from shop-app/docker-compose.yml (for % of limit)
CPU_LIMITS = {
    "frontend": 0.50,
    "checkoutservice": 0.50,
    "cartservice": 0.30,
    "productcatalogservice": 0.30,
    "recommendationservice": 0.30,
    "currencyservice": 0.25,
    "paymentservice": 0.25,
    "shippingservice": 0.25,
    "emailservice": 0.25,
    "adservice": 0.25,
}


def set_locust_users(users: int) -> None:
    spawn_rate = max(2, users // 3)
    r = httpx.post(
        f"{LOCUST_URL}/swarm",
        data={"user_count": users, "spawn_rate": spawn_rate},
        timeout=5.0,
    )
    r.raise_for_status()


def _fmt(v: float, scale: float = 1.0, digits: int = 4) -> str:
    if v is None or not math.isfinite(v):
        return ""
    return str(round(v * scale, digits))


async def run_capacity_test() -> None:
    client = PrometheusClient(
        base_url=collector_config.prometheus_url,
        queries_file=collector_config.queries_file,
    )
    services = collector_config.services
    rows: List[Dict[str, Any]] = []
    step_metrics: Dict[int, Dict[str, Dict[str, float]]] = {}

    try:
        for users in STEPS:
            print(f"\n=== Stepping Locust to {users} users (settle {SETTLE_SECONDS}s + measure {MEASURE_SECONDS}s) ===")
            set_locust_users(users)
            time.sleep(SETTLE_SECONDS)
            time.sleep(MEASURE_SECONDS)

            flat, _ = await client.poll_services(services)
            step_metrics[users] = {}

            for svc in services:
                rps = flat.get(f"{svc}_request_rate", float("nan"))
                p95_s = flat.get(f"{svc}_p95_latency", float("nan"))
                err = flat.get(f"{svc}_error_rate", float("nan"))
                cpu_cores = flat.get(f"{svc}_cpu_usage_rate", float("nan"))
                mem_pct = flat.get(f"{svc}_memory_usage_percent", float("nan"))

                cpu_limit = CPU_LIMITS.get(svc, 0.25)
                cpu_pct_limit = (cpu_cores / cpu_limit) * 100.0 if math.isfinite(cpu_cores) else float("nan")
                p95_ms = p95_s * 1000.0 if math.isfinite(p95_s) else float("nan")

                step_metrics[users][svc] = {
                    "rps": rps,
                    "p95_ms": p95_ms,
                    "err": err,
                    "cpu_pct_limit": cpu_pct_limit,
                    "mem_pct_limit": mem_pct,
                }
                rows.append({
                    "users": users,
                    "service": svc,
                    "requests_per_s": _fmt(rps, 1.0, 3),
                    "p95_latency_ms": _fmt(p95_ms, 1.0, 2),
                    "error_rate_pct": _fmt(err, 100.0, 3),
                    "cpu_pct_of_limit": _fmt(cpu_pct_limit, 1.0, 2),
                    "memory_pct_of_limit": _fmt(mem_pct, 1.0, 2),
                })

            fe = step_metrics[users]["frontend"]
            print(
                f"  frontend: rps={_fmt(fe['rps'],1,2) or 'n/a'} "
                f"p95={_fmt(fe['p95_ms'],1,1) or 'n/a'}ms "
                f"err={_fmt(fe['err'],100,2) or 'n/a'}% "
                f"cpu={_fmt(fe['cpu_pct_limit'],1,1) or 'n/a'}%"
            )
    finally:
        print("\nResetting Locust to 5 users...")
        try:
            set_locust_users(5)
        except Exception as exc:
            print(f"Warning: could not reset Locust: {exc}")

    csv_path = Path("capacity_results.csv")
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
    print(f"Wrote {csv_path.resolve()}")

    # Detect knee vs 5 users
    base = step_metrics[5]
    knee_idx = None
    knee_reason = None
    for idx, users in enumerate(STEPS):
        if users == 5:
            continue
        for svc in services:
            m = step_metrics[users][svc]
            b_p95 = base[svc]["p95_ms"]
            if math.isfinite(m["p95_ms"]) and math.isfinite(b_p95) and b_p95 > 0 and m["p95_ms"] >= 2.0 * b_p95:
                knee_idx = idx
                knee_reason = f"{svc} p95 doubled ({b_p95:.1f}ms -> {m['p95_ms']:.1f}ms)"
                break
            if math.isfinite(m["err"]) and m["err"] >= 0.01:
                knee_idx = idx
                knee_reason = f"{svc} error_rate >= 1% ({m['err']*100:.2f}%)"
                break
            if math.isfinite(m["cpu_pct_limit"]) and m["cpu_pct_limit"] >= 80.0:
                knee_idx = idx
                knee_reason = f"{svc} CPU >= 80% of limit ({m['cpu_pct_limit']:.1f}%)"
                break
        if knee_idx is not None:
            break

    if knee_idx is not None:
        levels = {
            "knee_found": True,
            "knee_reason": knee_reason,
            "normal_max_users": STEPS[knee_idx - 1],
            "stressed_from_users": STEPS[knee_idx],
            "overloaded_from_users": STEPS[min(knee_idx + 1, len(STEPS) - 1)],
        }
        Path("live_levels.json").write_text(json.dumps(levels, indent=2), encoding="utf-8")
        print("Knee found:", levels)
    else:
        print(
            "No knee detected up to 100 users (p95 did not double, errors < 1%, CPU < 80% of limit). "
            "Recommendation: lower container CPU limits slightly in shop-app/docker-compose.yml (e.g., frontend/checkoutservice 0.50 -> 0.25); "
            "live_levels.json not invented."
        )


if __name__ == "__main__":
    asyncio.run(run_capacity_test())

"""Async Prometheus HTTP API client with retry, NaN, and missing-series handling."""

import asyncio
import logging
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx
import yaml

logger = logging.getLogger(__name__)


class PrometheusUnavailableError(RuntimeError):
    """Raised when Prometheus cannot be reached after retries."""


def load_query_specs(path: Path) -> Dict[str, Dict[str, Any]]:
    """Load PromQL feature specifications from YAML."""
    with open(path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return data.get("features", {})


def _parse_float(raw: Any) -> Optional[float]:
    """Convert Prometheus string value to finite float, else None."""
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val):
        return None
    return val


def _aggregate_vector(results: List[Dict[str, Any]], agg: str = "sum") -> float:
    """Collapse a Prometheus instant-vector result into one finite float or NaN."""
    vals: List[float] = []
    for item in results:
        value_pair = item.get("value")
        if not isinstance(value_pair, (list, tuple)) or len(value_pair) < 2:
            continue
        parsed = _parse_float(value_pair[1])
        if parsed is not None:
            vals.append(parsed)

    if not vals:
        return float("nan")
    if agg == "max":
        return max(vals)
    if agg == "mean":
        return sum(vals) / len(vals)
    return sum(vals)


class PrometheusClient:
    """Queries Prometheus `/api/v1/query` with retries and missing/NaN handling."""

    def __init__(
        self,
        base_url: str,
        queries_file: Path,
        timeout_s: float = 5.0,
        max_retries: int = 3,
        retry_backoff_s: float = 1.0,
        rate_window: str = "1m",
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.query_specs = load_query_specs(queries_file)
        self.timeout_s = timeout_s
        self.max_retries = max(1, max_retries)
        self.retry_backoff_s = retry_backoff_s
        self.rate_window = rate_window or "1m"
        self.transport = transport

    async def query_instant(
        self,
        client: httpx.AsyncClient,
        promql: str,
    ) -> List[Dict[str, Any]]:
        """Execute one instant query against Prometheus with bounded retries."""
        url = f"{self.base_url}/api/v1/query"
        last_exc: Optional[Exception] = None

        for attempt in range(self.max_retries):
            try:
                resp = await client.get(url, params={"query": promql})
                resp.raise_for_status()
                payload = resp.json()
                if payload.get("status") != "success":
                    raise PrometheusUnavailableError(
                        f"Prometheus query failed: {payload.get('error', 'unknown error')}"
                    )
                return payload.get("data", {}).get("result", [])
            except (httpx.HTTPError, ValueError) as exc:
                last_exc = exc
                if attempt < self.max_retries - 1:
                    await asyncio.sleep(self.retry_backoff_s * (2 ** attempt))

        raise PrometheusUnavailableError(
            f"Prometheus unreachable at {self.base_url} after {self.max_retries} attempts: {last_exc}"
        )

    async def poll_services(
        self,
        services: List[str],
    ) -> Tuple[Dict[str, float], Dict[str, Any]]:
        """
        Poll all configured PromQL features for each service.

        Returns:
            (flat_metrics, meta) where flat_metrics maps "{service}_{feature}" -> float (NaN if missing/NaN).
        """
        flat: Dict[str, float] = {}
        sem = asyncio.Semaphore(20)
        client_kwargs: Dict[str, Any] = {"timeout": self.timeout_s}
        if self.transport is not None:
            client_kwargs["transport"] = self.transport

        async with httpx.AsyncClient(**client_kwargs) as client:
            # Probe connectivity first so a downed Prometheus fails fast once instead of N*M times
            await self.query_instant(client, "up")

            async def _fetch_one(service: str, feature: str, spec: Dict[str, Any]) -> Tuple[str, str, float, bool]:
                promql = spec["promql"].replace("SERVICE", service).replace("WINDOW", self.rate_window)
                agg = spec.get("aggregation", "sum")
                async with sem:
                    results = await self.query_instant(client, promql)
                val = _aggregate_vector(results, agg=agg)
                return service, feature, val, bool(results)

            tasks = [
                _fetch_one(service, feature, spec)
                for service in services
                for feature, spec in self.query_specs.items()
            ]
            rows = await asyncio.gather(*tasks)

            # Display-only process CPU/memory & cAdvisor limit fallback (does not alter detector features)
            display_resources: Dict[str, Dict[str, float]] = {s: {} for s in services}
            try:
                cpu_res, mem_res, cpu_lim_res, mem_lim_res = await asyncio.gather(
                    self.query_instant(client, f"rate(process_cpu_seconds_total[{self.rate_window}])"),
                    self.query_instant(client, "process_resident_memory_bytes"),
                    self.query_instant(client, "container_spec_cpu_quota / container_spec_cpu_period"),
                    self.query_instant(client, "container_spec_memory_limit_bytes"),
                )
                for item in cpu_res:
                    job = item.get("metric", {}).get("job")
                    v = _parse_float((item.get("value") or [None, None])[1])
                    if job in display_resources and v is not None:
                        display_resources[job]["proc_cpu_rate"] = v
                for item in mem_res:
                    job = item.get("metric", {}).get("job")
                    v = _parse_float((item.get("value") or [None, None])[1])
                    if job in display_resources and v is not None:
                        display_resources[job]["proc_mem_bytes"] = v
                for item in cpu_lim_res:
                    cname = item.get("metric", {}).get("name", "")
                    v = _parse_float((item.get("value") or [None, None])[1])
                    for s in services:
                        if s in cname and v is not None and v > 0:
                            display_resources[s]["cpu_limit"] = v
                for item in mem_lim_res:
                    cname = item.get("metric", {}).get("name", "")
                    v = _parse_float((item.get("value") or [None, None])[1])
                    for s in services:
                        if s in cname and v is not None and v > 0:
                            display_resources[s]["mem_limit"] = v
            except Exception:
                pass

        missing_count = 0
        for service, feature, val, has_series in rows:
            key = f"{service}_{feature}"
            flat[key] = val
            if not has_series or math.isnan(val):
                missing_count += 1

        # If a service has active request_rate and error_rate had no 5xx series, default error_rate to 0.0
        for service in services:
            req_val = flat.get(f"{service}_request_rate", float("nan"))
            err_key = f"{service}_error_rate"
            err_spec = self.query_specs.get("error_rate", {})
            default_err = err_spec.get("default_if_empty_with_traffic")
            if (
                default_err is not None
                and err_key in flat
                and math.isnan(flat[err_key])
                and not math.isnan(req_val)
            ):
                flat[err_key] = float(default_err)

        meta = {
            "total_queries": len(rows),
            "missing_or_nan": missing_count,
            "display_resources": display_resources,
        }
        return flat, meta

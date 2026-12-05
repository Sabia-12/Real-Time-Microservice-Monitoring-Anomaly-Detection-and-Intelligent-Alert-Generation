"""Configuration for the live Prometheus collector and anomaly detector."""

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import List


DEFAULT_SERVICES: List[str] = [
    "frontend",
    "cartservice",
    "productcatalogservice",
    "currencyservice",
    "checkoutservice",
    "recommendationservice",
    "paymentservice",
    "shippingservice",
    "emailservice",
    "adservice",
]


@dataclass
class CollectorConfig:
    """Runtime settings loaded from environment variables with safe defaults."""

    enabled: bool = field(
        default_factory=lambda: os.getenv("COLLECTOR_ENABLED", "true").lower() in ("1", "true", "yes")
    )
    prometheus_url: str = field(
        default_factory=lambda: os.getenv("PROMETHEUS_URL", "http://localhost:9090").rstrip("/")
    )
    poll_interval_s: float = field(
        default_factory=lambda: float(os.getenv("POLL_INTERVAL_S", "5"))
    )
    warmup_seconds: float = field(
        default_factory=lambda: float(os.getenv("WARMUP_SECONDS", "300"))
    )
    zscore_threshold: float = field(
        default_factory=lambda: float(os.getenv("ZSCORE_THRESHOLD", "7.0"))
    )
    std_floor_pct: float = field(
        default_factory=lambda: float(os.getenv("STD_FLOOR_PCT", "0.10"))
    )
    persist_polls: int = field(
        default_factory=lambda: int(os.getenv("PERSIST_POLLS", "3"))
    )
    resolve_polls: int = field(
        default_factory=lambda: int(os.getenv("RESOLVE_POLLS", "3"))
    )
    cpu_warn_util: float = field(
        default_factory=lambda: float(os.getenv("CPU_WARN_UTIL", "0.60"))
    )
    cpu_crit_util: float = field(
        default_factory=lambda: float(os.getenv("CPU_CRIT_UTIL", "0.85"))
    )
    mem_warn_util: float = field(
        default_factory=lambda: float(os.getenv("MEM_WARN_UTIL", "0.60"))
    )
    mem_crit_util: float = field(
        default_factory=lambda: float(os.getenv("MEM_CRIT_UTIL", "0.85"))
    )
    err_warn_rate: float = field(
        default_factory=lambda: float(os.getenv("ERR_WARN_RATE", "0.01"))
    )
    err_crit_rate: float = field(
        default_factory=lambda: float(os.getenv("ERR_CRIT_RATE", "0.05"))
    )
    lat_warn_mult: float = field(
        default_factory=lambda: float(os.getenv("LAT_WARN_MULT", "2.0"))
    )
    lat_crit_mult: float = field(
        default_factory=lambda: float(os.getenv("LAT_CRIT_MULT", "3.0"))
    )
    lat_crit_floor_ms: float = field(
        default_factory=lambda: float(os.getenv("LAT_CRIT_FLOOR_MS", "1000.0"))
    )
    sigma_warn: float = field(
        default_factory=lambda: float(os.getenv("SIGMA_WARN", "6.0"))
    )
    trend_window_s: float = field(
        default_factory=lambda: float(os.getenv("TREND_WINDOW_S", "180.0"))
    )
    corr_window_s: float = field(
        default_factory=lambda: float(os.getenv("CORR_WINDOW_S", "900.0"))
    )
    promql_rate_window: str = field(
        default_factory=lambda: os.getenv("PROMQL_RATE_WINDOW", "1m")
    )
    compose_file: Path = field(
        default_factory=lambda: Path(
            os.getenv("SHOP_APP_COMPOSE_FILE", r"D:\MajorProject\shop-app\docker-compose.yml")
        )
    )
    fault_log_path: Path = field(
        default_factory=lambda: Path(
            os.getenv("FAULT_LOG_PATH", r"D:\MajorProject\shop-app\faults\fault_log.jsonl")
        )
    )
    queries_file: Path = field(
        default_factory=lambda: Path(
            os.getenv("PROMQL_QUERIES_FILE", str(Path(__file__).parent / "promql_queries.yaml"))
        )
    )
    request_timeout_s: float = field(
        default_factory=lambda: float(os.getenv("PROMETHEUS_TIMEOUT_S", "5.0"))
    )
    max_retries: int = field(
        default_factory=lambda: int(os.getenv("PROMETHEUS_MAX_RETRIES", "3"))
    )
    retry_backoff_s: float = field(
        default_factory=lambda: float(os.getenv("PROMETHEUS_RETRY_BACKOFF_S", "1.0"))
    )
    series_maxlen: int = field(
        default_factory=lambda: int(os.getenv("LIVE_SERIES_MAXLEN", "120"))
    )
    services: List[str] = field(default_factory=lambda: list(DEFAULT_SERVICES))

    @property
    def min_warmup_samples(self) -> int:
        """Minimum number of polls required to finish warm-up."""
        if self.poll_interval_s <= 0:
            return 1
        return max(3, int(round(self.warmup_seconds / self.poll_interval_s)))


collector_config = CollectorConfig()

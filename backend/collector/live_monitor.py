"""Background live Prometheus monitor: warm-up, z-score scoring, alerting, auto-resolve, fault tailing."""

import asyncio
from collections import defaultdict, deque
from datetime import datetime
import json
import logging
import math
from pathlib import Path
import time
from typing import Any, Deque, Dict, List, Optional, Tuple

import pandas as pd
import yaml

from backend.alerts.engine import AlertEngine
from backend.app.db.models import AlertModel, AnomalyModel, IncidentModel, ServiceModel
from backend.app.db.session import SessionLocal
from backend.app.events import broadcaster
from backend.collector.config import CollectorConfig, collector_config
from backend.collector.prometheus_client import PrometheusClient, PrometheusUnavailableError
from backend.detection.zscore import RollingZScoreDetector
from backend.preprocessing.cleaner import clean_metrics

logger = logging.getLogger(__name__)

MAX_ZSCORE_DISPLAY = 100.0

# Container resource limits (fallback when cAdvisor spec limits lack container name labels)
DEFAULT_CPU_LIMITS: Dict[str, float] = {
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
DEFAULT_MEMORY_LIMITS_BYTES: Dict[str, float] = {
    "frontend": 200 * 1024 * 1024,
    "checkoutservice": 200 * 1024 * 1024,
    "cartservice": 150 * 1024 * 1024,
    "productcatalogservice": 150 * 1024 * 1024,
    "recommendationservice": 150 * 1024 * 1024,
    "currencyservice": 128 * 1024 * 1024,
    "paymentservice": 128 * 1024 * 1024,
    "shippingservice": 128 * 1024 * 1024,
    "emailservice": 128 * 1024 * 1024,
    "adservice": 128 * 1024 * 1024,
}


def _iso_to_ms(ts: Optional[str]) -> Optional[int]:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return int(dt.timestamp() * 1000)
    except ValueError:
        return None


def _abs_std_floor(col: str) -> float:
    """Return absolute minimum std floor by metric type."""
    if "latency" in col:
        return 0.01  # 0.01 seconds (10 ms)
    if "memory_usage_bytes" in col or "fs_usage_bytes" in col:
        return 1024.0 * 1024.0  # 1 MB
    return 0.01  # rates / counts / percentages


def _parse_mem_bytes(raw: Any) -> Optional[float]:
    """Parse docker-compose memory limit strings like '200M', '1G', '128Mi' into bytes."""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    units = [
        ("Gi", 1024 ** 3), ("G", 1024 ** 3),
        ("Mi", 1024 ** 2), ("M", 1024 ** 2),
        ("Ki", 1024), ("K", 1024),
        ("b", 1), ("B", 1),
    ]
    for suffix, mult in units:
        if s.endswith(suffix):
            try:
                return float(s[:-len(suffix)]) * mult
            except ValueError:
                return None
    try:
        return float(s)
    except ValueError:
        return None


def load_service_limits(compose_path: Path) -> Tuple[Dict[str, float], Dict[str, float]]:
    """Read per-service CPU and memory limits from docker-compose.yml with safe defaults."""
    cpu_limits = dict(DEFAULT_CPU_LIMITS)
    mem_limits = dict(DEFAULT_MEMORY_LIMITS_BYTES)
    if not compose_path.exists():
        return cpu_limits, mem_limits
    try:
        data = yaml.safe_load(compose_path.read_text(encoding="utf-8")) or {}
        services = data.get("services") or {}
        for svc, spec in services.items():
            limits = (((spec or {}).get("deploy") or {}).get("resources") or {}).get("limits") or {}
            if "cpus" in limits:
                try:
                    c = float(limits["cpus"])
                    if c > 0:
                        cpu_limits[svc] = c
                except (TypeError, ValueError):
                    pass
            if "memory" in limits:
                m = _parse_mem_bytes(limits["memory"])
                if m is not None and m > 0:
                    mem_limits[svc] = m
    except Exception as exc:
        logger.warning("Could not parse limits from %s: %s", compose_path, exc)
    return cpu_limits, mem_limits


def _ols_slope_per_min(xs_ms: List[int], ys: List[float]) -> Optional[float]:
    """Return linear trend slope in units per minute, or None if insufficient spread."""
    if len(xs_ms) < 3:
        return None
    t0 = xs_ms[0]
    ts = [(t - t0) / 60000.0 for t in xs_ms]
    if ts[-1] - ts[0] <= 0.0:
        return None
    mean_t = sum(ts) / len(ts)
    mean_y = sum(ys) / len(ys)
    denom = sum((t - mean_t) ** 2 for t in ts)
    if denom <= 1e-12:
        return None
    num = sum((t - mean_t) * (y - mean_y) for t, y in zip(ts, ys))
    return num / denom


def predict_util_risk(
    history: List[Tuple[int, Optional[float], Optional[float], Optional[float]]],
    crit_util: float = 0.85,
    normal_p95_ms: Optional[float] = None,
    lat_crit_mult: float = 3.0,
    lat_crit_floor_ms: float = 1000.0,
) -> str:
    """Estimate minutes until cpu_util, mem_util, or p95 reaches Critical via 3-min linear trend."""
    if len(history) < 3:
        return "stable"
    lat_crit = (
        max(lat_crit_mult * normal_p95_ms, lat_crit_floor_ms)
        if normal_p95_ms is not None and math.isfinite(normal_p95_ms) and normal_p95_ms > 0.0
        else lat_crit_floor_ms
    )
    targets = ((1, crit_util), (2, crit_util), (3, lat_crit))
    best_min: Optional[float] = None
    for idx, thresh in targets:
        pts = [
            (row[0], row[idx])
            for row in history
            if len(row) > idx and row[idx] is not None and math.isfinite(row[idx])
        ]
        if len(pts) < 3:
            continue
        cur = pts[-1][1]
        if cur >= thresh:
            return "risk: Critical in ~0 min"
        slope = _ols_slope_per_min([p[0] for p in pts], [p[1] for p in pts])
        if slope is not None and slope > 1e-6:
            mins = (thresh - cur) / slope
            if 0.0 <= mins < 10.0 and (best_min is None or mins < best_min):
                best_min = mins
    if best_min is not None:
        return f"risk: Critical in ~{max(1, round(best_min))} min"
    return "stable"


def estimate_cpu_at_2x_p95(
    points: List[Tuple[int, float, float]],
    normal_p95_ms: Optional[float],
) -> Optional[float]:
    """Estimate cpu_util where p95 reaches 2x normal_p95_ms ONLY if 2x normal was actually observed."""
    if normal_p95_ms is None or not math.isfinite(normal_p95_ms) or normal_p95_ms <= 0.0:
        return None
    target = 2.0 * normal_p95_ms
    valid = [(c, p) for _, c, p in points if math.isfinite(c) and math.isfinite(p)]
    if len(valid) < 3 or max(p for _, p in valid) < target:
        return None
    mean_c = sum(c for c, _ in valid) / len(valid)
    mean_p = sum(p for _, p in valid) / len(valid)
    denom = sum((c - mean_c) ** 2 for c, _ in valid)
    if denom > 1e-12:
        slope = sum((c - mean_c) * (p - mean_p) for c, p in valid) / denom
        if slope > 1e-6:
            est = (target - (mean_p - slope * mean_c)) / slope
            if math.isfinite(est) and est >= 0.0:
                return round(est, 4)
    reached = [c for c, p in valid if p >= target]
    return round(min(reached), 4) if reached else None


def grade_service(
    cpu_util: Optional[float],
    mem_util: Optional[float],
    p95_ms: Optional[float],
    normal_p95_ms: Optional[float],
    error_rate: Optional[float],
    sigma: float,
    util_crit_persistent: bool,
    config: CollectorConfig,
) -> Tuple[str, str]:
    """
    Grade a service's own resource & impact level: (level, alert_severity).
    Sigma alone NEVER sets Critical; comfortable usage + healthy latency => Info or no alert.
    """
    lat_crit_thresh = (
        max(config.lat_crit_mult * normal_p95_ms, config.lat_crit_floor_ms)
        if normal_p95_ms is not None and math.isfinite(normal_p95_ms) and normal_p95_ms > 0.0
        else config.lat_crit_floor_ms
    )
    lat_crit = p95_ms is not None and math.isfinite(p95_ms) and p95_ms >= lat_crit_thresh
    err_crit = error_rate is not None and math.isfinite(error_rate) and error_rate >= config.err_crit_rate

    if util_crit_persistent or lat_crit or err_crit:
        return "Critical", "Critical"

    cpu_warn = cpu_util is not None and math.isfinite(cpu_util) and cpu_util >= config.cpu_warn_util
    mem_warn = mem_util is not None and math.isfinite(mem_util) and mem_util >= config.mem_warn_util
    lat_warn = (
        p95_ms is not None
        and math.isfinite(p95_ms)
        and normal_p95_ms is not None
        and math.isfinite(normal_p95_ms)
        and normal_p95_ms > 0.0
        and p95_ms >= config.lat_warn_mult * normal_p95_ms
    )
    err_warn = error_rate is not None and math.isfinite(error_rate) and error_rate >= config.err_warn_rate
    resource_or_impact_warn = cpu_warn or mem_warn or lat_warn or err_warn

    if resource_or_impact_warn:
        return "Warning", "Warning"
    if sigma >= config.sigma_warn:
        return "Warning", "Info"
    return "Normal", "None"


def sync_live_health(
    db,
    services_list: List[str],
    now_ms: int,
    service_levels: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Derive service statuses and weighted Overview health % (Normal=100, Warning=70, Critical=30)."""
    active_alerts = (
        db.query(AlertModel)
        .filter(AlertModel.source == "live", AlertModel.status == "Active")
        .all()
    )

    svc_sev: Dict[str, str] = {}
    if service_levels:
        for name, lvl in service_levels.items():
            svc_sev[name] = "Healthy" if lvl == "Normal" else lvl
    for a in active_alerts:
        if a.severity not in ("Warning", "Critical"):
            continue  # Info alerts never degrade health
        cur = svc_sev.get(a.service, "Healthy")
        if a.severity == "Critical":
            svc_sev[a.service] = "Critical"
        elif a.severity == "Warning" and cur != "Critical":
            svc_sev[a.service] = "Warning"

    healthy = warning = critical = 0
    total = 0
    db_services = db.query(ServiceModel).all()
    if db_services:
        for svc in db_services:
            total += 1
            eff = svc_sev.get(svc.id, "Healthy")
            svc.status = eff
            if eff == "Healthy":
                svc.fault_type = None
                healthy += 1
            elif eff == "Warning":
                warning += 1
            elif eff == "Critical":
                critical += 1
    else:
        total = len(services_list)
        for name in services_list:
            eff = svc_sev.get(name, "Healthy")
            if eff == "Healthy":
                healthy += 1
            elif eff == "Warning":
                warning += 1
            elif eff == "Critical":
                critical += 1

    health_pct = round((healthy * 100 + warning * 70 + critical * 30) / max(1, total))
    load_badge = "Critical" if critical > 0 else ("Elevated" if warning > 0 else "Normal")
    return {
        "healthPct": health_pct,
        "loadBadge": load_badge,
        "total": total,
        "healthy": healthy,
        "warning": warning,
        "critical": critical,
        "activeAlerts": len(active_alerts),
        "updatedAt": now_ms,
    }


class LiveMonitor:
    """Polls Prometheus, learns normal baseline, scores polls, triggers and auto-resolves alerts."""

    def __init__(
        self,
        config: Optional[CollectorConfig] = None,
        client: Optional[PrometheusClient] = None,
        alert_engine: Optional[AlertEngine] = None,
    ):
        self.config = config or collector_config
        self.client = client or PrometheusClient(
            base_url=self.config.prometheus_url,
            queries_file=self.config.queries_file,
            timeout_s=self.config.request_timeout_s,
            max_retries=self.config.max_retries,
            retry_backoff_s=self.config.retry_backoff_s,
            rate_window=self.config.promql_rate_window,
        )
        self.alert_engine = alert_engine or AlertEngine(
            cooldown_seconds=300,
            incident_window_seconds=120,
        )

        self._task: Optional[asyncio.Task] = None
        self._running: bool = False

        # Connection & baseline state
        self._connected: bool = False
        self._conn_status: str = "idle"
        self._last_error: Optional[str] = None
        self._last_poll_ms: Optional[int] = None
        self._missing_series: int = 0

        self._phase: str = "idle"  # idle | learning | monitoring
        self._warmup_rows: List[Dict[str, float]] = []
        self._detector: Optional[RollingZScoreDetector] = None
        self._feature_cols: List[str] = []
        self._means: Optional[pd.Series] = None
        self._stds: Optional[pd.Series] = None
        self._last_peak_z: float = 0.0

        # Per-service container limits loaded from docker-compose.yml (fallback defaults)
        self._cpu_limits, self._mem_limits = load_service_limits(self.config.compose_file)

        # Learned normal per service + rolling correlation & trend histories
        self._normal_p95_ms: Dict[str, Optional[float]] = {}
        self._normal_cpu_util: Dict[str, Tuple[float, float]] = {}
        self._normal_mem_util: Dict[str, Tuple[float, float]] = {}
        self._corr_history: Dict[str, Deque[Tuple[int, float, float]]] = defaultdict(deque)
        self._util_history: Dict[str, Deque[Tuple[int, Optional[float], Optional[float]]]] = defaultdict(deque)
        self._service_levels: Dict[str, str] = {s: "Normal" for s in self.config.services}
        self._service_live_info: Dict[str, Dict[str, Any]] = {
            s: {"level": "Normal", "sigmaScore": 0.0, "risk": "stable", "cpuCritAt2x": None, "normalP95Ms": None}
            for s in self.config.services
        }

        # Persistence & auto-resolve streaks per service
        self._breach_streak: Dict[str, int] = defaultdict(int)
        self._util_crit_streak: Dict[str, int] = defaultdict(int)
        self._normal_streak: Dict[str, int] = defaultdict(int)

        # Health summary derived from Active live alerts
        self._health_summary: Dict[str, Any] = {
            "healthPct": 100,
            "total": len(self.config.services),
            "healthy": len(self.config.services),
            "warning": 0,
            "critical": 0,
            "activeAlerts": 0,
            "updatedAt": None,
        }

        # Live chart series & fault marker ring buffers
        self._series: Deque[Dict[str, Any]] = deque(maxlen=self.config.series_maxlen)
        self._fault_markers: Deque[Dict[str, Any]] = deque(maxlen=50)
        self._fault_file_offset: int = 0
        self._seen_fault_keys: set[str] = set()

    @property
    def status(self) -> Dict[str, Any]:
        req = self.config.min_warmup_samples
        collected = len(self._warmup_rows)
        pct = 100.0 if self._phase == "monitoring" else min(99.0, round((collected / max(1, req)) * 100.0, 1))
        return {
            "enabled": self.config.enabled,
            "running": self._running,
            "connected": self._connected,
            "connectionStatus": self._conn_status,
            "prometheusUrl": self.config.prometheus_url,
            "lastError": self._last_error,
            "lastPollMs": self._last_poll_ms,
            "missingSeries": self._missing_series,
            "baselinePhase": self._phase,
            "samplesCollected": collected,
            "samplesRequired": req,
            "progressPct": pct,
            "threshold": self.config.zscore_threshold,
            "lastPeakZ": round(min(MAX_ZSCORE_DISPLAY, self._last_peak_z), 2),
            "health": self._health_summary,
        }

    def get_series(self) -> List[Dict[str, Any]]:
        return list(self._series)

    def get_fault_markers(self) -> List[Dict[str, Any]]:
        return list(self._fault_markers)

    def get_service_live_snapshot(self) -> Dict[str, Dict[str, Any]]:
        """Return per-service live grading fields (level, sigmaScore, risk, cpuCritAt2x)."""
        return {k: dict(v) for k, v in self._service_live_info.items()}

    def _split_col(self, col: str) -> tuple[str, str]:
        for svc in sorted(self.config.services, key=len, reverse=True):
            prefix = f"{svc}_"
            if col.startswith(prefix):
                return svc, col[len(prefix):]
        parts = col.split("_", 1)
        return (parts[0], parts[1]) if len(parts) == 2 else ("unknown", col)

    def _init_fault_tail(self) -> None:
        path = self.config.fault_log_path
        if not path.exists():
            self._fault_file_offset = 0
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    self._record_fault_entry(entry, broadcast=False)
                self._fault_file_offset = f.tell()
        except OSError as exc:
            logger.warning("Could not read fault log %s: %s", path, exc)

    async def _poll_fault_log(self) -> None:
        path = self.config.fault_log_path
        if not path.exists():
            return
        try:
            size = path.stat().st_size
            if size < self._fault_file_offset:
                self._fault_file_offset = 0
            if size == self._fault_file_offset:
                return
            with open(path, "r", encoding="utf-8") as f:
                f.seek(self._fault_file_offset)
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    events = self._record_fault_entry(entry, broadcast=True)
                    for ev in events:
                        await broadcaster.broadcast("fault_event", ev)
                self._fault_file_offset = f.tell()
        except OSError as exc:
            logger.warning("Fault log poll failed: %s", exc)

    def _record_fault_entry(self, entry: Dict[str, Any], broadcast: bool) -> List[Dict[str, Any]]:
        emitted: List[Dict[str, Any]] = []
        fault_type = entry.get("fault_type", "unknown")
        target = entry.get("target_service", "unknown")
        desc = entry.get("description", "")

        for kind, field in (("start", "timestamp_start"), ("end", "timestamp_end")):
            ts_str = entry.get(field)
            ts_ms = _iso_to_ms(ts_str)
            if ts_ms is None:
                continue
            key = f"{kind}:{fault_type}:{target}:{ts_str}"
            if key in self._seen_fault_keys:
                continue
            self._seen_fault_keys.add(key)
            ev = {
                "kind": kind,
                "fault_type": fault_type,
                "target_service": target,
                "timestamp": ts_str,
                "t": ts_ms,
                "label": f"{fault_type}:{kind}",
                "description": desc,
            }
            self._fault_markers.append(ev)
            if broadcast:
                emitted.append(ev)
        return emitted

    def _fit_baseline(self) -> None:
        raw_df = pd.DataFrame(self._warmup_rows)
        metric_candidates = [c for c in raw_df.columns if c != "time"]

        # Ignore metrics with std == 0 (or all NaN) in the raw warm-up window
        raw_stds = raw_df[metric_candidates].std(skipna=True)
        valid_cols = [
            c for c in metric_candidates
            if not pd.isna(raw_stds[c]) and float(raw_stds[c]) > 0.0
        ]
        if not valid_cols:
            raise RuntimeError("No variable non-NaN metrics collected during warm-up.")

        keep_df = raw_df[["time"] + valid_cols] if "time" in raw_df.columns else raw_df[valid_cols]
        # Reuse existing cleaner rules (never fill NaN with 0)
        cleaned_df, _ = clean_metrics(keep_df, drop_constant=True, fill_remaining="ffill_bfill")
        metric_cols = [c for c in cleaned_df.columns if c != "time"]
        if not metric_cols:
            raise RuntimeError("All candidate metrics dropped after cleaning.")

        train_df = cleaned_df[metric_cols].dropna(axis=1, how="any")
        metric_cols = list(train_df.columns)
        if not metric_cols:
            raise RuntimeError("No complete non-NaN columns after cleaning.")

        means_map: Dict[str, float] = {}
        stds_map: Dict[str, float] = {}
        final_cols: List[str] = []
        for col in metric_cols:
            m = float(train_df[col].mean())
            s = float(train_df[col].std())
            if not math.isfinite(s) or s <= 0.0:
                continue
            floor = max(self.config.std_floor_pct * abs(m), _abs_std_floor(col))
            means_map[col] = m
            stds_map[col] = max(s, floor)
            final_cols.append(col)

        if not final_cols:
            raise RuntimeError("All columns had zero variance after cleaning.")

        detector = RollingZScoreDetector(threshold=self.config.zscore_threshold, use_max=True)
        detector.fit(train_df[final_cols])
        detector._means = pd.Series(means_map)
        detector._stds = pd.Series(stds_map)

        self._detector = detector
        self._feature_cols = final_cols
        self._means = detector._means
        self._stds = detector._stds

        # Store per-service learned normal p95 and normal range of cpu_util & mem_util
        for svc in self.config.services:
            lat_col = f"{svc}_p95_latency"
            if lat_col in raw_df.columns:
                vals = [float(v) * 1000.0 for v in raw_df[lat_col].dropna().tolist() if math.isfinite(float(v))]
                self._normal_p95_ms[svc] = (sum(vals) / len(vals)) if vals else None
            else:
                self._normal_p95_ms[svc] = None

            for key, store in ((f"{svc}_cpu_util", self._normal_cpu_util), (f"{svc}_mem_util", self._normal_mem_util)):
                if key in means_map and key in stds_map:
                    store[svc] = (means_map[key], stds_map[key])
                elif key in raw_df.columns:
                    vals = [float(v) for v in raw_df[key].dropna().tolist() if math.isfinite(float(v))]
                    if vals:
                        m = sum(vals) / len(vals)
                        var = sum((x - m) ** 2 for x in vals) / max(1, len(vals) - 1) if len(vals) > 1 else 0.0
                        floor = max(self.config.std_floor_pct * abs(m), 0.01)
                        store[svc] = (m, max(math.sqrt(var), floor))

        self._phase = "monitoring"
        logger.info(
            "Live baseline fitted on %d samples across %d features (threshold=%.1f)",
            len(train_df), len(final_cols), self.config.zscore_threshold,
        )

    def _enrich_usage_features(
        self, flat: Dict[str, float], meta: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Tuple[Optional[float], Optional[float], Optional[float], Optional[float]]]:
        """Compute per-service (cpu_util, mem_util, p95_ms, err_rate) and inject cpu_util/mem_util into flat."""
        disp_res = (meta or {}).get("display_resources", {})
        usage: Dict[str, Tuple[Optional[float], Optional[float], Optional[float], Optional[float]]] = {}
        for svc in self.config.services:
            res = disp_res.get(svc, {})
            cpu_rate = flat.get(f"{svc}_cpu_usage_rate", float("nan"))
            if not math.isfinite(cpu_rate):
                cpu_rate = res.get("proc_cpu_rate", float("nan"))
            cpu_limit = res.get("cpu_limit") or self._cpu_limits.get(svc, 1.0)
            cpu_util = (cpu_rate / cpu_limit) if (math.isfinite(cpu_rate) and cpu_limit > 0) else None

            mem_bytes = flat.get(f"{svc}_memory_usage_bytes", float("nan"))
            if not math.isfinite(mem_bytes):
                mem_bytes = res.get("proc_mem_bytes", float("nan"))
            mem_limit = res.get("mem_limit") or self._mem_limits.get(svc)
            if math.isfinite(mem_bytes) and mem_limit and mem_limit > 0:
                mem_util = mem_bytes / mem_limit
            else:
                mem_pct = flat.get(f"{svc}_memory_usage_percent", float("nan"))
                mem_util = (mem_pct / 100.0) if math.isfinite(mem_pct) else None

            p95_s = flat.get(f"{svc}_p95_latency", float("nan"))
            p95_ms = (p95_s * 1000.0) if math.isfinite(p95_s) else None
            err = flat.get(f"{svc}_error_rate", float("nan"))
            err_rate = float(err) if math.isfinite(err) else None

            flat[f"{svc}_cpu_util"] = cpu_util if cpu_util is not None else float("nan")
            flat[f"{svc}_mem_util"] = mem_util if mem_util is not None else float("nan")
            usage[svc] = (cpu_util, mem_util, p95_ms, err_rate)
        return usage

    def _record_rolling_windows(
        self,
        now_ms: int,
        usage: Dict[str, Tuple[Optional[float], Optional[float], Optional[float], Optional[float]]],
    ) -> None:
        """Maintain 3-min utilization trend window and 15-min (cpu_util, p95) window per service."""
        trend_cutoff = now_ms - int(self.config.trend_window_s * 1000)
        corr_cutoff = now_ms - int(self.config.corr_window_s * 1000)
        for svc, (cpu_util, mem_util, p95_ms, _) in usage.items():
            uh = self._util_history[svc]
            if cpu_util is not None or mem_util is not None or p95_ms is not None:
                uh.append((now_ms, cpu_util, mem_util, p95_ms))
            while uh and uh[0][0] < trend_cutoff:
                uh.popleft()

            ch = self._corr_history[svc]
            if cpu_util is not None and p95_ms is not None:
                ch.append((now_ms, cpu_util, p95_ms))
            while ch and ch[0][0] < corr_cutoff:
                ch.popleft()

    def _update_services_and_series(
        self,
        flat: Dict[str, float],
        now_ms: int,
        db,
        usage: Optional[Dict[str, Tuple[Optional[float], Optional[float], Optional[float], Optional[float]]]] = None,
    ) -> None:
        cpu_vals, mem_vals, lat_vals, err_vals = [], [], [], []
        usage = usage or {}

        for svc_name in self.config.services:
            cpu_util, mem_util, lat_ms, err_val = usage.get(svc_name, (None, None, None, None))
            req_rate = flat.get(f"{svc_name}_request_rate", float("nan"))
            rx = flat.get(f"{svc_name}_network_receive_rate", float("nan"))
            tx = flat.get(f"{svc_name}_network_transmit_rate", float("nan"))

            cpu_pct = (cpu_util * 100.0) if cpu_util is not None else None
            mem_pct = (mem_util * 100.0) if mem_util is not None else None
            err_pct = (err_val * 100.0) if err_val is not None else None
            rps_val = req_rate if math.isfinite(req_rate) else None

            if cpu_pct is not None:
                cpu_vals.append(cpu_pct)
            if mem_pct is not None:
                mem_vals.append(mem_pct)
            if lat_ms is not None:
                lat_vals.append(lat_ms)
            if err_pct is not None:
                err_vals.append(err_pct)

            svc = db.query(ServiceModel).filter(ServiceModel.id == svc_name).first()
            if svc:
                if cpu_pct is not None:
                    svc.cpu = round(cpu_pct, 2)
                if mem_pct is not None:
                    svc.memory = round(mem_pct, 2)
                svc.latency = round(lat_ms, 2) if lat_ms is not None else 0.0
                svc.error_rate = round(err_pct, 2) if err_pct is not None else 0.0
                svc.request_rate = round(rps_val, 2) if rps_val is not None else 0.0
                if math.isfinite(rx):
                    svc.rx_bytes = round(rx, 2)
                if math.isfinite(tx):
                    svc.tx_bytes = round(tx, 2)
                svc.updated_at = now_ms

        self._series.append({
            "t": now_ms,
            "cpu": round(sum(cpu_vals) / len(cpu_vals), 2) if cpu_vals else None,
            "memory": round(sum(mem_vals) / len(mem_vals), 2) if mem_vals else None,
            "latency": round(sum(lat_vals) / len(lat_vals), 2) if lat_vals else None,
            "errorRate": round(sum(err_vals) / len(err_vals), 2) if err_vals else None,
        })

    def _resolve_service_alerts(self, db, svc: str, now_ms: int) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Mark active live alerts on `svc` as Resolved and close incidents if all alerts resolved."""
        active = (
            db.query(AlertModel)
            .filter(
                AlertModel.service == svc,
                AlertModel.source == "live",
                AlertModel.status == "Active",
            )
            .all()
        )
        if not active:
            return [], []

        resolved_alerts: List[Dict[str, Any]] = []
        inc_ids = set()
        for a in active:
            a.status = "Resolved"
            a.resolved_at = now_ms
            resolved_alerts.append(a.to_dict())
            if a.incident_id:
                inc_ids.add(a.incident_id)

        # Close open live anomalies for this service
        open_anoms = (
            db.query(AnomalyModel)
            .filter(
                AnomalyModel.service == svc,
                AnomalyModel.source == "live",
                AnomalyModel.status == "Open",
            )
            .all()
        )
        for an in open_anoms:
            an.status = "Closed"

        db.flush()

        closed_incidents: List[Dict[str, Any]] = []
        for inc_id in inc_ids:
            remaining = (
                db.query(AlertModel)
                .filter(AlertModel.incident_id == inc_id, AlertModel.status != "Resolved")
                .count()
            )
            if remaining == 0:
                inc = db.query(IncidentModel).filter(IncidentModel.id == inc_id).first()
                if inc and inc.status != "Resolved":
                    inc.status = "Resolved"
                    inc.ongoing = False
                    inc.end = now_ms
                    closed_incidents.append(inc.to_dict())

        return resolved_alerts, closed_incidents

    async def process_poll(self, flat: Dict[str, float], meta: Dict[str, Any], now_ms: Optional[int] = None) -> Dict[str, Any]:
        """Process one poll snapshot through warm-up or persistent scoring + auto-resolve."""
        now_ms = now_ms or int(time.time() * 1000)
        self._last_poll_ms = now_ms
        self._missing_series = int(meta.get("missing_or_nan", 0))
        self._connected = True
        self._conn_status = "connected"
        self._last_error = None

        usage = self._enrich_usage_features(flat, meta)
        self._record_rolling_windows(now_ms, usage)
        row = {"time": now_ms / 1000.0, **flat}
        triggered_alert = False
        resolved_events: List[Dict[str, Any]] = []
        closed_incidents: List[Dict[str, Any]] = []
        created_events: List[tuple[str, Dict[str, Any]]] = []
        overall_peak_z = 0.0

        db = SessionLocal()
        try:
            self._update_services_and_series(flat, now_ms, db, usage=usage)

            if self._phase in ("idle", "learning"):
                self._phase = "learning"
                self._warmup_rows.append(row)
                if len(self._warmup_rows) >= self.config.min_warmup_samples:
                    self._fit_baseline()
                self._health_summary = sync_live_health(
                    db, self.config.services, now_ms, service_levels=self._service_levels
                )
                db.commit()
            else:
                # Group finite fitted features by service; NaN metrics are skipped (never 0, never scored)
                svc_cols: Dict[str, Dict[str, float]] = defaultdict(dict)
                for col in self._feature_cols:
                    val = flat.get(col, float("nan"))
                    if val is None or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
                        continue
                    svc, _ = self._split_col(col)
                    svc_cols[svc][col] = float(val)

                for svc_idx, svc in enumerate(self.config.services):
                    finite_map = svc_cols.get(svc)
                    cpu_util, mem_util, p95_ms, err_rate = usage.get(svc, (None, None, None, None))
                    normal_p95_ms = self._normal_p95_ms.get(svc)

                    svc_peak_z = 0.0
                    sample_df = None
                    if finite_map:
                        sample_df = pd.DataFrame([finite_map])
                        svc_peak_z = min(MAX_ZSCORE_DISPLAY, float(self._detector.score(sample_df)[0]))
                        if svc_peak_z > overall_peak_z:
                            overall_peak_z = svc_peak_z

                    over_crit_util = (
                        (cpu_util is not None and cpu_util > self.config.cpu_crit_util)
                        or (mem_util is not None and mem_util > self.config.mem_crit_util)
                    )
                    self._util_crit_streak[svc] = (self._util_crit_streak[svc] + 1) if over_crit_util else 0
                    util_crit_persistent = self._util_crit_streak[svc] >= self.config.persist_polls

                    level, alert_sev = grade_service(
                        cpu_util=cpu_util,
                        mem_util=mem_util,
                        p95_ms=p95_ms,
                        normal_p95_ms=normal_p95_ms,
                        error_rate=err_rate,
                        sigma=svc_peak_z,
                        util_crit_persistent=util_crit_persistent,
                        config=self.config,
                    )
                    risk_str = predict_util_risk(
                        list(self._util_history[svc]),
                        crit_util=self.config.cpu_crit_util,
                        normal_p95_ms=normal_p95_ms,
                        lat_crit_mult=self.config.lat_crit_mult,
                        lat_crit_floor_ms=self.config.lat_crit_floor_ms,
                    )
                    cpu_at_2x = estimate_cpu_at_2x_p95(
                        list(self._corr_history[svc]),
                        normal_p95_ms,
                    )

                    self._service_levels[svc] = level
                    self._service_live_info[svc] = {
                        "level": level,
                        "sigmaScore": round(svc_peak_z, 2),
                        "risk": risk_str,
                        "cpuCritAt2x": cpu_at_2x,
                        "normalP95Ms": round(normal_p95_ms, 2) if normal_p95_ms is not None else None,
                    }

                    should_alert = (
                        alert_sev in ("Critical", "Warning")
                        or (alert_sev == "Info" and svc_peak_z >= self.config.zscore_threshold)
                    )
                    if should_alert:
                        self._breach_streak[svc] += 1
                        self._normal_streak[svc] = 0

                        if self._breach_streak[svc] >= self.config.persist_polls:
                            if sample_df is not None and finite_map:
                                z_series = ((sample_df.iloc[0] - self._means[list(finite_map.keys())]) / self._stds[list(finite_map.keys())]).abs()
                                top_col = str(z_series.idxmax())
                                obs_val = float(finite_map[top_col])
                                base_val = float(self._means[top_col])
                            elif cpu_util is not None and cpu_util >= self.config.cpu_warn_util:
                                top_col, obs_val, base_val = f"{svc}_cpu_util", cpu_util, self.config.cpu_warn_util
                            elif mem_util is not None and mem_util >= self.config.mem_warn_util:
                                top_col, obs_val, base_val = f"{svc}_mem_util", mem_util, self.config.mem_warn_util
                            elif p95_ms is not None:
                                top_col, obs_val, base_val = f"{svc}_p95_latency", p95_ms / 1000.0, (normal_p95_ms or 0.0) / 1000.0
                            else:
                                top_col, obs_val, base_val = f"{svc}_error_rate", err_rate or 0.0, self.config.err_warn_rate

                            svc_lat_ms = p95_ms if p95_ms is not None else 0.0
                            svc_err = err_rate if err_rate is not None else 0.0

                            existing_active = (
                                db.query(AlertModel)
                                .filter(
                                    AlertModel.service == svc,
                                    AlertModel.source == "live",
                                    AlertModel.status == "Active",
                                )
                                .order_by(AlertModel.timestamp.desc())
                                .first()
                            )
                            prev_sev = existing_active.severity if existing_active else None
                            alert_metric = existing_active.metric if existing_active else top_col
                            anom, alert, inc, is_new = self.alert_engine.process_anomaly_event(
                                db=db,
                                service=svc,
                                metric=alert_metric,
                                observed=obs_val,
                                baseline=base_val,
                                score=round(svc_peak_z, 3),
                                timestamp_ms=now_ms + svc_idx,
                                error_rate=svc_err,
                                latency=svc_lat_ms,
                                severity_override=alert_sev,
                                source="live",
                            )
                            triggered_alert = True
                            created_events.append(("anomaly", anom.to_dict()))
                            if is_new or (prev_sev is not None and prev_sev != alert.severity):
                                created_events.append(("alert", alert.to_dict()))
                                created_events.append(("incident", inc.to_dict()))
                    else:
                        self._breach_streak[svc] = 0
                        self._normal_streak[svc] += 1

                        if self._normal_streak[svc] >= self.config.resolve_polls:
                            res_alerts, cl_incs = self._resolve_service_alerts(db, svc, now_ms)
                            resolved_events.extend(res_alerts)
                            closed_incidents.extend(cl_incs)

                self._last_peak_z = overall_peak_z
                self._health_summary = sync_live_health(
                    db, self.config.services, now_ms, service_levels=self._service_levels
                )
                db.commit()
        finally:
            db.close()

        for evt_type, payload in created_events:
            await broadcaster.broadcast(evt_type, payload)
        for al in resolved_events:
            await broadcaster.broadcast("alert_resolved", al)
        for inc in closed_incidents:
            await broadcaster.broadcast("incident", inc)
        if created_events or resolved_events:
            await broadcaster.broadcast("health_update", self._health_summary)

        await broadcaster.broadcast("collector_status", self.status)
        await broadcaster.broadcast("baseline_status", self.status)
        return {
            "t": now_ms,
            "phase": self._phase,
            "peak_z": round(min(MAX_ZSCORE_DISPLAY, self._last_peak_z), 3),
            "alert_triggered": triggered_alert,
            "resolved_count": len(resolved_events),
            "health_pct": self._health_summary["healthPct"],
        }

    async def _run_loop(self) -> None:
        self._phase = "learning"
        self._conn_status = "retrying"
        self._init_fault_tail()
        await broadcaster.broadcast("collector_status", self.status)
        await broadcaster.broadcast("baseline_status", self.status)

        while self._running:
            loop_t0 = time.monotonic()
            try:
                from backend.app.replay import replay_manager
                if replay_manager.status.get("running"):
                    await asyncio.sleep(self.config.poll_interval_s)
                    continue

                await self._poll_fault_log()
                flat, meta = await self.client.poll_services(self.config.services)
                await self.process_poll(flat, meta)
            except asyncio.CancelledError:
                break
            except PrometheusUnavailableError as exc:
                self._connected = False
                self._conn_status = "retrying"
                self._last_error = str(exc)
                logger.warning("Prometheus unavailable: %s", exc)
                await broadcaster.broadcast("collector_status", self.status)
            except Exception as exc:
                self._connected = False
                self._conn_status = "error"
                self._last_error = str(exc)
                logger.error("LiveMonitor error: %s", exc, exc_info=True)
                await broadcaster.broadcast("collector_status", self.status)

            elapsed = time.monotonic() - loop_t0
            await asyncio.sleep(max(0.5, self.config.poll_interval_s - elapsed))

    def start(self) -> None:
        if self._running or not self.config.enabled:
            return
        self._running = True
        self._task = asyncio.create_task(self._run_loop())
        logger.info("LiveMonitor started (prometheus=%s, interval=%.1fs)", self.config.prometheus_url, self.config.poll_interval_s)

    async def stop(self) -> None:
        self._running = False
        self._conn_status = "stopped"
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("LiveMonitor stopped.")


live_monitor = LiveMonitor()

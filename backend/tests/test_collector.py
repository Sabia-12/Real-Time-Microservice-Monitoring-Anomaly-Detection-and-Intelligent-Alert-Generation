"""Unit tests for Stage 1 live collector, z-score safeguards, auto-resolve, and health."""

import asyncio
import math
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.app.db.models import AlertModel, Base, IncidentModel, ServiceModel
from backend.collector.config import CollectorConfig
from backend.collector.live_monitor import LiveMonitor
from backend.collector.prometheus_client import PrometheusClient, PrometheusUnavailableError


QUERIES_YAML = Path(__file__).resolve().parents[1] / "collector" / "promql_queries.yaml"


def _make_memory_session_factory():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = Session()
    for s in ("frontend", "cartservice"):
        db.add(ServiceModel(id=s, name=s, description=s, status="Healthy"))
    db.commit()
    db.close()
    return Session


def test_prometheus_normal_missing_nan_and_down():
    def ok_handler(request: httpx.Request) -> httpx.Response:
        q = request.url.params.get("query", "")
        if q == "up":
            return httpx.Response(200, json={"status": "success", "data": {"result": [{"value": [1, "1"]}]}})
        if "http_requests_total" in q and "5.." not in q:
            return httpx.Response(200, json={"status": "success", "data": {"result": [{"value": [1, "2.5"]}]}})
        if "histogram_quantile" in q:
            return httpx.Response(200, json={"status": "success", "data": {"result": [{"value": [1, "NaN"]}]}})
        return httpx.Response(200, json={"status": "success", "data": {"result": []}})

    client = PrometheusClient("http://localhost:9090", QUERIES_YAML, transport=httpx.MockTransport(ok_handler))
    flat, _ = asyncio.run(client.poll_services(["frontend"]))
    assert flat["frontend_request_rate"] == pytest.approx(2.5)
    assert math.isnan(flat["frontend_p95_latency"])
    assert flat["frontend_error_rate"] == pytest.approx(0.0)

    def down_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    down_client = PrometheusClient(
        "http://localhost:9090", QUERIES_YAML, max_retries=2, retry_backoff_s=0.01,
        transport=httpx.MockTransport(down_handler),
    )
    with pytest.raises(PrometheusUnavailableError):
        asyncio.run(down_client.poll_services(["frontend"]))


def test_zero_std_ignored_and_nan_skipped(monkeypatch):
    Session = _make_memory_session_factory()
    monkeypatch.setattr("backend.collector.live_monitor.SessionLocal", Session)

    cfg = CollectorConfig(
        warmup_seconds=15, poll_interval_s=5, zscore_threshold=7.0,
        persist_polls=3, resolve_polls=3, services=["frontend"], queries_file=QUERIES_YAML,
    )
    monitor = LiveMonitor(config=cfg)

    # Warm-up: request_rate varies; error_rate is constant 0.0 (std == 0)
    for i, rps in enumerate([2.0, 2.2, 2.4]):
        res = asyncio.run(monitor.process_poll(
            {"frontend_request_rate": rps, "frontend_error_rate": 0.0},
            {"missing_or_nan": 0}, now_ms=1000 + i * 5000,
        ))
    assert res["phase"] == "monitoring"
    assert "frontend_error_rate" not in monitor._feature_cols
    assert "frontend_request_rate" in monitor._feature_cols

    # NaN metric during monitoring must be skipped (never treated as 0, never scored)
    nan_res = asyncio.run(monitor.process_poll(
        {"frontend_request_rate": float("nan")}, {"missing_or_nan": 1}, now_ms=20000,
    ))
    assert nan_res["peak_z"] == 0.0
    assert nan_res["alert_triggered"] is False


def test_persist_3_polls_autoresolve_and_health_recovery(monkeypatch):
    Session = _make_memory_session_factory()
    monkeypatch.setattr("backend.collector.live_monitor.SessionLocal", Session)

    cfg = CollectorConfig(
        warmup_seconds=15, poll_interval_s=5, zscore_threshold=7.0,
        persist_polls=3, resolve_polls=3, services=["frontend", "cartservice"], queries_file=QUERIES_YAML,
    )
    monitor = LiveMonitor(config=cfg)

    # Warm-up (3 polls)
    for i, (f_lat, c_lat) in enumerate([(0.04, 0.02), (0.05, 0.03), (0.06, 0.04)]):
        asyncio.run(monitor.process_poll(
            {"frontend_p95_latency": f_lat, "cartservice_p95_latency": c_lat},
            {"missing_or_nan": 0}, now_ms=1000 + i * 5000,
        ))

    # 2 breach polls (z = 8.0, in [7, 10)) -> NO alert yet (requires PERSIST_POLLS=3)
    for i in range(2):
        r = asyncio.run(monitor.process_poll(
            {"frontend_p95_latency": 0.13, "cartservice_p95_latency": 0.03},
            {"missing_or_nan": 0}, now_ms=20000 + i * 5000,
        ))
        assert r["alert_triggered"] is False
        assert r["health_pct"] == 85

    # 3rd consecutive breach poll (z = 8.0, lat = 130ms >= 2x normal 50ms) -> Warning alert, health 85%
    r3 = asyncio.run(monitor.process_poll(
        {"frontend_p95_latency": 0.13, "cartservice_p95_latency": 0.03},
        {"missing_or_nan": 0}, now_ms=30000,
    ))
    assert r3["alert_triggered"] is True
    assert r3["health_pct"] == 85

    db = Session()
    alerts = db.query(AlertModel).all()
    assert len(alerts) == 1
    assert alerts[0].status == "Active"
    assert alerts[0].severity == "Warning"
    assert alerts[0].source == "live"
    assert alerts[0].anomaly_score <= 100.0
    db.close()

    # Escalate: 3 polls with p95 >= 1000ms (and z capped at 100) -> upgrades to Critical, health 65%
    for i in range(3):
        rc = asyncio.run(monitor.process_poll(
            {"frontend_p95_latency": 2.5, "cartservice_p95_latency": 0.03},
            {"missing_or_nan": 0}, now_ms=32000 + i * 1000,
        ))
    assert rc["peak_z"] == 100.0
    assert rc["health_pct"] == 65

    # 2 normal polls -> still Active; 3rd normal poll -> auto-resolved, incident closed, health 100%
    for i in range(2):
        rn = asyncio.run(monitor.process_poll(
            {"frontend_p95_latency": 0.05, "cartservice_p95_latency": 0.03},
            {"missing_or_nan": 0}, now_ms=35000 + i * 5000,
        ))
        assert rn["resolved_count"] == 0

    rn3 = asyncio.run(monitor.process_poll(
        {"frontend_p95_latency": 0.05, "cartservice_p95_latency": 0.03},
        {"missing_or_nan": 0}, now_ms=45000,
    ))
    assert rn3["resolved_count"] == 1
    assert rn3["health_pct"] == 100

    db = Session()
    al = db.query(AlertModel).first()
    inc = db.query(IncidentModel).first()
    assert al.status == "Resolved"
    assert al.resolved_at == 45000
    assert inc.status == "Resolved"
    assert inc.ongoing is False
    db.close()



def test_grade_service_level_rules():
    from backend.collector.live_monitor import grade_service

    cfg = CollectorConfig()
    # Comfortable usage + healthy latency + high sigma -> NEVER Critical; Info alert
    lvl, sev = grade_service(
        cpu_util=0.20, mem_util=0.30, p95_ms=50.0, normal_p95_ms=45.0,
        error_rate=0.0, sigma=25.0, util_crit_persistent=False, config=cfg,
    )
    assert lvl == "Warning"
    assert sev == "Info"
    assert lvl != "Critical"

    # Normal when all metrics comfortable and sigma < 6
    lvl, sev = grade_service(
        cpu_util=0.20, mem_util=0.30, p95_ms=50.0, normal_p95_ms=45.0,
        error_rate=0.0, sigma=2.0, util_crit_persistent=False, config=cfg,
    )
    assert (lvl, sev) == ("Normal", "None")

    # Warning on cpu_util 0.60-0.85, p95 >= 2x normal, or errors 1-5%
    assert grade_service(0.70, 0.20, 40.0, 40.0, 0.0, 1.0, False, cfg) == ("Warning", "Warning")
    assert grade_service(0.20, 0.20, 90.0, 40.0, 0.0, 1.0, False, cfg) == ("Warning", "Warning")
    assert grade_service(0.20, 0.20, 40.0, 40.0, 0.02, 1.0, False, cfg) == ("Warning", "Warning")

    # Critical on persistent >0.85 util, p95 >= max(3x normal, 1000ms), or errors >= 5%
    assert grade_service(0.90, 0.20, 40.0, 40.0, 0.0, 1.0, True, cfg) == ("Critical", "Critical")
    assert grade_service(0.20, 0.20, 1000.0, 40.0, 0.0, 1.0, False, cfg) == ("Critical", "Critical")
    assert grade_service(0.20, 0.20, 40.0, 40.0, 0.05, 1.0, False, cfg) == ("Critical", "Critical")


def test_predict_util_risk():
    from backend.collector.live_monitor import predict_util_risk

    # Rising 0.10/min from 0.25 -> reaches 0.85 in 4 min (< 10)
    rising = [(0, 0.25, 0.20, 40.0), (60000, 0.35, 0.20, 40.0), (120000, 0.45, 0.20, 40.0)]
    assert predict_util_risk(rising, crit_util=0.85) == "risk: Critical in ~4 min"

    # Rising p95 towards 1000ms (200 -> 400 -> 600ms => +200ms/min => ~2 min to 1000ms)
    rising_lat = [(0, 0.10, 0.20, 200.0), (60000, 0.10, 0.20, 400.0), (120000, 0.10, 0.20, 600.0)]
    assert predict_util_risk(rising_lat, crit_util=0.85, normal_p95_ms=50.0) == "risk: Critical in ~2 min"

    # Flat trend -> stable
    flat = [(0, 0.25, 0.20, 40.0), (60000, 0.25, 0.20, 40.0), (120000, 0.25, 0.20, 40.0)]
    assert predict_util_risk(flat, crit_util=0.85) == "stable"


def test_dedup_ignores_resolved_alert():
    from backend.alerts.engine import AlertEngine

    Session = _make_memory_session_factory()
    db = Session()
    try:
        eng = AlertEngine(cooldown_seconds=300)
        _, al1, _, new1 = eng.process_anomaly_event(
            db, "frontend", "frontend_cpu_util", 0.90, 0.20, 8.0,
            timestamp_ms=10000, severity_override="Critical", source="live",
        )
        assert new1 is True
        al1.status = "Resolved"
        al1.resolved_at = 20000
        db.commit()

        _, al2, _, new2 = eng.process_anomaly_event(
            db, "frontend", "frontend_cpu_util", 0.90, 0.20, 8.0,
            timestamp_ms=25000, severity_override="Critical", source="live",
        )
        assert new2 is True
        assert al2.id != al1.id
        assert al1.status == "Resolved"
    finally:
        db.close()


def test_health_recovery_weights(tmp_path, monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from backend.app.db.session import Base
    from backend.collector import live_monitor as lm_mod
    from backend.collector.live_monitor import sync_live_health

    eng = create_engine(f"sqlite:///{tmp_path / 'health.db'}")
    Base.metadata.create_all(bind=eng)
    Session = sessionmaker(bind=eng)
    monkeypatch.setattr(lm_mod, "SessionLocal", Session)

    db = Session()
    try:
        h = sync_live_health(db, ["a", "b", "c"], 1000, service_levels={"a": "Normal", "b": "Warning", "c": "Critical"})
        assert h["healthPct"] == round((100 + 70 + 30) / 3)
        h_rec = sync_live_health(db, ["a", "b", "c"], 2000, service_levels={"a": "Normal", "b": "Normal", "c": "Normal"})
        assert h_rec["healthPct"] == 100
    finally:
        db.close()

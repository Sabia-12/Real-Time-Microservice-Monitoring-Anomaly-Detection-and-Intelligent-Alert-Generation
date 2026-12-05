# Real-Time Microservice Monitoring, Anomaly Detection and Intelligent Alert Generation

Real-time microservice monitoring, statistical anomaly detection, and alert generation for an online shop.
It pairs a live Prometheus telemetry collector and resource-based severity engine with a FastAPI + React dashboard.
It also supports historical fault-case replay from the 90-case RE2-OB (RCAEval) benchmark dataset.

## Project Status

| Phase | Scope | Status |
|---|---|---|
| Phase 1 | Dataset analysis & metric schema (`data-analysis/`) | Done |
| Phase 2 | React frontend & API contract (`src/`, `docs/api_contract.md`) | Done |
| Phase 3 | Preprocessing & detectors (`backend/preprocessing/`, `backend/detection/`) | Done |
| Phase 4 | Backend, alert engine & replay (`backend/app/`, `backend/alerts/`) | Done |
| Phase 5 | Live NovaMart integration & resource-based severity (`backend/collector/`) | Done |
| Phase 6 | Cloud deployment, full system testing & final report | Planned |

## Architecture

```mermaid
flowchart LR
    L["Locust Load"] --> S["NovaMart Services"]
    S --> M["Prometheus / cAdvisor / node-exporter"]
    M --> C["Collector (live_monitor.py)"]
    C --> D["Z-Score Detector (7.0)"]
    D --> G["Severity & Trend Grader"]
    G --> A["Alert Engine (dedup, grouping)"]
    A --> DB["SQLite DB"]
    DB --> API["FastAPI (REST + SSE)"]
    API --> UI["React Dashboard"]
```

Historical replay path: `data/raw/` RE2-OB parquet rows stream through `backend/app/replay.py` into the same detector, alert engine, DB, and SSE/REST dashboard.

## How Severity Works

Each service is graded independently over a recent sliding window (`PROMQL_RATE_WINDOW=1m`) using its own CPU % and memory % of container limit, p95 latency vs. its learned warm-up normal, and HTTP 5xx error rate (no user-count or request-rate severity rules):

| Level | Condition (highest signal wins) | Health Weight |
|---|---|---|
| **Normal** | `cpu_util < 0.60`, `mem_util < 0.60`, `p95 < 2x normal`, `errors < 1%`, `sigma < 6` | 100 |
| **Warning** | `cpu_util` or `mem_util` in `0.60–0.85`, `p95 >= 2x normal`, `errors` `1–5%`, or `sigma >= 6` | 70 |
| **Critical** | `cpu_util` or `mem_util > 0.85` for `PERSIST_POLLS`, `p95 >= max(3x normal, 1000 ms)`, or `errors >= 5%` | 30 |

Sigma (`ZSCORE_THRESHOLD=7.0`) never sets **Critical** alone; high sigma with healthy usage and latency raises at most an `Info` alert or `Warning` badge. Alerts auto-resolve after `RESOLVE_POLLS` normal polls so Overview health recovers automatically.

## Project Structure

```text
├── backend/
│   ├── alerts/          # Deduplication, severity, enrichment, incident grouping
│   ├── app/             # FastAPI REST + SSE API, SQLAlchemy SQLite models, replay
│   ├── collector/       # Prometheus client, PromQL config, live monitor & grader
│   ├── detection/       # Rolling Z-Score, Isolation Forest, One-Class SVM, LOF
│   ├── preprocessing/   # RE2-OB loader, cleaner, feature extractor, splitters
│   └── tests/           # Unit & integration tests (pytest)
├── src/                 # React + Vite dashboard (Overview, Services, Alerts, Anomalies)
├── data-analysis/       # Phase 1 & Phase 3 evaluation outputs
├── data/raw/            # RE2-OB parquet dataset (ignored by git, ~880 MB)
└── docs/                # API contract, Phase 3 report, live runbook
```

## Getting Started

1. **Python 3.12 venv & dependencies:**
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -r backend/requirements.txt
   npm install
   ```
2. **Download RE2-OB dataset (optional, for historical replay; not in git):**
   ```powershell
   python -c "from backend.preprocessing.loader import download_re2ob_dataset; download_re2ob_dataset()"
   ```
3. **Start order:** Start NovaMart (`D:\MajorProject\shop-app`: `docker compose up -d`), then backend + live collector, then dashboard:
   ```powershell
   .\.venv\Scripts\uvicorn.exe backend.app.main:app --port 8000
   $env:VITE_API_BASE_URL="http://localhost:8000"; npm run dev
   ```
4. **Tests & clearing alerts:**
   ```powershell
   .\.venv\Scripts\pytest.exe backend/tests/test_collector.py -v
   .\.venv\Scripts\python.exe clear_alerts.py
   ```

### Environment Variables (Defaults)

| Variable | Default | Purpose |
|---|---|---|
| `WARMUP_SECONDS` / `POLL_INTERVAL_S` | `300` / `5` | Warm-up baseline window & scrape poll interval |
| `ZSCORE_THRESHOLD` / `STD_FLOOR_PCT` | `7.0` / `0.10` | Deviation threshold & minimum std floor |
| `PERSIST_POLLS` / `RESOLVE_POLLS` | `3` / `3` | Consecutive breach/normal polls to alert/resolve |
| `PROMQL_RATE_WINDOW` | `1m` | Sliding rate window for counters & histograms |
| `CPU_WARN_UTIL` / `CPU_CRIT_UTIL` | `0.60` / `0.85` | Per-service CPU utilization thresholds |
| `MEM_WARN_UTIL` / `MEM_CRIT_UTIL` | `0.60` / `0.85` | Per-service memory utilization thresholds |
| `ERR_WARN_RATE` / `ERR_CRIT_RATE` | `0.01` / `0.05` | HTTP 5xx error rate thresholds (1% / 5%) |
| `SIGMA_WARN` / `LAT_WARN_MULT` / `LAT_CRIT_MULT` / `LAT_CRIT_FLOOR_MS` | `6.0` / `2.0` / `3.0` / `1000` | Sigma warning & latency multipliers/floor |

## Results & Limitations

- **Detector evaluation** (`docs/reports/phase3_detector_evaluation.md`, 24 held-out RE2-OB cases): `ZScore-max-7.0` achieved **76.1% precision**, **46.6% recall**, **0.512 F1**, **3.8% FPR**, and **26.2 s** mean detection delay.
- **Fault visibility on Docker Desktop:** `packet_loss`, `disk`, and `socket` faults can be injected in NovaMart, but their effects are not visible in container metrics on Docker Desktop.
- **Notifications:** Email, Slack, and push notification channels are **Not implemented**; the web dashboard is the only alert channel.
- **Deployment:** **Docker and Docker Compose only** (no Kubernetes, `kind`, `minikube`, or GKE). The RE2-OB dataset was collected on Kubernetes by its authors, so live Docker metrics differ in names and scale.

# Live Monitoring Runbook
1. NovaMart & compose limits: `cd D:\MajorProject\shop-app && docker compose up -d` (`SHOP_APP_COMPOSE_FILE=D:\MajorProject\shop-app\docker-compose.yml`).
2. Core collector env vars: `POLL_INTERVAL_S=5`, `WARMUP_SECONDS=300`, `ZSCORE_THRESHOLD=7.0`, `STD_FLOOR_PCT=0.10`, `PERSIST_POLLS=3`, `RESOLVE_POLLS=3`.
3. Grading env vars: `CPU_WARN_UTIL=0.60`, `CPU_CRIT_UTIL=0.85`, `MEM_WARN_UTIL=0.60`, `MEM_CRIT_UTIL=0.85`, `ERR_WARN_RATE=0.01`, `ERR_CRIT_RATE=0.05`.
4. Latency & trend env vars: `SIGMA_WARN=6.0`, `LAT_WARN_MULT=2.0`, `LAT_CRIT_MULT=3.0`, `LAT_CRIT_FLOOR_MS=1000`, `TREND_WINDOW_S=180`, `CORR_WINDOW_S=900`.
5. Run backend & UI: `.\.venv\Scripts\uvicorn.exe backend.app.main:app --port 8000` and `$env:VITE_API_BASE_URL="http://localhost:8000"; npm run dev`.
6. Tests: `.\.venv\Scripts\pytest backend/tests/test_collector.py -v` and `npm run build`.

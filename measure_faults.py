"""Measure fault detection rate, delay, alerts raised, and normal-window false alarms."""

import argparse
import csv
import subprocess
import sys
import time
from pathlib import Path
from typing import List, Dict, Any

import httpx


def fetch_alerts(api_url: str) -> List[Dict[str, Any]]:
    r = httpx.get(f"{api_url.rstrip('/')}/api/alerts", timeout=5.0)
    r.raise_for_status()
    return r.json()


def fetch_status(api_url: str) -> Dict[str, Any]:
    r = httpx.get(f"{api_url.rstrip('/')}/api/events/status", timeout=5.0)
    r.raise_for_status()
    return r.json()


def wait_for_monitoring(api_url: str, timeout_s: float = 600.0) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        st = fetch_status(api_url)
        if st.get("baselinePhase") == "monitoring":
            return
        print(f"Waiting for baseline warm-up: {st.get('samplesCollected')}/{st.get('samplesRequired')}...")
        time.sleep(5.0)
    raise TimeoutError("Collector did not reach monitoring phase within timeout.")


def main() -> None:
    p = argparse.ArgumentParser(description="Run fault N times and log detection metrics to CSV.")
    p.add_argument("--fault-script", required=True, help="Path to fault script in shop-app/faults/")
    p.add_argument("--runs", type=int, default=3, help="Number of fault runs")
    p.add_argument("--normal-window", type=int, default=60, help="Normal period seconds to count false alarms")
    p.add_argument("--detect-grace", type=int, default=45, help="Extra seconds after fault ends to watch for alerts")
    p.add_argument("--cooldown", type=int, default=30, help="Cooldown seconds between runs")
    p.add_argument("--api-url", default="http://localhost:8000", help="MSM backend base URL")
    p.add_argument("--python-exe", default=sys.executable, help="Python executable to invoke fault script")
    p.add_argument("--out", default="fault_measurement.csv", help="Output CSV path")
    p.add_argument("fault_args", nargs=argparse.REMAINDER, help="Extra args passed to fault script after --")
    args = p.parse_args()

    extra = [a for a in args.fault_args if a != "--"]
    wait_for_monitoring(args.api_url)

    # Normal period false-alarm count
    print(f"Measuring false alarms over {args.normal_window}s normal window...")
    t_norm_start_ms = int(time.time() * 1000)
    time.sleep(args.normal_window)
    t_norm_end_ms = int(time.time() * 1000)
    norm_alerts = [
        a for a in fetch_alerts(args.api_url)
        if t_norm_start_ms <= a.get("timestamp", 0) <= t_norm_end_ms
    ]
    false_alarms = len(norm_alerts)
    print(f"Normal window false alarms: {false_alarms}")

    rows = []
    for run_idx in range(1, args.runs + 1):
        print(f"\n--- Run {run_idx}/{args.runs} ---")
        t_start_ms = int(time.time() * 1000)
        cmd = [args.python_exe, args.fault_script, *extra]
        subprocess.run(cmd, check=True)
        t_end_ms = int(time.time() * 1000)

        # Wait grace period for Prometheus scrape + poll cycle
        time.sleep(args.detect_grace)
        window_end_ms = int(time.time() * 1000)

        alerts = [
            a for a in fetch_alerts(args.api_url)
            if t_start_ms <= a.get("timestamp", 0) <= window_end_ms
        ]
        detected = len(alerts) > 0
        delay_s = round((min(a["timestamp"] for a in alerts) - t_start_ms) / 1000.0, 2) if detected else ""

        rows.append({
            "run": run_idx,
            "fault_script": Path(args.fault_script).name,
            "t_start_ms": t_start_ms,
            "t_end_ms": t_end_ms,
            "detected": "yes" if detected else "no",
            "detection_delay_s": delay_s,
            "alerts_raised": len(alerts),
            "false_alarms_normal": false_alarms,
        })
        print(f"Run {run_idx}: detected={rows[-1]['detected']} delay={delay_s}s alerts={len(alerts)}")

        if run_idx < args.runs:
            time.sleep(args.cooldown)

    out_path = Path(args.out)
    with open(out_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
    print(f"\nSaved measurements to {out_path.resolve()}")


if __name__ == "__main__":
    main()

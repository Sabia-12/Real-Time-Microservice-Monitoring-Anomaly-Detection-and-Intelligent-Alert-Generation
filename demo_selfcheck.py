"""End-to-end live mode self-check: warm-up -> overloaded alert -> normal recovery."""

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx

from clear_alerts import clear_database

API_URL = "http://localhost:8000"
LOCUST_URL = "http://localhost:8090"


def _port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


def set_locust(users: int) -> None:
    r = httpx.post(
        f"{LOCUST_URL}/swarm",
        data={"user_count": users, "spawn_rate": max(2, users // 3)},
        timeout=5.0,
    )
    r.raise_for_status()


def get_status() -> dict:
    r = httpx.get(f"{API_URL}/api/events/status", timeout=15.0)
    r.raise_for_status()
    return r.json()


def get_active_live_alerts() -> list:
    r = httpx.get(f"{API_URL}/api/alerts?source=live&status=Active", timeout=15.0)
    r.raise_for_status()
    return r.json()


def main() -> None:
    if _port_in_use(8000):
        raise RuntimeError("Port 8000 is already in use; stop the existing backend before running demo_selfcheck.py.")

    levels_path = Path("live_levels.json")
    overloaded_users = 100
    if levels_path.exists():
        levels = json.loads(levels_path.read_text(encoding="utf-8"))
        overloaded_users = int(levels.get("overloaded_from_users") or 100)

    # 1. Clear old alerts & set Locust to 5 users
    clear_database()
    set_locust(5)

    # 2. Start backend with WARMUP_SECONDS=120
    env = os.environ.copy()
    env["WARMUP_SECONDS"] = "120"
    env.setdefault("POLL_INTERVAL_S", "5")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.app.main:app", "--port", "8000"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    try:
        # Wait for API up + warm-up completion (120s + buffer)
        deadline = time.time() + 300
        while time.time() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"uvicorn exited prematurely with code {proc.returncode}")
            try:
                st = get_status()
                if st.get("baselinePhase") == "monitoring":
                    print(f"Warm-up complete: {st.get('samplesCollected')}/{st.get('samplesRequired')} samples")
                    break
                print(f"Warm-up: {st.get('samplesCollected')}/{st.get('samplesRequired')} ({st.get('connectionStatus')})")
            except Exception:
                pass
            time.sleep(10)
        else:
            raise TimeoutError("Backend did not reach monitoring phase within 300s.")

        # 3. Normal check at 5 users
        st = get_status()
        active = get_active_live_alerts()
        health = st.get("health", {}).get("healthPct", 0)
        print(f"Normal state (5 users): active_alerts={len(active)}, health={health}%, peakZ={st.get('lastPeakZ')}")
        assert len(active) == 0, f"Expected 0 active alerts at 5 users, got {len(active)}: {active}"
        assert health >= 90, f"Expected health >= 90% at 5 users, got {health}%"

        # 4. Swarm to overloaded level -> expect alert within 2 minutes
        print(f"Swarming to overloaded level ({overloaded_users} users)...")
        t_overload = time.time()
        set_locust(overloaded_users)
        detect_time_s = None
        max_z_seen = 0.0
        detected_alerts = []

        while time.time() - t_overload < 120:
            st = get_status()
            max_z_seen = max(max_z_seen, float(st.get("lastPeakZ", 0.0)))
            active = get_active_live_alerts()
            if active and any(a.get("service") for a in active):
                detect_time_s = round(time.time() - t_overload, 1)
                detected_alerts = active
                break
            time.sleep(5)

        if detect_time_s is None:
            raise AssertionError(
                f"No alert raised within 120s at {overloaded_users} users (maxPeakZ={max_z_seen:.2f}). "
                f"If peakZ < ZSCORE_THRESHOLD (7.0), consider lowering ZSCORE_THRESHOLD (e.g. to {max(3.5, round(max_z_seen * 0.8, 1))})."
            )
        print(
            f"Detected in {detect_time_s}s: {[(a['service'], a['severity'], a['anomalyScore']) for a in detected_alerts]} "
            f"(health={get_status().get('health', {}).get('healthPct')}%)"
        )

        # 5. Swarm back to 5 users -> expect all alerts resolved & health >= 90% within 5 minutes
        print("Swarming back to 5 users and waiting for recovery...")
        t_recover_start = time.time()
        set_locust(5)
        recovery_time_s = None

        while time.time() - t_recover_start < 300:
            st = get_status()
            active = get_active_live_alerts()
            health = st.get("health", {}).get("healthPct", 0)
            if len(active) == 0 and health >= 90:
                recovery_time_s = round(time.time() - t_recover_start, 1)
                break
            time.sleep(5)

        assert recovery_time_s is not None, (
            f"Alerts did not auto-resolve within 300s (remaining={len(get_active_live_alerts())}, "
            f"health={get_status().get('health', {}).get('healthPct')}%)"
        )
        print(f"Recovered in {recovery_time_s}s: active_alerts=0, health={get_status().get('health', {}).get('healthPct')}%")
        print(json.dumps({
            "overloaded_users": overloaded_users,
            "detection_time_s": detect_time_s,
            "max_peak_z": round(max_z_seen, 2),
            "recovery_time_s": recovery_time_s,
            "final_health_pct": get_status().get("health", {}).get("healthPct"),
        }, indent=2))
    finally:
        try:
            set_locust(5)
        except Exception:
            pass
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()


if __name__ == "__main__":
    main()

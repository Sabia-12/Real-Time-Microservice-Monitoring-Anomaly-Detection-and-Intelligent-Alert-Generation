"""Server-Sent Events (SSE) streaming endpoint."""

import asyncio
import json
from pathlib import Path
from fastapi import APIRouter, Request
import httpx
from sse_starlette.sse import EventSourceResponse

from backend.app.events import broadcaster
from backend.collector.live_monitor import live_monitor

router = APIRouter(prefix="/events", tags=["Events"])
LEVELS_FILE = Path(__file__).resolve().parents[3] / "live_levels.json"


def _compute_load_level():
    if not LEVELS_FILE.exists():
        return None, None
    try:
        levels = json.loads(LEVELS_FILE.read_text(encoding="utf-8"))
        r = httpx.get("http://localhost:8090/stats/requests", timeout=0.6)
        if r.status_code != 200:
            return None, levels
        users = int(r.json().get("user_count", 0))
        if users >= int(levels.get("overloaded_from_users", 9999)):
            return "Overloaded", levels
        if users >= int(levels.get("stressed_from_users", 9999)):
            return "Stressed", levels
        return "Normal", levels
    except Exception:
        return None, None


@router.get("/status")
def get_live_status():
    """Return current live collector status, baseline phase, fault markers, and load level."""
    load_level, levels = _compute_load_level()
    return {
        **live_monitor.status,
        "faultMarkers": live_monitor.get_fault_markers(),
        "loadLevel": load_level,
        "liveLevels": levels,
    }


@router.get("")
async def stream_events(request: Request):
    """
    Server-Sent Events endpoint pushing real-time anomalies, alerts, and incidents to dashboard.
    """
    queue = broadcaster.subscribe()

    async def event_generator():
        try:
            # Send initial connection and live monitor status events
            yield {
                "event": "connected",
                "data": '{"status":"connected"}',
            }
            status_json = json.dumps(live_monitor.status)
            yield {
                "event": "collector_status",
                "data": status_json,
            }
            yield {
                "event": "baseline_status",
                "data": status_json,
            }

            while True:
                # Disconnect if client closed connection
                if await request.is_disconnected():
                    break

                try:
                    # Wait for next event with a timeout for ping/heartbeat
                    msg = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield msg
                except asyncio.TimeoutError:
                    # Send keep-alive ping
                    yield {
                        "event": "ping",
                        "data": '{"ping": true}',
                    }

        except asyncio.CancelledError:
            pass
        finally:
            broadcaster.unsubscribe(queue)

    return EventSourceResponse(event_generator())

"""Estado de cada componente por separado. Un latido caducado nunca cuenta como estado actual."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import datetime

from fastapi import APIRouter, HTTPException

from ..api_db import db_cursor
from ..heartbeat import INTERVAL_S

router = APIRouter()

STALE_AFTER_S = 3 * INTERVAL_S
MAX_HEARTBEAT_BYTES = 4096
COMPONENTS = ("engine", "gateway")


@dataclass(frozen=True)
class Beat:
    received: float
    payload: dict

    @property
    def fresh(self) -> bool:
        return time.monotonic() - self.received <= STALE_AFTER_S


beats: dict[str, Beat] = {}
broker_connected = False


def receive(component: str, payload: bytes) -> None:
    if component not in COMPONENTS:
        raise ValueError(f"componente desconocido: {component[:40]!r}")
    if len(payload) > MAX_HEARTBEAT_BYTES:
        raise ValueError(f"el latido supera {MAX_HEARTBEAT_BYTES} bytes")
    data = json.loads(payload.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("el latido debe ser un objeto JSON")
    if component == "engine" and _hides_active_engine(data):
        return
    beats[component] = Beat(time.monotonic(), data)


def _hides_active_engine(data: dict) -> bool:
    """Un segundo motor en espera late en el mismo tema que el que procesa las rondas."""
    current = beats.get("engine")
    return (current is not None and current.fresh and current.payload.get("standby") is False
            and data.get("standby") is not False and data.get("started_at") != current.payload.get("started_at"))


def set_broker(connected: bool) -> None:
    global broker_connected
    broker_connected = connected


def engine_settings(since: datetime) -> dict | None:
    """Ajustes del motor, solo si su latido es reciente y ya estaba en marcha en esa fecha."""
    beat = beats.get("engine")
    if beat is None or not beat.fresh:
        return None
    try:
        running_since = datetime.fromisoformat(beat.payload["started_at"]) <= since
    except (KeyError, TypeError, ValueError):
        return None
    settings = beat.payload.get("settings")
    return settings if running_since and isinstance(settings, dict) else None


def _component(name: str) -> dict:
    beat = beats.get(name)
    if beat is None:
        return {"status": "never", "age_s": None, "detail": None}
    age = time.monotonic() - beat.received
    return {"status": "ok" if beat.fresh else "stale", "age_s": round(age, 1), "detail": beat.payload}


async def _database() -> dict:
    started = time.perf_counter()
    try:
        async with db_cursor() as cur:
            await cur.execute("SELECT max(p.ts) FROM tags t CROSS JOIN LATERAL ("
                              "SELECT ts FROM positions WHERE tag_id = t.id ORDER BY ts DESC LIMIT 1) p")
            last = (await cur.fetchone())[0]
    except HTTPException as error:
        return {"status": "down", "message": error.detail, "latency_ms": None, "last_position_at": None}
    return {"status": "ok", "message": None, "last_position_at": last,
            "latency_ms": round((time.perf_counter() - started) * 1000, 1)}


@router.get("/health")
async def get_health():
    return {
        "stale_after_s": STALE_AFTER_S,
        "database": await _database(),
        "broker": {"status": "ok" if broker_connected else "down"},
        **{name: _component(name) for name in COMPONENTS},
    }

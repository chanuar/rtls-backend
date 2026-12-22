from __future__ import annotations

import json
from datetime import datetime

from fastapi import APIRouter, Query, WebSocket

from ..api_db import db_cursor
from ..live import LiveFeed

router = APIRouter()
feed = LiveFeed()
latest: dict[str, str] = {}

MAX_DIAGNOSTIC_BYTES = 16384
PERIOD_TIMEOUT = "12s"

ANCHORS_SQL = """
SELECT r.anchor_id, count(*), avg(r.rssi), max(r.ts),
       percentile_cont(0.5) WITHIN GROUP (ORDER BY e.residual) FILTER (WHERE e.usable),
       percentile_cont(0.95) WITHIN GROUP (ORDER BY abs(e.residual)) FILTER (WHERE e.usable)
FROM cycles c
JOIN ranges r ON r.tag_id = c.tag_id AND r.ts = c.ts
JOIN calibrations k ON k.id = c.calibration_id
CROSS JOIN LATERAL (
    SELECT (k.anchors->r.anchor_id->>0)::float8 AS ax, (k.anchors->r.anchor_id->>1)::float8 AS ay,
           (k.anchors->r.anchor_id->>2)::float8 - k.tag_height AS dz
) a
CROSS JOIN LATERAL (
    SELECT sqrt(greatest(r.distance ^ 2 - a.dz ^ 2, 0)) - sqrt((c.raw_x - a.ax) ^ 2 + (c.raw_y - a.ay) ^ 2) AS residual,
           c.outcome = 'accepted' AND r.distance >= abs(a.dz) AS usable
) e
WHERE c.tag_id = %s AND c.ts BETWEEN %s AND %s AND c.cycle IS NOT NULL
GROUP BY r.anchor_id ORDER BY r.anchor_id
"""


def parse(payload: bytes) -> tuple[str, str]:
    if len(payload) > MAX_DIAGNOSTIC_BYTES:
        raise ValueError(f"el diagnóstico supera {MAX_DIAGNOSTIC_BYTES} bytes")
    data = payload.decode("utf-8")
    diagnostic = json.loads(data)
    if not isinstance(diagnostic, dict):
        raise ValueError("el diagnóstico debe ser un objeto JSON")
    if not isinstance(diagnostic["tag"], str) or not diagnostic["tag"].strip():
        raise ValueError("tag debe ser texto no vacío")
    if not isinstance(diagnostic["outcome"], str) or not isinstance(diagnostic["ranges"], list):
        raise ValueError("faltan outcome o ranges")
    return diagnostic["tag"], data


def receive(tag: str, data: str) -> None:
    latest[tag] = data
    feed.broadcast(data)


@router.get("/diagnostics")
async def get_diagnostics():
    """Última ronda de cada tag desde que arrancó la API, aceptada o no."""
    return [json.loads(data) for _, data in sorted(latest.items())]


@router.websocket("/ws/diagnostics")
async def ws_diagnostics(ws: WebSocket):
    await ws.accept()
    await feed.serve(ws, latest.values())


@router.get("/diagnostics/{tag_id}/period")
async def get_period(tag_id: str, start: datetime = Query(...), end: datetime = Query(...)):
    """Resultado de las rondas guardadas y ajuste de cada anchor en las aceptadas."""
    async with db_cursor(transaction=True) as cur:
        await cur.execute(f"SET LOCAL statement_timeout = '{PERIOD_TIMEOUT}'")
        await cur.execute(
            "SELECT outcome, count(*) FROM cycles WHERE tag_id = %s AND ts BETWEEN %s AND %s"
            " GROUP BY outcome ORDER BY count(*) DESC, outcome", (tag_id, start, end))
        outcomes = dict(await cur.fetchall())
        await cur.execute(ANCHORS_SQL, (tag_id, start, end))
        anchors = await cur.fetchall()
        await cur.execute(
            "SELECT count(*) FROM cycles WHERE tag_id = %s AND ts BETWEEN %s AND %s AND cycle IS NOT NULL",
            (tag_id, start, end))
        rounds = (await cur.fetchone())[0]
    return {
        "processed": sum(outcomes.values()),
        "outcomes": outcomes,
        "rounds_with_ranges": rounds,
        "anchors": [{"id": r[0], "rounds": r[1], "mean_rssi": _rounded(r[2], 1), "last_seen": r[3],
                     "median_residual": _rounded(r[4], 3), "p95_residual": _rounded(r[5], 3)} for r in anchors],
    }


def _rounded(value: float | None, digits: int) -> float | None:
    return None if value is None else round(value, digits)

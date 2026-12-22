from __future__ import annotations

import asyncio
import json
import logging
import math
import sys
from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager
from datetime import datetime

import paho.mqtt.client as mqtt
from fastapi import FastAPI, Query, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse

from . import config
from .api_db import db_cursor
from .live import LiveFeed
from .routes import calibration, diagnostics, health, sessions, zones

log = logging.getLogger("rtls.api")

POSITIONS_PER_CHUNK = 2000
# PostgreSQL ordena NaN por encima de Infinity y greatest() ignora los NULL.
FINITE_POSITION = "greatest(abs(x), abs(y), abs(quality)) < 'Infinity'"
MQTT_MAX_RETRY_S = 10
SHUTDOWN_TIMEOUT_S = 5

_positions = LiveFeed()
_loop: asyncio.AbstractEventLoop | None = None


def _on_mqtt_connect(client, userdata, flags, reason_code, properties) -> None:
    if reason_code.is_failure:
        log.warning("Broker MQTT %s:%d rechaza la conexión: %s",
                    config.MQTT_HOST, config.MQTT_PORT, reason_code)
        return
    client.subscribe([(f"{topic}/#", 0) for topic in
                      (config.TOPIC_POSITIONS, config.TOPIC_DIAGNOSTICS, config.TOPIC_HEALTH)])
    health.set_broker(True)
    log.info("Directo conectado al broker MQTT %s:%d", config.MQTT_HOST, config.MQTT_PORT)


def _on_mqtt_connect_fail(client, userdata) -> None:
    log.warning("Broker MQTT %s:%d no disponible: sin posiciones en directo, se reintentará",
                config.MQTT_HOST, config.MQTT_PORT)


def _on_mqtt_disconnect(client, userdata, flags, reason_code, properties) -> None:
    health.set_broker(False)
    if reason_code.is_failure:
        log.warning("Conexión perdida con el broker MQTT %s:%d: sin posiciones en directo, se reintentará",
                    config.MQTT_HOST, config.MQTT_PORT)


def _on_mqtt_message(client, userdata, msg) -> None:
    if _loop is None:
        return
    try:
        if len(msg.payload) > 4096:
            raise ValueError("la posición supera 4096 bytes")
        data = msg.payload.decode("utf-8")
        position = json.loads(data)
        if not isinstance(position, dict):
            raise ValueError("la posición debe ser un objeto JSON")
        if not isinstance(position["tag"], str) or not position["tag"].strip():
            raise ValueError("tag debe ser texto no vacío")
        if not isinstance(position["ts"], str) or datetime.fromisoformat(
            position["ts"].replace("Z", "+00:00")
        ).tzinfo is None:
            raise ValueError("ts debe incluir zona horaria")
        if any(type(position[key]) not in (int, float) or not math.isfinite(position[key])
               for key in ("x", "y", "quality")) or position["quality"] < 0:
            raise ValueError("coordenadas o quality no válidos")
        if type(position["n_anchors"]) is not int or position["n_anchors"] < 3:
            raise ValueError("n_anchors debe ser un entero >= 3")
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError) as error:
        log.warning("Posición MQTT no válida descartada: %s", error)
        return
    _loop.call_soon_threadsafe(_positions.broadcast, data)


def _on_mqtt_diagnostic(client, userdata, msg) -> None:
    if _loop is None:
        return
    try:
        tag, data = diagnostics.parse(msg.payload)
    except (ValueError, TypeError, KeyError, RecursionError) as error:
        log.warning("Diagnóstico MQTT no válido descartado: %s", error)
        return
    _loop.call_soon_threadsafe(diagnostics.receive, tag, data)


def _on_mqtt_heartbeat(client, userdata, msg) -> None:
    try:
        health.receive(msg.topic.rpartition("/")[2], msg.payload)
    except (ValueError, RecursionError) as error:
        log.warning("Latido MQTT no válido descartado: %s", error)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _loop
    _loop = asyncio.get_running_loop()
    if isinstance(_loop, getattr(asyncio, "ProactorEventLoop", ())):
        raise RuntimeError("El bucle Proactor de Windows no es compatible con PostgreSQL asíncrono."
                           " Arranca la API con: python -m rtls.api")
    m = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    m.on_connect = _on_mqtt_connect
    m.on_connect_fail = _on_mqtt_connect_fail
    m.on_disconnect = _on_mqtt_disconnect
    m.on_message = _on_mqtt_message
    m.message_callback_add(f"{config.TOPIC_DIAGNOSTICS}/#", _on_mqtt_diagnostic)
    m.message_callback_add(f"{config.TOPIC_HEALTH}/#", _on_mqtt_heartbeat)
    m.reconnect_delay_set(max_delay=MQTT_MAX_RETRY_S)
    m.connect_async(config.MQTT_HOST, config.MQTT_PORT)
    m.loop_start()
    try:
        yield
    finally:
        m.disconnect()
        await asyncio.to_thread(m.loop_stop)
        health.set_broker(False)


app = FastAPI(title="RTLS UWB API", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # restringir en producción al dominio del frontend
    allow_methods=["*"],
    allow_headers=["*"],
)
for routes in (calibration, diagnostics, health, sessions, zones):
    app.include_router(routes.router)


def _warn_omitted_positions(count: int, tag_id: str | None, start: datetime, end: datetime) -> None:
    if count:
        log.warning(
            "%d posiciones no finitas omitidas (tag %s, de %s a %s). Siguen guardadas;"
            " para localizarlas: SELECT * FROM positions WHERE NOT (%s)",
            count, tag_id or "cualquiera", start.isoformat(), end.isoformat(), FINITE_POSITION,
        )


@app.get("/anchors")
async def get_anchors():
    async with db_cursor() as cur:
        await cur.execute("SELECT id, x, y, z, description FROM anchors ORDER BY id")
        rows = await cur.fetchall()
    return [{"id": r[0], "x": r[1], "y": r[2], "z": r[3], "description": r[4]} for r in rows]


@app.get("/tags")
async def get_tags():
    async with db_cursor() as cur:
        await cur.execute("SELECT id, employee, active FROM tags ORDER BY id")
        rows = await cur.fetchall()
    return [{"id": r[0], "employee": r[1], "active": r[2]} for r in rows]


@app.get("/positions/{tag_id}")
async def get_positions(
    tag_id: str,
    start: datetime = Query(..., description="ISO 8601, UTC"),
    end: datetime = Query(..., description="ISO 8601, UTC"),
):
    body = _position_chunks(tag_id, start, end)
    await anext(body)
    return _ClosingStream(body, media_type="application/json")


class _ClosingStream(StreamingResponse):
    """Libera la consulta también cuando el cliente abandona a mitad de envío."""

    async def stream_response(self, send) -> None:
        async with aclosing(self.body_iterator):
            await super().stream_response(send)


async def _position_chunks(tag_id: str, start: datetime, end: datetime) -> AsyncIterator[str]:
    """Emite "" cuando la consulta ya responde y después el array JSON por bloques."""
    async with db_cursor("positions") as cur:
        await cur.connection.execute("SET LOCAL idle_in_transaction_session_timeout = '30s'")
        await cur.execute(
            f"SELECT CASE WHEN {FINITE_POSITION} THEN row_to_json(p)::text END FROM ("
            "SELECT ts, x, y, quality, n_anchors FROM positions"
            " WHERE tag_id = %s AND ts BETWEEN %s AND %s) p ORDER BY ts",
            (tag_id, start, end),
        )
        rows = await cur.fetchmany(POSITIONS_PER_CHUNK)
        yield ""
        separator = "["
        omitted = 0
        while rows:
            samples = [sample for sample, in rows if sample is not None]
            omitted += len(rows) - len(samples)
            if samples:
                yield separator + ",".join(samples)
                separator = ","
            rows = await cur.fetchmany(POSITIONS_PER_CHUNK)
        _warn_omitted_positions(omitted, tag_id, start, end)
        yield "]" if separator == "," else "[]"


@app.get("/heatmap")
async def get_heatmap(
    start: datetime = Query(...),
    end: datetime = Query(...),
    cell: float = Query(0.5, gt=0.05, le=5, description="Tamaño de celda en metros"),
    tag_id: str | None = None,
):
    """Rejilla de ocupación: cuántas muestras de posición caen en cada celda."""
    filt = " AND tag_id = %s" if tag_id else ""
    params: list = [cell, cell, start, end] + ([tag_id] if tag_id else [])
    async with db_cursor() as cur:
        await cur.execute(
            f"SELECT floor(CASE WHEN {FINITE_POSITION} THEN x END / %s)::int AS cx,"
            f" floor(CASE WHEN {FINITE_POSITION} THEN y END / %s)::int AS cy, count(*)"
            f" FROM positions WHERE ts BETWEEN %s AND %s{filt}"
            f" GROUP BY cx, cy",
            params,
        )
        rows = await cur.fetchall()
    _warn_omitted_positions(sum(r[2] for r in rows if r[0] is None), tag_id, start, end)
    return {"cell": cell, "bins": [{"cx": r[0], "cy": r[1], "count": r[2]}
                                   for r in rows if r[0] is not None]}


@app.websocket("/ws/positions")
async def ws_positions(ws: WebSocket):
    await ws.accept()
    await _positions.serve(ws)


if __name__ == "__main__":
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    uvicorn.run(app, port=8000, loop="asyncio:SelectorEventLoop" if sys.platform == "win32" else "auto",
                timeout_graceful_shutdown=SHUTDOWN_TIMEOUT_S)

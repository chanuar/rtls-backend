from __future__ import annotations

import asyncio
import csv
import io
import json
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone

import numpy as np
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from .. import calibration
from ..accuracy import summarize
from ..api_db import db_cursor
from ..calibration import Calibration
from ..positioning.estimate import ACCEPTED, Settings
from ..replay import Round, RoundResult, replay
from . import health
from .calibration import current
from .local_writes import require_local_origin

router = APIRouter()

MIN_DURATION_S = 5
MAX_DURATION_S = 4 * 3600
LIST_LIMIT = 100
MAX_REPLAY_ROUNDS = 20_000
STATEMENT_TIMEOUT = "12s"
SESSION_COLUMNS = "id, label, tag_id, started_at, ended_at, truth_x, truth_y, tag_height, calibration_id, settings"
# Margen para que terminen de guardarse las ultimas rondas de una prueba.
SETTLED_AFTER = timedelta(seconds=30)

_replaying = asyncio.Lock()
_settled: dict[tuple, dict] = {}


class SessionInput(BaseModel):
    """Empieza ahora con duration_s, o delimita un tramo ya grabado con start y end."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    label: str = Field(min_length=1, max_length=80)
    tag_id: str = Field(min_length=1, max_length=80)
    duration_s: int | None = Field(None, ge=MIN_DURATION_S, le=MAX_DURATION_S)
    start: AwareDatetime | None = None
    end: AwareDatetime | None = None
    truth_x: float | None = Field(None, allow_inf_nan=False)
    truth_y: float | None = Field(None, allow_inf_nan=False)
    tag_height: float | None = Field(None, allow_inf_nan=False)

    @model_validator(mode="after")
    def _complete(self) -> SessionInput:
        if (self.truth_x is None) != (self.truth_y is None):
            raise ValueError("El punto conocido necesita X e Y")
        recorded = self.start is not None and self.end is not None
        if (self.duration_s is not None) == recorded or (self.start is None) != (self.end is None):
            raise ValueError("Indica una duración o un inicio y un final")
        if recorded:
            seconds = (self.end - self.start).total_seconds()
            if not MIN_DURATION_S <= seconds <= MAX_DURATION_S:
                raise ValueError(f"El tramo debe durar entre {MIN_DURATION_S} s y {MAX_DURATION_S // 3600} h")
        return self

    def period(self, now: datetime) -> tuple[datetime, datetime]:
        if self.duration_s is not None:
            return now, now + timedelta(seconds=self.duration_s)
        return self.start, self.end


class ReplayInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    settings: dict[str, float] = Field(default_factory=dict)
    calibration: int | None = Field(None, description="Versión con la que recalcular; por defecto, la de cada ronda")


async def _results(cur, tag_id: str, start: datetime, end: datetime) -> tuple[list[RoundResult], list[dict]]:
    await cur.execute(
        "SELECT ts, outcome, raw_x, raw_y, rms, x, y, calibration_id, source FROM cycles"
        " WHERE tag_id = %s AND ts BETWEEN %s AND %s ORDER BY ts", (tag_id, start, end))
    rows = await cur.fetchall()
    results = [RoundResult(r[0], r[1], None if r[2] is None else (r[2], r[3]), r[4],
                           None if r[5] is None else (r[5], r[6])) for r in rows]
    return results, [{"calibration": r[7], "source": r[8]} for r in rows]


def _truth(row: tuple) -> tuple[float, float] | None:
    return None if row[5] is None else (row[5], row[6])


async def _measure(cur, row: tuple, now: datetime) -> dict:
    """Lo medido en la prueba. Al terminar ya no cambia y la lista se consulta cada poco: se calcula una vez."""
    key = row[:7]
    if key in _settled:
        return _settled[key]
    results, origins = await _results(cur, row[2], row[3], row[4])
    # Lo que de verdad intervino en las rondas, por si algo cambió a mitad de la prueba.
    used = sorted({o["calibration"] for o in origins if o["calibration"] is not None})
    await cur.execute("SELECT DISTINCT tag_height FROM calibrations WHERE id = ANY(%s)", (used,))
    heights = await cur.fetchall()
    measured = {
        "calibrations_used": used,
        "assumed_tag_height": heights[0][0] if len(heights) == 1 else None,
        "sources": sorted({o["source"] or "sin declarar" for o in origins}),
        "summary": await asyncio.to_thread(summarize, results, _truth(row), _elapsed(row, now)),
    }
    if now > row[4] + SETTLED_AFTER:
        _settled[key] = measured
    return measured


def _elapsed(row: tuple, now: datetime) -> tuple[datetime, datetime]:
    return row[3], max(row[3], min(row[4], now))


async def _describe(cur, row: tuple) -> dict:
    now = datetime.now(timezone.utc)
    return {
        "id": row[0], "label": row[1], "tag_id": row[2], "started_at": row[3], "ended_at": row[4],
        "truth": None if row[5] is None else {"x": row[5], "y": row[6]},
        "tag_height": row[7], "calibration": row[8],
        "settings": asdict(_baseline(row[9])), "settings_recorded": row[9] is not None,
        "remaining_s": max(0, round((row[4] - now).total_seconds(), 1)),
        **await _measure(cur, row, now),
    }


async def _find(cur, session_id: int) -> tuple:
    await cur.execute(f"SELECT {SESSION_COLUMNS} FROM sessions WHERE id = %s", (session_id,))
    row = await cur.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"No existe la prueba {session_id}")
    return row


@router.get("/sessions")
async def get_sessions():
    return await _listed(LIST_LIMIT)


async def _listed(limit: int | None) -> list[dict]:
    async with db_cursor() as cur:
        await cur.execute(f"SELECT {SESSION_COLUMNS} FROM sessions ORDER BY id DESC LIMIT %s", (limit,))
        return [await _describe(cur, row) for row in await cur.fetchall()]


@router.post("/sessions", status_code=201, dependencies=[Depends(require_local_origin)])
async def create_session(body: SessionInput):
    start, end = body.period(datetime.now(timezone.utc))
    settings = health.engine_settings(start)
    async with db_cursor(transaction=True) as cur:
        active, _ = await current(cur)
        await cur.execute(
            "INSERT INTO sessions (label, tag_id, started_at, ended_at, truth_x, truth_y, tag_height, calibration_id,"
            f" settings) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING {SESSION_COLUMNS}",
            (body.label, body.tag_id, start, end, body.truth_x, body.truth_y, body.tag_height, active.version or None,
             None if settings is None else json.dumps(settings)))
        return await _describe(cur, await cur.fetchone())


@router.delete("/sessions/{session_id}", status_code=204, dependencies=[Depends(require_local_origin)])
async def delete_session(session_id: int):
    """Quita la prueba de la lista. Las rondas y posiciones grabadas se conservan."""
    async with db_cursor(transaction=True) as cur:
        await _find(cur, session_id)
        await cur.execute("DELETE FROM sessions WHERE id = %s", (session_id,))


@router.get("/sessions/{session_id}/track")
async def get_track(session_id: int):
    async with db_cursor() as cur:
        row = await _find(cur, session_id)
        results, _ = await _results(cur, row[2], row[3], row[4])
    return _track(results)


@router.get("/sessions/{session_id}/rounds.csv")
async def get_rounds_csv(session_id: int):
    async with db_cursor() as cur:
        row = await _find(cur, session_id)
        results, origins = await _results(cur, row[2], row[3], row[4])
    lines = [[r.ts.isoformat(), r.outcome, *(r.raw or ("", "")), "" if r.rms is None else r.rms,
              *(r.position or ("", "")), origin["calibration"] or "", origin["source"] or ""]
             for r, origin in zip(results, origins)]
    return _csv(f"prueba-{session_id}-rondas.csv",
                ["ts", "outcome", "raw_x_m", "raw_y_m", "rms_m", "x_m", "y_m", "calibration", "source"], lines)


@router.get("/sessions.csv")
async def get_sessions_csv():
    lines = []
    for item in await _listed(None):
        summary, truth = item["summary"], item["truth"] or {"x": "", "y": ""}
        filtered, raw = summary["filtered"] or {}, summary["raw"] or {}
        lines.append([
            item["id"], item["label"], item["tag_id"], item["started_at"].isoformat(), item["ended_at"].isoformat(),
            truth["x"], truth["y"], item["tag_height"], item["assumed_tag_height"], " ".join(map(str, item["calibrations_used"])),
            " ".join(item["sources"]), summary["processed"], summary["accepted"], summary["update_rate_hz"],
            summary["longest_gap_s"],
            *(filtered.get(key) for key in ("median", "p95", "max", "bias", "jitter")),
            *(raw.get(key) for key in ("median", "p95", "max", "bias", "jitter")),
        ])
    metrics = ("median", "p95", "max", "bias", "jitter")
    return _csv("pruebas.csv", [
        "id", "label", "tag", "start", "end", "truth_x_m", "truth_y_m", "tag_height_m", "assumed_tag_height_m",
        "calibrations", "sources", "processed", "accepted", "update_rate_hz", "longest_gap_s", *(f"filtered_{name}_m" for name in metrics),
        *(f"raw_{name}_m" for name in metrics)], lines)


@router.post("/sessions/{session_id}/replay", dependencies=[Depends(require_local_origin)])
async def replay_session(session_id: int, body: ReplayInput):
    """Recalcula las mismas medidas con los ajustes de referencia y con los cambiados. No guarda ni publica nada."""
    if _replaying.locked():
        raise HTTPException(status_code=409, detail="Ya hay una comparación en marcha. Espera a que termine")
    async with _replaying:
        async with db_cursor(transaction=True) as cur:
            await cur.execute(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT}'")
            row = await _find(cur, session_id)
            baseline = _baseline(row[9])
            try:
                changed = baseline.changed(body.settings)
            except ValueError as error:
                raise HTTPException(status_code=422, detail=str(error)) from error
            calibrations = await _calibrations(cur)
            if body.calibration is not None and body.calibration not in calibrations:
                raise HTTPException(status_code=404, detail=f"No existe la calibración {body.calibration}")
            rounds = await _rounds(cur, row, calibrations)
        if not rounds:
            raise HTTPException(status_code=409, detail="La prueba no tiene rondas completas que recalcular")
        override = None if body.calibration is None else calibrations[body.calibration]
        reference = await asyncio.to_thread(replay, rounds, baseline)
        if not changed.same_solutions(baseline):
            rounds = [replace(item, solution=None) for item in rounds]
        variant = await asyncio.to_thread(replay, rounds, changed, override)
    truth, period = _truth(row), _elapsed(row, datetime.now(timezone.utc))
    return {
        "rounds": len(rounds),
        "baseline": {"settings": asdict(baseline), "calibration": None,
                     "summary": summarize(reference, truth, period), "track": _track(reference)},
        "variant": {"settings": asdict(changed), "calibration": body.calibration,
                    "summary": summarize(variant, truth, period), "track": _track(variant)},
    }


def _baseline(stored: dict | None) -> Settings:
    settings = Settings.from_config()
    if stored is None:
        return settings
    known = asdict(settings).keys()
    return settings.changed({name: value for name, value in stored.items() if name in known})


async def _calibrations(cur) -> dict[int, Calibration]:
    await cur.execute("SELECT id, tag_height, anchors FROM calibrations")
    return {r[0]: Calibration(r[0], r[1], calibration.anchors_from_json(r[2])) for r in await cur.fetchall()}


async def _rounds(cur, row: tuple, calibrations: dict[int, Calibration]) -> list[Round]:
    await cur.execute(
        "SELECT c.ts, c.calibration_id, array_agg(r.anchor_id ORDER BY r.id), array_agg(r.distance ORDER BY r.id),"
        " c.raw_x, c.raw_y, c.rms"
        " FROM cycles c JOIN ranges r ON r.tag_id = c.tag_id AND r.ts = c.ts"
        " WHERE c.tag_id = %s AND c.ts BETWEEN %s AND %s AND c.cycle IS NOT NULL"
        " GROUP BY c.tag_id, c.ts ORDER BY c.ts LIMIT %s",
        (row[2], row[3], row[4], MAX_REPLAY_ROUNDS + 1))
    rows = await cur.fetchall()
    if len(rows) > MAX_REPLAY_ROUNDS:
        raise HTTPException(status_code=413, detail=f"La prueba supera {MAX_REPLAY_ROUNDS} rondas. Delimita un tramo más corto")
    return [Round(r[0], calibrations[r[1]], dict(zip(r[2], r[3])),
                  None if r[4] is None or r[6] is None else (np.array(r[4:6]), r[6])) for r in rows]


def _track(results: list[RoundResult]) -> list[dict]:
    return [{"ts": r.ts, "x": round(r.position[0], 3), "y": round(r.position[1], 3),
             "raw_x": round(r.raw[0], 3), "raw_y": round(r.raw[1], 3)} for r in results if r.outcome == ACCEPTED]


def _csv(name: str, header: list[str], lines: list[list]) -> Response:
    text = io.StringIO()
    writer = csv.writer(text)
    writer.writerow(header)
    writer.writerows([[_plain(value) for value in line] for line in lines])
    return Response(text.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


def _plain(value: object) -> object:
    """Una hoja de cálculo ejecutaría como fórmula un texto que empiece así."""
    return f"'{value}" if isinstance(value, str) and value.startswith(("=", "+", "-", "@")) else value

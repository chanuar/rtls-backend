from __future__ import annotations

import json
from dataclasses import replace

import psycopg
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from .. import calibration, config
from ..api_db import db_cursor
from ..calibration import Calibration
from .local_writes import require_local_origin

router = APIRouter()

HISTORY_LIMIT = 50
MAX_NOTE = 200

Finite = Field(allow_inf_nan=False)


class AnchorInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=40)
    x: float = Finite
    y: float = Finite
    z: float = Finite


class CalibrationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_version: int = Field(ge=0, description="Versión sobre la que se editó; 0 si aún no había ninguna")
    tag_height: float = Finite
    anchors: list[AnchorInput]
    note: str | None = Field(None, max_length=MAX_NOTE)


class RestoreInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_version: int = Field(ge=0)


async def current(cur) -> tuple[Calibration, str]:
    await cur.execute(calibration.CURRENT_SQL)
    return calibration.from_rows(await cur.fetchall(), config.TAG_HEIGHT)


async def _state(cur) -> dict:
    active, _ = await current(cur)
    await cur.execute(
        "SELECT id, applied_at, tag_height, anchors, note, restored_from FROM calibrations ORDER BY id DESC LIMIT %s",
        (HISTORY_LIMIT,))
    return {
        "version": active.version,
        "tag_height": active.tag_height,
        "anchors": _listed(active.anchors),
        "history": [{"version": r[0], "applied_at": r[1], "tag_height": r[2], "note": r[4], "restored_from": r[5],
                     "anchors": _listed(calibration.anchors_from_json(r[3]))} for r in await cur.fetchall()],
    }


def _listed(anchors: calibration.Anchors) -> list[dict]:
    return [{"id": anchor, "x": x, "y": y, "z": z} for anchor, (x, y, z) in sorted(anchors.items())]


@router.get("/calibration")
async def get_calibration():
    async with db_cursor() as cur:
        return await _state(cur)


@router.post("/calibration", dependencies=[Depends(require_local_origin)])
async def apply_calibration(body: CalibrationInput):
    anchors = {anchor.id: (anchor.x, anchor.y, anchor.z) for anchor in body.anchors}
    if len(anchors) != len(body.anchors):
        raise HTTPException(status_code=422, detail="Hay identificadores de anchor repetidos")
    note = (body.note or "").strip() or None
    return await _apply(body.base_version, anchors, body.tag_height, note, None)


@router.post("/calibration/{version}/restore", dependencies=[Depends(require_local_origin)])
async def restore_calibration(version: int, body: RestoreInput):
    async with db_cursor() as cur:
        await cur.execute("SELECT tag_height, anchors FROM calibrations WHERE id = %s", (version,))
        row = await cur.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"No existe la calibración {version}")
    return await _apply(body.base_version, calibration.anchors_from_json(row[1]), row[0], None, version)


async def _apply(base_version: int, anchors: calibration.Anchors, tag_height: float, note: str | None,
                 restored_from: int | None) -> dict:
    """Cambia todo o nada: anchors, altura y versión en la misma transacción."""
    try:
        calibration.validate(anchors, tag_height, config.MIN_ANCHOR_SPREAD)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    try:
        async with db_cursor(transaction=True) as cur:
            await cur.execute(calibration.LOCK_SQL)
            active, pending_note = await current(cur)
            if active.version != base_version:
                raise HTTPException(status_code=409, detail="La calibración ha cambiado mientras la editabas."
                                                            " Revisa la versión actual y repite el cambio")
            if not active.registered and active.anchors:
                await cur.execute(calibration.REGISTER_SQL, (active.tag_height, pending_note))
                active = replace(active, version=(await cur.fetchone())[0])
            if (anchors, tag_height) == (active.anchors, active.tag_height):
                raise HTTPException(status_code=409, detail="No hay ningún cambio respecto a la calibración actual")
            await _replace_anchors(cur, anchors)
            await cur.execute(
                "INSERT INTO calibrations (tag_height, anchors, note, restored_from) VALUES (%s, %s, %s, %s)",
                (tag_height, json.dumps(anchors), note, restored_from))
            return await _state(cur)
    except psycopg.errors.ForeignKeyViolation as error:
        raise HTTPException(status_code=409, detail="No se puede quitar un anchor que ya tiene medidas guardadas") from error


async def _replace_anchors(cur, anchors: calibration.Anchors) -> None:
    await cur.execute("DELETE FROM anchors WHERE NOT (id = ANY(%s))", (list(anchors),))
    await cur.executemany(
        "INSERT INTO anchors (id, x, y, z) VALUES (%s, %s, %s, %s)"
        " ON CONFLICT (id) DO UPDATE SET x = EXCLUDED.x, y = EXCLUDED.y, z = EXCLUDED.z",
        [(anchor, *xyz) for anchor, xyz in anchors.items()])

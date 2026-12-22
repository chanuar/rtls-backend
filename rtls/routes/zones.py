from __future__ import annotations

import json
from itertools import combinations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from .. import calibration
from ..api_db import db_cursor
from .calibration import Finite, current
from .local_writes import require_local_origin

router = APIRouter()

MIN_SIDE_M = 0.1
MAX_ZONES = 40
# Dos zonas dibujadas borde con borde pueden solaparse por redondeo.
OVERLAP_TOLERANCE_M = 1e-6


class Zone(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    id: str = Field(min_length=1, max_length=40)
    name: str = Field(min_length=1, max_length=60)
    x: float = Finite
    y: float = Finite
    w: float = Field(allow_inf_nan=False, ge=MIN_SIDE_M)
    h: float = Field(allow_inf_nan=False, ge=MIN_SIDE_M)


class ZonesInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_version: int = Field(ge=0)
    zones: list[Zone] = Field(max_length=MAX_ZONES)


def overlap(a: Zone, b: Zone) -> bool:
    return (min(a.x + a.w, b.x + b.w) - max(a.x, b.x) > OVERLAP_TOLERANCE_M
            and min(a.y + a.h, b.y + b.h) - max(a.y, b.y) > OVERLAP_TOLERANCE_M)


def validate(zones: list[Zone]) -> None:
    if len({zone.id for zone in zones}) != len(zones):
        raise ValueError("Hay identificadores de zona repetidos")
    if len({zone.name.casefold() for zone in zones}) != len(zones):
        raise ValueError("Hay nombres de zona repetidos")
    for a, b in combinations(zones, 2):
        if overlap(a, b):
            raise ValueError(f"Las zonas «{a.name}» y «{b.name}» se solapan")


async def _state(cur) -> dict:
    await cur.execute(
        "SELECT z.id, z.applied_at, z.zones, c.anchors FROM zone_layouts z"
        " LEFT JOIN calibrations c ON c.id = z.calibration_id ORDER BY z.id DESC LIMIT 1")
    row = await cur.fetchone()
    if row is None:
        return {"version": 0, "applied_at": None, "zones": None, "anchors_moved": False}
    active, _ = await current(cur)
    drawn_with = None if row[3] is None else calibration.anchors_from_json(row[3])
    return {"version": row[0], "applied_at": row[1], "zones": row[2],
            "anchors_moved": drawn_with is not None and drawn_with != active.anchors}


@router.get("/zones")
async def get_zones():
    """zones es null mientras nadie haya guardado un plano de zonas."""
    async with db_cursor() as cur:
        return await _state(cur)


@router.put("/zones", dependencies=[Depends(require_local_origin)])
async def put_zones(body: ZonesInput):
    try:
        validate(body.zones)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    async with db_cursor(transaction=True) as cur:
        await cur.execute("LOCK TABLE zone_layouts IN SHARE ROW EXCLUSIVE MODE")
        await cur.execute("SELECT coalesce(max(id), 0) FROM zone_layouts")
        if (await cur.fetchone())[0] != body.base_version:
            raise HTTPException(status_code=409, detail="Las zonas han cambiado mientras las editabas."
                                                        " Revisa la versión actual y repite el cambio")
        active, _ = await current(cur)
        await cur.execute("INSERT INTO zone_layouts (calibration_id, zones) VALUES (%s, %s)",
                          (active.version or None, json.dumps([zone.model_dump() for zone in body.zones])))
        return await _state(cur)

"""Calibracion versionada: coordenadas de los anchors y altura del tag.

La tabla anchors guarda las coordenadas en uso y calibrations, el historial. Un
cambio hecho con SQL en anchors tambien recibe version cuando el motor lo ve.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass

import numpy as np

MIN_ANCHORS = 3
UNVERSIONED = 0

CURRENT_SQL = """
SELECT a.id, a.x, a.y, a.z, c.id, c.tag_height, c.anchors
FROM anchors a LEFT JOIN (SELECT * FROM calibrations ORDER BY id DESC LIMIT 1) c ON true
ORDER BY a.id
"""
REGISTER_SQL = """
INSERT INTO calibrations (tag_height, anchors, note)
SELECT %s, jsonb_object_agg(id, jsonb_build_array(x, y, z)), %s FROM anchors
RETURNING id
"""
LOCK_SQL = "LOCK TABLE calibrations IN SHARE ROW EXCLUSIVE MODE"
INITIAL_NOTE = "Calibración inicial"
EXTERNAL_NOTE = "Coordenadas cambiadas fuera de la aplicación"

Anchors = dict[str, tuple[float, float, float]]


@dataclass(frozen=True)
class Calibration:
    version: int
    tag_height: float
    anchors: Anchors

    @property
    def registered(self) -> bool:
        return self.version != UNVERSIONED


def from_rows(rows: list[tuple], default_tag_height: float) -> tuple[Calibration, str]:
    """Calibracion en uso y nota con la que registrarla si aun no tiene version."""
    anchors = {row[0]: (row[1], row[2], row[3]) for row in rows}
    if not rows or rows[0][4] is None:
        return Calibration(UNVERSIONED, default_tag_height, anchors), INITIAL_NOTE
    version, tag_height, stored = rows[0][4:7]
    if anchors_from_json(stored) != anchors:
        return Calibration(UNVERSIONED, tag_height, anchors), EXTERNAL_NOTE
    return Calibration(version, tag_height, anchors), ""


def anchors_from_json(stored: dict | str) -> Anchors:
    values = json.loads(stored) if isinstance(stored, str) else stored
    return {anchor: tuple(float(value) for value in xyz) for anchor, xyz in values.items()}


def validate(anchors: Anchors, tag_height: float, min_spread: float) -> None:
    if not math.isfinite(tag_height):
        raise ValueError("La altura del tag debe ser un número finito")
    if len(anchors) < MIN_ANCHORS:
        raise ValueError(f"Hacen falta al menos {MIN_ANCHORS} anchors")
    for anchor, xyz in anchors.items():
        if not anchor.strip() or anchor != anchor.strip():
            raise ValueError("El identificador de un anchor no puede estar vacío ni empezar o acabar con espacios")
        if not all(math.isfinite(value) for value in xyz):
            raise ValueError(f"Las coordenadas de {anchor} deben ser números finitos")
    points = np.array([xyz[:2] for xyz in anchors.values()])
    along, across = np.linalg.svd(points - points.mean(axis=0), compute_uv=False)
    if across <= min_spread * along:
        raise ValueError("Los anchors están casi en línea: la posición reflejada encajaría igual de bien."
                         " Separa alguno de la línea que forman los demás")

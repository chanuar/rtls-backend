"""Repite rondas guardadas con otros ajustes, sin tocar el seguimiento en directo ni la base de datos."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

import numpy as np

from .calibration import Calibration
from .positioning.estimate import Settings, Solution, estimate, horizontal_distances


@dataclass(frozen=True)
class Round:
    ts: datetime
    calibration: Calibration
    distances: dict[str, float]
    solution: Solution | None = None


@dataclass(frozen=True)
class RoundResult:
    ts: datetime
    outcome: str
    raw: tuple[float, float] | None = None
    rms: float | None = None
    position: tuple[float, float] | None = None


def _point(value: np.ndarray | None) -> tuple[float, float] | None:
    return None if value is None else (float(value[0]), float(value[1]))


def replay(rounds: Iterable[Round], settings: Settings, calibration: Calibration | None = None) -> list[RoundResult]:
    """Mismo calculo que el motor, desde un filtro nuevo y con las fechas originales.

    La solucion guardada de una ronda se reutiliza mientras se calcule con su
    calibracion. calibration sustituye a la que tenia cada ronda. Como en el motor, un cambio
    de calibracion a mitad de sesion reinicia el seguimiento.
    """
    results = []
    track, last_position, last_ts = settings.new_filter(), None, None
    current: Calibration | None = None
    for item in rounds:
        applied = calibration or item.calibration
        if current is not None and applied != current:
            track, last_position = settings.new_filter(), None
        current = applied
        known = {anchor: distance for anchor, distance in item.distances.items() if anchor in applied.anchors}
        horizontal = horizontal_distances(known, applied.anchors, applied.tag_height, settings.range_height_tolerance)
        now = item.ts.timestamp()
        result = estimate(horizontal, applied.anchors, settings, track, last_position,
                          0.0 if last_ts is None else now - last_ts,
                          item.solution if applied == item.calibration else None)
        if result.accepted:
            track, last_position, last_ts = result.track, result.filtered, now
        results.append(RoundResult(item.ts, result.outcome, _point(result.raw), result.rms, _point(result.filtered)))
    return results

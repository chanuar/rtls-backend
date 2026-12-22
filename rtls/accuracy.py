"""Medidas de precision y disponibilidad de una sesion. El RMS de ajuste no es una de ellas."""
from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from datetime import datetime

import numpy as np

from .positioning.estimate import ACCEPTED
from .replay import RoundResult

Point = tuple[float, float]
Period = tuple[datetime, datetime]


def summarize(results: Sequence[RoundResult], truth: Point | None, period: Period) -> dict:
    """Disponibilidad sobre todo el periodo: un corte al principio o al final tambien cuenta."""
    accepted = [result for result in results if result.outcome == ACCEPTED]
    start, end = (limit.timestamp() for limit in period)
    times = np.array([start, *(result.ts.timestamp() for result in accepted), end])
    return {
        "processed": len(results),
        "accepted": len(accepted),
        "outcomes": dict(Counter(result.outcome for result in results)),
        "update_rate_hz": round(len(accepted) / (end - start), 3) if accepted and end > start else None,
        "longest_gap_s": round(float(np.diff(times).max()), 3) if accepted else None,
        "mean_rms": round(float(np.mean([result.rms for result in accepted])), 4) if accepted else None,
        # La solucion de cada ronda aceptada, antes del filtro: el suavizado puede ocultar un sesgo.
        "raw": _spread([result.raw for result in accepted], truth),
        "filtered": _spread([result.position for result in accepted], truth),
    }


def _spread(points: list[Point], truth: Point | None) -> dict | None:
    if not points:
        return None
    values = np.array(points)
    summary = {"roughness": _roughness(values)}
    if truth is None:
        return summary
    errors = np.linalg.norm(values - truth, axis=1)
    centre = values.mean(axis=0)
    offset = centre - truth
    return summary | {
        "median": round(float(np.median(errors)), 4),
        "p95": round(float(np.percentile(errors, 95)), 4),
        "max": round(float(errors.max()), 4),
        "bias_x": round(float(offset[0]), 4),
        "bias_y": round(float(offset[1]), 4),
        "bias": round(float(np.linalg.norm(offset)), 4),
        # Dispersion alrededor de la media: cuanto baila un tag quieto, este o no bien situado.
        "jitter": round(float(np.sqrt(np.mean(np.sum((values - centre)**2, axis=1)))), 4),
    }


def _roughness(values: np.ndarray) -> float | None:
    """Separacion tipica entre cada posicion y el punto medio de sus vecinas. Sirve tambien andando."""
    if len(values) < 3:
        return None
    middle = (values[:-2] + values[2:]) / 2
    return round(float(np.sqrt(np.mean(np.sum((values[1:-1] - middle)**2, axis=1)))), 4)

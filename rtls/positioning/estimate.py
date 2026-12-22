"""Calculo de una ronda, sin estado propio: lo comparten el motor y la repeticion de sesiones."""
from __future__ import annotations

import math
from copy import deepcopy
from dataclasses import asdict, dataclass, fields

import numpy as np

from .. import config
from .kalman import KalmanFilter2D
from .trilateration import GeometryError, project_to_2d, trilaterate

ACCEPTED = "accepted"
INSUFFICIENT_ANCHORS = "insufficient_anchors"
INVALID_GEOMETRY = "invalid_geometry"
SOLVER_FAILED = "solver_failed"
EXCESSIVE_RESIDUAL = "excessive_residual"
OFF_TRACK = "off_track"
NON_FINITE = "non_finite"

MIN_POSSIBLE_ANCHORS = 3

Solution = tuple[np.ndarray, float]


@dataclass(frozen=True)
class Settings:
    min_anchors: int
    range_height_tolerance: float
    max_rms: float
    min_anchor_spread: float
    process_noise: float
    measurement_noise: float
    max_innovation: float
    track_timeout_s: float

    @classmethod
    def from_config(cls) -> Settings:
        return cls(
            min_anchors=config.MIN_ANCHORS,
            range_height_tolerance=config.RANGE_HEIGHT_TOLERANCE,
            max_rms=config.MAX_RMS,
            min_anchor_spread=config.MIN_ANCHOR_SPREAD,
            process_noise=config.KF_PROCESS_NOISE,
            measurement_noise=config.KF_MEASUREMENT_NOISE,
            max_innovation=config.MAX_INNOVATION,
            track_timeout_s=config.TRACK_TIMEOUT_S,
        )

    def changed(self, changes: dict[str, float]) -> Settings:
        """Copia con otros valores, con los mismos limites que las variables de entorno."""
        known = {field.name for field in fields(self)}
        values = asdict(self)
        for name, value in changes.items():
            if name not in known:
                raise ValueError(f"ajuste desconocido: {name}")
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError(f"{name} debe ser un numero finito")
            if name == "min_anchors":
                if value != int(value) or value < MIN_POSSIBLE_ANCHORS:
                    raise ValueError(f"min_anchors debe ser un entero >= {MIN_POSSIBLE_ANCHORS}")
                value = int(value)
            elif value < 0 or (value == 0 and name != "range_height_tolerance"):
                raise ValueError(f"{name} debe ser mayor que 0")
            values[name] = value
        return Settings(**values)

    def same_solutions(self, other: Settings) -> bool:
        """Si ambos dan la misma solucion a cada ronda y solo difieren en como la filtran."""
        return (self.range_height_tolerance, self.min_anchor_spread) == (
            other.range_height_tolerance, other.min_anchor_spread)

    def new_filter(self) -> KalmanFilter2D:
        return KalmanFilter2D(self.process_noise, self.measurement_noise)


@dataclass(frozen=True)
class Estimate:
    outcome: str
    message: str | None = None
    raw: np.ndarray | None = None
    rms: float | None = None
    filtered: np.ndarray | None = None
    track: KalmanFilter2D | None = None

    @property
    def accepted(self) -> bool:
        return self.outcome == ACCEPTED


def horizontal_distances(
    distances: dict[str, float],
    anchors: dict[str, tuple[float, float, float]],
    tag_height: float,
    tolerance: float,
) -> dict[str, float]:
    """Distancias en planta. Omite las imposibles por ser menores que la separacion vertical."""
    horizontal = {}
    for anchor, distance in distances.items():
        try:
            horizontal[anchor] = project_to_2d(distance, anchors[anchor][2], tag_height, tolerance)
        except ValueError:
            continue
    return horizontal


def estimate(
    horizontal: dict[str, float],
    anchors: dict[str, tuple[float, float, float]],
    settings: Settings,
    track: KalmanFilter2D,
    last_position: np.ndarray | None,
    dt: float,
    solution: Solution | None = None,
) -> Estimate:
    """Posicion de una ronda. No modifica track: el filtro actualizado va en el resultado.

    solution evita repetir la trilateracion cuando ya se conoce su resultado.
    """
    if len(horizontal) < settings.min_anchors:
        return Estimate(INSUFFICIENT_ANCHORS, f"{len(horizontal)} anchors utiles, hacen falta {settings.min_anchors}")
    try:
        raw, rms = solution or trilaterate(
            np.array([anchors[anchor][:2] for anchor in horizontal]), np.array(list(horizontal.values())),
            initial_guess=last_position, min_spread=settings.min_anchor_spread,
        )
    except GeometryError as error:
        return Estimate(INVALID_GEOMETRY, str(error))
    except ValueError as error:
        return Estimate(SOLVER_FAILED, str(error))
    if not math.isfinite(rms) or rms > settings.max_rms:
        return Estimate(EXCESSIVE_RESIDUAL, f"RMS {rms:.3f} m, limite {settings.max_rms:g} m", raw, rms)

    candidate = deepcopy(track)
    filtered = candidate.track(raw, dt, settings.max_innovation, settings.track_timeout_s)
    if filtered is None:
        return Estimate(OFF_TRACK, "incompatible con la trayectoria", raw, rms)
    if not all(np.isfinite(value).all() for value in (filtered, candidate.x, candidate.P)):
        return Estimate(NON_FINITE, "resultado no finito", raw, rms)
    return Estimate(ACCEPTED, None, raw, rms, filtered, candidate)

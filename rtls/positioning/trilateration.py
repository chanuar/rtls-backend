"""Trilateración 2D por mínimos cuadrados no lineales.

Dadas distancias del tag a N anchors (N >= 3), estima (x, y) minimizando
los residuos  ||p - anchor_i|| - d_i  con Levenberg-Marquardt (SciPy).

Las distancias UWB son 3D; antes de resolver en 2D se proyectan al plano
horizontal con Pitágoras usando las alturas medidas de anchors y tag.
"""
from __future__ import annotations

import numpy as np
from scipy.optimize import leastsq


class GeometryError(ValueError):
    """Los anchors de la ronda no determinan una posicion unica."""


def project_to_2d(distance_3d: float, anchor_z: float, tag_z: float, tolerance: float = 0.1) -> float:
    dz = anchor_z - tag_z
    if not np.isfinite([distance_3d, anchor_z, tag_z, tolerance]).all() or distance_3d <= 0 or tolerance < 0:
        raise ValueError("Distancia, altura o tolerancia invalida")
    if distance_3d < abs(dz) - tolerance:
        raise ValueError("Distancia menor que la separacion vertical")
    horiz_sq = distance_3d**2 - dz**2
    # Si la medida es menor que la diferencia de altura (ruido), acotar a ~0
    return float(np.sqrt(max(horiz_sq, 1e-6)))


def trilaterate(
    anchors_xy: np.ndarray,   # shape (N, 2)
    distances: np.ndarray,    # shape (N,) distancias horizontales en metros
    initial_guess: np.ndarray | None = None,
    min_spread: float = 0.08,
) -> tuple[np.ndarray, float]:
    """Devuelve ((x, y), residuo_rms).

    residuo_rms es una medida de calidad: metros de desajuste medio entre
    las distancias medidas y la posición estimada. >0.5 m suele indicar
    NLOS (obstáculos) o una medida mala.

    min_spread es la dispersion minima de los anchors a lo ancho de su eje
    principal, relativa a la dispersion a lo largo (0 = linea, 1 = simetrica).
    Cerca de 0 el punto reflejado encaja igual de bien y el RMS no lo delata.
    """
    anchors_xy = np.asarray(anchors_xy, dtype=float)
    distances = np.asarray(distances, dtype=float)

    if anchors_xy.ndim != 2 or anchors_xy.shape[1] != 2 or len(anchors_xy) < 3:
        raise ValueError("Se necesitan al menos 3 anchors 2D")
    if distances.shape != (len(anchors_xy),) or not np.isfinite(distances).all() or np.any(distances < 0):
        raise ValueError("Distancias invalidas")
    if not np.isfinite(anchors_xy).all():
        raise ValueError("Geometria de anchors invalida")
    along, across = np.linalg.svd(anchors_xy - anchors_xy.mean(axis=0), compute_uv=False)
    if across <= min_spread * along:
        raise GeometryError(f"Geometria de anchors casi colineal (dispersion {across:.2f}/{along:.2f})")

    def residuals(p: np.ndarray) -> np.ndarray:
        return np.hypot(anchors_xy[:, 0] - p[0], anchors_xy[:, 1] - p[1]) - distances

    def jacobian(p: np.ndarray) -> np.ndarray:
        offsets = p - anchors_xy
        return offsets / np.maximum(np.hypot(offsets[:, 0], offsets[:, 1]), 1e-12)[:, None]

    best_position: np.ndarray | None = None
    best_rms = float("inf")
    for start in _start_points(anchors_xy, initial_guess):
        # leastsq llama al mismo MINPACK que least_squares(method="lm") con mucho menos coste por arranque
        position, _, info, _, status = leastsq(
            residuals, start, Dfun=jacobian, full_output=True, ftol=1e-8, xtol=1e-8, gtol=1e-8)
        if status not in (1, 2, 3, 4):
            continue
        if not np.isfinite(position).all() or not np.isfinite(info["fvec"]).all():
            continue
        rms = float(np.sqrt(np.mean(info["fvec"]**2)))
        if rms < best_rms:
            best_position, best_rms = position, rms

    if best_position is None:
        raise ValueError("La trilateracion no converge a una posicion finita")
    return best_position, best_rms


def _start_points(anchors_xy: np.ndarray, initial_guess: np.ndarray | None) -> list[np.ndarray]:
    """Puntos de arranque para el solver, sin repetidos.

    Levenberg-Marquardt es un optimizador local; una geometria alargada puede
    presentar minimos locales. Arrancar solo desde el centroide o desde la ultima posicion puede
    dejar el ajuste atrapado en el minimo equivocado, y si esa posicion se
    rechaza por RMS la semilla nunca se actualiza y el tag queda encallado.
    Se prueban varios arranques y se conserva el de menor residuo.
    """
    candidates = []
    if initial_guess is not None:
        candidates.append(np.asarray(initial_guess, dtype=float))
    candidates.append(anchors_xy.mean(axis=0))
    candidates.extend(anchors_xy)
    low = anchors_xy.min(axis=0)
    high = anchors_xy.max(axis=0)
    candidates.extend([
        np.array([low[0], low[1]]), np.array([low[0], high[1]]),
        np.array([high[0], low[1]]), np.array([high[0], high[1]]),
    ])

    unique: list[np.ndarray] = []
    for candidate in candidates:
        if candidate.shape != (2,) or not np.isfinite(candidate).all():
            continue
        x, y = candidate.tolist()
        if not any(abs(x - kept[0]) <= 1e-9 and abs(y - kept[1]) <= 1e-9 for kept in unique):
            unique.append(candidate)
    return unique

from __future__ import annotations

import numpy as np


class KalmanFilter2D:
    def __init__(self, process_noise: float = 0.5, measurement_noise: float = 0.3):
        self.q = process_noise       # densidad de aceleración blanca (m/s^1.5)
        self.r = measurement_noise   # ruido de medida (m)
        self.x: np.ndarray | None = None  # estado [x, y, vx, vy]
        self.P: np.ndarray | None = None
        self._H = np.array([[1, 0, 0, 0], [0, 1, 0, 0]], dtype=float)

    def predict(self, dt: float) -> tuple[np.ndarray, np.ndarray]:
        """Estado y covarianza dt segundos después, sin modificar el filtro."""
        dt = max(dt, 1e-3)
        F = np.array([
            [1, 0, dt, 0],
            [0, 1, 0, dt],
            [0, 0, 1, 0],
            [0, 0, 0, 1],
        ], dtype=float)
        # Aceleración blanca en tiempo continuo: el ruido acumulado en un
        # intervalo es el mismo con una muestra que con diez.
        position, cross, velocity = dt**3 / 3, dt**2 / 2, dt
        Q = self.q**2 * np.array([
            [position, 0, cross, 0],
            [0, position, 0, cross],
            [cross, 0, velocity, 0],
            [0, cross, 0, velocity],
        ])
        return F @ self.x, F @ self.P @ F.T + Q

    def update(self, measurement: np.ndarray, dt: float) -> np.ndarray:
        """Incorpora una medida (x, y) tomada dt segundos después de la anterior.

        Devuelve la posición filtrada (x, y).
        """
        z = np.asarray(measurement, dtype=float)

        if self.x is None:
            self.x = np.array([z[0], z[1], 0.0, 0.0])
            self.P = np.diag([self.r**2, self.r**2, 1.0, 1.0])
            return self.x[:2].copy()

        self.x, self.P = self.predict(dt)

        R = np.eye(2) * self.r**2
        y = z - self._H @ self.x
        S = self._H @ self.P @ self._H.T + R
        K = self.P @ self._H.T @ np.linalg.inv(S)
        self.x = self.x + K @ y
        self.P = (np.eye(4) - K @ self._H) @ self.P

        return self.x[:2].copy()

    def track(
        self, measurement: np.ndarray, dt: float, max_innovation: float, timeout: float,
    ) -> np.ndarray | None:
        """Como update, pero contrasta antes la medida con la trayectoria.

        Hasta timeout segundos desde la última medida aceptada devuelve None, sin
        modificar el filtro, si la medida se aleja de la predicción más de
        max_innovation desviaciones típicas. Pasado ese tiempo nunca rechaza:
        conserva la velocidad si la medida encaja con seguir andando y, si no,
        reinicia el filtro en el punto medido.
        """
        if self.x is None:
            return self.update(measurement, dt)

        x, P = self.predict(dt)
        innovation = np.asarray(measurement, dtype=float) - x[:2]
        if dt <= timeout:
            S = P[:2, :2] + np.eye(2) * self.r**2
            if innovation @ np.linalg.solve(S, innovation) > max_innovation**2:
                return None
        else:
            # Encaja si la velocidad media del hueco se parece más a la estimada que a estar parado
            walked = np.linalg.norm(x[2:]) * dt
            if np.linalg.norm(innovation) > max(max_innovation * self.r, walked / 2):
                self.reset()
        return self.update(measurement, dt)

    def reset(self) -> None:
        self.x = None
        self.P = None

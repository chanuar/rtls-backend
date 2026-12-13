import unittest

import numpy as np
from scipy.optimize import least_squares

from rtls.positioning.trilateration import trilaterate

LAYOUTS = (
    [(6.2, 2.2), (7.37, 4.4), (0.0, 4.4), (0.0, 0.67)],
    [(6.5, 1.5), (8.0, 3.2), (1.7, 3.2), (0.0, 0.0)],
    [(12.0, 0.27), (1.6, 0.8), (1.6, 5.6), (12.4, 4.6)],
)


def reference_rms(anchors, distances):
    """Mejor residuo desde una malla densa con jacobiano numerico."""
    def residuals(point):
        return np.linalg.norm(anchors - point, axis=1) - distances
    low, high = anchors.min(axis=0) - 1, anchors.max(axis=0) + 1
    grid = [(x, y) for x in np.linspace(low[0], high[0], 5) for y in np.linspace(low[1], high[1], 4)]
    return min(float(np.sqrt(np.mean(least_squares(residuals, start, method="lm").fun ** 2))) for start in grid)


class SolverTest(unittest.TestCase):
    def test_random_rounds_reach_the_reference_minimum(self):
        rng = np.random.default_rng(19)
        for case in range(60):
            layout = np.array(LAYOUTS[case % len(LAYOUTS)])
            size = 3 + case % 2
            anchors = layout[rng.permutation(4)[:size]]
            point = rng.uniform(layout.min(axis=0) - 1, layout.max(axis=0) + 1)
            biased = rng.uniform(0, 2, size) * (rng.random(size) < 0.3)
            distances = np.maximum(
                np.linalg.norm(anchors - point, axis=1) + rng.normal(0, 0.1, size) + biased, 0.001)
            with self.subTest(case=case):
                _, rms = trilaterate(anchors, distances)
                self.assertLessEqual(rms, reference_rms(anchors, distances) + 1e-6)

    def test_starting_on_an_anchor_is_finite(self):
        anchors = np.array(LAYOUTS[0])
        for start in anchors:
            position, rms = trilaterate(anchors, np.linalg.norm(anchors - start, axis=1), initial_guess=start)
            np.testing.assert_allclose(position, start, atol=1e-5)
            self.assertLess(rms, 1e-5)


if __name__ == "__main__":
    unittest.main()

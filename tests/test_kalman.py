import unittest

import numpy as np

from rtls.positioning.kalman import KalmanFilter2D


class KalmanFilter2DTest(unittest.TestCase):
    def test_first_measurement_initialises_state_without_smoothing(self):
        kf = KalmanFilter2D()
        np.testing.assert_array_equal(kf.update(np.array([3.0, 1.5]), dt=0.0), [3.0, 1.5])
        np.testing.assert_array_equal(kf.x, [3.0, 1.5, 0.0, 0.0])

    def test_reset_discards_history(self):
        kf = KalmanFilter2D()
        kf.update(np.array([0.0, 0.0]), dt=0.0)
        kf.update(np.array([1.0, 1.0]), dt=1.0)
        kf.reset()
        np.testing.assert_array_equal(kf.update(np.array([5.0, 4.0]), dt=1.0), [5.0, 4.0])

    def test_noisy_jump_is_damped_toward_previous_track(self):
        kf = KalmanFilter2D(process_noise=0.5, measurement_noise=0.3)
        for _ in range(10):
            kf.update(np.array([2.0, 2.0]), dt=1.0)
        filtered = kf.update(np.array([4.0, 2.0]), dt=1.0)
        self.assertGreater(filtered[0], 2.0)
        self.assertLess(filtered[0], 4.0)
        self.assertAlmostEqual(filtered[1], 2.0)

    def test_tracks_constant_walking_velocity(self):
        kf = KalmanFilter2D()
        velocity = np.array([1.0, 0.5])
        for step in range(40):
            filtered = kf.update(velocity * step, dt=1.0)
        np.testing.assert_allclose(filtered, velocity * 39, atol=0.05)
        np.testing.assert_allclose(kf.x[2:], velocity, atol=0.05)


if __name__ == "__main__":
    unittest.main()

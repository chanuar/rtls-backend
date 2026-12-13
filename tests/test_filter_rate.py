import unittest

import numpy as np

from rtls.positioning.kalman import KalmanFilter2D


def overshoot_after_stopping(rate, speed=1.2):
    kf = KalmanFilter2D()
    walk = np.arange(20 * rate + 1) / rate * speed
    for x in walk:
        kf.update(np.array([x, 0.0]), dt=1 / rate)
    stopped = [kf.update(np.array([walk[-1], 0.0]), dt=1 / rate)[0] for _ in range(10 * rate)]
    return max(stopped) - walk[-1]


def still_jitter(rate, noise=0.1):
    rng = np.random.default_rng(0)
    kf = KalmanFilter2D()
    track = np.array([kf.update(rng.normal(0, noise, 2), dt=1 / rate) for _ in range(300 * rate)])
    return float(np.sqrt(np.mean(track[20 * rate:] ** 2)))


class FilterRateTest(unittest.TestCase):
    def test_overshoot_after_stopping_does_not_depend_on_sample_rate(self):
        for rate in (1, 5, 10):
            with self.subTest(rate=rate):
                self.assertAlmostEqual(overshoot_after_stopping(rate), 0.2, delta=0.03)

    def test_faster_sampling_does_not_add_jitter_to_a_still_tag(self):
        jitter = [still_jitter(rate) for rate in (1, 5, 10)]
        self.assertLess(jitter[0], 0.1)
        self.assertEqual(jitter, sorted(jitter, reverse=True))

    def test_prediction_does_not_depend_on_how_a_gap_is_split(self):
        whole, split = KalmanFilter2D(), KalmanFilter2D()
        for kf in (whole, split):
            kf.update(np.array([0.0, 0.0]), dt=0.0)
        _, expected = whole.predict(1.0)
        for _ in range(10):
            split.x, split.P = split.predict(0.1)
        np.testing.assert_allclose(split.P, expected)


if __name__ == "__main__":
    unittest.main()

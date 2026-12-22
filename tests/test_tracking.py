import unittest
from datetime import datetime, timedelta, timezone
from itertools import combinations
from unittest.mock import MagicMock, patch

import numpy as np

from rtls import config
from rtls.engine import Engine
from tests.support import anchor_rows, sent_positions

ANCHORS = {"A0": (6.2, 2.2, 0.8), "A1": (7.37, 4.4, 0.8),
           "A2": (0.0, 4.4, 0.8), "A3": (0.0, 0.67, 0.8)}
START = datetime(2026, 12, 12, tzinfo=timezone.utc)


class TrackingTest(unittest.TestCase):
    def setUp(self):
        self.restart()

    def restart(self):
        db = MagicMock(closed=False)
        db.cursor.return_value.__enter__.return_value.fetchall.return_value = anchor_rows(ANCHORS)
        with patch("rtls.engine.psycopg.connect", return_value=db), patch("rtls.engine.mqtt.Client"):
            self.engine = Engine()
        self.sequence = 0

    def send(self, seconds, point, longer=None, active=tuple(ANCHORS)):
        """Devuelve si la ronda produjo una posicion."""
        published = len(sent_positions(self.engine))
        self.sequence += 1
        self.engine._handle_cycle({
            "tag": "T0", "cycle": self.sequence, "ts": (START + timedelta(seconds=seconds)).isoformat(),
            "ranges": [{"anchor": anchor, "distance": float(np.linalg.norm(
                np.array(ANCHORS[anchor]) - [*point, config.TAG_HEIGHT])) + (2 if anchor == longer else 0)}
                for anchor in active],
        })
        return len(sent_positions(self.engine)) > published

    def walk(self, rate, seconds, speed=1.2):
        for step in range(int(seconds * rate) + 1):
            self.assertTrue(self.send(step / rate, (1 + speed * step / rate, 2)))
        return step / rate, 1 + speed * step / rate

    def velocity(self):
        return self.engine.filters["T0"].x[2:]

    def position(self):
        return self.engine.last_position["T0"]

    def test_lengthened_range_is_rejected_without_changing_state(self):
        for step in range(20):
            self.send(step / 10, (3, 2), active=("A0", "A1", "A3"))
        before = self.engine.filters["T0"]
        state, covariance = before.x.copy(), before.P.copy()
        with self.assertLogs("rtls.engine", "WARNING"):
            self.assertFalse(self.send(2.0, (3, 2), longer="A1", active=("A0", "A1", "A3")))
        np.testing.assert_array_equal(self.engine.filters["T0"].x, state)
        np.testing.assert_array_equal(self.engine.filters["T0"].P, covariance)
        self.assertEqual(self.engine.last_position_ts["T0"], (START + timedelta(seconds=1.9)).timestamp())
        self.assertTrue(self.send(2.1, (3, 2)))
        np.testing.assert_allclose(self.position(), (3, 2), atol=0.01)

    def test_one_lengthened_range_cannot_move_an_established_track_far(self):
        for size in (3, 4):
            for active in combinations(ANCHORS, size):
                for longer in active:
                    self.restart()
                    for step in range(30):
                        self.send(step / 10, (3, 2))
                    self.send(3.0, (3, 2), longer=longer, active=active)
                    with self.subTest(active=active, longer=longer):
                        self.assertLess(np.linalg.norm(self.position() - [3, 2]), 0.45)

    def test_bad_first_fix_does_not_lock_the_tag(self):
        for rate in (1, 10):
            for longer in ANCHORS:
                self.restart()
                active = tuple(a for a in ANCHORS if a != ("A2" if longer != "A2" else "A1"))
                self.send(0, (3, 2), longer=longer, active=active)
                for step in range(1, 4 * rate + 1):
                    self.send(step / rate, (3, 2))
                with self.subTest(rate=rate, longer=longer):
                    np.testing.assert_allclose(self.position(), (3, 2), atol=0.35)

    def test_real_move_is_accepted_within_the_track_timeout(self):
        for step in range(20):
            self.send(step / 10, (1, 2))
        accepted = [self.send(2 + step / 10, (6, 3)) for step in range(20)]
        self.assertFalse(accepted[0])
        self.assertLessEqual(accepted.index(True) / 10, config.TRACK_TIMEOUT_S)
        self.assertTrue(all(accepted[accepted.index(True):]))
        np.testing.assert_allclose(self.position(), (6, 3), atol=0.01)

    def test_return_to_the_same_place_after_a_gap_restarts_at_the_measurement(self):
        for rate, gap in ((1, 10), (10, 2), (10, 10)):
            self.restart()
            seconds, x = self.walk(rate, 4)
            with self.subTest(rate=rate, gap=gap):
                self.assertTrue(self.send(seconds + gap, (x, 2)))
                np.testing.assert_allclose(self.position(), (x, 2), atol=1e-3)
                np.testing.assert_allclose(self.velocity(), (0, 0), atol=1e-6)

    def test_continued_walk_after_a_gap_keeps_the_velocity(self):
        for rate, gap in ((1, 10), (10, 2), (10, 10)):
            self.restart()
            seconds, x = self.walk(rate, 4)
            with self.subTest(rate=rate, gap=gap):
                self.assertTrue(self.send(seconds + gap, (x + 1.2 * gap, 2)))
                np.testing.assert_allclose(self.velocity(), (1.2, 0), atol=0.1)

    def test_turning_back_and_stopping_at_walking_speed_is_accepted(self):
        for rate in (1, 5, 10):
            for after in (-1.2, 0.0):
                self.restart()
                seconds, x = self.walk(rate, 4)
                for step in range(1, 3 * rate + 1):
                    with self.subTest(rate=rate, after=after, step=step):
                        self.assertTrue(self.send(seconds + step / rate, (x + after * step / rate, 2)))


if __name__ == "__main__":
    unittest.main()

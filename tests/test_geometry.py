import unittest
from itertools import combinations
from unittest.mock import MagicMock, patch

import numpy as np

from rtls import config
from rtls.engine import Engine
from rtls.positioning.trilateration import trilaterate
from tests.support import anchor_rows, sent_positions

LAYOUTS = {
    "schema": [(6.2, 2.2), (7.37, 4.4), (0.0, 4.4), (0.0, 0.67)],
    "trial_2026_09_08": [(6.5, 1.5), (8.0, 3.2), (1.7, 3.2), (0.0, 0.0)],
    "trial_2026_09_08_02": [(12.0, 0.27), (1.6, 5.6), (1.6, 0.8), (12.4, 4.6)],
    "trial_2026_09_08_03": [(12.0, 0.27), (1.6, 0.8), (1.6, 5.6), (12.4, 4.6)],
}


class AnchorGeometryTest(unittest.TestCase):
    def test_nearly_collinear_anchors_are_rejected(self):
        layouts = {
            "exact": [(0, 0), (3, 0), (6, 0)],
            "three": [(0, 0), (3, 0.1), (6, 0)],
            "four": [(0, 0), (3, 0.1), (6, 0), (9, 0.1)],
        }
        for name, layout in layouts.items():
            anchors = np.array(layout, dtype=float)
            with self.subTest(name), self.assertRaisesRegex(ValueError, "colineal"):
                trilaterate(anchors, np.linalg.norm(anchors - [3, 2], axis=1))

    def test_rejection_ignores_orientation_origin_and_scale(self):
        line = np.array([(0, 0), (3, 0.1), (6, 0)])
        turn = np.array([[0.6, -0.8], [0.8, 0.6]])
        for anchors in (line @ turn + [20, -7], line * 5):
            with self.subTest(anchors=anchors.tolist()), self.assertRaisesRegex(ValueError, "colineal"):
                trilaterate(anchors, np.linalg.norm(anchors - [3, 2], axis=1))

    def test_documented_layouts_and_their_subsets_remain_usable(self):
        for name, layout in LAYOUTS.items():
            anchors = np.array(layout)
            for size in (3, 4):
                for active in combinations(range(4), size):
                    selected = anchors[list(active)]
                    point = np.array([4.0, 2.0])
                    with self.subTest(name, active=active):
                        actual, rms = trilaterate(selected, np.linalg.norm(selected - point, axis=1))
                        np.testing.assert_allclose(actual, point, atol=1e-5)
                        self.assertLess(rms, 1e-5)

    def test_round_with_nearly_collinear_anchors_keeps_tracking_state(self):
        layout = {"A0": (0.0, 0.0, 1.0), "A1": (3.0, 0.1, 1.0), "A2": (6.0, 0.0, 1.0), "A3": (3.0, 4.0, 1.0)}
        db = MagicMock(closed=False)
        db.cursor.return_value.__enter__.return_value.fetchall.return_value = anchor_rows(layout)
        with patch("rtls.engine.psycopg.connect", return_value=db), patch("rtls.engine.mqtt.Client"):
            engine = Engine()

        def send(sequence, anchors):
            engine._handle_cycle({
                "tag": "T0", "cycle": sequence, "ts": f"2026-12-12T10:00:0{sequence}+00:00",
                "ranges": [{"anchor": anchor, "distance": float(np.linalg.norm(
                    np.array(layout[anchor]) - [3.0, 2.0, config.TAG_HEIGHT]))} for anchor in anchors],
            })

        send(1, layout)
        before = engine.filters["T0"].x.copy()
        with self.assertLogs("rtls.engine", "WARNING") as logs:
            send(2, ("A0", "A1", "A2"))
        self.assertIn("colineal", logs.output[0])
        self.assertEqual(len(sent_positions(engine)), 1)
        np.testing.assert_array_equal(engine.filters["T0"].x, before)
        stored = db.cursor.return_value.__enter__.return_value.executemany.call_args.args[1]
        self.assertEqual(len(stored), 3)


if __name__ == "__main__":
    unittest.main()

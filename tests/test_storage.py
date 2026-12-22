import json
import unittest
from unittest.mock import MagicMock, patch

import numpy as np

from rtls import config
from rtls.engine import Engine
from tests.support import anchor_rows, sent_positions
from tests.test_mauwb import ANCHORS, cycle


class StorageTest(unittest.TestCase):
    def setUp(self):
        self.db = MagicMock(closed=False)
        self.cursor = self.db.cursor.return_value.__enter__.return_value
        self.cursor.fetchall.return_value = anchor_rows(ANCHORS)
        self.cursor.fetchone.return_value = (True,)
        with patch("rtls.engine.psycopg.connect", return_value=self.db), patch("rtls.engine.mqtt.Client"):
            self.engine = Engine()

    def test_full_message_is_stored_once_per_round(self):
        payload = {**cycle(), "firmware": "1.2"}
        self.engine._handle_cycle(payload)
        rows = self.cursor.executemany.call_args.args[1]
        self.assertEqual([row[1] for row in rows], list(ANCHORS))
        self.assertEqual(json.loads(rows[0][5]), payload)
        self.assertEqual([row[5] for row in rows[1:]], [None] * 3)

    def test_position_conflict_is_not_published_or_filtered(self):
        self.engine._handle_cycle(cycle())
        before = self.engine.filters["T0"].x.copy()
        self.cursor.rowcount = 0
        with self.assertLogs("rtls.engine", "WARNING") as logs:
            for sequence in range(2, 12):
                self.engine._handle_cycle(cycle((5.0, 3.0), sequence))
        self.assertEqual(len(logs.output), 1)
        self.assertEqual(len(sent_positions(self.engine)), 1)
        np.testing.assert_array_equal(self.engine.filters["T0"].x, before)
        np.testing.assert_allclose(self.engine.last_position["T0"], [4, 2], atol=1e-5)

    def test_round_is_ignored_while_another_engine_holds_the_lock(self):
        self.cursor.fetchone.return_value = (False,)
        with self.assertLogs("rtls.engine", "WARNING") as logs:
            for sequence in range(1, 11):
                self.engine._handle_cycle(cycle(sequence=sequence))
        self.assertEqual(len(logs.output), 1)
        self.cursor.executemany.assert_not_called()
        self.assertEqual(sent_positions(self.engine), [])
        self.assertNotIn("T0", self.engine.last_measurement_ts)
        self.cursor.fetchone.return_value = (True,)
        self.engine._handle_cycle(cycle(sequence=11))
        self.cursor.executemany.assert_called_once()
        self.assertEqual(len(sent_positions(self.engine)), 1)

    def test_non_finite_estimate_is_not_stored_published_or_kept(self):
        with patch.object(config, "KF_PROCESS_NOISE", float("nan")):
            self.engine._handle_cycle(cycle())
            before = self.engine.filters["T0"].x.copy()
            self.cursor.execute.reset_mock()
            with self.assertLogs("rtls.engine", "WARNING"):
                self.engine._handle_cycle(cycle(sequence=2))
        self.assertFalse([call for call in self.cursor.execute.call_args_list
                          if "INSERT INTO positions" in call.args[0]])
        self.assertEqual(self.cursor.executemany.call_count, 2)
        self.assertEqual(len(sent_positions(self.engine)), 1)
        np.testing.assert_array_equal(self.engine.filters["T0"].x, before)
        np.testing.assert_allclose(self.engine.last_position["T0"], [4, 2], atol=1e-5)


if __name__ == "__main__":
    unittest.main()

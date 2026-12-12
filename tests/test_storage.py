import json
import unittest
from unittest.mock import MagicMock, patch

import numpy as np

from rtls import config
from rtls.engine import Engine
from tests.test_mauwb import ANCHORS, cycle


class StorageTest(unittest.TestCase):
    def setUp(self):
        self.db = MagicMock(closed=False)
        self.cursor = self.db.cursor.return_value.__enter__.return_value
        self.cursor.fetchall.return_value = [(anchor, *xyz) for anchor, xyz in ANCHORS.items()]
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
        self.engine.mqtt.publish.assert_called_once()
        np.testing.assert_array_equal(self.engine.filters["T0"].x, before)
        np.testing.assert_allclose(self.engine.last_position["T0"], [4, 2], atol=1e-5)


if __name__ == "__main__":
    unittest.main()

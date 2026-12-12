import json
import unittest
from unittest.mock import MagicMock, patch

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


if __name__ == "__main__":
    unittest.main()

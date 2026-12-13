import json
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np

from rtls import config
from rtls.engine import Engine

ANCHORS = {"A0": (6.2, 2.2, 0.8), "A1": (7.37, 4.4, 0.8),
           "A2": (0.0, 4.4, 0.8), "A3": (0.0, 0.67, 0.8)}
START = datetime(2026, 8, 17, tzinfo=timezone.utc)


def at(seconds):
    return START + timedelta(seconds=seconds)


def distance(anchor, position=(4.0, 2.0)):
    return float(np.linalg.norm(np.array(ANCHORS[anchor]) - [*position, config.TAG_HEIGHT]))


def cycle(number, seconds, tag="T0"):
    return {"tag": tag, "cycle": number, "ts": at(seconds).isoformat(),
            "ranges": [{"anchor": anchor, "distance": distance(anchor)} for anchor in ANCHORS]}


def legacy(anchor, seconds, tag="T0"):
    return {"tag": tag, "anchor": anchor, "distance": distance(anchor), "ts": at(seconds).isoformat()}


def database():
    db = MagicMock(closed=False)
    db.cursor.return_value.__enter__.return_value.fetchall.return_value = [
        (anchor, *xyz) for anchor, xyz in ANCHORS.items()]
    return db


class EngineCase(unittest.TestCase):
    def setUp(self):
        self.db = database()
        with patch("rtls.engine.psycopg.connect", return_value=self.db), patch("rtls.engine.mqtt.Client"):
            self.engine = Engine()
        patcher = patch("rtls.engine.datetime", wraps=datetime)
        self.clock = patcher.start()
        self.addCleanup(patcher.stop)

    def receive(self, payload, clock):
        self.clock.now.return_value = at(clock)
        message = SimpleNamespace(payload=json.dumps(payload).encode(), topic=config.TOPIC_RANGES)
        self.engine._on_message(None, None, message)

    @property
    def stored(self):
        calls = self.db.cursor.return_value.__enter__.return_value.executemany.call_args_list
        return [(row[1], (row[2] - START).total_seconds()) for call in calls for row in call.args[1]]

    @property
    def stored_rounds(self):
        return [seconds for anchor, seconds in self.stored if anchor == "A0"]

    @property
    def published(self):
        return [(datetime.fromisoformat(json.loads(call.args[1])["ts"]) - START).total_seconds()
                for call in self.engine.mqtt.publish.call_args_list]


class TagTopicTest(EngineCase):
    def test_tag_that_is_not_one_topic_level_changes_nothing(self):
        for tag in ("T+", "#", "T/0", "T\0", "T\x01"):
            for payload in (cycle(1, 1, tag), legacy("A0", 1, tag)):
                with self.subTest(tag=tag, legacy="anchor" in payload):
                    with self.assertLogs("rtls.engine", "ERROR"):
                        self.receive(payload, 1)
                    self.assertEqual(self.stored, [])
                    self.assertEqual(self.published, [])
                    self.assertFalse(self.engine.buffer)
                    self.assertFalse(self.engine.last_measurement_ts)

    def test_tag_with_spaces_and_accents_is_accepted(self):
        self.receive(cycle(1, 1, "Carro almacén 1"), 1)
        self.engine.mqtt.publish.assert_called_once()
        self.assertEqual(self.engine.mqtt.publish.call_args.args[0],
                         f"{config.TOPIC_POSITIONS}/Carro almacén 1")


if __name__ == "__main__":
    unittest.main()

import json
import socket
import threading
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import psycopg

from rtls import config
from rtls.engine import Engine
from tests.support import anchor_rows, sent_positions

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
    db.cursor.return_value.__enter__.return_value.fetchall.return_value = anchor_rows(ANCHORS)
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
        return [(datetime.fromisoformat(position["ts"]) - START).total_seconds()
                for position in sent_positions(self.engine)]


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
        self.assertEqual(len(sent_positions(self.engine)), 1)
        self.assertEqual([call.args[0] for call in self.engine.mqtt.publish.call_args_list],
                         [f"{config.TOPIC_POSITIONS}/Carro almacén 1", f"{config.TOPIC_DIAGNOSTICS}/Carro almacén 1"])


class OrderTest(EngineCase):
    def test_sender_slightly_ahead_is_dated_at_receipt(self):
        for number, clock in enumerate((1.0, 1.1, 1.2)):
            self.receive(cycle(number, clock + 0.5), clock)
        self.assertEqual(self.stored_rounds, [1.0, 1.1, 1.2])
        self.assertEqual(self.published, [1.0, 1.1, 1.2])

    def test_sender_slightly_ahead_keeps_order_between_rounds(self):
        self.receive(cycle(10, 2.0), 1.0)
        self.receive(cycle(9, 1.9), 1.1)
        self.receive(cycle(10, 2.0), 1.2)
        self.assertEqual(self.stored_rounds, [1.0])
        self.assertEqual(self.published, [1.0])

    def test_sender_slightly_ahead_keeps_order_between_legacy_ranges(self):
        self.receive(legacy("A0", 2.0), 1.0)
        self.receive(legacy("A0", 2.0), 1.1)
        self.receive(legacy("A1", 1.9), 1.2)
        self.assertEqual(self.stored, [("A0", 1.0)])
        self.receive(legacy("A1", 2.1), 1.3)
        self.receive(legacy("A2", 2.2), 1.4)
        self.assertEqual(self.published, [1.4])

    def test_legacy_ranges_with_one_timestamp_ahead_give_one_position(self):
        for offset, anchor in enumerate(ANCHORS):
            self.receive(legacy(anchor, 1.5), 1 + offset / 1000)
        self.assertEqual(self.published, [1.002])
        for offset, anchor in enumerate(ANCHORS):
            self.receive(legacy(anchor, 2.5), 2 + offset / 1000)
        self.assertEqual(self.published, [1.002, 2.0])

    def test_sender_far_ahead_does_not_block_following_rounds(self):
        with self.assertLogs("rtls.engine", "WARNING"):
            self.receive(cycle(1, 600), 1)
        for number in range(2, 7):
            self.receive(cycle(number, number), number)
        self.assertEqual(self.stored_rounds, [2, 3, 4, 5, 6])
        self.assertEqual(self.published, [2, 3, 4, 5, 6])

    def test_discards_are_logged_without_flooding(self):
        self.receive(cycle(1, 100), 100)
        cases = {"anterior": cycle(2, 50), "repetido": cycle(1, 100.5), "futuro": cycle(3, 900)}
        for text, payload in cases.items():
            with self.subTest(text), patch("rtls.engine.time.monotonic") as monotonic, \
                    self.assertLogs("rtls.engine", "WARNING") as logs:
                for tick in range(101):
                    monotonic.return_value = 1000 + tick / 10
                    self.receive(payload, 101)
                self.assertEqual(len(logs.output), 2)
                self.assertIn(text, logs.output[0])
                self.assertIn("T0", logs.output[0])
                self.assertIn("descartadas: 100,", logs.output[1])


class ClockGoingBackTest(EngineCase):
    def test_rounds_resume_after_clock_goes_back(self):
        self.receive(cycle(1, 599), 599)
        self.receive(cycle(2, 600), 600)
        with self.assertLogs("rtls.engine", "WARNING") as logs:
            self.receive(cycle(3, 1), 1)
        self.assertIn("reloj", logs.output[0])
        self.receive(cycle(4, 2), 2)
        self.assertEqual(self.stored_rounds, [599, 600, 1, 2])
        self.assertEqual(self.published, [599, 600, 1, 2])
        raw = json.loads(self.db.cursor.return_value.__enter__.return_value
                         .executemany.call_args_list[2].args[1][0][5])
        self.assertEqual(raw["ts"], at(1).isoformat())

    def test_recovered_tag_starts_from_a_clean_filter(self):
        self.receive(cycle(1, 600), 600)
        self.engine.filters["T0"].x[:] = [50, 50, 9, 9]
        self.engine.last_position["T0"] = np.array([50.0, 50.0])
        self.receive(cycle(2, 1), 1)
        np.testing.assert_allclose(self.engine.last_position["T0"], [4, 2], atol=1e-5)

    def test_legacy_ranges_resume_after_clock_goes_back(self):
        for offset, anchor in enumerate(("A0", "A1", "A2")):
            self.receive(legacy(anchor, 600 + offset / 10), 601)
        for offset, anchor in enumerate(("A0", "A1", "A2")):
            self.receive(legacy(anchor, 1 + offset / 10), 2)
        self.assertEqual(self.published, [600.2, 1.2])

    def test_recovery_keeps_rejecting_old_and_repeated_rounds(self):
        self.receive(cycle(1, 600), 600)
        self.receive(cycle(2, 10), 10)
        self.receive(cycle(2, 10), 10.1)
        self.receive(cycle(1, 9), 10.2)
        self.receive(cycle(1, 600), 10.3)
        self.assertEqual(self.stored_rounds, [600, 10])

    def test_recovery_only_affects_the_tag_dated_after_the_clock(self):
        self.receive(cycle(1, 5, "T1"), 5)
        self.receive(cycle(1, 600), 600)
        self.receive(cycle(2, 6), 6)
        self.receive(cycle(2, 4, "T1"), 6)
        self.assertEqual(self.stored_rounds, [5, 600, 6])

    def test_step_within_tolerance_waits_for_the_clock(self):
        self.receive(cycle(1, 10), 10)
        with self.assertLogs("rtls.engine", "WARNING") as logs:
            self.receive(cycle(2, 9), 9)
        self.assertIn("anterior", logs.output[0])
        self.receive(cycle(3, 10.1), 10.1)
        self.assertEqual(self.stored_rounds, [10, 10.1])

    def test_old_round_with_a_healthy_clock_never_resets_the_tag(self):
        self.receive(cycle(1, 600), 600)
        self.receive(cycle(2, 1), 600.1)
        self.receive(legacy("A0", 1), 600.2)
        self.assertEqual(self.stored_rounds, [600])
        self.assertEqual(self.engine.last_cycle["T0"], "1")


class CycleNumberTest(EngineCase):
    def test_retransmission_with_a_new_date_is_discarded(self):
        self.receive(cycle(7, 10), 10)
        self.receive(cycle(7, 10.5), 10.5)
        self.assertEqual(self.stored_rounds, [10])

    def test_number_repeated_after_a_counter_restart_is_a_new_round(self):
        self.receive(cycle(0, 10), 10)
        self.receive(cycle(0, 910), 910)
        self.receive(cycle(1, 911), 911)
        self.assertEqual(self.stored_rounds, [10, 910, 911])
        self.assertEqual(self.published, [10, 910, 911])


class StartupTest(unittest.TestCase):
    def test_first_database_connection_is_bounded_and_retried(self):
        db = database()
        failures = [psycopg.OperationalError("connection refused"), psycopg.errors.ConnectionTimeout("expired")]
        with patch("rtls.engine.psycopg.connect", side_effect=[*failures, db]) as connect, \
                patch("rtls.engine.time.sleep") as sleep, patch("rtls.engine.mqtt.Client"), \
                self.assertLogs("rtls.engine", "WARNING") as logs:
            engine = Engine()
        self.assertEqual(len(logs.output), 2)
        self.assertIn("connection refused", logs.output[0])
        self.assertEqual(sleep.call_count, 2)
        for call in connect.call_args_list:
            self.assertGreater(call.kwargs["connect_timeout"], 0)
        self.assertEqual(engine.anchors, ANCHORS)

    def test_connection_lost_while_loading_anchors_is_retried(self):
        lost, db = database(), database()
        lost.cursor.side_effect = psycopg.OperationalError("server closed the connection")
        with patch("rtls.engine.psycopg.connect", side_effect=[lost, db]), \
                patch("rtls.engine.time.sleep"), patch("rtls.engine.mqtt.Client"), \
                self.assertLogs("rtls.engine", "WARNING"):
            engine = Engine()
        lost.close.assert_called_once()
        self.assertIs(engine.db, db)

    def test_empty_anchor_table_is_an_error(self):
        db = database()
        db.cursor.return_value.__enter__.return_value.fetchall.return_value = []
        with patch("rtls.engine.psycopg.connect", return_value=db), patch("rtls.engine.mqtt.Client"), \
                patch("rtls.engine.time.sleep") as sleep, self.assertRaisesRegex(RuntimeError, "anchors"):
            Engine()
        sleep.assert_not_called()

    def test_engine_waits_for_a_broker_that_starts_later(self):
        broker = socket.socket()
        self.addCleanup(broker.close)
        broker.bind(("127.0.0.1", 0))
        broker.settimeout(15)
        with patch("rtls.engine.psycopg.connect", return_value=database()):
            engine = Engine()
        runner = threading.Thread(target=engine.run, daemon=True)
        with patch.object(config, "MQTT_HOST", "127.0.0.1"), \
                patch.object(config, "MQTT_PORT", broker.getsockname()[1]), \
                self.assertLogs("rtls.engine", "WARNING") as logs:
            runner.start()
            runner.join(4)
            self.assertTrue(runner.is_alive())
            self.assertIn("MQTT", logs.output[0])
            broker.listen()
            connection, _ = broker.accept()
            with connection:
                connection.settimeout(5)
                self.assertEqual(connection.recv(1), b"\x10")
                engine.mqtt.disconnect()
        runner.join(5)
        self.assertFalse(runner.is_alive())

    def test_rejected_mqtt_connection_is_reported_and_not_subscribed(self):
        with patch("rtls.engine.psycopg.connect", return_value=database()), patch("rtls.engine.mqtt.Client"):
            engine = Engine()
        client = MagicMock()
        with self.assertLogs("rtls.engine", "WARNING") as logs:
            engine._on_connect(client, None, None, SimpleNamespace(is_failure=True), None)
        self.assertIn("MQTT", logs.output[0])
        client.subscribe.assert_not_called()
        engine._on_connect(client, None, None, SimpleNamespace(is_failure=False), None)
        client.subscribe.assert_called_once_with(config.TOPIC_RANGES)


if __name__ == "__main__":
    unittest.main()

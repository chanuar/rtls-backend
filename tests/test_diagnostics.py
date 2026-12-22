import json
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from rtls import config
from rtls.calibration import Calibration
from tests.support import sent_diagnostics, sent_positions
from tests.test_engine_ingest import ANCHORS, EngineCase, cycle, legacy


class DiagnosticTest(EngineCase):
    def last(self):
        return sent_diagnostics(self.engine)[-1]

    def stored_cycles(self):
        execute = self.db.cursor.return_value.__enter__.return_value.execute
        return [call.args[1] for call in execute.call_args_list if "INSERT INTO cycles" in call.args[0]]

    def test_accepted_round_explains_every_range(self):
        self.receive({**cycle(1, 1), "source": "gateway"}, 1)
        diagnostic = self.last()
        self.assertEqual((diagnostic["outcome"], diagnostic["cycle"], diagnostic["source"]), ("accepted", "1", "gateway"))
        self.assertEqual([item["anchor"] for item in diagnostic["ranges"]], list(ANCHORS))
        for item in diagnostic["ranges"]:
            self.assertTrue(item["used"])
            self.assertAlmostEqual(item["residual"], 0, places=3)
        position = sent_positions(self.engine)[-1]
        self.assertEqual(diagnostic["position"], {"x": position["x"], "y": position["y"]})
        self.assertEqual(diagnostic["calibration"], 1)
        self.assertEqual(self.stored_cycles()[0][5], "accepted")

    def test_each_rejection_has_its_reason_and_keeps_the_filter(self):
        self.receive(cycle(1, 1), 1)
        before = self.engine.filters["T0"].x.copy()
        few = cycle(2, 2)
        few["ranges"] = few["ranges"][:2]
        impossible = cycle(3, 3)
        for item in impossible["ranges"][:2]:
            item["distance"] = 0.01
        residual = cycle(4, 4)
        residual["ranges"][0]["distance"] += 20
        for payload, seconds, outcome in ((few, 2, "insufficient_anchors"), (impossible, 3, "insufficient_anchors"),
                                          (residual, 4, "excessive_residual")):
            with self.subTest(seconds=seconds):
                self.receive(payload, seconds)
                self.assertEqual(self.last()["outcome"], outcome)
                self.assertIsNone(self.last()["position"])
                self.assertTrue(self.last()["message"])
                self.assertEqual(self.stored_cycles()[-1][5], outcome)
        self.assertEqual([item["reason"] for item in sent_diagnostics(self.engine)[-2]["ranges"]],
                         ["impossible_range", "impossible_range", None, None])
        self.assertIsNotNone(self.last()["raw"])
        self.assertEqual(self.engine.filters["T0"].x.tolist(), before.tolist())
        self.assertEqual(len(sent_positions(self.engine)), 1)
        self.assertEqual(self.engine.health()["outcomes"],
                         {"accepted": 1, "insufficient_anchors": 2, "excessive_residual": 1})

    def test_messages_that_are_not_a_round_are_reported_but_not_stored(self):
        self.receive(cycle(1, 5), 5)
        unknown = cycle(2, 6)
        unknown["ranges"][0]["anchor"] = "A9"
        for payload, outcome in ((cycle(2, 4), "stale"), (cycle(1, 5.5), "repeated"), (cycle(3, 900), "future"),
                                 (unknown, "invalid_input")):
            with self.subTest(outcome):
                self.receive(payload, 6)
                self.assertEqual(self.last()["outcome"], outcome)
        self.assertIn("A9", self.last()["message"])
        health = self.engine.health()
        self.assertEqual(health["last_discard"], "invalid_input")
        self.assertIsNotNone(datetime.fromisoformat(health["last_discard_at"]).tzinfo)
        self.assertEqual(len(self.stored_cycles()), 1)

    def test_message_without_a_usable_tag_is_only_counted(self):
        for payload in ([], {"tag": "T/0"}, {"cycle": 1}):
            self.receive(payload, 1)
        self.assertEqual(sent_diagnostics(self.engine), [])
        self.assertEqual(self.engine.health()["outcomes"], {"invalid_input": 3})

    def test_waiting_engine_reports_nothing(self):
        self.db.cursor.return_value.__enter__.return_value.fetchone.return_value = (False,)
        self.receive(cycle(1, 1), 1)
        self.receive({"tag": "T0", "ranges": []}, 2)
        self.engine.mqtt.publish.assert_not_called()
        self.assertTrue(self.engine.health()["standby"])

    def test_legacy_ranges_store_their_position_without_a_cycle_number(self):
        for offset, anchor in enumerate(("A0", "A1", "A2")):
            self.receive(legacy(anchor, 1 + offset / 10), 2)
        self.assertEqual([row[2] for row in self.stored_cycles()], [None])

    def test_untrusted_source_is_not_forwarded(self):
        for second, source in enumerate((7, "a\nb", None), 1):
            self.receive({**cycle(second, second), "source": source}, second)
            self.assertEqual(self.last()["outcome"], "accepted")
            self.assertIsNone(self.last()["source"])

    def test_tag_height_comes_from_the_calibration(self):
        self.receive(cycle(1, 1), 1)
        self.assertEqual(self.last()["raw"]["rms"], 0)
        with patch.object(self.engine, "_load_calibration",
                          return_value=Calibration(4, config.TAG_HEIGHT + 0.8, ANCHORS)):
            self.receive(cycle(2, 2), 2)
        self.assertGreater(self.last()["raw"]["rms"], 0.01)
        self.assertEqual(self.last()["calibration"], 4)

    def test_heartbeat_does_not_share_the_connection_that_a_query_can_block(self):
        with patch("rtls.engine.mqtt.Client") as client, patch("rtls.engine.Heartbeat") as heartbeat:
            self.engine.run()
        self.assertIs(heartbeat.call_args.args[0], client.return_value)
        self.assertIsNot(client.return_value, self.engine.mqtt)
        client.return_value.loop_stop.assert_called_once()

    def test_health_is_plain_json(self):
        self.engine.mqtt.is_connected.return_value = True
        self.receive(cycle(1, 1), 1)
        health = json.loads(json.dumps(self.engine.health()))
        self.assertEqual(health["last_round_at"], datetime(2026, 8, 17, 0, 0, 1, tzinfo=timezone.utc).isoformat())
        self.assertEqual(health["busy_s"], 0)
        self.assertEqual(health["settings"]["max_rms"], config.MAX_RMS)


if __name__ == "__main__":
    unittest.main()

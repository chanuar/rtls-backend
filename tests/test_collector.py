import json
import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from rtls.merging import CLOCK_BUCKET_S, REMEMBER_CLOSED_S, AnchorClock, RoundMerger, parse_report
from tools.collector import Collector

WINDOW = 0.06
NOW = datetime(2027, 1, 1, 12, tzinfo=timezone.utc)


def body(distances, cycle=1, tag="T0", uptime_ms=1000, **extra):
    return {"tag": tag, "cycle": cycle, "uptime_ms": uptime_ms,
            "ranges": [{"anchor": anchor, "distance": distance} for anchor, distance in distances.items()], **extra}


def report(anchor, distances, **options):
    return parse_report(anchor, body(distances, **options))


def distances(merged):
    return {item["anchor"]: item["distance"] for item in merged.ranges}


class MergerTest(unittest.TestCase):
    def setUp(self):
        self.merger = RoundMerger(WINDOW)

    def test_own_distances_become_one_round(self):
        for index, anchor in enumerate(("A3", "A0", "A5")):
            self.assertTrue(self.merger.add(report(anchor, {anchor: index + 1.0}), 10.0, 10.0 + index / 100))
        self.assertEqual(self.merger.due(10.0 + WINDOW - 0.001), [])
        [merged] = self.merger.due(10.0 + WINDOW + 0.001)
        self.assertEqual(distances(merged), {"A0": 2.0, "A3": 1.0, "A5": 3.0})
        self.assertEqual((merged.reporters, merged.measured, merged.conflicts), (["A0", "A3", "A5"], 10.0, 0))

    def test_same_complete_round_heard_twice_counts_once(self):
        heard = {"A0": 1.0, "A1": 2.0, "A2": 3.0}
        self.merger.add(report("A0", heard), 10.0, 10.0)
        self.merger.add(report("A1", heard), 10.0, 10.02)
        [merged] = self.merger.due(11.0)
        self.assertEqual((distances(merged), merged.conflicts), (heard, 0))

    def test_an_anchor_is_trusted_about_its_own_distance_in_any_order(self):
        for order in (("A0", "A1"), ("A1", "A0")):
            with self.subTest(order=order):
                merger = RoundMerger(WINDOW)
                heard = {"A0": {"A0": 1.0, "A1": 9.0}, "A1": {"A1": 2.0}}
                for anchor in order:
                    merger.add(report(anchor, heard[anchor]), 10.0, 10.0)
                [merged] = merger.due(11.0)
                self.assertEqual((distances(merged), merged.conflicts), ({"A0": 1.0, "A1": 2.0}, 1))

    def test_late_report_neither_reopens_nor_changes_a_closed_round(self):
        self.merger.add(report("A0", {"A0": 1.0}), 10.0, 10.0)
        self.assertEqual(len(self.merger.due(10.07)), 1)
        self.assertFalse(self.merger.add(report("A1", {"A1": 1.0}), 10.01, 10.07))
        self.assertFalse(self.merger.add(report("A1", {"A1": 1.0}, cycle=2), 10.0, 10.2))
        self.assertEqual(self.merger.due(12.0), [])

    def test_cycle_number_can_be_reused_after_the_counter_wraps(self):
        self.merger.add(report("A0", {"A0": 1.0}), 10.0, 10.0)
        self.merger.due(10.1)
        later = 10.1 + REMEMBER_CLOSED_S
        self.merger.due(later)
        self.assertTrue(self.merger.add(report("A0", {"A0": 1.0}), later, later))

    def test_rounds_leave_in_measurement_order_and_tags_stay_apart(self):
        self.merger.add(report("A0", {"A0": 1.0}, cycle=2), 10.03, 10.03)
        self.merger.add(report("A1", {"A1": 1.0}, cycle=1), 10.0, 10.05)
        self.merger.add(report("A1", {"A1": 4.0}, cycle=1, tag="T1"), 10.01, 10.05)
        self.assertEqual([(m.tag, m.cycle) for m in self.merger.due(11.0)], [("T0", 1), ("T1", 1), ("T0", 2)])

    def test_invalid_reports_are_rejected(self):
        good = body({"A0": 1.0})
        twice = [{"anchor": "A0", "distance": 1}, {"anchor": "A0", "distance": 2}]
        for change in ({"tag": ""}, {"tag": "T/0"}, {"cycle": True}, {"cycle": "1"}, {"cycle": -1}, {"uptime_ms": -1},
                       {"uptime_ms": 1.5}, {"uptime_ms": None}, {"ranges": []}, {"ranges": {}}, {"ranges": [1]},
                       {"ranges": twice}, {"ranges": [{"anchor": "A0", "distance": 0}]},
                       {"ranges": [{"anchor": "A0", "distance": float("nan")}]},
                       {"ranges": [{"anchor": "A0", "distance": 1, "rssi": float("inf")}]},
                       {"ranges": [{"anchor": f"A{n}", "distance": 1} for n in range(9)]}):
            with self.subTest(change=change):
                publisher = MagicMock()
                collector = Collector(publisher, "reports", WINDOW)
                collector.receive(1.0, "reports/A0", json.dumps({**good, **change}).encode())
                self.assertEqual((collector.invalid, collector.anchors), (1, {}))


class ClockTest(unittest.TestCase):
    def test_network_delay_does_not_move_the_measurement(self):
        clock = AnchorClock()
        clock.measured(1.0, 101.0)
        measured, restarted = clock.measured(2.0, 102.5)
        self.assertAlmostEqual(measured, 102.0)
        self.assertFalse(restarted)

    def test_restart_starts_a_new_reference(self):
        clock = AnchorClock()
        clock.measured(500.0, 600.0)
        self.assertEqual(clock.measured(1.0, 620.0), (620.0, True))

    def test_reference_follows_crystal_drift(self):
        clock = AnchorClock()
        drift = 1 + 100e-6
        for second in range(3600):
            arrival = float(second)
            measured, _ = clock.measured(second / drift, arrival)
            self.assertLess(abs(arrival - measured), 2 * CLOCK_BUCKET_S * 110e-6)


class CollectorTest(unittest.TestCase):
    def setUp(self):
        self.publisher = MagicMock()
        self.publisher.health.return_value = {"source": "collector"}
        self.collector = Collector(self.publisher, "rtls/reports", WINDOW)
        self.now = 100.0
        for target, value in (("tools.collector.time.monotonic", lambda: self.now),):
            patcher = patch(target, side_effect=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch("tools.collector.datetime", wraps=datetime)
        patcher.start().now.return_value = NOW
        self.addCleanup(patcher.stop)

    def send(self, topic, data, arrival):
        self.collector.receive(arrival, f"rtls/reports/{topic}", json.dumps(data).encode())

    def test_published_round_keeps_the_engine_contract(self):
        self.send("A0", body({"A0": 1.5}, cycle=7), 99.9)
        self.send("A4", body({"A4": 2.5}, cycle=7), 99.91)
        self.collector.inbox.put((99.92, "rtls/reports/A4/status", b'{"uptime_ms": 1020}'))
        self.collector.step()
        sent = self.publisher.publish.call_args.args[0]
        self.assertEqual(sent, {"tag": "T0", "cycle": 7, "ts": "2027-01-01T11:59:59.900000+00:00",
                                "ranges": [{"anchor": "A0", "distance": 1.5}, {"anchor": "A4", "distance": 2.5}],
                                "source": "collector", "reporters": ["A0", "A4"]})

    def test_report_held_by_the_network_is_not_dated_as_new(self):
        self.send("A0", body({"A0": 1.0}, cycle=1, uptime_ms=1000), 90.0)
        self.send("A0", body({"A0": 1.0}, cycle=9, uptime_ms=2000), 94.0)
        state = self.collector.anchors["A0"]
        self.assertEqual((state.reports, state.late), (2, 1))

    def test_status_shows_an_anchor_that_hears_no_tag(self):
        self.send("A5/status", {"uptime_ms": 5}, 99.0)
        anchor = self.collector.health()["anchors"]["A5"]
        self.assertEqual((anchor["seen_at"], anchor["last_report_at"], anchor["link"]), (NOW.isoformat(), None, None))
        self.assertEqual(self.collector.invalid, 0)

    def test_status_tells_which_network_the_anchor_uses(self):
        for link in ("ethernet", "wifi"):
            self.send("A5/status", {"uptime_ms": 5, "link": link}, 99.0)
            self.send("A5", body({"A5": 1.0}), 99.0)
            self.assertEqual(self.collector.health()["anchors"]["A5"]["link"], link)

    def test_noise_is_counted_and_does_not_stop_the_collector(self):
        for topic, payload in (("A0", b"{"), ("A0", b"[]"), ("A0", b"\xff"), ("A0/otro", b"{}"), ("", b"{}"),
                               ("A0/status", b"{}"), ("A0/status", b'{"uptime_ms": 1, "link": []}'),
                               ("A0", b" " * 5000)):
            self.collector.receive(1.0, f"rtls/reports/{topic}", payload)
        self.assertEqual(self.collector.invalid, 8)
        self.assertEqual(self.collector.anchors, {})


if __name__ == "__main__":
    unittest.main()

import json
import os
import runpy
import unittest
from itertools import combinations
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import numpy as np
import psycopg

from rtls import config
from rtls.api import _on_mqtt_connect
from rtls.calibration import Calibration
from rtls.engine import Engine, _timestamp
from rtls.positioning.trilateration import project_to_2d, trilaterate
from tools.mauwb_gateway import parse_at_range
from tools.simulator import WalkingTag
from tests.support import anchor_rows, sent_positions


ANCHORS = {"A0": (6.2, 2.2, 0.8), "A1": (7.37, 4.4, 0.8),
           "A2": (0.0, 4.4, 0.8), "A3": (0.0, 0.67, 0.8)}
START = datetime(2026, 8, 17, tzinfo=timezone.utc)


def cycle(position=(4.0, 2.0), sequence=1):
    return {"tag": "T0", "cycle": sequence,
            "ts": (START + timedelta(seconds=sequence)).isoformat(),
            "ranges": [{"anchor": anchor, "distance": float(np.linalg.norm(
                np.array(xyz) - [*position, config.TAG_HEIGHT]))}
                for anchor, xyz in ANCHORS.items()]}


class MaUWBTest(unittest.TestCase):
    def setUp(self):
        self.db = MagicMock(closed=False)
        self.db.cursor.return_value.__enter__.return_value.fetchall.return_value = anchor_rows(ANCHORS)
        with patch("rtls.engine.psycopg.connect", return_value=self.db), patch("rtls.engine.mqtt.Client"):
            self.engine = Engine()

    def test_parser_supports_current_and_rssiless_firmware(self):
        parsed = parse_at_range("AT+RANGE=tid:0,mask:03,seq:182,range:(232,401,0,0),"
                                "rssi:(-79.80,-81.10,0,0),ancid:(0,1,-1,-1)")
        self.assertEqual(parsed["tag"], "T0")
        self.assertEqual(parsed["cycle"], 182)
        self.assertEqual(parsed["ranges"][0], {"anchor": "A0", "distance": 2.32, "rssi": -79.8})
        parsed = parse_at_range("AT+RANGE=tid:0,mask:01,seq:183,range:(250,0),ancid:(3,-1)")
        self.assertEqual(parsed["ranges"], [{"anchor": "A3", "distance": 2.5}])

    def test_parser_rejects_malformed_lines(self):
        for line in ("OK",
                     "AT+RANGE=tid:0,seq:1,range:(232,401),ancid:(0)",
                     "AT+RANGE=tid:0,seq:1,range:(0,-5),ancid:(0,1)",
                     "AT+RANGE=tid:0,seq:1,range:(232),ancid:(-1)",
                     "AT+RANGE=seq:1,range:(232),ancid:(0)"):
            with self.subTest(line=line), self.assertRaises(ValueError):
                parse_at_range(line)

    def test_parser_applies_distance_scale(self):
        parsed = parse_at_range("AT+RANGE=tid:2,seq:7,range:(2320),ancid:(1)", distance_scale=0.001)
        self.assertEqual(parsed["tag"], "T2")
        self.assertEqual(parsed["ranges"], [{"anchor": "A1", "distance": 2.32}])

    def test_rejected_cycle_stores_nothing_and_keeps_state(self):
        unknown = cycle()
        unknown["ranges"][0]["anchor"] = "A9"
        repeated = cycle()
        repeated["ranges"][1]["anchor"] = "A0"
        naive_ts = cycle()
        naive_ts["ts"] = START.replace(tzinfo=None).isoformat()
        boolean_cycle = cycle()
        boolean_cycle["cycle"] = True
        non_finite = cycle()
        non_finite["ranges"][2]["distance"] = float("nan")
        for payload in (unknown, repeated, naive_ts, boolean_cycle, non_finite):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                self.engine._handle_cycle(payload)
        self.db.cursor.return_value.__enter__.return_value.executemany.assert_not_called()
        self.assertEqual(sent_positions(self.engine), [])
        self.assertNotIn("T0", self.engine.last_cycle)
        self.assertNotIn("T0", self.engine.last_measurement_ts)

    def test_legacy_ranges_within_window_yield_position(self):
        point = np.array([4.0, 2.0, config.TAG_HEIGHT])
        for offset, (anchor, xyz) in enumerate(list(ANCHORS.items())[:3]):
            self.engine._handle_range({
                "tag": "T0", "anchor": anchor,
                "distance": float(np.linalg.norm(np.array(xyz) - point)),
                "ts": (START + timedelta(seconds=0.1 * offset)).isoformat(),
            })
        self.assertEqual(len(sent_positions(self.engine)), 1)
        published = sent_positions(self.engine)[-1]
        self.assertEqual(published["n_anchors"], 3)
        self.assertAlmostEqual(published["x"], 4.0, places=3)
        self.assertAlmostEqual(published["y"], 2.0, places=3)

    def test_known_positions_with_real_solver(self):
        anchors = np.array(list(ANCHORS.values()))
        for point in [(0.0, 0.0), (0.8, 0.7), (3.7, 2.2), (7.4, 4.4), (4, 2)]:
            for indices in [*combinations(range(4), 3), (0, 1, 2, 3)]:
                selected = anchors[list(indices)]
                with self.subTest(point=point, indices=indices):
                    distances = [project_to_2d(np.linalg.norm(a - [*point, config.TAG_HEIGHT]),
                                               a[2], config.TAG_HEIGHT) for a in selected]
                    actual, rms = trilaterate(selected[:, :2], distances)
                    np.testing.assert_allclose(actual, point, atol=1e-5)
                    self.assertLess(rms, 1e-5)

    def test_impossible_projection_and_noise_tolerance(self):
        self.assertAlmostEqual(project_to_2d(5.0, 4.0, 1.0), 4.0)
        self.assertAlmostEqual(project_to_2d(5.0, 1.0, 4.0), 4.0)
        with self.assertRaises(ValueError):
            project_to_2d(0.5, 3, 1.2)
        self.assertLess(project_to_2d(1.75, 3, 1.2, tolerance=0.1), 0.01)
        with self.assertRaises(ValueError):
            project_to_2d(1.75, 3, 1.2, tolerance=0.01)

    def test_invalid_geometry_and_failed_solver(self):
        for anchors in ([[0, 0], [1, 0], [2, 0]], [[0, 0]] * 3):
            with self.assertRaises(ValueError):
                trilaterate(anchors, [1, 2, 3])
        with patch("rtls.positioning.trilateration.leastsq",
                   return_value=(np.zeros(2), None, {"fvec": np.zeros(3)}, "", 5)):
            with self.assertRaises(ValueError):
                trilaterate([[0, 0], [1, 0], [0, 1]], [1, 1, 1])

    def test_one_real_position_per_cycle_and_stale_rejection(self):
        self.engine._handle_cycle(cycle())
        self.engine._handle_cycle(cycle())
        self.engine._handle_cycle(cycle(sequence=0))
        self.assertEqual(len(sent_positions(self.engine)), 1)
        np.testing.assert_allclose(self.engine.last_position["T0"], [4, 2], atol=1e-5)
        payload = cycle(sequence=2)
        payload["ranges"] = payload["ranges"][:2]
        self.engine._handle_cycle(payload)
        self.assertEqual(len(sent_positions(self.engine)), 1)

    def test_solver_escapes_wrong_basin_from_bad_seed(self):
        anchors = np.array(list(ANCHORS.values()))
        point = (4.0, 2.0)
        distances = [project_to_2d(np.linalg.norm(a - [*point, config.TAG_HEIGHT]),
                                   a[2], config.TAG_HEIGHT) for a in anchors]
        for seed in [(0.0, 0.0), (27.5, 5.1), (4.0, -30.0), (500.0, 500.0)]:
            with self.subTest(seed=seed):
                actual, rms = trilaterate(anchors[:, :2], distances,
                                          initial_guess=np.array(seed))
                np.testing.assert_allclose(actual, point, atol=1e-5)
                self.assertLess(rms, 1e-5)

    @patch.object(config, "MAX_RMS", 1.0)
    def test_fit_below_one_metre_is_accepted_and_raw_ranges_preserved(self):
        self.engine._handle_cycle(cycle())
        payload = cycle(sequence=2)
        horizontal = [3.15534034, 5.68642585, 3.88428194, 5.20985108]
        for item, distance in zip(payload["ranges"], horizontal):
            dz = ANCHORS[item["anchor"]][2] - config.TAG_HEIGHT
            item["distance"] = float(np.hypot(distance, dz))
        self.engine._handle_cycle(payload)
        self.assertEqual(len(sent_positions(self.engine)), 2)
        published = sent_positions(self.engine)[-1]
        self.assertAlmostEqual(published["quality"], 0.885, places=3)
        self.assertEqual(published["n_anchors"], 4)
        stored = self.db.cursor.return_value.__enter__.return_value.executemany.call_args.args[1]
        self.assertEqual(len(stored), 4)

    @patch.object(config, "MAX_RMS", 1.0)
    def test_one_metre_rms_limit_is_inclusive(self):
        with patch("rtls.positioning.estimate.trilaterate", return_value=(np.array([4., 2.]), 1.0)):
            self.engine._handle_cycle(cycle())
        self.assertEqual(len(sent_positions(self.engine)), 1)
        before = self.engine.filters["T0"].x.copy()
        with patch("rtls.positioning.estimate.trilaterate", return_value=(np.array([5., 3.]), 1.000001)):
            self.engine._handle_cycle(cycle(sequence=2))
        self.assertEqual(len(sent_positions(self.engine)), 1)
        np.testing.assert_array_equal(self.engine.filters["T0"].x, before)
        stored = self.db.cursor.return_value.__enter__.return_value.executemany.call_args.args[1]
        self.assertEqual(len(stored), 4)

    def test_simulator_uses_supplied_survey_and_configured_height(self):
        tag = WalkingTag("T0", ANCHORS)
        tag.x, tag.y = 4.0, 2.0
        with patch("tools.simulator.random.gauss", return_value=0):
            payload = tag.cycle(1)
        self.engine._handle_cycle(payload)
        np.testing.assert_allclose(self.engine.last_position["T0"], [4, 2], atol=0.002)

    def test_future_measurements_do_not_change_tracking_or_block_current_input(self):
        for format_name in ("cycle", "incomplete_cycle", "legacy"):
            with self.subTest(format=format_name):
                self.setUp()
                self.engine._handle_cycle(cycle())
                before = self.engine.filters["T0"].x.copy()
                last_ts = self.engine.last_measurement_ts["T0"]
                self.db.reset_mock()
                future = cycle(sequence=2)
                future["ts"] = (START + timedelta(days=1)).isoformat()
                if format_name == "incomplete_cycle":
                    future["ranges"] = future["ranges"][:2]
                handler = self.engine._handle_cycle
                if format_name == "legacy":
                    future = {"tag": "T0", "ts": future["ts"], **future["ranges"][0]}
                    handler = self.engine._handle_range
                with patch("rtls.engine.datetime", wraps=datetime) as clock:
                    clock.now.return_value = START + timedelta(seconds=2)
                    with self.assertRaisesRegex(ValueError, "futuro"):
                        handler(future)
                    self.db.cursor.assert_not_called()
                    self.assertEqual(self.engine.last_measurement_ts["T0"], last_ts)
                    self.assertEqual(self.engine.last_position_ts["T0"], last_ts)
                    self.assertEqual(self.engine.last_cycle["T0"], "1")
                    self.assertFalse(self.engine.buffer)
                    np.testing.assert_array_equal(self.engine.filters["T0"].x, before)
                    self.engine._handle_cycle(cycle(sequence=2))
                self.assertEqual(len(sent_positions(self.engine)), 2)
                self.assertEqual(self.engine.last_measurement_ts["T0"], (START + timedelta(seconds=2)).timestamp())

    def test_timestamp_skew_tolerance_is_bounded(self):
        with patch.object(config, "MAX_FUTURE_S", 2.0):
            self.assertEqual(_timestamp(None, START), START)
            for offset in (-1, 0, 2):
                sent_at = START + timedelta(seconds=offset)
                self.assertEqual(_timestamp(sent_at.isoformat(), START), sent_at)
            with self.assertRaisesRegex(ValueError, "futuro"):
                _timestamp((START + timedelta(seconds=2, microseconds=1)).isoformat(), START)
            with self.assertRaises(ValueError):
                _timestamp("2026-08-17T00:00:00", START)
            config.MAX_FUTURE_S = 0
            with self.assertRaisesRegex(ValueError, "futuro"):
                _timestamp((START + timedelta(microseconds=1)).isoformat(), START)

    def test_future_skew_config_rejects_invalid_limits(self):
        for value in ("-1", "nan", "inf"):
            with self.subTest(value=value), patch.dict(os.environ, {"RTLS_MAX_FUTURE_S": value}):
                with self.assertRaisesRegex(ValueError, "RTLS_MAX_FUTURE_S"):
                    runpy.run_path(config.__file__)

    def test_bad_fit_does_not_change_filter(self):
        self.engine._handle_cycle(cycle())
        before = self.engine.filters["T0"].x.copy()
        payload = cycle(sequence=2)
        payload["ranges"][0]["distance"] += 20
        self.engine._handle_cycle(payload)
        np.testing.assert_array_equal(self.engine.filters["T0"].x, before)
        self.assertEqual(len(sent_positions(self.engine)), 1)

    def test_impossible_range_excluded_but_stored(self):
        payload = cycle()
        payload["ranges"][0]["distance"] = 0.01
        self.engine._handle_cycle(payload)
        published = sent_positions(self.engine)[-1]
        self.assertEqual(published["n_anchors"], 3)
        self.assertAlmostEqual(published["x"], 4)
        stored = self.db.cursor.return_value.__enter__.return_value.executemany.call_args.args[1]
        self.assertEqual(len(stored), 4)

    def test_stale_legacy_input_and_future_window(self):
        self.engine._handle_cycle(cycle(sequence=2))
        self.engine._handle_range({"tag": "T0", "anchor": "A0", "distance": 3,
                                   "ts": START.isoformat()})
        self.assertFalse(self.engine.buffer["T0"])
        now = START.timestamp()
        self.engine.buffer["T0"] = {"A0": (now + 1, 3), "A1": (now, 3), "A2": (now - 10, 3)}
        self.engine._try_position("T0", START, now)
        self.assertEqual(set(self.engine.buffer["T0"]), {"A1"})

    def test_failed_position_write_preserves_filter(self):
        self.engine._handle_cycle(cycle())
        before = self.engine.filters["T0"].x.copy()
        self.db.cursor.return_value.__enter__.return_value.execute.side_effect = psycopg.OperationalError("offline")
        with self.assertRaises(psycopg.OperationalError):
            self.engine._calculate_position("T0", START + timedelta(seconds=2),
                                            {a: np.linalg.norm(np.array(xyz[:2]) - [5, 2])
                                             for a, xyz in ANCHORS.items()})
        np.testing.assert_array_equal(self.engine.filters["T0"].x, before)
        self.assertEqual(self.engine.last_position_ts["T0"], (START + timedelta(seconds=1)).timestamp())

    def test_database_recovers_on_next_message(self):
        message = SimpleNamespace(payload=json.dumps(cycle()).encode(), topic=config.TOPIC_RANGES)
        with patch.object(self.engine, "_load_calibration", side_effect=psycopg.OperationalError("offline")):
            self.engine._on_message(None, None, message)
        self.db.close.assert_called_once()
        self.db.closed = True
        with patch("rtls.engine.psycopg.connect", return_value=self.db) as connect:
            self.engine._on_message(None, None, message)
        connect.assert_called_once()
        self.assertEqual(len(sent_positions(self.engine)), 1)

    def test_calibration_refresh_resets_tracking(self):
        self.engine._handle_cycle(cycle())
        changed = {a: (x + 1, y, z) for a, (x, y, z) in ANCHORS.items()}
        message = SimpleNamespace(payload=json.dumps(cycle(sequence=2)).encode(), topic=config.TOPIC_RANGES)
        with patch.object(self.engine, "_load_calibration",
                          return_value=Calibration(2, config.TAG_HEIGHT, changed)):
            self.engine._on_message(None, None, message)
        np.testing.assert_allclose(self.engine.last_position["T0"], [5, 2], atol=1e-5)

    def test_mqtt_subscription_on_each_connection(self):
        client = Mock()
        for _ in range(2):
            _on_mqtt_connect(client, None, None, SimpleNamespace(is_failure=False), None)
        self.assertEqual(client.subscribe.call_count, 2)
        client.subscribe.assert_called_with([(f"{topic}/#", 0) for topic in (
            config.TOPIC_POSITIONS, config.TOPIC_DIAGNOSTICS, config.TOPIC_HEALTH)])
        _on_mqtt_connect(client, None, None, SimpleNamespace(is_failure=True), None)
        self.assertEqual(client.subscribe.call_count, 2)

    def test_windows_api_loop_factory_is_supported(self):
        import asyncio
        from uvicorn import Config

        factory = Config("rtls.api:app", loop="asyncio:SelectorEventLoop").get_loop_factory()
        self.assertIs(factory, asyncio.SelectorEventLoop)


if __name__ == "__main__":
    unittest.main()

import math
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import numpy as np

from rtls.accuracy import summarize
from rtls.calibration import Calibration, from_rows, validate
from rtls.positioning.estimate import Settings
from rtls.replay import Round, RoundResult, replay
from tests.support import anchor_rows

START = datetime(2026, 12, 12, tzinfo=timezone.utc)
ANCHORS = {"A0": (6.2, 2.2, 0.8), "A1": (7.37, 4.4, 0.8), "A2": (0.0, 4.4, 0.8), "A3": (0.0, 0.67, 0.8)}
CALIBRATION = Calibration(1, 1.0, ANCHORS)


def accepted(second, raw, position):
    return RoundResult(START + timedelta(seconds=second), "accepted", raw, 0.1, position)


def rounds(points, noise=0.0, seed=1, calibration=CALIBRATION):
    random = np.random.default_rng(seed)
    return [Round(START + timedelta(seconds=second), calibration, {
        anchor: math.dist(xyz, (*point, calibration.tag_height)) + random.normal(0, noise)
        for anchor, xyz in ANCHORS.items()}) for second, point in enumerate(points)]


def summary_of(results, truth, seconds=10):
    return summarize(results, truth, (START, START + timedelta(seconds=seconds)))


class SummaryTest(unittest.TestCase):
    def test_known_errors(self):
        results = [accepted(0, (3, 2), (3.1, 2)), accepted(1, (3, 2), (3.3, 2)), accepted(2, (3, 2), (3.2, 2)),
                   RoundResult(START + timedelta(seconds=3), "off_track", (9, 9), 0.2),
                   accepted(6, (3, 2), (3.4, 2))]
        summary = summary_of(results, (3, 2), 8)
        self.assertEqual((summary["processed"], summary["accepted"]), (5, 4))
        self.assertEqual(summary["outcomes"], {"accepted": 4, "off_track": 1})
        self.assertEqual(summary["update_rate_hz"], 0.5)
        self.assertEqual(summary["longest_gap_s"], 4)
        self.assertEqual(summary["raw"]["max"], 0)
        filtered = summary["filtered"]
        self.assertEqual((filtered["median"], filtered["max"], filtered["bias_x"], filtered["bias_y"]),
                         (0.25, 0.4, 0.25, 0))
        self.assertAlmostEqual(filtered["p95"], 0.385)
        self.assertAlmostEqual(filtered["jitter"], np.std([0.1, 0.3, 0.2, 0.4]), places=4)

    def test_silence_at_either_end_of_the_test_counts_as_lost_availability(self):
        burst = [accepted(second, (3, 2), (3, 2)) for second in range(20, 30)]
        for seconds, rate, gap in ((60, 0.167, 31), (30, 0.333, 20)):
            with self.subTest(seconds=seconds):
                summary = summary_of(burst, (3, 2), seconds)
                self.assertEqual((summary["update_rate_hz"], summary["longest_gap_s"]), (rate, gap))

    def test_smooth_but_displaced_track_keeps_its_bias(self):
        summary = summary_of([accepted(i, (3 + (-1)**i, 2), (4, 2)) for i in range(10)], (3, 2))
        self.assertEqual((summary["filtered"]["jitter"], summary["filtered"]["bias"]), (0, 1))
        self.assertEqual(summary["raw"]["bias"], 0)

    def test_session_without_positions_has_no_error_figure(self):
        rejected = [RoundResult(START, "insufficient_anchors")]
        for results in ([], rejected):
            summary = summary_of(results, (3, 2))
            self.assertEqual(summary["accepted"], 0)
            self.assertIsNone(summary["filtered"])
            self.assertIsNone(summary["raw"])
            self.assertIsNone(summary["update_rate_hz"])

    def test_walk_reports_roughness_but_no_error(self):
        walk = summary_of([accepted(i, (i, 0), (i, 0)) for i in range(5)], None)
        self.assertEqual(walk["filtered"], {"roughness": 0})


class ReplayTest(unittest.TestCase):
    def test_same_session_and_settings_give_the_same_result(self):
        session = rounds([(1 + 0.5 * i, 2) for i in range(12)], noise=0.1)
        settings = Settings.from_config()
        self.assertEqual(replay(session, settings), replay(session, settings))

    def test_smaller_process_noise_smooths_a_still_tag(self):
        session = rounds([(3, 2)] * 60, noise=0.1)
        base = Settings.from_config()
        jitter = [summary_of(replay(session, settings), (3, 2))["filtered"]["jitter"]
                  for settings in (base, base.changed({"process_noise": 0.05}))]
        self.assertLess(jitter[1], jitter[0])

    def test_known_solutions_are_reused_only_with_the_calibration_that_produced_them(self):
        session = rounds([(1 + 0.5 * i, 2) for i in range(12)], noise=0.1)
        settings = Settings.from_config()
        solved = replay(session, settings)
        known = [replace(item, solution=(np.array(result.raw), result.rms)) for item, result in zip(session, solved)]
        with patch("rtls.positioning.estimate.trilaterate", side_effect=AssertionError("ya resuelta")):
            self.assertEqual(replay(known, settings), solved)
        moved = Calibration(2, 1.0, {anchor: (x + 1, y, z) for anchor, (x, y, z) in ANCHORS.items()})
        self.assertEqual(replay(known, settings, moved), replay(session, settings, moved))

    def test_another_calibration_can_be_applied_to_the_same_measurements(self):
        moved = Calibration(2, 1.0, {anchor: (x + 1, y, z) for anchor, (x, y, z) in ANCHORS.items()})
        result = replay(rounds([(3, 2)] * 3), Settings.from_config(), moved)
        np.testing.assert_allclose(result[-1].position, (4, 2), atol=1e-4)

    def test_calibration_change_inside_the_session_restarts_tracking(self):
        moved = Calibration(2, 1.0, {anchor: (x + 5, y, z) for anchor, (x, y, z) in ANCHORS.items()})
        first, second = rounds([(3, 2)] * 6)[:3], rounds([(3, 2)] * 6)[3:]
        result = replay(first + [Round(r.ts, moved, r.distances) for r in second], Settings.from_config())
        self.assertEqual({r.outcome for r in result}, {"accepted"})
        np.testing.assert_allclose(result[3].position, (8, 2), atol=1e-4)

    def test_invalid_changes_are_rejected(self):
        for changes in ({"nope": 1}, {"max_rms": 0}, {"max_rms": math.nan}, {"min_anchors": 2}, {"min_anchors": 3.5},
                        {"process_noise": -1}, {"process_noise": True}, {"process_noise": "1"}):
            with self.subTest(changes), self.assertRaises(ValueError):
                Settings.from_config().changed(changes)


class CalibrationTest(unittest.TestCase):
    def test_unregistered_and_externally_changed_coordinates_need_a_version(self):
        current, note = from_rows(anchor_rows(ANCHORS, version=3, tag_height=1.2), 9)
        self.assertEqual((current, note), (Calibration(3, 1.2, ANCHORS), ""))
        rows = [(*row[:4], None, None, None) for row in anchor_rows(ANCHORS)]
        current, note = from_rows(rows, 0.9)
        self.assertFalse(current.registered)
        self.assertEqual(current.tag_height, 0.9)
        self.assertIn("inicial", note)
        rows = [(row[0], row[1] + 0.1, *row[2:]) for row in anchor_rows(ANCHORS, tag_height=1.2)]
        current, note = from_rows(rows, 9)
        self.assertFalse(current.registered)
        self.assertEqual(current.tag_height, 1.2)
        self.assertIn("fuera", note)

    def test_unusable_calibrations_are_rejected(self):
        validate(ANCHORS, 1.0, 0.08)
        two = dict(list(ANCHORS.items())[:2])
        line = {f"A{i}": (3.0 * i, 0.0, 1.0) for i in range(4)}
        for anchors, height in ((ANCHORS, math.nan), (two, 1.0), (line, 1.0), ({**ANCHORS, " ": (1, 1, 1)}, 1.0),
                                ({**ANCHORS, "A0": (math.inf, 1, 1)}, 1.0)):
            with self.subTest(anchors=anchors), self.assertRaises(ValueError):
                validate(anchors, height, 0.08)


if __name__ == "__main__":
    unittest.main()

import os
import runpy
import unittest
from unittest.mock import patch

from rtls import config


class ConfigTest(unittest.TestCase):
    def load(self, name, value):
        with patch.dict(os.environ, {name: value}):
            return runpy.run_path(config.__file__)

    def test_tuning_values_must_be_finite_and_within_limits(self):
        invalid = {
            "RTLS_MERGE_WINDOW_S": ("nan", "inf", "0"),
            "RTLS_RANGE_WINDOW_S": ("nan", "inf", "0"),
            "RTLS_MAX_FUTURE_S": ("nan", "inf", "-1"),
            "RTLS_TAG_HEIGHT": ("nan", "-inf"),
            "RTLS_RANGE_HEIGHT_TOLERANCE": ("nan", "-0.1"),
            "RTLS_MAX_RMS": ("nan", "inf", "0"),
            "RTLS_MIN_ANCHOR_SPREAD": ("nan", "0"),
            "RTLS_KF_PROCESS_NOISE": ("nan", "inf", "0", "-1"),
            "RTLS_KF_MEAS_NOISE": ("nan", "inf", "0", "-1"),
            "RTLS_MAX_INNOVATION": ("nan", "inf", "0"),
            "RTLS_TRACK_TIMEOUT_S": ("nan", "inf", "0"),
        }
        for name, values in invalid.items():
            for value in values:
                with self.subTest(name=name, value=value), self.assertRaisesRegex(ValueError, name):
                    self.load(name, value)

    def test_boundary_values_are_accepted(self):
        self.assertEqual(self.load("RTLS_RANGE_HEIGHT_TOLERANCE", "0")["RANGE_HEIGHT_TOLERANCE"], 0)
        self.assertEqual(self.load("RTLS_TAG_HEIGHT", "-0.5")["TAG_HEIGHT"], -0.5)


if __name__ == "__main__":
    unittest.main()

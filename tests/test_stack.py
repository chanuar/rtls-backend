"""El sistema completo en procesos reales. Se ejecuta con: python tests/run_all.py"""
import json
import math
import os
import time
import unittest
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from websockets.exceptions import InvalidStatus

from tests.stack import ANCHORS, TAG_HEIGHT, Stack, eventually

DATABASE_URL = os.getenv("RTLS_TEST_DATABASE_URL")
MQTT_PORT = os.getenv("RTLS_TEST_MQTT_PORT")


@unittest.skipUnless(DATABASE_URL and MQTT_PORT, "RTLS_TEST_DATABASE_URL o RTLS_TEST_MQTT_PORT no definidas")
class StackCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stack = Stack(DATABASE_URL, int(MQTT_PORT))
        cls.addClassCleanup(cls.stack.close)
        cls.start()

    @classmethod
    def start(cls):
        cls.stack.start_all()

    def setUp(self):
        self.addCleanup(self.show_logs)
        self.wait_for_rounds()

    def show_logs(self):
        if self._outcome.result.failures or self._outcome.result.errors:
            for name in self.stack.processes:
                print(f"--- {name}\n{self.stack.log(name)[-1500:]}")

    def diagnostic(self, tag="T0"):
        status, rounds = self.stack.call("GET", "/diagnostics")
        return next((item for item in rounds if item["tag"] == tag), None) if status == 200 else None

    def wait_for_rounds(self, outcome="accepted"):
        """Espera una ronda posterior a este momento con ese resultado."""
        since = datetime.now(timezone.utc)

        def fresh():
            last = self.diagnostic()
            return last and last["outcome"] == outcome and datetime.fromisoformat(last["ts"]) > since and last
        return eventually(fresh, message=f"no llega ninguna ronda {outcome}")

    def period(self, minutes=5):
        now = datetime.now(timezone.utc)
        return f"start={quote((now - timedelta(minutes=minutes)).isoformat())}&end={quote(now.isoformat())}"

    def assert_near(self, position, point, tolerance=0.05):
        self.assertLess(math.dist((position["x"], position["y"]), point), tolerance)


class MeasurementTest(StackCase):
    def test_serial_rounds_reach_the_map_the_history_and_the_database(self):
        with self.stack.live() as positions:
            live = json.loads(positions.recv(timeout=5))
        self.assert_near(live, self.stack.board.point)
        self.assertEqual((live["tag"], live["n_anchors"]), ("T0", 4))

        stored = eventually(lambda: [p for p in self.stack.get(f"/positions/T0?{self.period()}")
                                     if datetime.fromisoformat(p["ts"]) == datetime.fromisoformat(live["ts"])])[0]
        self.assert_near(stored, (live["x"], live["y"]), 0.001)
        ranges = self.stack.rows("SELECT anchor_id, distance, rssi FROM ranges WHERE ts = %s ORDER BY anchor_id", live["ts"])
        self.assertEqual([row[0] for row in ranges], list(ANCHORS))
        for anchor, distance, rssi in ranges:
            self.assertAlmostEqual(distance, math.dist(ANCHORS[anchor], (*self.stack.board.point, TAG_HEIGHT)), delta=0.006)
            self.assertLess(rssi, 0)

        heat = self.stack.get(f"/heatmap?{self.period()}&cell=1&tag_id=T0")["bins"]
        self.assertEqual(max(heat, key=lambda cell: cell["count"])["cx"], 3)

    def test_incomplete_rounds_and_noise_are_explained_and_never_move_the_tag(self):
        self.addCleanup(setattr, self.stack.board, "visible", list(ANCHORS))
        self.stack.board.visible = ["A0", "A1"]
        with self.stack.live("/ws/diagnostics") as diagnostics:
            self.wait_for_rounds("insufficient_anchors")
            while (rejected := json.loads(diagnostics.recv(timeout=5)))["outcome"] == "accepted":
                pass
        self.assertIsNone(rejected["position"])
        count = "SELECT count(*) FROM positions"
        before = self.stack.rows(count)
        for line in ("ruido", "AT+RANGE=tid:0,seq:x", "AT+RANGE=tid:0,seq:1,range:(1,2),ancid:(0)"):
            self.stack.board.send(line)
        self.wait_for_rounds("insufficient_anchors")
        self.assertEqual(self.stack.rows(count), before)
        summary = self.stack.get(f"/diagnostics/T0/period?{self.period()}")
        self.assertGreater(summary["outcomes"]["insufficient_anchors"], 0)

        self.stack.board.visible = list(ANCHORS)
        self.wait_for_rounds()
        self.assertGreater(self.stack.rows(count), before)

    def test_simulator_adds_a_second_tag_with_its_biased_anchor(self):
        self.stack.start("simulator", "-m", "tools.simulator", "--tag", "T7", "--still", "6.5", "2", "--rate", "5",
                         "--bias", "A2=0.6")
        self.addCleanup(self.stack.kill, "simulator")
        eventually(lambda: self.diagnostic("T7"))
        summary = eventually(lambda: (s := self.stack.get(f"/diagnostics/T7/period?{self.period()}"))["processed"] >= 10 and s)
        residuals = {item["id"]: item["median_residual"] for item in summary["anchors"]}
        self.assertEqual(max(residuals, key=residuals.get), "A2")
        self.assertIn("T7", [tag["id"] for tag in self.stack.get("/tags")])

    def test_foreign_pages_cannot_read_or_change_anything(self):
        foreign = "https://example.com"
        self.assertEqual(self.stack.call("GET", "/tags", Origin=foreign)[0], 403)
        self.assertEqual(self.stack.call("GET", "/tags", Host="example.com")[0], 403)
        self.assertEqual(self.stack.call("PUT", "/zones", {"base_version": 0, "zones": []}, Origin=foreign)[0], 403)
        with self.assertRaises(InvalidStatus) as refused, self.stack.live(origin=foreign):
            pass
        self.assertEqual(refused.exception.response.status_code, 403)


class InstallationTest(StackCase):
    def test_calibration_reaches_the_running_engine_and_can_be_restored(self):
        original = self.stack.get("/calibration")
        moved = [{**anchor, "x": anchor["x"] + 1} for anchor in original["anchors"]]
        change = {"base_version": original["version"], "tag_height": original["tag_height"], "anchors": moved}
        status, applied = self.stack.call("POST", "/calibration", change)
        self.assertEqual(status, 200)
        self.assertEqual(self.stack.call("POST", "/calibration", change)[0], 409)

        x, y = self.stack.board.point
        eventually(lambda: self.diagnostic()["calibration"] == applied["version"])
        shifted = eventually(lambda: (p := self.wait_for_rounds()["position"])["x"] > x + 0.95 and p)
        self.assert_near(shifted, (x + 1, y))

        status, restored = self.stack.call("POST", f"/calibration/{original['version']}/restore",
                                           {"base_version": applied["version"]})
        self.assertEqual((status, restored["anchors"]), (200, original["anchors"]))
        eventually(lambda: self.diagnostic()["calibration"] == restored["version"])
        self.assert_near(eventually(lambda: (p := self.wait_for_rounds()["position"])["x"] < x + 0.05 and p), (x, y))

    def test_zones_are_saved_once_per_version(self):
        zone = {"id": "mostrador", "name": "Mostrador", "x": 0, "y": 0, "w": 3, "h": 2}
        base = self.stack.get("/zones")["version"]
        status, saved = self.stack.call("PUT", "/zones", {"base_version": base, "zones": [zone]})
        self.assertEqual((status, saved["zones"]), (200, [zone]))
        self.assertEqual(self.stack.call("PUT", "/zones", {"base_version": base, "zones": []})[0], 409)
        self.assertEqual(self.stack.get("/zones")["zones"], [zone])

    def test_accuracy_test_measures_the_known_point_and_replays_the_same_rounds(self):
        x, y = self.stack.board.point
        eventually(lambda: self.stack.get("/health")["engine"]["status"] == "ok")
        status, session = self.stack.call("POST", "/sessions", {
            "label": "=Mostrador", "tag_id": "T0", "duration_s": 5, "truth_x": x + 0.3, "truth_y": y})
        self.assertEqual(status, 201)
        self.assertTrue(session["settings_recorded"])
        path = f"/sessions/{session['id']}"
        time.sleep(5)
        finished = eventually(lambda: next((s for s in self.stack.get("/sessions")
                                            if s["id"] == session["id"] and s["remaining_s"] == 0), None))
        self.assertGreaterEqual(finished["summary"]["accepted"], 15)
        self.assertEqual(finished["sources"], ["gateway"])
        self.assertAlmostEqual(finished["summary"]["filtered"]["median"], 0.3, delta=0.05)

        status, replay = self.stack.call("POST", f"{path}/replay", {"settings": {"process_noise": 0.1}})
        self.assertEqual(status, 200)
        self.assertEqual(replay["baseline"]["summary"]["accepted"], finished["summary"]["accepted"])
        self.assertEqual(replay["variant"]["settings"]["process_noise"], 0.1)
        self.assertIn("'=Mostrador", self.stack.get("/sessions.csv"))
        self.assertGreater(len(self.stack.get(f"{path}/rounds.csv").splitlines()), 15)

        kept = self.stack.rows("SELECT count(*) FROM cycles")
        self.assertEqual(self.stack.call("DELETE", path)[0], 204)
        self.assertEqual(self.stack.call("GET", f"{path}/track")[0], 404)
        self.assertGreaterEqual(self.stack.rows("SELECT count(*) FROM cycles"), kept)


class OutageTest(StackCase):
    def test_unplugged_board_is_reported_and_comes_back_alone(self):
        eventually(lambda: (self.stack.get("/health")["gateway"]["detail"] or {}).get("port_open"))
        self.stack.board.unplug()
        self.addCleanup(lambda: self.stack.board.listener.fileno() == -1 and self.stack.board.plug())
        eventually(lambda: self.stack.get("/health")["gateway"]["detail"]["port_open"] is False)
        self.assertEqual(self.stack.get("/health")["engine"]["status"], "ok")
        self.stack.board.plug()
        self.wait_for_rounds()
        eventually(lambda: self.stack.get("/health")["gateway"]["detail"]["port_open"])

    def test_broker_outage_recovers_without_restarting_anything(self):
        with self.stack.live() as positions:
            positions.recv(timeout=5)
            self.stack.broker.cut()
            try:
                eventually(lambda: self.stack.get("/health")["broker"]["status"] == "down")
                self.assertEqual(self.stack.call("GET", "/tags")[0], 200)
            finally:
                self.stack.broker.restore()
            since = datetime.now(timezone.utc)
            self.wait_for_rounds()
            while datetime.fromisoformat(json.loads(positions.recv(timeout=25))["ts"]) < since:
                pass
        self.assertEqual(self.stack.get("/health")["broker"]["status"], "ok")
        self.assertTrue(all(process.poll() is None for process in self.stack.processes.values()))

    def test_database_outage_is_reported_and_recovers_without_duplicates(self):
        self.stack.database.cut()
        try:
            status, body = eventually(lambda: (r := self.stack.call("GET", "/tags"))[0] == 503 and r)
            self.assertTrue(body["detail"])
            self.assertEqual(self.stack.get("/health")["database"]["status"], "down")
        finally:
            self.stack.database.restore()
        self.wait_for_rounds()
        self.assertEqual(self.stack.get("/health")["database"]["status"], "ok")
        self.assertEqual(self.stack.rows("SELECT count(*) - count(DISTINCT (tag_id, ts, anchor_id)) FROM ranges"), [(0,)])

    def test_second_engine_waits_and_takes_over_when_the_first_dies(self):
        self.stack.start("standby", "-m", "rtls.engine")
        time.sleep(3)
        self.assertIsNone(self.stack.processes["standby"].poll())
        self.assertEqual(self.stack.rows("SELECT count(*) - count(DISTINCT (tag_id, ts)) FROM positions"), [(0,)])
        self.stack.kill("engine")
        self.wait_for_rounds()
        self.stack.processes["engine"] = self.stack.processes.pop("standby")


class NetworkAnchorsTest(StackCase):
    @classmethod
    def start(cls):
        cls.anchors = cls.stack.start_with_network_anchors()
        cls.addClassCleanup(cls.anchors.close)

    def test_separate_reports_become_one_stored_round(self):
        last = self.wait_for_rounds()
        self.assertEqual(last["source"], "collector")
        self.assertEqual([item["anchor"] for item in last["ranges"]], list(ANCHORS))
        self.assert_near(last["position"], self.anchors.point)
        raw = eventually(lambda: self.stack.rows("SELECT raw FROM ranges WHERE ts = %s AND raw IS NOT NULL", last["ts"]))
        self.assertEqual(raw[0][0]["reporters"], list(ANCHORS))
        outcomes = self.stack.get(f"/diagnostics/T0/period?{self.period()}")["outcomes"]
        self.assertGreater(outcomes["accepted"], 0)

    def test_disconnected_anchor_is_visible_and_the_rest_keep_positioning(self):
        self.addCleanup(setattr, self.anchors, "connected", list(ANCHORS))
        self.anchors.connected = ["A0", "A1", "A2"]
        eventually(lambda: len(self.wait_for_rounds()["ranges"]) == 3)
        before = eventually(lambda: self.stack.get("/health")["gateway"]["detail"])["anchors"]
        later = eventually(lambda: (a := self.stack.get("/health")["gateway"]["detail"]["anchors"])
                           and a["A0"]["reports"] > before["A0"]["reports"] + 5 and a)
        self.assertEqual(list(later), list(ANCHORS))
        self.assertGreater(later["A0"]["seen_at"], later["A3"]["seen_at"])

    def test_broker_outage_recovers_without_restarting_the_collector(self):
        self.stack.broker.cut()
        try:
            eventually(lambda: self.stack.get("/health")["broker"]["status"] == "down")
        finally:
            self.stack.broker.restore()
        self.wait_for_rounds()
        self.assertIsNone(self.stack.processes["collector"].poll())


if __name__ == "__main__":
    unittest.main()

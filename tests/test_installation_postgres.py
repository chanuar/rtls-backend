"""Necesita un PostgreSQL desechable en RTLS_TEST_DATABASE_URL, igual que test_storage_postgres."""
import asyncio
import json
import math
import random
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from rtls import config
from rtls.routes import health, sessions
from tests import test_storage_postgres as storage
from tests.support import request, sent_diagnostics

START = datetime(2026, 12, 12, 9, tzinfo=timezone.utc)
ANCHORS = {"A0": (6.2, 2.2, 0.8), "A1": (7.37, 4.4, 0.8), "A2": (0.0, 4.4, 0.8), "A3": (0.0, 0.67, 0.8)}


def round_message(sequence, point=(3.0, 2.0), noise=0.0, anchors=ANCHORS, height=1.0, bias=None, **extra):
    return {"tag": "T0", "cycle": sequence, "ts": (START + timedelta(seconds=sequence)).isoformat(),
            "source": "simulator", **extra,
            "ranges": [{"anchor": anchor, "distance": math.dist(xyz, (*point, height)) + random.gauss(0, noise)
                        + (bias or {}).get(anchor, 0)} for anchor, xyz in anchors.items()]}


class InstallationCase(unittest.TestCase):
    apply = storage.PostgresStorageTest.apply
    rows = storage.PostgresStorageTest.rows
    engine = storage.PostgresStorageTest.engine
    stop = storage.PostgresStorageTest.stop

    def setUp(self):
        if not storage.DATABASE_URL:
            self.skipTest("RTLS_TEST_DATABASE_URL no definida")
        storage.PostgresStorageTest.setUp(self)
        self.enterContext(patch.dict(sessions._settled, clear=True))

    def call(self, method, path, body=None, **options):
        with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
            return runner.run(request(method, path, body, database_url=self.url, **options))

    def receive(self, engine, *messages):
        for message in messages:
            engine._on_message(None, None, SimpleNamespace(payload=json.dumps(message).encode(), topic="rtls/ranges"))

    def calibrate(self, base, tag_height=1.0, **changes):
        anchors = {**ANCHORS, **changes}
        return self.call("POST", "/calibration", {"base_version": base, "tag_height": tag_height, "anchors": [
            {"id": anchor, "x": x, "y": y, "z": z} for anchor, (x, y, z) in anchors.items() if anchor]})


class UpgradeTest(InstallationCase):
    def test_engine_completes_an_existing_database_without_touching_its_data(self):
        self.admin.execute("INSERT INTO positions (tag_id, ts, x, y) VALUES ('T0', now(), 1, 2)")
        self.admin.execute("UPDATE anchors SET x = 6.5 WHERE id = 'A0'")
        self.admin.execute("DELETE FROM tags")
        self.admin.execute("DROP TABLE sessions, zone_layouts, cycles, calibrations")
        status, body = self.call("GET", "/calibration")
        self.assertEqual(status, 503)
        self.assertIn("motor", body["detail"])
        for _ in range(2):
            engine = self.engine()
            self.assertEqual(engine.calibration.version, 1)
            self.assertEqual(engine.anchors["A0"][0], 6.5)
        self.assertEqual(self.rows("SELECT count(*) FROM positions"), [(1,)])
        self.assertEqual(self.rows("SELECT count(*) FROM tags"), [(0,)])
        self.assertEqual(self.rows("SELECT note, tag_height FROM calibrations"),
                         [("Calibración inicial", config.TAG_HEIGHT)])


class CalibrationTest(InstallationCase):
    def test_change_is_versioned_applied_and_restorable(self):
        engine = self.engine()
        self.receive(engine, round_message(1))
        status, state = self.calibrate(1, A0=(6.7, 2.2, 0.8), tag_height=1.2)
        self.assertEqual((status, state["version"], state["tag_height"]), (200, 2, 1.2))
        moved = {**ANCHORS, "A0": (6.7, 2.2, 0.8)}
        self.receive(engine, round_message(2, anchors=moved, height=1.2))
        self.assertEqual(sent_diagnostics(engine)[-1]["calibration"], 2)
        self.assertAlmostEqual(sent_diagnostics(engine)[-1]["position"]["x"], 3, places=2)
        status, state = self.call("POST", "/calibration/1/restore", {"base_version": 2})
        self.assertEqual((status, state["version"], state["history"][0]["restored_from"]), (200, 3, 1))
        self.assertEqual({a["id"]: (a["x"], a["y"], a["z"]) for a in state["anchors"]}, ANCHORS)
        self.receive(engine, round_message(3))
        self.assertEqual(self.rows("SELECT calibration_id, outcome FROM cycles ORDER BY ts"),
                         [(1, "accepted"), (2, "accepted"), (3, "accepted")])
        self.assertEqual(self.rows("SELECT x FROM anchors WHERE id = 'A0'"), [(6.2,)])

    def test_first_change_without_an_engine_keeps_the_previous_coordinates(self):
        self.assertEqual(self.call("GET", "/calibration")[1]["version"], 0)
        status, state = self.calibrate(0, A0=(6.7, 2.2, 0.8))
        self.assertEqual((status, state["version"]), (200, 2))
        self.assertEqual([a["x"] for a in state["history"][1]["anchors"] if a["id"] == "A0"], [6.2])

    def test_coordinates_changed_with_sql_get_their_own_version(self):
        engine = self.engine()
        self.admin.execute("UPDATE anchors SET x = 6.9 WHERE id = 'A0'")
        self.receive(engine, round_message(1))
        self.assertEqual(engine.calibration.version, 2)
        self.assertEqual(self.rows("SELECT note FROM calibrations WHERE id = 2"),
                         [("Coordenadas cambiadas fuera de la aplicación",)])

    def test_rejected_changes_leave_everything_as_it_was(self):
        engine = self.engine()
        self.receive(engine, round_message(1))
        line = {a: (float(i), 0.0, 1.0) for i, a in enumerate(ANCHORS)}
        without_a0 = {"base_version": 1, "tag_height": 1.0, "anchors": [
            {"id": a, "x": x, "y": y, "z": z} for a, (x, y, z) in ANCHORS.items() if a != "A0"]}
        repeated = {**without_a0, "anchors": without_a0["anchors"] + without_a0["anchors"][:1]}
        for expected, (status, body) in (
            (409, self.calibrate(7, A0=(6.7, 2.2, 0.8))), (409, self.calibrate(1)), (422, self.calibrate(1, **line)),
            (409, self.call("POST", "/calibration", without_a0)), (422, self.call("POST", "/calibration", repeated)),
            (404, self.call("POST", "/calibration/99/restore", {"base_version": 1})),
            (403, self.call("POST", "/calibration/1/restore", {"base_version": 1}, origin="https://example.com")),
        ):
            with self.subTest(body=body):
                self.assertEqual(status, expected)
        self.assertEqual(self.rows("SELECT count(*) FROM calibrations"), [(1,)])
        self.assertEqual({r[0]: r[1:] for r in self.rows("SELECT id, x, y, z FROM anchors")}, ANCHORS)


class ZonesTest(InstallationCase):
    def zone(self, **changes):
        return {"id": "a", "name": "Atención", "x": 0, "y": 0, "w": 3, "h": 4, **changes}

    def put(self, base, *zones, **options):
        return self.call("PUT", "/zones", {"base_version": base, "zones": list(zones)}, **options)

    def test_layouts_are_saved_whole_and_flag_moved_anchors(self):
        self.engine()
        self.assertIsNone(self.call("GET", "/zones")[1]["zones"])
        neighbours = self.zone(), self.zone(id="b", name="Rebotica", x=3)
        status, state = self.put(0, *neighbours, origin="http://localhost:5173")
        self.assertEqual((status, state["version"], len(state["zones"]), state["anchors_moved"]), (200, 1, 2, False))
        self.calibrate(1, tag_height=1.3)
        self.assertFalse(self.call("GET", "/zones")[1]["anchors_moved"])
        self.calibrate(2, A0=(6.7, 2.2, 0.8))
        self.assertTrue(self.call("GET", "/zones")[1]["anchors_moved"])
        self.assertEqual(self.put(1)[1]["zones"], [])

    def test_ambiguous_layouts_are_rejected(self):
        self.engine()
        for status, zones in ((422, (self.zone(), self.zone(id="b", name="B", x=2.9))), (422, (self.zone(w=0),)),
                              (422, (self.zone(), self.zone(name="B", x=5))),
                              (422, (self.zone(), self.zone(id="b", name="atención", x=5))),
                              (422, (self.zone(name="  "),))):
            with self.subTest(zones=zones):
                self.assertEqual(self.put(0, *zones)[0], status)
        self.assertEqual(self.put(0, self.zone(), origin="https://example.com")[0], 403)
        self.assertEqual(self.put(4, self.zone())[0], 409)
        self.assertEqual(self.rows("SELECT count(*) FROM zone_layouts"), [(0,)])


class SessionsTest(InstallationCase):
    def record(self, count=40, **options):
        random.seed(3)
        engine = self.engine()
        self.receive(engine, *(round_message(i, noise=0.05, **options) for i in range(1, count + 1)))
        return engine

    def create(self, **changes):
        return self.call("POST", "/sessions", {
            "label": "Centro", "tag_id": "T0", "start": START.isoformat(),
            "end": (START + timedelta(minutes=5)).isoformat(), "truth_x": 3.0, "truth_y": 2.0, **changes})

    def test_known_point_reports_error_and_origin(self):
        self.record(bias={"A1": 0.4})
        status, session = self.create()
        self.assertEqual((status, session["sources"], session["calibrations_used"]), (201, ["simulator"], [1]))
        summary = session["summary"]
        self.assertEqual((summary["processed"], summary["update_rate_hz"], summary["longest_gap_s"]), (40, 0.133, 260))
        self.assertGreater(summary["filtered"]["bias"], 0.08)
        self.assertLess(summary["filtered"]["jitter"], summary["filtered"]["bias"])
        self.assertEqual(self.call("GET", "/sessions")[1][0]["id"], session["id"])
        status, csv = self.call("GET", f"/sessions/{session['id']}/rounds.csv")
        self.assertEqual((status, len(csv.splitlines())), (200, 41))
        self.assertIn("Centro", self.call("GET", "/sessions.csv")[1])
        self.assertEqual(self.call("DELETE", f"/sessions/{session['id']}")[0], 204)
        self.assertEqual(self.call("GET", f"/sessions/{session['id']}/track")[0], 404)
        self.assertEqual(self.rows("SELECT count(*) FROM cycles"), [(40,)])

    def test_replay_reproduces_what_the_engine_stored_and_publishes_nothing(self):
        engine = self.record()
        session = self.create()[1]
        messages, before = engine.mqtt.publish.call_count, self.rows("SELECT * FROM positions ORDER BY id")
        status, result = self.call("POST", f"/sessions/{session['id']}/replay", {"settings": {"process_noise": 0.05}})
        self.assertEqual(status, 200)
        stored = self.rows("SELECT x, y FROM cycles ORDER BY ts")
        self.assertEqual([(p["x"], p["y"]) for p in result["baseline"]["track"]],
                         [(round(x, 3), round(y, 3)) for x, y in stored])
        self.assertEqual(result["baseline"]["summary"], session["summary"])
        self.assertLess(result["variant"]["summary"]["filtered"]["jitter"],
                        result["baseline"]["summary"]["filtered"]["jitter"])
        self.assertEqual(engine.mqtt.publish.call_count, messages)
        self.assertEqual(self.rows("SELECT * FROM positions ORDER BY id"), before)

    def test_replay_can_use_another_calibration(self):
        moved = {**ANCHORS, "A0": (6.7, 2.2, 0.8)}
        self.record(anchors=moved)
        session = self.create()[1]
        self.assertEqual(self.calibrate(1, A0=moved["A0"])[0], 200)
        result = self.call("POST", f"/sessions/{session['id']}/replay", {"calibration": 2})[1]
        self.assertLess(result["variant"]["summary"]["filtered"]["bias"], 0.05)
        self.assertGreater(result["baseline"]["summary"]["filtered"]["bias"], 0.1)

    def test_live_session_keeps_the_settings_of_the_running_engine(self):
        engine = self.engine()
        engine.mqtt.is_connected.return_value = True
        with patch.dict(health.beats, clear=True), patch.object(config, "MAX_RMS", 0.7):
            health.receive("engine", json.dumps(engine.health()).encode())
            session = self.call("POST", "/sessions", {"label": "Paseo", "tag_id": "T0", "duration_s": 30})[1]
            older = self.create()[1]
        self.assertEqual((session["settings"]["max_rms"], session["settings_recorded"]), (0.7, True))
        self.assertFalse(older["settings_recorded"], "el motor arranco despues de esas medidas")
        self.assertIsNone(session["truth"])
        self.assertTrue(28 < session["remaining_s"] <= 30)
        self.assertIsNone(session["summary"]["filtered"])
        self.assertEqual(self.call("POST", f"/sessions/{session['id']}/replay", {})[0], 409)

    def test_countdown_does_not_depend_on_the_database_clock(self):
        self.engine()
        self.admin.execute(f"CREATE FUNCTION {self.schema}.now() RETURNS timestamptz LANGUAGE sql"
                           " AS $$ SELECT pg_catalog.now() + interval '1 hour' $$")
        shifted = storage.psycopg.conninfo.make_conninfo(
            storage.DATABASE_URL, options=f"-csearch_path={self.schema},pg_catalog")
        with patch.object(self, "url", shifted):
            session = self.call("POST", "/sessions", {"label": "Reloj", "tag_id": "T0", "duration_s": 30})[1]
        self.assertTrue(28 < session["remaining_s"] <= 30, session["remaining_s"])

    def test_real_tag_height_is_kept_apart_from_the_assumed_one(self):
        self.record(3)
        self.assertIsNone(self.create()[1]["tag_height"])
        session = self.create(tag_height=1.4)[1]
        self.assertEqual((session["tag_height"], session["assumed_tag_height"]), (1.4, 1.0))

    def test_finished_sessions_are_measured_once(self):
        self.record(3)
        first = self.create()[1]
        with patch.object(sessions, "summarize", side_effect=AssertionError("ya medida")):
            self.assertEqual(self.call("GET", "/sessions")[1][0]["summary"], first["summary"])

    def test_csv_includes_the_tests_left_out_of_the_list(self):
        self.engine()
        for label in ("Uno", "Dos", "Tres"):
            self.create(label=label)
        with patch.object(sessions, "LIST_LIMIT", 2):
            self.assertEqual(len(self.call("GET", "/sessions")[1]), 2)
            self.assertEqual(len(self.call("GET", "/sessions.csv")[1].splitlines()), 4)

    def test_invalid_sessions_and_replays_are_rejected(self):
        self.record(3)
        for changes in ({"truth_x": None}, {"duration_s": 30}, {"end": None}, {"start": None, "end": None},
                        {"end": START.isoformat()}, {"label": " "}, {"start": "2026-12-12T09:00:00"}):
            with self.subTest(changes):
                self.assertEqual(self.create(**changes)[0], 422)
        path = f"/sessions/{self.create()[1]['id']}/replay"
        self.assertEqual(self.call("POST", path, {"settings": {"max_rms": -1}})[0], 422)
        self.assertEqual(self.call("POST", path, {"settings": {"other": 1}})[0], 422)
        self.assertEqual(self.call("POST", path, {"calibration": 9})[0], 404)


class PeriodTest(InstallationCase):
    def test_outcomes_and_anchor_residuals(self):
        engine = self.engine()
        self.receive(engine, *(round_message(i, bias={"A1": 0.4}) for i in range(1, 11)))
        few = round_message(11)
        few["ranges"] = few["ranges"][:2]
        self.receive(engine, few)
        end = (START + timedelta(minutes=1)).isoformat().replace("+", "%2B")
        status, period = self.call(
            "GET", f"/diagnostics/T0/period?start={START.isoformat().replace('+', '%2B')}&end={end}")
        self.assertEqual((status, period["outcomes"]), (200, {"accepted": 10, "insufficient_anchors": 1}))
        anchors = {anchor["id"]: anchor for anchor in period["anchors"]}
        self.assertEqual([anchors[a]["rounds"] for a in ANCHORS], [11, 11, 10, 10])
        self.assertEqual(max(anchors.values(), key=lambda a: a["median_residual"])["id"], "A1")
        details = {item["anchor"]: item["residual"] for item in sent_diagnostics(engine)[0]["ranges"]}
        self.assertAlmostEqual(anchors["A1"]["median_residual"], details["A1"], places=2)


class HealthTest(InstallationCase):
    def test_each_component_is_reported_apart(self):
        with patch.dict(health.beats, clear=True), patch.object(health, "broker_connected", False):
            state = self.call("GET", "/health")[1]
            self.assertEqual([state[c]["status"] for c in ("database", "broker", "engine", "gateway")],
                             ["ok", "down", "never", "never"])
            health.receive("gateway", b'{"port_open": true, "last_round_at": null}')
            health.beats["engine"] = health.Beat(time.monotonic() - health.STALE_AFTER_S - 1, {"settings": {}})
            state = self.call("GET", "/health")[1]
            self.assertEqual((state["engine"]["status"], state["gateway"]["status"]), ("stale", "ok"))
            self.assertIsNone(health.engine_settings(START))
        for payload in (b"[]", b"\xff", b"{", b" " * 5000):
            with self.subTest(payload=payload[:4]), self.assertRaises(ValueError):
                health.receive("engine", payload)
        with self.assertRaises(ValueError):
            health.receive("other", b"{}")

    def test_waiting_engine_does_not_hide_the_one_that_works(self):
        def beat(started_at, standby):
            health.receive("engine", json.dumps({"started_at": started_at, "standby": standby}).encode())
            return health.beats["engine"].payload

        with patch.dict(health.beats, clear=True):
            beat("a", False)
            for standby in (None, True):
                self.assertEqual(beat("b", standby)["started_at"], "a")
            self.assertTrue(beat("a", True)["standby"], "su propio cambio de estado si cuenta")
            self.assertEqual(beat("b", False)["started_at"], "b")
            health.beats["engine"] = health.Beat(time.monotonic() - health.STALE_AFTER_S - 1, {"standby": False})
            self.assertEqual(beat("c", None)["started_at"], "c")

    def test_last_position_is_reported_whatever_its_age(self):
        self.admin.execute("INSERT INTO positions (tag_id, ts, x, y) VALUES ('T0', %s, 1, 2)", (START,))
        last = self.call("GET", "/health")[1]["database"]["last_position_at"]
        self.assertEqual(datetime.fromisoformat(last), START)

    def test_unreachable_database_is_a_state_not_an_error(self):
        self.url = "postgresql://rtls:rtls@127.0.0.1:1/rtls"
        status, state = self.call("GET", "/health")
        self.assertEqual((status, state["database"]["status"]), (200, "down"))


if __name__ == "__main__":
    unittest.main()

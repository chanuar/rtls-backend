"""Necesita un PostgreSQL desechable en RTLS_TEST_DATABASE_URL; cada prueba usa su propio esquema."""
import os
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import psycopg

from rtls import config
from rtls.engine import Engine
from tests.support import sent_positions
from tests.test_mauwb import cycle

DATABASE_URL = os.getenv("RTLS_TEST_DATABASE_URL")
SQL = Path(__file__).parents[1] / "sql"


@unittest.skipUnless(DATABASE_URL, "RTLS_TEST_DATABASE_URL no definida")
class PostgresStorageTest(unittest.TestCase):
    def setUp(self):
        self.schema = f"rtls_test_{uuid.uuid4().hex}"
        self.admin = psycopg.connect(DATABASE_URL, autocommit=True)
        self.addCleanup(self.admin.close)
        self.admin.execute(f"CREATE SCHEMA {self.schema}")
        self.addCleanup(self.admin.execute, f"DROP SCHEMA {self.schema} CASCADE")
        self.admin.execute(f"SET search_path TO {self.schema}")
        self.apply("schema.sql")
        self.apply("seed.sql")
        self.url = psycopg.conninfo.make_conninfo(DATABASE_URL, options=f"-csearch_path={self.schema}")

    def apply(self, name):
        self.admin.execute((SQL / name).read_text(encoding="utf-8"))

    def rows(self, query, params=None):
        return self.admin.execute(query, params).fetchall()

    def engine(self):
        with patch.object(config, "DATABASE_URL", self.url), patch("rtls.engine.mqtt.Client"):
            engine = Engine()
        self.addCleanup(self.stop, engine)
        return engine

    def stop(self, engine):
        if engine.db.closed:
            return
        pid = engine.db.info.backend_pid
        engine.db.close()
        deadline = time.monotonic() + 5
        while self.rows("SELECT 1 FROM pg_stat_activity WHERE pid = %s", (pid,)):
            self.assertLess(time.monotonic(), deadline, "El bloqueo del motor sigue ocupado")

    def restore_original_schema(self):
        self.admin.execute("ALTER TABLE positions DROP CONSTRAINT positions_tag_ts_key,"
                           " DROP CONSTRAINT positions_finite")
        self.admin.execute("CREATE INDEX idx_positions_tag_ts ON positions (tag_id, ts DESC)")

    def insert_position(self, second, x, quality=0.1):
        self.admin.execute(
            "INSERT INTO positions (tag_id, ts, x, y, quality, n_anchors)"
            " VALUES ('T0', '2026-08-17T00:00:00Z'::timestamptz + %s * interval '1 second', %s, 2, %s, 4)",
            (second, x, quality))

    def test_interrupted_round_leaves_no_partial_rows(self):
        engine = self.engine()
        self.admin.execute("DELETE FROM anchors WHERE id = 'A3'")
        payload = {**cycle(), "tag": "T9"}
        with self.assertRaises(psycopg.errors.ForeignKeyViolation):
            engine._handle_cycle(payload)
        self.assertEqual(self.rows("SELECT id FROM tags WHERE id = 'T9'"), [])
        self.assertEqual(self.rows("SELECT count(*) FROM ranges"), [(0,)])

    def test_only_one_engine_stores_and_publishes_each_round(self):
        for migrated in (True, False):
            with self.subTest(migrated=migrated):
                self.admin.execute("TRUNCATE ranges, positions")
                if not migrated:
                    self.restore_original_schema()
                first, second = self.engine(), self.engine()
                for sequence in range(1, 6):
                    first._handle_cycle(cycle(sequence=sequence))
                    second._handle_cycle(cycle(sequence=sequence))
                self.stop(first)
                second._handle_cycle(cycle(sequence=5))
                second._handle_cycle(cycle(sequence=6))
                self.stop(second)
                self.assertEqual(len(sent_positions(first)), 5)
                self.assertEqual(len(sent_positions(second)), 1)
                self.assertEqual(self.rows("SELECT count(*), count(DISTINCT ts) FROM positions"), [(6, 6)])
                self.assertEqual(self.rows("SELECT count(*), count(DISTINCT ts), count(raw) FROM ranges"),
                                 [(24, 6, 6)])

    def test_engine_takes_the_lock_again_after_losing_its_connection(self):
        first, second = self.engine(), self.engine()
        first._handle_cycle(cycle(sequence=1))
        self.admin.execute("SELECT pg_terminate_backend(%s, 5000)", (first.db.info.backend_pid,))
        with self.assertRaises(psycopg.OperationalError):
            first._handle_cycle(cycle(sequence=2))
        first.db = psycopg.connect(self.url, autocommit=True)
        first._handle_cycle(cycle(sequence=3))
        second._handle_cycle(cycle(sequence=3))
        self.assertEqual(len(sent_positions(first)), 2)
        self.assertEqual(sent_positions(second), [])

    def test_existing_position_is_neither_published_nor_filtered(self):
        engine = self.engine()
        self.insert_position(1, 3.5)
        engine._handle_cycle(cycle(sequence=1))
        self.assertEqual(sent_positions(engine), [])
        self.assertNotIn("T0", engine.last_position)
        self.assertEqual(self.rows("SELECT x FROM positions"), [(3.5,)])
        self.assertEqual(self.rows("SELECT count(*) FROM ranges"), [(4,)])

    def test_migration_archives_duplicates_and_keeps_every_row(self):
        self.restore_original_schema()
        self.admin.execute("INSERT INTO ranges (tag_id, anchor_id, ts, distance)"
                           " SELECT 'T0', 'A0', '2026-08-17T00:00:01Z', 3 FROM generate_series(1, 2)")
        nan, infinity = float("nan"), float("inf")
        for row in ((1, 4.0), (1, 4.5), (2, nan), (2, 5.0), (3, nan), (3, nan), (4, 1.0, infinity), (5, 6.0)):
            self.insert_position(*row)
        everything = "SELECT id, x::text FROM {} ORDER BY id"
        before = self.rows(everything.format("positions"))
        for _ in range(2):
            self.apply("migrate_positions.sql")
            self.assertEqual(self.rows("SELECT id FROM positions ORDER BY id"), [(1,), (4,), (5,), (7,), (8,)])
            self.assertEqual(self.rows("SELECT id, reason FROM positions_archive ORDER BY id"),
                             [(2, "duplicate"), (3, "duplicate"), (6, "duplicate")])
            self.assertEqual(self.rows("SELECT count(*) FROM ranges"), [(2,)])
        self.assertEqual(sorted(self.rows(everything.format("positions"))
                                + self.rows(everything.format("positions_archive"))), before)
        for _ in range(2):
            self.apply("archive_non_finite_positions.sql")
            self.assertEqual(self.rows("SELECT id FROM positions ORDER BY id"), [(1,), (4,), (8,)])
            self.assertEqual(self.rows("SELECT count(*) FROM positions_archive"), [(5,)])

    def test_migrated_and_new_tables_have_the_same_rules(self):
        definition = ("SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint"
                      " WHERE conrelid = 'positions'::regclass AND contype IN ('u', 'c') ORDER BY conname")
        new = self.rows(definition)
        self.apply("migrate_positions.sql")
        self.assertEqual(self.rows(definition), new)
        self.restore_original_schema()
        self.apply("migrate_positions.sql")
        self.assertEqual(self.rows(definition), [(new[0][0], new[0][1] + " NOT VALID"), new[1]])
        for x, quality in ((float("nan"), 0.1), (float("-inf"), 0.1), (1.0, float("nan"))):
            with self.subTest(x=x, quality=quality), self.assertRaises(psycopg.errors.CheckViolation):
                self.insert_position(1, x, quality)
        self.insert_position(1, 1.0, None)
        with self.assertRaises(psycopg.errors.UniqueViolation):
            self.insert_position(1, 2.0)


if __name__ == "__main__":
    unittest.main()

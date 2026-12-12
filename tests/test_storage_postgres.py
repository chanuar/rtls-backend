"""Necesita un PostgreSQL desechable en RTLS_TEST_DATABASE_URL; cada prueba usa su propio esquema."""
import os
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import psycopg

from rtls import config
from rtls.engine import Engine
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
        self.url = psycopg.conninfo.make_conninfo(DATABASE_URL, options=f"-csearch_path={self.schema}")

    def apply(self, name):
        self.admin.execute((SQL / name).read_text(encoding="utf-8"))

    def rows(self, query):
        return self.admin.execute(query).fetchall()

    def engine(self):
        with patch.object(config, "DATABASE_URL", self.url), patch("rtls.engine.mqtt.Client"):
            engine = Engine()
        self.addCleanup(engine.db.close)
        return engine

    def test_interrupted_round_leaves_no_partial_rows(self):
        engine = self.engine()
        self.admin.execute("DELETE FROM anchors WHERE id = 'A3'")
        payload = {**cycle(), "tag": "T9"}
        with self.assertRaises(psycopg.errors.ForeignKeyViolation):
            engine._handle_cycle(payload)
        self.assertEqual(self.rows("SELECT id FROM tags WHERE id = 'T9'"), [])
        self.assertEqual(self.rows("SELECT count(*) FROM ranges"), [(0,)])


if __name__ == "__main__":
    unittest.main()

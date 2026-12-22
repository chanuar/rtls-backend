import asyncio
import json
import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import psycopg

from rtls import api


def sample(second: int) -> tuple[str]:
    return (json.dumps({"ts": f"2026-12-12T10:00:{second:02}+00:00", "x": 1.5, "y": 2,
                        "quality": None, "n_anchors": 4}),)


class PositionStreamTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = MagicMock(close=AsyncMock(), execute=AsyncMock())
        self.cur = self.db.cursor.return_value.__aenter__.return_value
        self.cur.connection = self.db
        self.cur.execute = AsyncMock()
        patcher = patch.object(psycopg.AsyncConnection, "connect", AsyncMock(return_value=self.db))
        patcher.start()
        self.addCleanup(patcher.stop)

    async def request(self, disconnect: asyncio.Event | None = None) -> None:
        received = iter([{"type": "http.request", "body": b"", "more_body": False}])

        async def receive():
            for message in received:
                return message
            await (disconnect or asyncio.Event()).wait()
            return {"type": "http.disconnect"}

        async def send(message):
            self.messages.append(message)
            if disconnect is not None and b"10:00:00" in message.get("body", b""):
                disconnect.set()
                await asyncio.Event().wait()

        self.messages = []
        await asyncio.wait_for(api.app({
            "type": "http", "asgi": {"spec_version": "2.3"}, "method": "GET", "scheme": "http",
            "path": "/positions/T0", "raw_path": b"/positions/T0", "root_path": "",
            "headers": [(b"host", b"localhost")],
            "query_string": b"start=2026-12-12T10:00:00Z&end=2026-12-12T11:00:00Z",
        }, receive, send), timeout=5)

    @property
    def status(self) -> int:
        return self.messages[0]["status"]

    @property
    def body(self) -> bytes:
        return b"".join(message.get("body", b"") for message in self.messages)

    async def test_every_sample_is_streamed_in_order_as_one_array(self):
        rows = [sample(second) for second in range(5)]
        self.cur.fetchmany = AsyncMock(side_effect=[rows[:2], rows[2:4], rows[4:], []])
        await self.request()
        self.assertEqual(self.status, 200)
        self.assertEqual(json.loads(self.body), [json.loads(text) for text, in rows])
        self.assertGreater(len(self.messages), 4)
        self.db.close.assert_awaited_once()

    async def test_period_without_samples_is_an_empty_array(self):
        self.cur.fetchmany = AsyncMock(return_value=[])
        await self.request()
        self.assertEqual(json.loads(self.body), [])

    async def test_failure_before_the_first_block_is_reported_as_unavailable(self):
        self.cur.fetchmany = AsyncMock(side_effect=psycopg.OperationalError("offline"))
        with self.assertLogs("rtls.api", "WARNING"):
            await self.request()
        self.assertEqual(self.status, 503)
        self.db.close.assert_awaited_once()

    async def test_failure_between_blocks_never_completes_the_array(self):
        self.cur.fetchmany = AsyncMock(side_effect=[[sample(0)], psycopg.OperationalError("offline")])
        with self.assertLogs("rtls.api", "WARNING"), self.assertRaises(RuntimeError):
            await self.request()
        self.assertIn(b"10:00:00", self.body)
        self.assertTrue(self.messages[-1]["more_body"])
        with self.assertRaises(json.JSONDecodeError):
            json.loads(self.body)
        self.db.close.assert_awaited_once()

    async def test_abandoned_request_stops_reading_and_closes_the_connection(self):
        self.cur.fetchmany = AsyncMock(return_value=[sample(0)])
        await self.request(disconnect=asyncio.Event())
        self.cur.fetchmany.assert_awaited_once()
        self.db.close.assert_awaited_once()

    async def test_non_finite_samples_are_left_out_and_counted(self):
        self.cur.fetchmany = AsyncMock(side_effect=[[(None,), (None,)], [sample(1), (None,), sample(2)], []])
        with self.assertLogs("rtls.api", "WARNING") as logs:
            await self.request()
        self.assertEqual(json.loads(self.body), [json.loads(text) for text, in (sample(1), sample(2))])
        self.assertIn("3 posiciones no finitas", logs.output[0])
        self.assertIn("T0", logs.output[0])

    async def test_heatmap_counts_non_finite_samples_apart(self):
        self.cur.fetchall = AsyncMock(return_value=[(1, 2, 5), (None, None, 3)])
        start = datetime(2026, 12, 12, tzinfo=timezone.utc)
        with self.assertLogs("rtls.api", "WARNING") as logs:
            heatmap = await api.get_heatmap(start, start, 0.5)
        self.assertEqual(heatmap, {"cell": 0.5, "bins": [{"cx": 1, "cy": 2, "count": 5}]})
        self.assertIn("3 posiciones no finitas", logs.output[0])


if __name__ == "__main__":
    unittest.main()

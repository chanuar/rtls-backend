import unittest
from unittest.mock import AsyncMock, patch

from rtls import api
from tests.support import request

FOREIGN_ORIGINS = ("https://example.com", "http://localhost.example.com", "http://127.0.0.1@example.com", "null", "http://[")


class LocalOnlyTest(unittest.IsolatedAsyncioTestCase):
    async def test_other_sites_and_rebound_domains_get_nothing(self):
        cases = [{"origin": origin} for origin in FOREIGN_ORIGINS] + [{"host": "example.com:8000"}, {"host": ""}]
        for options in cases:
            for method, path in (("GET", "/diagnostics"), ("PUT", "/zones")):
                with self.subTest(method=method, **options):
                    self.assertEqual((await request(method, path, **options))[0], 403)

    async def test_pages_on_this_computer_are_served(self):
        for options in ({}, {"origin": "http://localhost:5173"}, {"origin": "http://[::1]:5173", "host": "[::1]:8000"},
                        {"host": "127.0.0.1"}):
            with self.subTest(**options):
                self.assertEqual(await request("GET", "/diagnostics", **options), (200, []))

    async def test_live_feed_is_closed_before_it_is_accepted(self):
        for path in ("/ws/positions", "/ws/diagnostics"):
            with self.subTest(path), patch.object(api.LiveFeed, "serve", AsyncMock()) as serve:
                send = AsyncMock()
                await api.app({"type": "websocket", "path": path, "raw_path": path.encode(), "root_path": "",
                               "query_string": b"", "subprotocols": [],
                               "headers": [(b"host", b"localhost:8000"), (b"origin", b"https://example.com")]},
                              AsyncMock(return_value={"type": "websocket.connect"}), send)
                send.assert_awaited_once_with({"type": "websocket.close", "code": 1008})
                serve.assert_not_called()

    async def test_dates_without_time_zone_are_rejected(self):
        period = "start=2026-12-12T09:00:00&end=2026-12-12T10:00:00Z"
        for path in ("/positions/T0", "/heatmap", "/diagnostics/T0/period"):
            with self.subTest(path):
                self.assertEqual((await request("GET", f"{path}?{period}"))[0], 422)


if __name__ == "__main__":
    unittest.main()

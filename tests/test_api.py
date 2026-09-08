import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from rtls import api


class PositionMessageTest(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_messages_do_not_interrupt_delivery_of_next_position(self):
        position = {"tag": "T0", "ts": "2026-09-08T10:00:00Z", "x": 1, "y": 2,
                    "quality": 0.1, "n_anchors": 4}
        invalid = [b"\xff", b"not json", b"null", b"[]", b"{}", b" " * 4097,
                   b"[" * 1500 + b"]" * 1500]
        for key, value in [("tag", " "), ("ts", None), ("ts", "invalid"),
                           ("ts", "2026-09-08T10:00:00"), ("x", True),
                           ("x", "1"), ("x", 10**400), ("y", float("inf")),
                           ("quality", float("nan")), ("quality", -1),
                           ("n_anchors", 2), ("n_anchors", 4.0), ("n_anchors", True)]:
            invalid.append(json.dumps({**position, key: value}).encode())

        clients = [AsyncMock(), AsyncMock()]
        with patch.object(api, "_loop", asyncio.get_running_loop()), \
                patch.object(api, "_clients", set(clients)):
            for payload in invalid:
                with self.subTest(payload=payload[:80]), self.assertLogs("rtls.api", "WARNING"):
                    await asyncio.to_thread(api._on_mqtt_message, None, None,
                                            SimpleNamespace(payload=payload))
                for client in clients:
                    client.send_text.assert_not_called()

            delivered = [asyncio.Event() for _ in clients]
            for client, event in zip(clients, delivered):
                client.send_text.side_effect = lambda _, event=event: event.set()
            data = json.dumps(position)
            await asyncio.to_thread(api._on_mqtt_message, None, None,
                                    SimpleNamespace(payload=data.encode()))
            await asyncio.wait_for(asyncio.gather(*(event.wait() for event in delivered)), timeout=1)
            for client in clients:
                client.send_text.assert_awaited_once_with(data)

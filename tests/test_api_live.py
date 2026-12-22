import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import WebSocketDisconnect

from rtls import api, live


class FakeWebSocket:
    def __init__(self):
        self.received = []
        self.incoming = asyncio.Queue()
        self.reading = asyncio.Event()
        self.reading.set()

    async def accept(self):
        pass

    async def receive(self):
        return await self.incoming.get()

    async def receive_text(self):
        message = await self.receive()
        if message["type"] == "websocket.disconnect":
            raise WebSocketDisconnect(message["code"])
        return message["text"]

    async def send_text(self, data):
        await self.reading.wait()
        await asyncio.sleep(0)
        self.received.append(json.loads(data)["x"])

    async def wait_for(self, count):
        async with asyncio.timeout(1):
            while len(self.received) < count:
                await asyncio.sleep(0)


class LiveClientsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        patcher = patch.object(api, "_loop", asyncio.get_running_loop())
        patcher.start()
        self.addCleanup(patcher.stop)

    def connect(self):
        ws = FakeWebSocket()
        return ws, asyncio.create_task(api.ws_positions(ws))

    async def publish(self, numbers):
        for number in numbers:
            api._on_mqtt_message(None, None, SimpleNamespace(payload=json.dumps({
                "tag": "T0", "ts": "2026-12-12T10:00:00Z", "x": number, "y": 2,
                "quality": 0.1, "n_anchors": 4}).encode()))
            await asyncio.sleep(0)

    async def test_client_that_stops_reading_is_dropped_without_affecting_the_others(self):
        tasks_before = asyncio.all_tasks()
        slow, slow_task = self.connect()
        healthy, healthy_task = self.connect()
        await asyncio.sleep(0)
        slow.reading.clear()
        numbers = range(live.CLIENT_BACKLOG + 10)
        with self.assertLogs("rtls.api", "WARNING") as logs:
            await self.publish(numbers)
            await asyncio.wait_for(slow_task, timeout=1)
        self.assertEqual(len(logs.output), 1)
        self.assertEqual(slow.received, [])
        await healthy.wait_for(len(numbers))
        self.assertEqual(healthy.received, list(numbers))
        self.assertEqual(len(asyncio.all_tasks() - tasks_before), 3)

        healthy.incoming.put_nowait({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(healthy_task, timeout=1)
        self.assertEqual(asyncio.all_tasks(), tasks_before)
        self.assertFalse(api._positions.clients)

    async def test_client_that_recovers_in_time_receives_everything_in_order(self):
        ws, task = self.connect()
        await asyncio.sleep(0)
        ws.reading.clear()
        await self.publish(range(50))
        ws.reading.set()
        await self.publish(range(50, 60))
        await ws.wait_for(60)
        self.assertEqual(ws.received, list(range(60)))
        ws.incoming.put_nowait({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(task, timeout=1)


if __name__ == "__main__":
    unittest.main()

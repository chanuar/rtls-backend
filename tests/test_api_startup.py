import asyncio
import socket
import sys
import threading
import unittest
from unittest.mock import patch

from rtls import api


def mqtt_threads() -> list[threading.Thread]:
    return [thread for thread in threading.enumerate() if thread.name.startswith("paho-mqtt-client")]


class StartupWithoutBrokerTest(unittest.IsolatedAsyncioTestCase):
    loop_factory = asyncio.SelectorEventLoop

    async def test_api_starts_warns_and_stops_cleanly_while_the_broker_is_down(self):
        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            with patch.object(api.config, "MQTT_HOST", "127.0.0.1"), \
                    patch.object(api.config, "MQTT_PORT", reserved.getsockname()[1]), \
                    self.assertLogs("rtls.api", "WARNING") as logs:
                async with api.lifespan(api.app):
                    async with asyncio.timeout(10):
                        while not logs.output:
                            await asyncio.sleep(0.01)
                    self.assertEqual(len(mqtt_threads()), 1)
        self.assertIn("Broker MQTT", logs.output[0])
        self.assertEqual(mqtt_threads(), [])


@unittest.skipUnless(sys.platform == "win32", "Proactor only exists on Windows")
class IncompatibleLoopTest(unittest.IsolatedAsyncioTestCase):
    loop_factory = asyncio.ProactorEventLoop if sys.platform == "win32" else None

    async def test_proactor_loop_is_rejected_at_startup_with_the_working_command(self):
        with self.assertRaisesRegex(RuntimeError, "python -m rtls.api"):
            async with api.lifespan(api.app):
                pass
        self.assertEqual(mqtt_threads(), [])


if __name__ == "__main__":
    unittest.main()

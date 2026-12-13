import asyncio
import sys
import threading
import unittest

from rtls import api


def mqtt_threads() -> list[threading.Thread]:
    return [thread for thread in threading.enumerate() if thread.name.startswith("paho-mqtt-client")]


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

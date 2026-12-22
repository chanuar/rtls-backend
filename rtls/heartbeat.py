"""Latido periodico de un componente en rtls/health/{componente}."""
from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from datetime import datetime, timezone

import paho.mqtt.client as mqtt

from . import config

log = logging.getLogger("rtls.heartbeat")

INTERVAL_S = 5.0


class Heartbeat:
    """No se retiene en el broker: un latido antiguo nunca puede parecer actual."""

    def __init__(self, client: mqtt.Client, component: str, snapshot: Callable[[], dict]) -> None:
        self._client = client
        self._topic = f"{config.TOPIC_HEALTH}/{component}"
        self._snapshot = snapshot
        self._stopped = threading.Event()
        self._thread = threading.Thread(target=self._run, name=f"heartbeat-{component}", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stopped.set()
        if self._thread.is_alive():
            self._thread.join()

    def beat(self) -> None:
        if self._client.is_connected():
            sent_at = datetime.now(timezone.utc).isoformat()
            self._client.publish(self._topic, json.dumps({**self._snapshot(), "ts": sent_at}))

    def _run(self) -> None:
        delay = 0.5
        while not self._stopped.wait(delay):
            try:
                self.beat()
            except Exception:
                log.exception("No se pudo publicar el latido en %s", self._topic)
            delay = INTERVAL_S

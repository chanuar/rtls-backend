"""Recolector: une en una sola ronda lo que informa cada anchor conectado a la red.

Cada placa publica en rtls/reports/{anchor}; el resultado sale por rtls/ranges.
"""
from __future__ import annotations

import logging
import queue
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import paho.mqtt.client as mqtt

from rtls import config
from rtls.heartbeat import Heartbeat
from rtls.merging import AnchorClock, MergedRound, RoundMerger, decode, parse_report, uptime
from tools.mauwb_gateway import (
    MQTT_KEEPALIVE_S,
    RETRY_MAX_S,
    RETRY_MIN_S,
    RangePublisher,
    connect_publisher,
)

log = logging.getLogger("tools.collector")

SOURCE = "collector"
STATUS = "status"
LINKS = ("ethernet", "wifi")
REPEATED_WARNING_S = 60.0
IDLE_WAIT_S = 1.0


@dataclass
class AnchorState:
    clock: AnchorClock = field(default_factory=AnchorClock)
    seen_at: str | None = None
    last_report_at: str | None = None
    link: str | None = None
    reports: int = 0
    late: int = 0

    def health(self) -> dict:
        return {"seen_at": self.seen_at, "last_report_at": self.last_report_at, "link": self.link,
                "reports": self.reports, "late": self.late}


class Collector:
    def __init__(self, publisher: RangePublisher, topic: str, window_s: float) -> None:
        self.publisher = publisher
        self.topic = topic
        self.merger = RoundMerger(window_s)
        self.inbox: queue.SimpleQueue[tuple[float, str, bytes]] = queue.SimpleQueue()
        self.anchors: dict[str, AnchorState] = {}
        self.invalid = 0
        self.conflicts = 0
        self._next_warning: dict[str, float] = {}

    def subscribe(self, client: mqtt.Client) -> None:
        client.on_connect = self._on_connect
        client.on_message = self._on_message

    def _on_connect(self, client, userdata, flags, reason_code, properties) -> None:
        if not reason_code.is_failure:
            client.subscribe(f"{self.topic}/#")

    def _on_message(self, client, userdata, msg) -> None:
        self.inbox.put((time.monotonic(), msg.topic, msg.payload))

    def step(self) -> None:
        """Espera lo que falte para cerrar una ronda o a que llegue algo, y publica lo que esté listo."""
        wait = self.merger.wait_s(time.monotonic())
        try:
            message = self.inbox.get(timeout=IDLE_WAIT_S if wait is None else wait)
            while True:
                self.receive(*message)
                message = self.inbox.get_nowait()
        except queue.Empty:
            pass
        now = time.monotonic()
        for merged in self.merger.due(now):
            self._publish(merged, now)

    def receive(self, arrival: float, topic: str, payload: bytes) -> None:
        try:
            anchor, _, kind = topic.removeprefix(f"{self.topic}/").partition("/")
            if not anchor.strip() or kind not in ("", STATUS):
                raise ValueError("tema desconocido")
            data = decode(payload)
            report = None if kind == STATUS else parse_report(anchor, data)
            uptime_s = uptime(data)
            link = data.get("link")
            if link is not None and link not in LINKS:
                raise ValueError("link desconocido")
        except (ValueError, TypeError, RecursionError) as error:
            self.invalid += 1
            self._warn(f"invalid/{topic}", "Informe no válido en %s: %s", topic, error)
            return
        state = self.anchors.get(anchor) or AnchorState()
        self.anchors[anchor] = state
        if state.seen_at is None:
            log.info("%s conectado", anchor)
        measured, restarted = state.clock.measured(uptime_s, arrival)
        if restarted:
            self._warn(f"restart/{anchor}", "%s se ha reiniciado; si se repite, hay dos placas con ese ID", anchor)
        state.seen_at = datetime.now(timezone.utc).isoformat()
        if report is None:
            state.link = link
            return
        state.last_report_at = state.seen_at
        state.reports += 1
        if not self.merger.add(report, measured, arrival):
            state.late += 1
            self._warn(f"late/{anchor}", "%s llega tarde a sus rondas; %d informes perdidos hasta ahora",
                       anchor, state.late)

    def _publish(self, merged: MergedRound, now: float) -> None:
        self.conflicts += merged.conflicts
        if merged.conflicts:
            self._warn("conflict", "Distancias distintas para un mismo anchor en la ronda %d de %s",
                       merged.cycle, merged.tag)
        measured_at = datetime.now(timezone.utc) - timedelta(seconds=now - merged.measured)
        self.publisher.publish({
            "tag": merged.tag, "cycle": merged.cycle, "ts": measured_at.isoformat(),
            "ranges": merged.ranges, "source": SOURCE, "reporters": merged.reporters,
        })

    def _warn(self, key: str, message: str, *args: object) -> None:
        now = time.monotonic()
        if now >= self._next_warning.get(key, 0.0):
            self._next_warning[key] = now + REPEATED_WARNING_S
            log.warning(message, *args)

    def health(self) -> dict:
        return {**self.publisher.health(SOURCE, None, None), "invalid": self.invalid, "conflicts": self.conflicts,
                "anchors": {anchor: state.health() for anchor, state in sorted(self.anchors.copy().items())}}


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    publisher = connect_publisher(config.MQTT_HOST, config.MQTT_PORT, config.TOPIC_RANGES)
    collector = Collector(publisher, config.TOPIC_REPORTS, config.MERGE_WINDOW_S)
    subscriber = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    collector.subscribe(subscriber)
    subscriber.reconnect_delay_set(RETRY_MIN_S, RETRY_MAX_S)
    subscriber.connect_async(config.MQTT_HOST, config.MQTT_PORT, MQTT_KEEPALIVE_S)
    subscriber.loop_start()
    heartbeat = Heartbeat(publisher.client, "gateway", collector.health)
    heartbeat.start()
    log.info("Uniendo %s/+ -> %s en mqtt://%s:%d", config.TOPIC_REPORTS, config.TOPIC_RANGES,
             config.MQTT_HOST, config.MQTT_PORT)
    try:
        while True:
            collector.step()
    except KeyboardInterrupt:
        log.info("Recolector detenido")
    finally:
        heartbeat.stop()
        subscriber.disconnect()
        subscriber.loop_stop()
        publisher.close()


if __name__ == "__main__":
    main()

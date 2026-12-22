"""Pasarela serie MaUWB AT -> MQTT.

Conecta por USB solo el anchor A0, que recibe la ronda completa del sistema.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
from collections import deque
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from functools import partial
from pathlib import Path

import paho.mqtt.client as mqtt
import serial
from serial.tools import list_ports

sys.path.insert(0, str(Path(__file__).parents[1]))

from rtls.heartbeat import Heartbeat  # noqa: E402

log = logging.getLogger("tools.mauwb_gateway")

SOURCE = "gateway"

SERIAL_TIMEOUT_S = 1
RETRY_MIN_S = 1
RETRY_MAX_S = 10
SILENCE_WARNING_S = 10
MQTT_STARTUP_WAIT_S = 1
MAX_LINE_BYTES = 4096
# paho tarda hasta dos periodos en notar un broker que deja de responder sin cerrar.
MQTT_KEEPALIVE_S = 5


def _field(line: str, name: str) -> str:
    match = re.search(rf"(?:^|,)\s*{re.escape(name)}:([^,]+)", line)
    if not match:
        raise ValueError(f"falta {name}")
    return match.group(1).strip()


def _array(line: str, name: str) -> list[str]:
    match = re.search(rf"(?:^|,)\s*{re.escape(name)}:\(([^)]*)\)", line)
    if not match:
        raise ValueError(f"falta {name}")
    return [value.strip() for value in match.group(1).split(",")]


def parse_at_range(line: str, distance_scale: float = 0.01) -> dict:
    """Convierte una linea AT+RANGE de Makerfabs al ciclo MQTT del backend."""
    line = line.strip()
    if not line.startswith("AT+RANGE="):
        raise ValueError("no es una linea AT+RANGE")
    body = line.removeprefix("AT+RANGE=")
    tag = int(_field(body, "tid"))
    sequence = int(_field(body, "seq"))
    raw_ranges = _array(body, "range")
    anchor_ids = _array(body, "ancid")
    if len(raw_ranges) != len(anchor_ids):
        raise ValueError("range y ancid tienen distinta longitud")

    try:
        raw_rssi = _array(body, "rssi")
    except ValueError:
        raw_rssi = []

    ranges = []
    for index, (raw_distance, raw_anchor) in enumerate(zip(raw_ranges, anchor_ids)):
        anchor = int(raw_anchor)
        distance = float(raw_distance) * distance_scale
        if anchor < 0 or distance <= 0:
            continue
        item = {"anchor": f"A{anchor}", "distance": round(distance, 4)}
        if index < len(raw_rssi):
            rssi = float(raw_rssi[index])
            if rssi != 0:
                item["rssi"] = rssi
        ranges.append(item)

    if not ranges:
        raise ValueError("la linea no contiene rangos validos")
    return {
        "tag": f"T{tag}",
        "cycle": sequence,
        "ts": datetime.now(timezone.utc).isoformat(),
        "ranges": ranges,
    }


def _open_error(port: str, error: Exception) -> str:
    available = ", ".join(item.device for item in list_ports.comports()) or "ninguno"
    return f"No se pudo abrir {port}: {error}. Puertos disponibles: {available}"


def _range_lines(source: serial.SerialBase, port: str) -> Iterator[str]:
    """Entrega solo lineas AT+RANGE terminadas; lo pendiente se pierde con el corte."""
    pending = b""
    last_range = time.monotonic()
    silent = False
    while True:
        if not silent and time.monotonic() - last_range >= SILENCE_WARNING_S:
            silent = True
            log.warning(
                "%s esta abierto pero no entrega lineas AT+RANGE desde hace %d s;"
                " revisa puerto, baudios, firmware USB y que T0 este encendido",
                port, SILENCE_WARNING_S,
            )
        pending += source.readline(MAX_LINE_BYTES)
        if not pending.endswith(b"\n"):
            if len(pending) >= MAX_LINE_BYTES:
                pending = b""
            continue
        line, pending = pending.decode("utf-8", errors="replace").strip(), b""
        if line.startswith("AT+RANGE="):
            last_range = time.monotonic()
            silent = False
            yield line


def _reopen(open_port: Callable[[], serial.SerialBase], port: str, delay: float) -> tuple[serial.SerialBase, float]:
    last_warning = None
    while True:
        time.sleep(delay)
        delay = min(delay * 2, RETRY_MAX_S)
        try:
            source = open_port()
        except OSError as error:
            warning = _open_error(port, error)
            if warning != last_warning:
                log.warning("%s. Se sigue reintentando", warning)
                last_warning = warning
        else:
            log.info("Puerto serie %s recuperado", port)
            return source, delay


def read_rounds(open_port: Callable[[], serial.SerialBase], source: serial.SerialBase, port: str) -> Iterator[str]:
    """Lee rondas sin fin; tras un corte cierra el puerto antes de reabrirlo."""
    delay = RETRY_MIN_S
    while True:
        try:
            with source:
                for line in _range_lines(source, port):
                    delay = RETRY_MIN_S
                    yield line
        except OSError as error:
            log.warning("Puerto serie %s perdido: %s. Se reintenta abrirlo", port, error)
        source, delay = _reopen(open_port, port, delay)


class RangePublisher:
    """Publica con QoS 0 y cuenta las rondas que no llegan a salir hacia el broker.

    La cuenta es un minimo: sin confirmacion, una ronda entregada al sistema
    operativo justo antes de un corte puede perderse sin que se sepa.
    """

    def __init__(self, client: mqtt.Client, topic: str) -> None:
        self.client = client
        self.topic = topic
        self.lost = 0
        self.sent_total = 0
        self.lost_total = 0
        self.last_round_at: str | None = None
        self._unsent: deque[mqtt.MQTTMessageInfo] = deque()
        self._connection_warnings: set[str] = set()
        client.on_connect = self._on_connect
        client.on_connect_fail = self._on_connect_fail
        client.on_disconnect = self._on_disconnect

    def publish(self, payload: dict) -> None:
        self.last_round_at = datetime.now(timezone.utc).isoformat()
        self._count_dropped()
        # paho acepta rondas antes del CONNACK y las entregaria tarde.
        if not self.client.is_connected():
            self._lose_round()
            return
        info = self.client.publish(self.topic, json.dumps(payload))
        if info.rc != mqtt.MQTT_ERR_SUCCESS:
            self._lose_round()
            return
        self._unsent.append(info)
        self.sent_total += 1
        if self.lost:
            log.info("Publicacion MQTT recuperada. Rondas perdidas: %d como minimo", self.lost)
            self.lost = 0

    def close(self) -> None:
        connected = self.client.is_connected()
        self.client.disconnect()
        if connected:
            self.client.loop_stop()
        self._count_dropped()
        if self.lost:
            log.warning("Salida sin recuperar MQTT. Rondas perdidas: %d como minimo", self.lost)

    def _count_dropped(self) -> None:
        while self._unsent:
            try:
                if not self._unsent[0].is_published():
                    return
            except RuntimeError:
                self._lose_round()
            self._unsent.popleft()

    def _lose_round(self) -> None:
        if not self.lost:
            log.warning("MQTT no disponible: las rondas se pierden hasta recuperar la conexion")
        self.lost += 1
        self.lost_total += 1

    def health(self, source: str, port: str | None, port_open: bool | None) -> dict:
        """El puerto abierto no implica medidas: last_round_at dice cuando llego la ultima."""
        return {"source": source, "port": port, "port_open": port_open, "last_round_at": self.last_round_at,
                "sent": self.sent_total, "lost": self.lost_total}

    def _warn_connection(self, message: str) -> None:
        if message not in self._connection_warnings:
            self._connection_warnings.add(message)
            log.warning("%s; se sigue reintentando", message)

    def _on_connect(self, client, userdata, flags, reason_code, properties) -> None:
        if reason_code.is_failure:
            self._warn_connection(f"El broker MQTT rechaza la conexion ({reason_code})")
            return
        self._connection_warnings.clear()
        log.info("Conectado a MQTT")

    def _on_connect_fail(self, client, userdata) -> None:
        self._warn_connection("No se puede conectar con el broker MQTT")

    def _on_disconnect(self, client, userdata, flags, reason_code, properties) -> None:
        if reason_code.is_failure:
            self._warn_connection(f"Conexion MQTT perdida ({reason_code})")


def connect_publisher(host: str, port: int, topic: str) -> RangePublisher:
    """Espera un momento al broker y, si no responde, sigue conectando en segundo plano."""
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    publisher = RangePublisher(client, topic)
    client.reconnect_delay_set(RETRY_MIN_S, RETRY_MAX_S)
    client.connect_async(host, port, MQTT_KEEPALIVE_S)
    client.loop_start()
    deadline = time.monotonic() + MQTT_STARTUP_WAIT_S
    while not client.is_connected() and time.monotonic() < deadline:
        time.sleep(0.05)
    return publisher


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Publica las medidas MaUWB serie en MQTT")
    parser.add_argument("--port", default=os.getenv("MAUWB_SERIAL_PORT"), required=not os.getenv("MAUWB_SERIAL_PORT"))
    parser.add_argument("--baud", type=int, default=int(os.getenv("MAUWB_BAUD", "115200")))
    parser.add_argument("--mqtt-host", default=os.getenv("RTLS_MQTT_HOST", "localhost"))
    parser.add_argument("--mqtt-port", type=int, default=int(os.getenv("RTLS_MQTT_PORT", "1883")))
    parser.add_argument("--topic", default=os.getenv("RTLS_TOPIC_RANGES", "rtls/ranges"))
    parser.add_argument("--distance-scale", type=float, default=float(os.getenv("MAUWB_DISTANCE_SCALE", "0.01")))
    return parser.parse_args()


def run(args: argparse.Namespace) -> None:
    open_port = partial(serial.serial_for_url, args.port, baudrate=args.baud, timeout=SERIAL_TIMEOUT_S)
    log.info("Leyendo %s a %d baud -> mqtt://%s:%d/%s",
             args.port, args.baud, args.mqtt_host, args.mqtt_port, args.topic)
    # El puerto se abre al final para no leer rondas antes de poder publicarlas.
    publisher = connect_publisher(args.mqtt_host, args.mqtt_port, args.topic)
    opened: list[serial.SerialBase] = []

    def tracked_open() -> serial.SerialBase:
        opened[:] = [open_port()]
        return opened[0]

    heartbeat = Heartbeat(publisher.client, "gateway", lambda: publisher.health(
        SOURCE, args.port, bool(opened) and opened[0].is_open))
    heartbeat.start()
    try:
        try:
            source = tracked_open()
        except (OSError, ValueError) as error:
            raise SystemExit(_open_error(args.port, error)) from None
        for line in read_rounds(tracked_open, source, args.port):
            try:
                payload = parse_at_range(line, args.distance_scale)
            except ValueError as error:
                log.warning("Medida descartada: %s: %s", error, line[:160])
                continue
            publisher.publish({**payload, "source": SOURCE})
    finally:
        heartbeat.stop()
        publisher.close()


def main() -> None:
    args = _parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        run(args)
    except KeyboardInterrupt:
        log.info("Pasarela detenida")


if __name__ == "__main__":
    main()

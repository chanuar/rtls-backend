"""Pasarela serie MaUWB AT -> MQTT.

Conecta por USB solo el anchor A0, que recibe la ronda completa del sistema.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import time
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from functools import partial

import paho.mqtt.client as mqtt
import serial
from serial.tools import list_ports

log = logging.getLogger("tools.mauwb_gateway")

SERIAL_TIMEOUT_S = 1
RETRY_MIN_S = 1
RETRY_MAX_S = 10
SILENCE_WARNING_S = 10
MAX_LINE_BYTES = 4096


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
    try:
        source = open_port()
    except (OSError, ValueError) as error:
        raise SystemExit(_open_error(args.port, error)) from None
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    client.connect(args.mqtt_host, args.mqtt_port)
    client.loop_start()
    for line in read_rounds(open_port, source, args.port):
        try:
            payload = parse_at_range(line, args.distance_scale)
        except ValueError as error:
            log.warning("Medida descartada: %s: %s", error, line[:160])
            continue
        client.publish(args.topic, json.dumps(payload))


def main() -> None:
    args = _parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        run(args)
    except KeyboardInterrupt:
        log.info("Pasarela detenida")


if __name__ == "__main__":
    main()

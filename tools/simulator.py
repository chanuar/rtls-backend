from __future__ import annotations

import argparse
import logging
import math
import random
import time
from datetime import datetime, timezone

import psycopg

from rtls import calibration, config
from rtls.heartbeat import Heartbeat
from tools.mauwb_gateway import connect_publisher

NOISE_STD = 0.10
UPDATE_RATE_HZ = 1.0
SOURCE = "simulator"


class WalkingTag:
    def __init__(self, tag_id: str, anchors: dict[str, tuple[float, float, float]],
                 tag_height: float = config.TAG_HEIGHT, still_at: tuple[float, float] | None = None,
                 biases: dict[str, float] | None = None):
        self.id = tag_id
        self.anchors = anchors
        self.tag_height = tag_height
        self.still_at = still_at
        self.biases = biases or {}
        self.walk_x = (min(a[0] for a in anchors.values()), max(a[0] for a in anchors.values()))
        self.walk_y = (min(a[1] for a in anchors.values()), max(a[1] for a in anchors.values()))
        self.x = random.uniform(*self.walk_x)
        self.y = random.uniform(*self.walk_y)
        self.target = (random.uniform(*self.walk_x), random.uniform(*self.walk_y))
        self.speed = random.uniform(0.6, 1.2)
        if still_at:
            self.x, self.y = still_at

    def step(self, dt: float) -> None:
        if self.still_at:
            return
        tx, ty = self.target
        dx, dy = tx - self.x, ty - self.y
        distance = math.hypot(dx, dy)
        if distance < 0.3:
            if random.random() < 0.3:
                self.target = (random.uniform(*self.walk_x), random.uniform(*self.walk_y))
            return
        movement = min(self.speed * dt, distance)
        self.x += dx / distance * movement
        self.y += dy / distance * movement

    def cycle(self, sequence: int) -> dict:
        ranges = []
        for anchor, (ax, ay, az) in self.anchors.items():
            real = math.sqrt((self.x - ax) ** 2 + (self.y - ay) ** 2 + (az - self.tag_height) ** 2)
            real += self.biases.get(anchor, 0.0)
            ranges.append({
                "anchor": anchor,
                "distance": max(0.001, round(real + random.gauss(0, NOISE_STD), 3)),
                "rssi": round(random.uniform(-85, -70), 1),
            })
        return {
            "tag": self.id,
            "cycle": sequence,
            "ts": datetime.now(timezone.utc).isoformat(),
            "ranges": ranges,
            "source": SOURCE,
        }


def publish_walk(tag: WalkingTag, rate_hz: float = UPDATE_RATE_HZ) -> None:
    publisher = connect_publisher(config.MQTT_HOST, config.MQTT_PORT, config.TOPIC_RANGES)
    heartbeat = Heartbeat(publisher.client, "gateway", lambda: publisher.health(SOURCE, None, None))
    heartbeat.start()
    last = time.time()
    sequence = 0
    try:
        while True:
            now = time.time()
            tag.step(now - last)
            last = now
            publisher.publish(tag.cycle(sequence))
            sequence = (sequence + 1) % 256
            time.sleep(1 / rate_hz)
    finally:
        heartbeat.stop()
        publisher.close()


def _bias(text: str) -> tuple[str, float]:
    anchor, separator, metres = text.partition("=")
    if not separator or not anchor:
        raise argparse.ArgumentTypeError("usa ANCHOR=METROS, por ejemplo A1=0.4")
    return anchor, _finite(metres)


def _finite(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise argparse.ArgumentTypeError("debe ser un numero finito")
    return value


def _parse_args(arguments: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Publica rondas sinteticas de un tag en MQTT")
    parser.add_argument("--tag", default="T0")
    parser.add_argument("--still", nargs=2, type=_finite, metavar=("X", "Y"), help="deja el tag quieto en ese punto (m)")
    parser.add_argument("--rate", type=_finite, default=UPDATE_RATE_HZ, help="rondas por segundo")
    parser.add_argument("--bias", type=_bias, action="append", default=[], metavar="ANCHOR=METROS",
                        help="alarga siempre las distancias de un anchor; se puede repetir")
    args = parser.parse_args(arguments)
    if args.rate <= 0:
        parser.error("--rate debe ser mayor que 0")
    return args


def main() -> None:
    args = _parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    with psycopg.connect(config.DATABASE_URL) as db, db.cursor() as cur:
        cur.execute(calibration.CURRENT_SQL)
        current, _ = calibration.from_rows(cur.fetchall(), config.TAG_HEIGHT)
    if len(current.anchors) < calibration.MIN_ANCHORS:
        raise ValueError("Se necesitan las coordenadas de al menos 3 anchors en PostgreSQL")
    unknown = {anchor for anchor, _ in args.bias} - current.anchors.keys()
    if unknown:
        raise SystemExit(f"Anchors desconocidos en --bias: {', '.join(sorted(unknown))}")
    tag = WalkingTag(args.tag, current.anchors, current.tag_height, args.still and tuple(args.still), dict(args.bias))
    print(f"Simulando {tag.id} con {len(current.anchors)} anchors -> mqtt://{config.MQTT_HOST}:{config.MQTT_PORT}"
          f"/{config.TOPIC_RANGES} (Ctrl+C para parar)")
    try:
        publish_walk(tag, args.rate)
    except KeyboardInterrupt:
        print("Simulador detenido")


if __name__ == "__main__":
    main()

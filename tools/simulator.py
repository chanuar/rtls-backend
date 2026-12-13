from __future__ import annotations

import logging
import math
import random
import time
from datetime import datetime, timezone

import psycopg

from rtls import config
from tools.mauwb_gateway import connect_publisher

NOISE_STD = 0.10
UPDATE_PERIOD = 1.0


class WalkingTag:
    def __init__(self, tag_id: str, anchors: dict[str, tuple[float, float, float]]):
        self.id = tag_id
        self.anchors = anchors
        self.walk_x = (min(a[0] for a in anchors.values()), max(a[0] for a in anchors.values()))
        self.walk_y = (min(a[1] for a in anchors.values()), max(a[1] for a in anchors.values()))
        self.x = random.uniform(*self.walk_x)
        self.y = random.uniform(*self.walk_y)
        self.target = (random.uniform(*self.walk_x), random.uniform(*self.walk_y))
        self.speed = random.uniform(0.6, 1.2)

    def step(self, dt: float) -> None:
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
            real = math.sqrt((self.x - ax) ** 2 + (self.y - ay) ** 2 + (az - config.TAG_HEIGHT) ** 2)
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
        }


def publish_walk(tag: WalkingTag) -> None:
    publisher = connect_publisher(config.MQTT_HOST, config.MQTT_PORT, config.TOPIC_RANGES)
    last = time.time()
    sequence = 0
    try:
        while True:
            now = time.time()
            tag.step(now - last)
            last = now
            publisher.publish(tag.cycle(sequence))
            sequence = (sequence + 1) % 256
            time.sleep(UPDATE_PERIOD)
    finally:
        publisher.close()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    with psycopg.connect(config.DATABASE_URL) as db, db.cursor() as cur:
        cur.execute("SELECT id, x, y, z FROM anchors WHERE id IN ('A0', 'A1', 'A2', 'A3') ORDER BY id")
        anchors = {row[0]: tuple(row[1:]) for row in cur.fetchall()}
    if len(anchors) != 4 or not all(math.isfinite(v) for xyz in anchors.values() for v in xyz):
        raise ValueError("Se necesitan coordenadas finitas de A0-A3 en PostgreSQL")
    tag = WalkingTag("T0", anchors)
    print(f"Simulando T0 con 4 anchors -> mqtt://{config.MQTT_HOST}:{config.MQTT_PORT}/{config.TOPIC_RANGES} (Ctrl+C para parar)")
    try:
        publish_walk(tag)
    except KeyboardInterrupt:
        print("Simulador detenido")


if __name__ == "__main__":
    main()

"""Motor MQTT -> trilateracion -> PostgreSQL -> MQTT.

El formato recomendado agrupa en un ciclo todas las distancias que entrega el
MaUWB. El formato antiguo de una distancia por mensaje sigue aceptado para no
romper clientes existentes.

Ejecutar: python -m rtls.engine
"""
from __future__ import annotations

import json
import logging
import math
import time
from collections import defaultdict
from copy import deepcopy
from datetime import datetime, timezone

import numpy as np
import paho.mqtt.client as mqtt
import psycopg

from . import config
from .positioning.kalman import KalmanFilter2D
from .positioning.trilateration import project_to_2d, trilaterate

log = logging.getLogger("rtls.engine")

DB_CONNECT_TIMEOUT_S = 3
DB_RETRY_S = 2
MQTT_MAX_RETRY_S = 10
DISCARD_LOG_INTERVAL_S = 10
ENGINE_LOCK_ID = 0x52544C53
REPEATED_WARNING_S = 60.0


class FutureTimestampError(ValueError):
    pass


def _timestamp(value: object | None, now: datetime) -> datetime:
    if value is None:
        return now
    if not isinstance(value, str):
        raise ValueError("ts debe ser una fecha ISO 8601")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("ts debe incluir zona horaria")
    if (parsed - now).total_seconds() > config.MAX_FUTURE_S:
        raise FutureTimestampError("ts demasiado adelantado en el futuro")
    return parsed


def _id(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} debe ser texto no vacio")
    return value.strip()


def _tag(value: object) -> str:
    tag = _id(value, "tag")
    if not tag.isprintable() or any(character in tag for character in "+#/"):
        raise ValueError("tag no puede contener +, #, / ni caracteres de control")
    return tag


def _number(value: object, name: str, *, positive: bool = False) -> float:
    result = float(value)
    if not math.isfinite(result) or (positive and result <= 0):
        raise ValueError(f"{name} no es valido")
    return result


def _cycle(value: object) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError("cycle debe ser un numero o texto")
    return _id(str(value), "cycle")


class Engine:
    def __init__(self) -> None:
        self._open_db()
        self.buffer: dict[str, dict[str, tuple[float, float]]] = defaultdict(dict)
        self.filters: dict[str, KalmanFilter2D] = defaultdict(
            lambda: KalmanFilter2D(config.KF_PROCESS_NOISE, config.KF_MEASUREMENT_NOISE)
        )
        self.last_position_ts: dict[str, float] = {}
        self.last_position: dict[str, np.ndarray] = {}
        self.last_cycle: dict[str, str] = {}
        self.last_measurement_ts: dict[str, float] = {}
        self.last_legacy_fix_ts: dict[str, float] = {}
        self.discards: dict[tuple[str, str], tuple[float, int]] = {}
        self.locked_db: psycopg.Connection | None = None
        self.next_warning: dict[str, float] = {}

        self.mqtt = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        self.mqtt.on_connect = self._on_connect
        self.mqtt.on_connect_fail = self._on_connect_fail
        self.mqtt.on_disconnect = self._on_disconnect
        self.mqtt.on_message = self._on_message

    def _connect_db(self) -> psycopg.Connection:
        return psycopg.connect(
            config.DATABASE_URL, autocommit=True, connect_timeout=DB_CONNECT_TIMEOUT_S,
        )

    def _open_db(self) -> None:
        while True:
            try:
                self.db = self._connect_db()
                try:
                    self.anchors = self._load_anchors()
                except Exception:
                    self.db.close()
                    raise
                return
            except (psycopg.OperationalError, psycopg.InterfaceError) as error:
                log.warning("PostgreSQL no disponible, reintento en %d s: %s", DB_RETRY_S, error)
                time.sleep(DB_RETRY_S)

    def _load_anchors(self) -> dict[str, tuple[float, float, float]]:
        with self.db.cursor() as cur:
            cur.execute("SELECT id, x, y, z FROM anchors")
            anchors = {row[0]: (row[1], row[2], row[3]) for row in cur.fetchall()}
        if not anchors:
            raise RuntimeError("No hay anchors en la BD. Carga sql/schema.sql.")
        return anchors

    def _on_connect(self, client, userdata, flags, reason_code, properties) -> None:
        if reason_code.is_failure:
            log.warning("El broker MQTT rechaza la conexion (%s)", reason_code)
            return
        log.info("Conectado a MQTT (%s)", reason_code)
        client.subscribe(config.TOPIC_RANGES)

    def _on_connect_fail(self, client, userdata) -> None:
        log.warning("Broker MQTT %s:%d no disponible; se reintentara", config.MQTT_HOST, config.MQTT_PORT)

    def _on_disconnect(self, client, userdata, flags, reason_code, properties) -> None:
        if reason_code.is_failure:
            log.warning("Conexion MQTT perdida (%s); se reintentara", reason_code)

    def _on_message(self, client, userdata, msg) -> None:
        try:
            payload = json.loads(msg.payload)
            if not isinstance(payload, dict):
                raise ValueError("El mensaje debe ser un objeto")
            if self.db.closed:
                self.db = self._connect_db()
            anchors = self._load_anchors()
            if anchors != self.anchors:
                self.anchors = anchors
                self.buffer.clear()
                self.filters.clear()
                self.last_position.clear()
                log.info("Coordenadas actualizadas; filtros reiniciados")
            if "ranges" in payload:
                self._handle_cycle(payload)
            else:
                self._handle_range(payload)
        except (psycopg.OperationalError, psycopg.InterfaceError):
            self.db.close()
            log.exception("Conexion PostgreSQL perdida; se reintentara con el siguiente mensaje")
        except FutureTimestampError as error:
            self._log_discard(_tag(payload["tag"]), str(error), payload["ts"])
        except (ValueError, TypeError, KeyError):
            log.exception("Mensaje invalido en %s: %r", msg.topic, msg.payload[:200])
        except Exception:
            log.exception("Error procesando mensaje en %s", msg.topic)

    def _log_discard(self, tag: str, reason: str, sent_at: object) -> None:
        now = time.monotonic()
        next_notice, pending = self.discards.get((tag, reason), (now, 0))
        pending += 1
        if now >= next_notice:
            log.warning("%s: medidas descartadas: %d, %s (ultima ts=%s)", tag, pending, reason, sent_at)
            next_notice, pending = now + DISCARD_LOG_INTERVAL_S, 0
        self.discards[tag, reason] = (next_notice, pending)

    def _recover_from_clock_step(self, tag: str, now: datetime) -> None:
        last = self.last_measurement_ts.get(tag, float("-inf"))
        if last - now.timestamp() <= config.MAX_FUTURE_S:
            return
        log.warning(
            "El reloj del motor ha retrocedido: la ultima medida de %s queda %.1f s en el futuro;"
            " se reinicia su seguimiento", tag, last - now.timestamp(),
        )
        for state in (self.buffer, self.filters, self.last_position, self.last_position_ts,
                      self.last_cycle, self.last_measurement_ts, self.last_legacy_fix_ts):
            state.pop(tag, None)

    def _handle_cycle(self, payload: dict) -> None:
        tag = _tag(payload.get("tag"))
        cycle = _cycle(payload.get("cycle"))
        now = datetime.now(timezone.utc)
        sent_at = _timestamp(payload.get("ts"), now)
        ts = min(sent_at, now)
        self._recover_from_clock_step(tag, now)
        elapsed = sent_at.timestamp() - self.last_measurement_ts.get(tag, float("-inf"))
        if elapsed <= 0:
            self._log_discard(tag, "ts no posterior a la anterior", sent_at)
            return
        if self.last_cycle.get(tag) == cycle and elapsed <= config.RANGE_WINDOW_S:
            self._log_discard(tag, "ciclo repetido", sent_at)
            return

        raw_ranges = payload.get("ranges")
        if not isinstance(raw_ranges, list) or not raw_ranges:
            raise ValueError("ranges debe ser una lista no vacia")

        distances: dict[str, float] = {}
        seen = set()
        rows = []
        for item in raw_ranges:
            if not isinstance(item, dict):
                raise ValueError("cada rango debe ser un objeto")
            anchor = _id(item.get("anchor"), "anchor")
            if anchor not in self.anchors:
                raise ValueError(f"anchor desconocido: {anchor}")
            if anchor in seen:
                raise ValueError(f"anchor repetido en el ciclo: {anchor}")
            seen.add(anchor)
            distance = _number(item.get("distance"), "distance", positive=True)
            rssi = None if item.get("rssi") is None else _number(item["rssi"], "rssi")
            az = self.anchors[anchor][2]
            rows.append((tag, anchor, ts, distance, rssi, None if rows else json.dumps(payload)))
            try:
                distances[anchor] = project_to_2d(distance, az, config.TAG_HEIGHT, config.RANGE_HEIGHT_TOLERANCE)
            except ValueError:
                log.warning("Rango imposible descartado para posicion: %s/%s", tag, anchor)

        if not self._store_ranges(tag, rows):
            return
        if len(distances) < config.MIN_ANCHORS:
            log.warning(
                "Ciclo %s/%s guardado sin posicion: %d anchors",
                tag, cycle, len(distances),
            )
        else:
            self._calculate_position(tag, ts, distances)
        self.last_cycle[tag] = cycle
        self.last_measurement_ts[tag] = sent_at.timestamp()

    def _handle_range(self, payload: dict) -> None:
        """Compatibilidad con el formato historico de un rango por mensaje."""
        tag = _tag(payload.get("tag"))
        anchor = _id(payload.get("anchor"), "anchor")
        distance = _number(payload.get("distance"), "distance", positive=True)
        rssi = None if payload.get("rssi") is None else _number(payload["rssi"], "rssi")
        now = datetime.now(timezone.utc)
        sent_at = _timestamp(payload.get("ts"), now)
        ts = min(sent_at, now)
        measured_at = sent_at.timestamp()
        self._recover_from_clock_step(tag, now)
        if (measured_at < self.last_measurement_ts.get(tag, float("-inf"))
                or measured_at <= self.buffer[tag].get(anchor, (float("-inf"), 0))[0]):
            self._log_discard(tag, "ts no posterior a la anterior", sent_at)
            return
        if anchor not in self.anchors:
            log.warning("Rango de anchor desconocido %s ignorado", anchor)
            return

        if not self._store_ranges(tag, [(tag, anchor, ts, distance, rssi, json.dumps(payload))]):
            return
        az = self.anchors[anchor][2]
        self.last_measurement_ts[tag] = measured_at
        try:
            horizontal = project_to_2d(distance, az, config.TAG_HEIGHT, config.RANGE_HEIGHT_TOLERANCE)
        except ValueError:
            self.buffer[tag].pop(anchor, None)
            log.warning("Rango imposible descartado para posicion: %s/%s", tag, anchor)
            return
        self.buffer[tag][anchor] = (measured_at, horizontal)
        self._try_position(tag, ts, measured_at)

    def _warn(self, message: str, *args: object) -> None:
        now = time.monotonic()
        if now >= self.next_warning.get(message, 0.0):
            self.next_warning[message] = now + REPEATED_WARNING_S
            log.warning(message, *args)

    def _lock_engine(self) -> bool:
        if self.locked_db is self.db:
            return True
        with self.db.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s)", (ENGINE_LOCK_ID,))
            if not cur.fetchone()[0]:
                self._warn("Otro motor ya procesa las rondas de esta base de datos; este queda en espera")
                return False
            # PostgreSQL libera el bloqueo en unos 20 s si el equipo del motor desaparece de la red.
            cur.execute(
                "SET tcp_keepalives_idle = 10; SET tcp_keepalives_interval = 5; SET tcp_user_timeout = 20000"
            )
        self.locked_db = self.db
        log.info("Este motor procesa las rondas de la base de datos")
        return True

    def _store_ranges(self, tag: str, rows: list[tuple]) -> bool:
        if not self._lock_engine():
            return False
        with self.db.transaction(), self.db.cursor() as cur:
            cur.execute(
                "SELECT NOT EXISTS (SELECT 1 FROM ranges WHERE tag_id = %s AND anchor_id = %s AND ts = %s)",
                rows[0][:3],
            )
            if not cur.fetchone()[0]:
                self._warn("Ronda de %s en %s ya guardada; se ignora", tag, rows[0][2])
                return False
            cur.execute("INSERT INTO tags (id) VALUES (%s) ON CONFLICT (id) DO NOTHING", (tag,))
            cur.executemany(
                "INSERT INTO ranges (tag_id, anchor_id, ts, distance, rssi, raw)"
                " VALUES (%s, %s, %s, %s, %s, %s)",
                rows,
            )
        return True

    def _try_position(self, tag: str, ts: datetime, now: float) -> None:
        fresh = {
            anchor: (measured_at, distance)
            for anchor, (measured_at, distance) in self.buffer[tag].items()
            if 0 <= now - measured_at <= config.RANGE_WINDOW_S
        }
        self.buffer[tag] = fresh
        if len(fresh) < config.MIN_ANCHORS or self.last_legacy_fix_ts.get(tag) == now:
            return
        self._calculate_position(tag, ts, {anchor: value[1] for anchor, value in fresh.items()})
        if self.last_position_ts.get(tag) == ts.timestamp():
            self.last_legacy_fix_ts[tag] = now

    def _calculate_position(self, tag: str, ts: datetime, distances: dict[str, float]) -> None:
        now = ts.timestamp()
        if now <= self.last_position_ts.get(tag, float("-inf")):
            return
        anchor_ids = list(distances)
        anchors_xy = np.array([self.anchors[anchor][:2] for anchor in anchor_ids])
        measured = np.array([distances[anchor] for anchor in anchor_ids])
        try:
            raw_position, rms = trilaterate(
                anchors_xy, measured,
                initial_guess=self.last_position.get(tag),
                min_spread=config.MIN_ANCHOR_SPREAD,
            )
        except ValueError as error:
            log.warning("Posicion rechazada para %s: %s", tag, error)
            return

        if not math.isfinite(rms) or rms > config.MAX_RMS:
            log.warning("Posicion rechazada para %s: RMS %.3f m", tag, rms)
            return
        dt = now - self.last_position_ts.get(tag, now)
        candidate_filter = deepcopy(self.filters[tag])
        filtered = candidate_filter.track(
            raw_position, dt, config.MAX_INNOVATION, config.TRACK_TIMEOUT_S)
        if filtered is None:
            log.warning("Posicion rechazada para %s: incompatible con la trayectoria", tag)
            return
        if not all(np.isfinite(value).all() for value in (filtered, candidate_filter.x, candidate_filter.P)):
            log.warning("Posicion rechazada para %s: resultado no finito", tag)
            return

        with self.db.cursor() as cur:
            cur.execute(
                "INSERT INTO positions (tag_id, ts, x, y, z, quality, n_anchors)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s)"
                " ON CONFLICT DO NOTHING",
                (tag, ts, float(filtered[0]), float(filtered[1]),
                 config.TAG_HEIGHT, rms, len(anchor_ids)),
            )
            if cur.rowcount == 0:
                self._warn("Posicion de %s en %s ya guardada por otro motor; no se publica", tag, ts)
                return
        self.filters[tag] = candidate_filter
        self.last_position_ts[tag] = now
        self.last_position[tag] = filtered
        self.mqtt.publish(
            f"{config.TOPIC_POSITIONS}/{tag}",
            json.dumps({
                "tag": tag,
                "ts": ts.isoformat(),
                "x": round(float(filtered[0]), 3),
                "y": round(float(filtered[1]), 3),
                "quality": round(rms, 3),
                "n_anchors": len(anchor_ids),
            }),
        )
        log.debug("%s -> (%.2f, %.2f) rms=%.2f n=%d", tag, filtered[0], filtered[1], rms, len(anchor_ids))

    def run(self) -> None:
        self.mqtt.reconnect_delay_set(max_delay=MQTT_MAX_RETRY_S)
        self.mqtt.connect_async(config.MQTT_HOST, config.MQTT_PORT)
        log.info("Motor de posicionamiento arrancado")
        self.mqtt.loop_forever(retry_first_connection=True)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    Engine().run()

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
import os
import time
from collections import Counter, defaultdict
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import paho.mqtt.client as mqtt
import psycopg

from . import calibration, config
from .calibration import Calibration
from .heartbeat import Heartbeat
from .positioning.estimate import Estimate, Settings, estimate, horizontal_distances
from .positioning.kalman import KalmanFilter2D

log = logging.getLogger("rtls.engine")

DB_CONNECT_TIMEOUT_S = 3
DB_RETRY_S = 2
MQTT_MAX_RETRY_S = 10
DISCARD_LOG_INTERVAL_S = 10
ENGINE_LOCK_ID = 0x52544C53
REPEATED_WARNING_S = 60.0
SCHEMA_LOCK_ID = 0x52544C54
SCHEMA_LOCK_TIMEOUT = "5s"
SCHEMA = Path(__file__).parents[1] / "sql" / "schema.sql"

MAX_SOURCE_LENGTH = 40

FUTURE = "future"
STALE = "stale"
REPEATED = "repeated"
INVALID_INPUT = "invalid_input"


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


def _source(payload: object) -> str | None:
    source = payload.get("source") if isinstance(payload, dict) else None
    return source[:MAX_SOURCE_LENGTH] if isinstance(source, str) and source.isprintable() else None


def _finite(value: float) -> float | None:
    return float(value) if math.isfinite(value) else None


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


class Engine:
    def __init__(self) -> None:
        self._open_db()
        self.buffer: dict[str, dict[str, tuple[float, float]]] = defaultdict(dict)
        self.filters: dict[str, KalmanFilter2D] = defaultdict(lambda: Settings.from_config().new_filter())
        self.last_position_ts: dict[str, float] = {}
        self.last_position: dict[str, np.ndarray] = {}
        self.last_cycle: dict[str, str] = {}
        self.last_measurement_ts: dict[str, float] = {}
        self.last_legacy_fix_ts: dict[str, float] = {}
        self.discards: dict[tuple[str, str], tuple[float, int]] = {}
        self.locked_db: psycopg.Connection | None = None
        self.next_warning: dict[str, float] = {}
        self.standby: bool | None = None
        self.started_at = datetime.now(timezone.utc)
        self.last_round_at: datetime | None = None
        self.last_position_at: datetime | None = None
        self.last_discard_at: datetime | None = None
        self.last_discard: str | None = None
        self.outcomes: Counter[str] = Counter()
        self.busy_since: float | None = None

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
                    self._prepare_schema()
                    self.calibration = self._load_calibration()
                    self._warn_ignored_tag_height()
                except Exception:
                    self.db.close()
                    raise
                return
            except (psycopg.OperationalError, psycopg.InterfaceError) as error:
                log.warning("PostgreSQL no disponible, reintento en %d s: %s", DB_RETRY_S, error)
                time.sleep(DB_RETRY_S)

    @property
    def anchors(self) -> calibration.Anchors:
        return self.calibration.anchors

    def _prepare_schema(self) -> None:
        with self.db.transaction(), self.db.cursor() as cur:
            cur.execute(f"SET LOCAL lock_timeout = '{SCHEMA_LOCK_TIMEOUT}'")
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (SCHEMA_LOCK_ID,))
            cur.execute(SCHEMA.read_text(encoding="utf-8"))

    def _load_calibration(self) -> Calibration:
        with self.db.cursor() as cur:
            cur.execute(calibration.CURRENT_SQL)
            current, note = calibration.from_rows(cur.fetchall(), config.TAG_HEIGHT)
        if not current.anchors:
            raise RuntimeError("No hay anchors en la BD. Carga sql/seed.sql.")
        return current if current.registered else self._register_calibration(note)

    def _warn_ignored_tag_height(self) -> None:
        if "RTLS_TAG_HEIGHT" in os.environ and self.calibration.tag_height != config.TAG_HEIGHT:
            log.warning("RTLS_TAG_HEIGHT=%g no se usa: la calibracion %d guarda %g m. Cambia la altura en Instalacion",
                        config.TAG_HEIGHT, self.calibration.version, self.calibration.tag_height)

    def _register_calibration(self, note: str) -> Calibration:
        with self.db.transaction(), self.db.cursor() as cur:
            cur.execute(calibration.LOCK_SQL)
            cur.execute(calibration.CURRENT_SQL)
            current, _ = calibration.from_rows(cur.fetchall(), config.TAG_HEIGHT)
            if current.registered:
                return current
            cur.execute(calibration.REGISTER_SQL, (current.tag_height, note))
            version = cur.fetchone()[0]
        log.info("Calibracion %d registrada: %s", version, note)
        return replace(current, version=version)

    def _apply_calibration(self, current: Calibration) -> None:
        if current == self.calibration:
            return
        moved = (current.anchors, current.tag_height) != (self.calibration.anchors, self.calibration.tag_height)
        self.calibration = current
        if moved:
            self.buffer.clear()
            self.filters.clear()
            self.last_position.clear()
            log.info("Calibracion %d aplicada; filtros reiniciados", current.version)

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
        payload = None
        self.busy_since = time.monotonic()
        try:
            payload = json.loads(msg.payload)
            if not isinstance(payload, dict):
                raise ValueError("El mensaje debe ser un objeto")
            if self.db.closed:
                self.db = self._connect_db()
            self._apply_calibration(self._load_calibration())
            if "ranges" in payload:
                self._handle_cycle(payload)
            else:
                self._handle_range(payload)
        except (psycopg.OperationalError, psycopg.InterfaceError):
            self.db.close()
            log.exception("Conexion PostgreSQL perdida; se reintentara con el siguiente mensaje")
        except FutureTimestampError as error:
            self._discard(payload, FUTURE, str(error), payload["ts"])
        except (ValueError, TypeError, KeyError) as error:
            log.exception("Mensaje invalido en %s: %r", msg.topic, msg.payload[:200])
            self._report_discard(payload, INVALID_INPUT, str(error))
        except Exception:
            log.exception("Error procesando mensaje en %s", msg.topic)
        finally:
            self.busy_since = None

    def _discard(self, payload: dict, outcome: str, reason: str, sent_at: object) -> None:
        self._log_discard(_tag(payload["tag"]), reason, sent_at)
        self._report_discard(payload, outcome, reason)

    def _report_discard(self, payload: object, outcome: str, reason: str) -> None:
        """Avisa de un mensaje que no llega a ser ronda. No se guarda: su contenido no es de fiar."""
        if self.standby:
            return
        self.outcomes[outcome] += 1
        self.last_discard_at, self.last_discard = datetime.now(timezone.utc), outcome
        try:
            tag = _tag(payload.get("tag") if isinstance(payload, dict) else None)
        except ValueError:
            return
        self._publish_diagnostic(tag, {"cycle": None, "ts": None, "source": _source(payload), "ranges": [],
                                       "outcome": outcome, "message": reason, "raw": None, "position": None})

    def _publish_diagnostic(self, tag: str, diagnostic: dict) -> None:
        self.mqtt.publish(f"{config.TOPIC_DIAGNOSTICS}/{tag}", json.dumps({
            "tag": tag,
            "received_at": datetime.now(timezone.utc).isoformat(),
            "calibration": self.calibration.version,
            "min_anchors": config.MIN_ANCHORS,
            **diagnostic,
        }))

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
            self._discard(payload, STALE, "ts no posterior a la anterior", sent_at)
            return
        if self.last_cycle.get(tag) == cycle and elapsed <= config.RANGE_WINDOW_S:
            self._discard(payload, REPEATED, "ciclo repetido", sent_at)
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
            distances[anchor] = distance
            rows.append((tag, anchor, ts, distance, rssi, None if rows else json.dumps(payload)))

        if not self._store_ranges(tag, rows):
            return
        horizontal = self._horizontal(tag, distances)
        source = _source(payload)
        result = self._calculate_position(tag, ts, horizontal, cycle, source)
        self._publish_diagnostic(tag, {
            "cycle": cycle,
            "ts": ts.isoformat(),
            "source": source,
            "ranges": self._range_details(rows, horizontal, result),
            "outcome": result.outcome,
            "message": result.message,
            "raw": None if result.raw is None else {
                "x": round(float(result.raw[0]), 3), "y": round(float(result.raw[1]), 3), "rms": round(result.rms, 3)},
            "position": None if not result.accepted else {
                "x": round(float(result.filtered[0]), 3), "y": round(float(result.filtered[1]), 3)},
        })
        self.last_cycle[tag] = cycle
        self.last_measurement_ts[tag] = sent_at.timestamp()

    def _horizontal(self, tag: str, distances: dict[str, float]) -> dict[str, float]:
        horizontal = horizontal_distances(
            distances, self.anchors, self.calibration.tag_height, config.RANGE_HEIGHT_TOLERANCE)
        for anchor in distances.keys() - horizontal.keys():
            log.warning("Rango imposible descartado para posicion: %s/%s", tag, anchor)
        return horizontal

    def _range_details(self, rows: list[tuple], horizontal: dict[str, float], result: Estimate) -> list[dict]:
        details = []
        for _, anchor, _, distance, rssi, _ in rows:
            used = anchor in horizontal
            residual = None
            if used and result.raw is not None:
                residual = round(horizontal[anchor] - math.dist(result.raw, self.anchors[anchor][:2]), 3)
            details.append({"anchor": anchor, "distance": round(distance, 3), "rssi": rssi,
                            "used": used and result.raw is not None,
                            "reason": None if used else "impossible_range", "residual": residual})
        return details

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
            self._discard(payload, STALE, "ts no posterior a la anterior", sent_at)
            return
        if anchor not in self.anchors:
            log.warning("Rango de anchor desconocido %s ignorado", anchor)
            self._report_discard(payload, INVALID_INPUT, f"anchor desconocido: {anchor}")
            return

        if not self._store_ranges(tag, [(tag, anchor, ts, distance, rssi, json.dumps(payload))]):
            return
        self.last_measurement_ts[tag] = measured_at
        horizontal = self._horizontal(tag, {anchor: distance})
        if not horizontal:
            self.buffer[tag].pop(anchor, None)
            return
        self.buffer[tag][anchor] = (measured_at, horizontal[anchor])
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
            self.standby = not cur.fetchone()[0]
            if self.standby:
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
        self.last_round_at = rows[0][2]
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

    def _calculate_position(
        self, tag: str, ts: datetime, horizontal: dict[str, float], cycle: str | None = None, source: str | None = None,
    ) -> Estimate:
        now = ts.timestamp()
        if now <= self.last_position_ts.get(tag, float("-inf")):
            return Estimate(STALE, "ts no posterior a la ultima posicion")
        dt = now - self.last_position_ts.get(tag, now)
        result = estimate(horizontal, self.anchors, Settings.from_config(), self.filters[tag],
                          self.last_position.get(tag), dt)
        if not self._store_result(tag, ts, len(horizontal), cycle, source, result):
            self._warn("Posicion de %s en %s ya guardada por otro motor; no se publica", tag, ts)
            return Estimate(REPEATED, "posicion ya guardada por otro motor", result.raw, result.rms)
        self.outcomes[result.outcome] += 1
        if not result.accepted:
            log.warning("Ronda de %s sin posicion (%s): %s", tag, result.outcome, result.message)
            return result

        self.filters[tag] = result.track
        self.last_position_ts[tag] = now
        self.last_position[tag] = result.filtered
        self.last_position_at = ts
        self.mqtt.publish(
            f"{config.TOPIC_POSITIONS}/{tag}",
            json.dumps({
                "tag": tag,
                "ts": ts.isoformat(),
                "x": round(float(result.filtered[0]), 3),
                "y": round(float(result.filtered[1]), 3),
                "quality": round(result.rms, 3),
                "n_anchors": len(horizontal),
            }),
        )
        log.debug("%s -> (%.2f, %.2f) rms=%.2f n=%d", tag, *result.filtered, result.rms, len(horizontal))
        return result

    def _store_result(
        self, tag: str, ts: datetime, n_anchors: int, cycle: str | None, source: str | None, result: Estimate,
    ) -> bool:
        """Guarda juntos la posicion y el resultado de la ronda. False si la posicion ya existia."""
        raw = [None, None] if result.raw is None else [_finite(value) for value in result.raw]
        filtered = [float(value) for value in result.filtered] if result.accepted else [None, None]
        rms = None if result.rms is None else _finite(result.rms)
        with self.db.transaction(), self.db.cursor() as cur:
            if result.accepted:
                cur.execute(
                    "INSERT INTO positions (tag_id, ts, x, y, z, quality, n_anchors)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s)"
                    " ON CONFLICT DO NOTHING",
                    (tag, ts, *filtered, self.calibration.tag_height, rms, n_anchors),
                )
                if cur.rowcount == 0:
                    return False
            cur.execute(
                "INSERT INTO cycles (tag_id, ts, cycle, source, calibration_id, outcome, raw_x, raw_y, rms, x, y)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
                " ON CONFLICT DO NOTHING",
                (tag, ts, cycle, source, self.calibration.version, result.outcome, *raw, rms, *filtered),
            )
        return True

    def health(self) -> dict:
        busy_since = self.busy_since
        return {
            "started_at": self.started_at.isoformat(),
            "standby": self.standby,
            "broker": self.mqtt.is_connected(),
            "database": not self.db.closed,
            "busy_s": 0 if busy_since is None else round(time.monotonic() - busy_since, 1),
            "last_round_at": _iso(self.last_round_at),
            "last_position_at": _iso(self.last_position_at),
            "last_discard_at": _iso(self.last_discard_at),
            "last_discard": self.last_discard,
            "outcomes": dict(self.outcomes),
            "calibration": self.calibration.version,
            "settings": asdict(Settings.from_config()),
        }

    def run(self) -> None:
        self.mqtt.reconnect_delay_set(max_delay=MQTT_MAX_RETRY_S)
        self.mqtt.connect_async(config.MQTT_HOST, config.MQTT_PORT)
        log.info("Motor de posicionamiento arrancado")
        # Conexion propia: la del motor no envia nada mientras una consulta la tiene bloqueada.
        health_client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        health_client.reconnect_delay_set(max_delay=MQTT_MAX_RETRY_S)
        health_client.connect_async(config.MQTT_HOST, config.MQTT_PORT)
        health_client.loop_start()
        heartbeat = Heartbeat(health_client, "engine", self.health)
        heartbeat.start()
        try:
            self.mqtt.loop_forever(retry_first_connection=True)
        finally:
            heartbeat.stop()
            health_client.disconnect()
            health_client.loop_stop()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    Engine().run()

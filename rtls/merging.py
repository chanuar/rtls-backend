"""Une los informes de varios anchors en una ronda por tag y ciclo. Sin red ni reloj propios."""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field

from .messages import finite_number, tag_id, text_id

MAX_REPORT_BYTES = 4096
MAX_RANGES = 8
CLOCK_BUCKET_S = 30.0
REMEMBER_CLOSED_S = 1.0
CONFLICT_M = 0.05


@dataclass(frozen=True)
class Report:
    """Lo que un anchor oye de un ciclo: puede ser la ronda entera o solo su propia distancia."""
    anchor: str
    tag: str
    cycle: int
    ranges: dict[str, dict]


@dataclass(frozen=True)
class MergedRound:
    tag: str
    cycle: int
    measured: float
    ranges: list[dict]
    reporters: list[str]
    conflicts: int


@dataclass
class _OpenRound:
    measured: float
    ranges: dict[str, dict] = field(default_factory=dict)
    reporters: set[str] = field(default_factory=set)
    conflicts: set[str] = field(default_factory=set)


def decode(payload: bytes) -> dict:
    if len(payload) > MAX_REPORT_BYTES:
        raise ValueError(f"el mensaje supera {MAX_REPORT_BYTES} bytes")
    data = json.loads(payload.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("el mensaje debe ser un objeto JSON")
    return data


def uptime(data: dict) -> float:
    value = data.get("uptime_ms")
    if type(value) is not int or value < 0:
        raise ValueError("uptime_ms debe ser un entero >= 0")
    return value / 1000


def parse_report(anchor: str, data: dict) -> Report:
    cycle = data.get("cycle")
    if type(cycle) is not int or cycle < 0:
        raise ValueError("cycle debe ser un entero >= 0")
    items = data.get("ranges")
    if not isinstance(items, list) or not 0 < len(items) <= MAX_RANGES:
        raise ValueError(f"ranges debe tener entre 1 y {MAX_RANGES} distancias")
    ranges: dict[str, dict] = {}
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("cada rango debe ser un objeto")
        measured = text_id(item.get("anchor"), "anchor")
        if measured in ranges:
            raise ValueError(f"anchor repetido en el informe: {measured}")
        ranges[measured] = {"anchor": measured,
                            "distance": finite_number(item.get("distance"), "distance", positive=True)}
        if item.get("rssi") is not None:
            ranges[measured]["rssi"] = finite_number(item["rssi"], "rssi")
    return Report(anchor, tag_id(data.get("tag")), cycle, ranges)


class AnchorClock:
    """Sitúa en el reloj del ordenador lo que fecha una placa que solo conoce su tiempo encendida.

    La llegada más rápida reciente marca la diferencia entre ambos relojes; lo que tarde
    de más es retraso de red. El mínimo se renueva para seguir la deriva del cuarzo.
    """

    def __init__(self) -> None:
        self._last_uptime = -math.inf
        self._reset(-math.inf)

    def _reset(self, now: float) -> None:
        self._previous = self._current = math.inf
        self._bucket_started = now

    def measured(self, uptime_s: float, arrival: float) -> tuple[float, bool]:
        """Momento de la medida y si la placa parece haberse reiniciado."""
        restarted = uptime_s < self._last_uptime
        self._last_uptime = uptime_s
        if restarted:
            self._reset(arrival)
        elif arrival - self._bucket_started >= CLOCK_BUCKET_S:
            self._previous, self._current, self._bucket_started = self._current, math.inf, arrival
        self._current = min(self._current, arrival - uptime_s)
        return uptime_s + min(self._previous, self._current), restarted


class RoundMerger:
    """Cada ronda se cierra window_s después de medirse, así que salen siempre en orden."""

    def __init__(self, window_s: float) -> None:
        self.window_s = window_s
        self._open: dict[tuple[str, int], _OpenRound] = {}
        self._closed: dict[tuple[str, int], float] = {}

    def add(self, report: Report, measured: float, now: float) -> bool:
        """False si el informe llega cuando su ronda ya se ha cerrado."""
        key = report.tag, report.cycle
        if now - measured > self.window_s or key in self._closed:
            return False
        merged = self._open.setdefault(key, _OpenRound(measured))
        merged.measured = min(merged.measured, measured)
        merged.reporters.add(report.anchor)
        for anchor, item in report.ranges.items():
            known = merged.ranges.get(anchor)
            if known and abs(known["distance"] - item["distance"]) > CONFLICT_M:
                merged.conflicts.add(anchor)
            if known is None or anchor == report.anchor:
                merged.ranges[anchor] = item
        return True

    def wait_s(self, now: float) -> float | None:
        if not self._open:
            return None
        return max(0.0, min(merged.measured for merged in self._open.values()) + self.window_s - now)

    def due(self, now: float) -> list[MergedRound]:
        self._closed = {key: at for key, at in self._closed.items() if now - at < REMEMBER_CLOSED_S}
        ready = sorted((merged.measured, key) for key, merged in self._open.items()
                       if now - merged.measured >= self.window_s)
        rounds = []
        for measured, key in ready:
            merged = self._open.pop(key)
            self._closed[key] = now
            rounds.append(MergedRound(*key, measured, [merged.ranges[anchor] for anchor in sorted(merged.ranges)],
                                      sorted(merged.reporters), len(merged.conflicts)))
        return rounds

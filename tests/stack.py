"""Arranca el sistema real en procesos separados, con una placa falsa y cortes de red provocados."""
import json
import math
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import paho.mqtt.client as mqtt
import psycopg
from websockets.sync.client import connect

ROOT = Path(__file__).parents[1]
ANCHORS = {"A0": (6.2, 2.2, 0.8), "A1": (7.37, 4.4, 0.8), "A2": (0.0, 4.4, 0.8), "A3": (0.0, 0.67, 0.8)}
TAG_HEIGHT = 1.0


def eventually(check, timeout=25.0, message="la condición no se cumple"):
    """Repite check hasta que devuelve algo verdadero."""
    deadline = time.monotonic() + timeout
    while True:
        result = check()
        if result:
            return result
        if time.monotonic() > deadline:
            raise AssertionError(f"Tras {timeout:g} s {message}. Último valor: {result!r}")
        time.sleep(0.1)


class Proxy:
    """Reenvía TCP a un servidor compartido y permite cortarlo solo para este sistema."""

    def __init__(self, host: str, port: int) -> None:
        self.target = (host, port)
        self.open: set[socket.socket] = set()
        self.port = 0
        self.restore()

    def restore(self) -> None:
        self.listener = socket.create_server(("127.0.0.1", self.port))
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._accept, args=(self.listener,), daemon=True).start()

    def cut(self) -> None:
        self.listener.close()
        for connection in list(self.open):
            _close(connection)

    def _accept(self, listener: socket.socket) -> None:
        while True:
            try:
                client, _ = listener.accept()
            except OSError:
                return
            try:
                server = socket.create_connection(self.target, 5)
            except OSError:
                client.close()
                continue
            server.settimeout(None)
            self.open |= {client, server}
            for source, sink in ((client, server), (server, client)):
                threading.Thread(target=self._copy, args=(source, sink), daemon=True).start()

    def _copy(self, source: socket.socket, sink: socket.socket) -> None:
        try:
            while data := source.recv(65536):
                sink.sendall(data)
        except OSError:
            pass
        for connection in (source, sink):
            _close(connection)
            self.open.discard(connection)


def _close(connection: socket.socket) -> None:
    try:
        connection.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    connection.close()


class Board:
    """Imita el puerto serie de A0: líneas AT+RANGE con las distancias de un tag en un punto."""

    def __init__(self, rate: float = 5.0) -> None:
        self.rate = rate
        self.point = (3.0, 2.0)
        self.visible = list(ANCHORS)
        self.sequence = 0
        self.port = 0
        self.connection: socket.socket | None = None
        self.plug()

    def plug(self) -> None:
        self.listener = socket.create_server(("127.0.0.1", self.port))
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._serve, args=(self.listener,), daemon=True).start()

    def unplug(self) -> None:
        self.listener.close()
        if self.connection:
            _close(self.connection)

    def send(self, line: str) -> None:
        self.connection.sendall(line.encode() + b"\r\n")

    def _serve(self, listener: socket.socket) -> None:
        while True:
            try:
                self.connection, _ = listener.accept()
                while True:
                    self.send(self._round())
                    time.sleep(1 / self.rate)
            except OSError:
                if listener.fileno() == -1:
                    return

    def _round(self) -> str:
        self.sequence += 1
        centimetres = [round(100 * math.dist(xyz, (*self.point, TAG_HEIGHT))) if anchor in self.visible else 0
                       for anchor, xyz in ANCHORS.items()]
        return (f"AT+RANGE=tid:0,mask:0F,seq:{self.sequence},range:({','.join(map(str, centimetres))}),"
                "ancid:(0,1,2,3),rssi:(-70.10,-71.20,-72.30,-73.40)")


class Anchors:
    """Imita anchors conectados a la red: cada uno publica solo la distancia que mide él."""

    def __init__(self, broker_port: int, topic: str, rate: float = 5.0) -> None:
        self.topic = topic
        self.rate = rate
        self.point = (3.0, 2.0)
        self.connected = list(ANCHORS)
        self.started = time.monotonic()
        self.stopped = threading.Event()
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        self.client.reconnect_delay_set(1, 1)
        self.client.connect_async("127.0.0.1", broker_port, 5)
        self.client.loop_start()
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        sequence = 0
        while not self.stopped.wait(1 / self.rate):
            sequence = (sequence + 1) % 256
            for anchor in list(self.connected):
                if self.client.is_connected():
                    self.client.publish(f"{self.topic}/{anchor}", json.dumps({
                        "tag": "T0", "cycle": sequence, "uptime_ms": round(1000 * (time.monotonic() - self.started)),
                        "ranges": [{"anchor": anchor,
                                    "distance": round(math.dist(ANCHORS[anchor], (*self.point, TAG_HEIGHT)), 4)}]}))

    def close(self) -> None:
        self.stopped.set()
        self.client.disconnect()
        self.client.loop_stop()


class Stack:
    def __init__(self, database_url: str, mqtt_port: int, api_port: int = 0) -> None:
        self.name = f"rtls_stack_{uuid.uuid4().hex[:12]}"
        self.server_url = database_url
        self.logs = Path(tempfile.mkdtemp(prefix="rtls-stack-"))
        self.processes: dict[str, subprocess.Popen] = {}
        with psycopg.connect(database_url, autocommit=True) as admin:
            admin.execute(f"CREATE DATABASE {self.name}")
        self.direct_url = psycopg.conninfo.make_conninfo(database_url, dbname=self.name)
        with psycopg.connect(self.direct_url) as db:
            for name in ("schema.sql", "seed.sql"):
                db.execute((ROOT / "sql" / name).read_text(encoding="utf-8"))
        info = psycopg.conninfo.conninfo_to_dict(database_url)
        self.database = Proxy(str(info["host"]), int(info["port"]))
        self.broker = Proxy("127.0.0.1", mqtt_port)
        self.board = Board()
        self.api_port = api_port or _free_port()
        self.env = {
            **os.environ, "PYTHONUTF8": "1", "RTLS_API_PORT": str(self.api_port),
            "RTLS_MQTT_HOST": "127.0.0.1", "RTLS_MQTT_PORT": str(self.broker.port),
            "RTLS_DATABASE_URL": psycopg.conninfo.make_conninfo(self.direct_url, host="127.0.0.1", port=self.database.port),
            **{f"RTLS_TOPIC_{topic}": f"{self.name}/{topic.lower()}"
               for topic in ("REPORTS", "RANGES", "POSITIONS", "DIAGNOSTICS", "HEALTH")},
        }

    def start(self, name: str, *command: str) -> subprocess.Popen:
        with open(self.logs / f"{name}.log", "ab") as log:
            self.processes[name] = subprocess.Popen([sys.executable, *command], cwd=ROOT, env=self.env,
                                                    stdout=log, stderr=subprocess.STDOUT)
        return self.processes[name]

    def start_all(self) -> None:
        self.start("api", "-m", "rtls.api")
        self.start("engine", "-m", "rtls.engine")
        self.start("gateway", "tools/mauwb_gateway.py", "--port", f"socket://127.0.0.1:{self.board.port}")

    def start_with_network_anchors(self) -> Anchors:
        self.start("api", "-m", "rtls.api")
        self.start("engine", "-m", "rtls.engine")
        self.start("collector", "-m", "tools.collector")
        return Anchors(self.broker.port, self.env["RTLS_TOPIC_REPORTS"])

    def kill(self, name: str) -> None:
        process = self.processes.pop(name)
        process.kill()
        process.wait()

    def close(self) -> None:
        for name in list(self.processes):
            self.kill(name)
        self.board.unplug()
        for proxy in (self.database, self.broker):
            proxy.cut()
        with psycopg.connect(self.server_url, autocommit=True) as admin:
            admin.execute(f"DROP DATABASE {self.name} WITH (FORCE)")
        shutil.rmtree(self.logs, ignore_errors=True)

    def log(self, name: str) -> str:
        return (self.logs / f"{name}.log").read_text(encoding="utf-8", errors="replace")

    def call(self, method: str, path: str, body=None, **headers):
        """Estado y cuerpo; 0 si la API todavía no escucha."""
        request = urllib.request.Request(f"http://127.0.0.1:{self.api_port}{path}", method=method,
                                         data=None if body is None else json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json", **headers})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                status, content, kind = response.status, response.read().decode(), response.headers.get_content_type()
        except urllib.error.HTTPError as error:
            with error:
                status, content, kind = error.code, error.read().decode(), error.headers.get_content_type()
        except OSError:
            return 0, None
        return status, json.loads(content) if kind == "application/json" and content else content

    def get(self, path: str):
        status, body = self.call("GET", path)
        if status != 200:
            raise AssertionError(f"GET {path} -> {status}: {body}")
        return body

    def live(self, path: str = "/ws/positions", **options):
        return connect(f"ws://127.0.0.1:{self.api_port}{path}", open_timeout=10, **options)

    def rows(self, query: str, *params):
        with psycopg.connect(self.direct_url) as db:
            return db.execute(query, params or None).fetchall()


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]

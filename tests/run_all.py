"""Ejecuta todas las pruebas con PostgreSQL y Mosquitto desechables: python tests/run_all.py

Con --serve PUERTO deja el sistema completo en marcha para las pruebas de navegador.
"""
import argparse
import os
import re
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psycopg

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT))

from tests import test_stack  # noqa: E402

WORKERS = 6
SERVED = "rtls-e2e"


def _docker(*arguments: str) -> str:
    return subprocess.run(["docker", *arguments], check=True, capture_output=True, text=True).stdout.strip()


def _image(name: str) -> str:
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    return re.search(rf"image: ({re.escape(name)}:\S+)", compose)[1]


class Containers:
    def __init__(self, prefix: str) -> None:
        self.names = [f"{prefix}-postgres", f"{prefix}-mosquitto"]
        self.prefix = prefix

    def __enter__(self):
        self.remove()
        postgres, mosquitto = self.names
        _docker("run", "-d", "--rm", "--name", postgres, "-p", "127.0.0.1::5432", "--tmpfs", "/var/lib/postgresql",
                "-e", "POSTGRES_USER=rtls", "-e", "POSTGRES_PASSWORD=rtls", _image("postgres"))
        _docker("run", "-d", "--rm", "--name", mosquitto, "-p", "127.0.0.1::1883",
                "-v", f"{ROOT / 'mosquitto.conf'}:/mosquitto/config/mosquitto.conf:ro", _image("eclipse-mosquitto"))
        self.database_url = f"postgresql://rtls:rtls@127.0.0.1:{self._port(postgres, 5432)}/rtls"
        self.mqtt_port = self._port(mosquitto, 1883)
        self._wait_for_database()
        return self

    def __exit__(self, *_):
        self.remove()

    def remove(self) -> None:
        subprocess.run(["docker", "rm", "-f", "-v", *self.names], capture_output=True)

    def _port(self, name: str, port: int) -> int:
        return int(_docker("port", name, str(port)).splitlines()[0].rpartition(":")[2])

    def _wait_for_database(self) -> None:
        deadline = time.monotonic() + 60
        while True:
            try:
                psycopg.connect(self.database_url, connect_timeout=2).close()
                return
            except psycopg.OperationalError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.3)


def _run(target: str, containers: Containers) -> tuple[str, int, str]:
    """Cada grupo usa su propia base: el bloqueo del motor es único por base de datos."""
    database = target.lower().replace(".", "_")
    with psycopg.connect(containers.database_url, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {database}")
    env = {**os.environ, "PYTHONUTF8": "1", "RTLS_TEST_MQTT_PORT": str(containers.mqtt_port),
           "RTLS_TEST_DATABASE_URL": psycopg.conninfo.make_conninfo(containers.database_url, dbname=database)}
    result = subprocess.run([sys.executable, "-m", "unittest", f"tests.{target}"], cwd=ROOT, env=env,
                            capture_output=True, text=True, encoding="utf-8", errors="replace")
    return target, result.returncode, result.stdout + result.stderr


def test() -> int:
    targets = sorted(path.stem for path in (ROOT / "tests").glob("test_*.py"))
    targets.remove("test_stack")
    targets[:0] = [f"test_stack.{name}" for name, value in vars(test_stack).items()
                   if isinstance(value, type) and issubclass(value, test_stack.StackCase) and value is not test_stack.StackCase]
    total = skipped = failed = 0
    with Containers(f"rtls-test-{uuid.uuid4().hex[:8]}") as containers, ThreadPoolExecutor(WORKERS) as pool:
        for target, code, output in pool.map(lambda target: _run(target, containers), targets):
            total += int((re.search(r"^Ran (\d+) test", output, re.M) or (0, 0))[1])
            skipped += int((re.search(r"skipped=(\d+)", output) or (0, 0))[1])
            failed += code != 0
            print(f"{'FALLA' if code else 'ok':6}{target}", flush=True)
            if code:
                print(output)
    print(f"{total} pruebas, {skipped} omitidas, {failed} grupos con fallos")
    return 1 if failed or skipped else 0


def serve(port: int) -> None:
    with Containers(SERVED) as containers:
        stack = test_stack.Stack(containers.database_url, containers.mqtt_port, port)
        try:
            stack.start_all()
            print(f"Sistema en http://127.0.0.1:{port} (Ctrl+C para parar)", flush=True)
            while all(process.poll() is None for process in stack.processes.values()):
                time.sleep(1)
            raise SystemExit("\n".join(stack.log(name) for name in stack.processes))
        finally:
            stack.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serve", type=int, metavar="PUERTO")
    options = parser.parse_args()
    try:
        sys.exit(serve(options.serve) if options.serve else test())
    except (FileNotFoundError, subprocess.CalledProcessError) as error:
        sys.exit(f"Docker no responde: {getattr(error, 'stderr', '') or error}")
    except KeyboardInterrupt:
        pass

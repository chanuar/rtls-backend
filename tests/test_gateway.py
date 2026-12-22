import json
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import paho.mqtt.client as mqtt
import serial

from tools import mauwb_gateway, simulator


def range_line(sequence):
    return f"AT+RANGE=tid:0,seq:{sequence},range:(232,401),ancid:(0,1)\n".encode()


UNPLUGGED = serial.SerialException("ClearCommError failed")
CTRL_C = KeyboardInterrupt()


class Clock:
    """Replaces time in the gateway; `interrupt_after` is Ctrl+C during that wait."""

    def __init__(self, interrupt_after=None):
        self.now = 0.0
        self.waits = []
        self.interrupt_after = interrupt_after

    def monotonic(self):
        return self.now

    time = monotonic

    def sleep(self, seconds):
        self.waits.append(seconds)
        self.now += seconds
        if len(self.waits) == self.interrupt_after:
            raise KeyboardInterrupt


class FakeBoard:
    """Each session is one time the port opens: an error, or the results of its reads."""

    def __init__(self, clock, *sessions):
        self.clock = clock
        self.sessions = list(sessions)
        self.open_handles = 0
        self.max_handles = 0

    def port(self, port=None, baudrate=None, timeout=None):
        return FakePort(self, port)


class FakePort:
    def __init__(self, board, port):
        self.board = board
        self.is_open = False
        if port is not None:
            self.open()

    def open(self):
        session = self.board.sessions.pop(0)
        if isinstance(session, BaseException):
            raise session
        self.reads = list(session)
        self.is_open = True
        self.board.open_handles += 1
        self.board.max_handles = max(self.board.max_handles, self.board.open_handles)

    def readline(self, size=-1):
        result = self.reads.pop(0) if self.reads else CTRL_C
        if isinstance(result, BaseException):
            raise result
        if not result.endswith(b"\n"):
            self.board.clock.now += 1
        return result

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.board.open_handles -= self.is_open
        self.is_open = False


class FakeClient:
    """`broker` gives, for each round, whether the client is connected and the result of the send."""

    def __init__(self, broker=()):
        self.broker = list(broker)
        self.sent = []

    def is_connected(self):
        return self.broker[0][0] if self.broker else True

    def publish(self, topic, payload):
        _, result = self.broker.pop(0) if self.broker else (True, mqtt.MQTT_ERR_SUCCESS)
        if result == mqtt.MQTT_ERR_SUCCESS:
            self.sent.append(json.loads(payload)["cycle"])
        return SimpleNamespace(rc=result, is_published=lambda: True)

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


class GatewayTest(unittest.TestCase):
    def run_gateway(self, *sessions, client=None, interrupt_after=None):
        self.clock = Clock(interrupt_after)
        self.board = FakeBoard(self.clock, *sessions)
        self.client = client or FakeClient()
        with (patch("sys.argv", ["gateway", "--port", "COM5"]),
              patch("serial.Serial", self.board.port),
              patch("paho.mqtt.client.Client", return_value=self.client),
              patch.object(mauwb_gateway, "time", self.clock, create=True),
              self.assertLogs(mauwb_gateway.log) as logs):
            try:
                mauwb_gateway.main()
            except KeyboardInterrupt:
                self.fail("Ctrl+C escaped from main")
        self.logs = [record.getMessage() for record in logs.records]
        return self.client.sent

    def logged(self, text):
        return [message for message in self.logs if text in message]


class SerialRecoveryTest(GatewayTest):
    def test_unplugged_port_is_closed_and_reopened_without_repeating_rounds(self):
        missing = serial.SerialException("could not open port 'COM5'")
        sent = self.run_gateway(
            [range_line(1), range_line(2), UNPLUGGED], missing, missing, missing, missing, missing,
            [range_line(3), UNPLUGGED], [range_line(4)])
        self.assertEqual(sent, [1, 2, 3, 4])
        self.assertEqual(self.board.max_handles, 1)
        self.assertEqual(self.board.open_handles, 0)
        self.assertEqual(self.clock.waits, [1, 2, 4, 8, 10, 10, 1])
        self.assertEqual(len(self.logged("Puerto serie COM5 perdido")), 2)
        self.assertEqual(len(self.logged("No se pudo abrir COM5")), 1)
        self.assertEqual(len(self.logged("Puerto serie COM5 recuperado")), 2)

    def test_port_that_opens_but_never_reads_keeps_backing_off(self):
        self.run_gateway(*[[UNPLUGGED]] * 4, [range_line(1)])
        self.assertEqual(self.clock.waits, [1, 2, 4, 8])

    def test_line_split_by_the_read_timeout_is_published_whole(self):
        line = range_line(7)
        self.assertEqual(self.run_gateway([line[:30], b"", line[30:]]), [7])

    def test_partial_line_from_before_the_cut_is_dropped(self):
        unfinished = range_line(1).rstrip(b"\n")
        tail_of_lost_round = range_line(2)[20:]
        sent = self.run_gateway([unfinished, UNPLUGGED], [tail_of_lost_round, range_line(3)])
        self.assertEqual(sent, [3])

    def test_noise_without_line_ends_does_not_accumulate(self):
        noise = b"\xff" * mauwb_gateway.MAX_LINE_BYTES
        self.assertEqual(self.run_gateway([noise, range_line(1)]), [1])

    def test_wrong_port_at_startup_ends_with_the_available_ports(self):
        with (patch("serial.tools.list_ports.comports", return_value=[SimpleNamespace(device="COM7")]),
              self.assertRaisesRegex(SystemExit, "No se pudo abrir COM5.*COM7")):
            self.run_gateway(serial.SerialException("could not open port 'COM5'"))

    def test_open_port_without_ranges_warns_once_per_silence(self):
        self.run_gateway([b""] * 40 + [b"ESP-ROM:esp32s3\n", range_line(1)] + [b""] * 40)
        self.assertEqual(len(self.logged("no entrega lineas AT+RANGE")), 2)

    def test_ctrl_c_while_waiting_to_reconnect_exits_cleanly(self):
        self.run_gateway([range_line(1), UNPLUGGED], UNPLUGGED, interrupt_after=2)
        self.assertEqual(self.board.open_handles, 0)
        self.assertEqual(self.logs[-1], "Pasarela detenida")


class PublicationTest(GatewayTest):
    OK = (True, mqtt.MQTT_ERR_SUCCESS)
    REFUSED = (True, mqtt.MQTT_ERR_NO_CONN)

    def test_lost_rounds_warn_once_and_are_totalled_on_recovery(self):
        client = FakeClient([self.OK, self.REFUSED, self.REFUSED, self.REFUSED, self.OK, self.OK])
        sent = self.run_gateway([range_line(n) for n in range(6)], client=client)
        self.assertEqual(sent, [0, 4, 5])
        self.assertEqual(len(self.logged("se pierden")), 1)
        self.assertEqual(self.logged("recuperada"),
                         ["Publicacion MQTT recuperada. Rondas perdidas: 3 como minimo"])

    def test_losses_without_recovery_are_totalled_at_exit(self):
        self.run_gateway([range_line(1), range_line(2)], client=FakeClient([self.REFUSED] * 2))
        self.assertEqual(self.logged("sin recuperar"),
                         ["Salida sin recuperar MQTT. Rondas perdidas: 2 como minimo"])

    def test_round_is_not_handed_to_paho_before_the_broker_accepts_the_session(self):
        client = FakeClient([(False, mqtt.MQTT_ERR_SUCCESS)])
        self.assertEqual(self.run_gateway([range_line(1), range_line(2)], client=client), [])
        self.assertEqual(len(self.logged("Rondas perdidas: 2")), 1)

    def test_round_queued_by_paho_and_dropped_on_reconnection_counts_as_lost(self):
        client = FakeClient()
        publisher = mauwb_gateway.RangePublisher(client, "rtls/ranges")
        queued = mqtt.MQTTMessageInfo(1)
        client.publish = lambda topic, payload: queued
        publisher.publish({"cycle": 1})
        publisher.publish({"cycle": 2})
        self.assertEqual(publisher.lost, 0)
        queued.rc = mqtt.MQTT_ERR_CONN_LOST
        with self.assertLogs(mauwb_gateway.log) as logs:
            publisher.close()
        self.assertIn("Rondas perdidas: 2", logs.output[-1])


class SimulatorTest(unittest.TestCase):
    def test_starts_without_broker_and_reports_the_lost_rounds_on_ctrl_c(self):
        client = FakeClient([(False, mqtt.MQTT_ERR_NO_CONN)])
        client.connect = MagicMock(side_effect=ConnectionRefusedError)
        db = MagicMock()
        db.__enter__.return_value.cursor.return_value.__enter__.return_value.fetchall.return_value = [
            (*row, None, None, None) for row in (
                ("A0", 0.0, 0.0, 0.8), ("A1", 5.0, 0.0, 0.8), ("A2", 5.0, 4.0, 0.8), ("A3", 0.0, 4.0, 0.8))]
        with (patch("tools.simulator.psycopg.connect", return_value=db),
              patch("paho.mqtt.client.Client", return_value=client),
              patch("tools.simulator.time", Clock(interrupt_after=2)),
              patch.object(mauwb_gateway, "time", Clock()),
              patch("builtins.print"), patch("sys.argv", ["simulator"]),
              self.assertLogs(mauwb_gateway.log) as logs):
            simulator.main()
        self.assertIn("Rondas perdidas: 2", logs.output[-1])

    def test_still_tag_stays_put_and_declares_a_synthetic_source(self):
        anchors = {"A0": (0.0, 0.0, 1.0), "A1": (4.0, 0.0, 1.0)}
        tag = simulator.WalkingTag("T0", anchors, 1.0, (4.0, 3.0), {"A1": 10.0})
        for _ in range(5):
            tag.step(1.0)
        with patch("tools.simulator.random.gauss", return_value=0.0):
            message = tag.cycle(1)
        self.assertEqual([item["distance"] for item in message["ranges"]], [5.0, 13.0])
        self.assertEqual(message["source"], "simulator")

    def test_unusable_options_are_rejected(self):
        for arguments in (["--rate", "0"], ["--still", "1", "nan"], ["--bias", "A1"], ["--bias", "A1=x"]):
            with self.subTest(arguments), patch("sys.stderr"), self.assertRaises(SystemExit):
                simulator._parse_args(arguments)


if __name__ == "__main__":
    unittest.main()

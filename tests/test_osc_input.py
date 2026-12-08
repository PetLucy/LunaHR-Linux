"""LunaHR OSC receiver tests. Run with LunaHR's normal Python dependencies.

    python test_osc_input.py /path/to/lunahr.py

No phone, VRChat, Discord, Bluetooth, or display server is required. This uses
actual python-osc packets, localhost UDP sockets, and Qt's offscreen event loop.
"""
import importlib.util
import os
import socket
import sys
import tempfile
import time
import unittest
from pathlib import Path

from pythonosc.osc_bundle_builder import OscBundleBuilder, IMMEDIATELY
from pythonosc.osc_message_builder import OscMessageBuilder
from pythonosc.osc_packet import OscPacket
from pythonosc.udp_client import SimpleUDPClient

os.environ["QT_QPA_PLATFORM"] = "offscreen"
HERE = Path(__file__).resolve().parent
DEFAULT_SOURCE = HERE / "lunahr-v2.4-osc-input.py"
if not DEFAULT_SOURCE.exists():
    DEFAULT_SOURCE = HERE / "lunahr.py"
SOURCE = Path(sys.argv.pop(1)).resolve() if len(sys.argv) > 1 and not sys.argv[1].startswith("-") else DEFAULT_SOURCE
TEMP = tempfile.TemporaryDirectory(prefix="lunahr-osc-test-")
# Isolate configuration and logs from the user's real LunaHR session.
previous = {key: os.environ.get(key) for key in ("HOME", "USERPROFILE")}
try:
    for key in previous:
        os.environ[key] = TEMP.name
    spec = importlib.util.spec_from_file_location("lunahr_under_test", SOURCE)
    appmod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = appmod
    spec.loader.exec_module(appmod)
finally:
    for key, value in previous.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value

from PySide6.QtWidgets import QApplication
APP = QApplication.instance() or QApplication([])
APP.setQuitOnLastWindowClosed(False)
HR = appmod.OSC_INPUT_HR_PATH
CONNECTED = appmod.OSC_INPUT_CONNECTED_PATH
EXTRA = appmod.OSC_INPUT_EXTRA_PATHS


def msg(address, value):
    builder = OscMessageBuilder(address=address)
    builder.add_arg(value)
    return builder.build()


def bundle(*messages):
    builder = OscBundleBuilder(IMMEDIATELY)
    for message in messages:
        builder.add_content(message)
    return builder.build()


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def eventually(predicate, timeout=3):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        APP.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    APP.processEvents()
    return bool(predicate())


def decoded(packet):
    return appmod.decode_osc_input(packet, HR, CONNECTED, EXTRA)


class OscDecodeTests(unittest.TestCase):
    def test_heart_rate_types(self):
        for value in (87, 87.0, 300):
            events, relay, accepted = decoded(msg(HR, value).dgram)
            self.assertEqual(events, [("hr", int(value))])
            self.assertTrue(accepted)
            self.assertEqual(relay[0].dgram, msg(HR, value).dgram)
        for value in (True, -1, 301, 80.5, float("nan"), float("inf"), "87"):
            self.assertEqual(decoded(msg(HR, value).dgram), ([], [], False))
        self.assertEqual(decoded(msg(HR, 0).dgram)[0], [("disconnected", None)])

    def test_boolean_status(self):
        self.assertEqual(decoded(msg(CONNECTED, True).dgram)[0], [("connected", None)])
        self.assertEqual(decoded(msg(CONNECTED, False).dgram)[0], [("disconnected", None)])
        self.assertEqual(decoded(msg(CONNECTED, "false").dgram), ([], [], False))

    def test_bundle_preserves_allowed_packets(self):
        original = bundle(msg(HR, 92), bundle(msg(EXTRA[0], True), msg(CONNECTED, True)))
        events, relay, accepted = decoded(original.dgram)
        self.assertIn(("hr", 92), events)
        self.assertTrue(accepted)
        self.assertEqual(len(relay), 1)
        self.assertEqual(relay[0].dgram, original.dgram)

    def test_mixed_bundle_filters_unknown_addresses(self):
        original = bundle(msg(HR, 92), msg("/input/Jump", True), msg(EXTRA[0], False))
        events, relay, accepted = decoded(original.dgram)
        self.assertEqual(events, [("hr", 92)])
        self.assertTrue(accepted)
        self.assertEqual([m.address for m in relay], [HR, EXTRA[0]])

    def test_native_output_is_not_relayed_twice(self):
        path = "/avatar/parameters/hr/heart_rate"
        events, relay, accepted = appmod.decode_osc_input(msg(path, 88).dgram, path, CONNECTED, EXTRA)
        self.assertEqual(events, [("hr", 88)])
        self.assertTrue(accepted)
        self.assertEqual(relay, [])

    def test_malformed_and_unrelated_datagrams(self):
        for data in (b"", b"not OSC", b"x" * 16385, msg("/input/Jump", True).dgram):
            self.assertEqual(decoded(data), ([], [], False))

    def test_config_validation_and_loop_prevention(self):
        cfg = dict(appmod.DEFAULT_CONFIG, source="osc_input")
        appmod.validate_osc_input_config(cfg)
        for bad in ({"osc_input_port": 9000}, {"osc_input_sender": "not an IP"},
                    {"osc_input_hr_path": "/avatar/*"}, {"osc_input_host": "224.0.0.1"},
                    {"osc_input_connected_path": HR}, {"osc_ports": [0]}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                appmod.validate_osc_input_config(dict(cfg, **bad))


class OscSocketTests(unittest.TestCase):
    def test_listen_timeout_resume_stop_and_rebind(self):
        port = free_port()
        cfg = dict(appmod.DEFAULT_CONFIG, osc_input_host="127.0.0.1", osc_input_port=port,
                   osc_input_sender="127.0.0.1")
        worker = appmod.OscInputWorker(cfg, timeout_seconds=0.6)
        statuses, bpm, lost, relay = [], [], [], []
        worker.status_signal.connect(statuses.append)
        worker.heart_rate_signal.connect(bpm.append)
        worker.stream_lost_signal.connect(lost.append)
        worker.relay_signal.connect(relay.append)
        worker.start()
        client = SimpleUDPClient("127.0.0.1", port)
        try:
            self.assertTrue(eventually(lambda: any("Listening" in x for x in statuses)))
            client.send_message("/input/Jump", True)
            client.send_message(HR, 87)
            self.assertTrue(eventually(lambda: bpm == [87]))
            self.assertTrue(eventually(lambda: bool(relay)))
            self.assertEqual(relay[0].address, HR)
            self.assertTrue(eventually(lambda: len(lost) == 1))
            self.assertTrue(worker.isRunning())
            client.send_message(HR, 96)
            self.assertTrue(eventually(lambda: bpm == [87, 96]))
            client.send_message(CONNECTED, False)
            self.assertTrue(eventually(lambda: len(lost) == 2))
            client.send_message(HR, 103)
            self.assertTrue(eventually(lambda: bpm == [87, 96, 103]))
        finally:
            client.close()
            worker.stop()
            self.assertTrue(worker.wait(3000))
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind(("127.0.0.1", port))

    def test_port_conflict(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as blocker:
            blocker.bind(("127.0.0.1", 0))
            cfg = dict(appmod.DEFAULT_CONFIG, osc_input_host="127.0.0.1", osc_input_port=blocker.getsockname()[1])
            worker = appmod.OscInputWorker(cfg)
            statuses = []
            worker.status_signal.connect(statuses.append)
            worker.start()
            try:
                self.assertTrue(eventually(lambda: any("listener error" in x for x in statuses)))
                self.assertTrue(worker.wait(3000))
            finally:
                worker.stop()
                worker.wait(3000)

    def test_gui_pipeline_and_cli_idempotence(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as output:
            output.bind(("127.0.0.1", 0))
            output.setblocking(False)
            in_port = free_port()
            out_port = output.getsockname()[1]
            while in_port == out_port:
                in_port = free_port()
            cfg = dict(appmod.DEFAULT_CONFIG, source="osc_input", osc_input_host="127.0.0.1",
                       osc_input_port=in_port, osc_ports=[out_port], discord_rpc_enabled=False)
            appmod.save_config(cfg)
            window = appmod.MainWindow()
            client = SimpleUDPClient("127.0.0.1", in_port)
            received = []

            def read_outputs():
                while True:
                    try:
                        data = output.recv(65535)
                    except BlockingIOError:
                        break
                    received.extend((x.message.address, x.message.params) for x in OscPacket(data).messages)
                return (HR, [89]) in received and ("/avatar/parameters/hr/heart_rate", [89]) in received

            try:
                window.request_connect()
                self.assertTrue(eventually(lambda: "Listening for OSC" in window.status_label.text()))
                original = window.worker
                window.request_connect()
                self.assertIs(window.worker, original)
                client.send_message(HR, 89)
                self.assertTrue(eventually(lambda: window.last_hr_value == 89))
                self.assertEqual(window.y_data[-1], 89)
                self.assertTrue(eventually(read_outputs))
                client.send_message(CONNECTED, False)
                self.assertTrue(eventually(lambda: window.last_hr_value is None))
                self.assertIn("waiting for HR", window.status_label.text())
                self.assertIs(window.worker, original)
                window.on_connect_clicked()
                self.assertIsNone(window.worker)
            finally:
                client.close()
                window.shutdown()
                window.deleteLater()
                APP.processEvents()


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""LunaHR OSC receiver tests. Run with LunaHR's normal Python dependencies.

    python test_osc_input.py /path/to/lunahr.py

No phone, VRChat, Discord, Bluetooth, or display server is required. This uses
actual python-osc packets, localhost UDP sockets, and Qt's offscreen event loop.
"""
import importlib.util
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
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
if not DEFAULT_SOURCE.exists():
    DEFAULT_SOURCE = HERE.parent / "lunahr.py"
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


class InstanceForwardingTests(unittest.TestCase):
    """Exercise the real CLI in separate processes, not just window methods."""

    def test_headless_cli_and_normal_startup(self):
        with tempfile.TemporaryDirectory(prefix="lunahr-ipc-test-") as home:
            # Use a unique Qt server name so the tests never contact a real LunaHR.
            user = "lunahr-test-" + uuid.uuid4().hex[:12]
            env = dict(os.environ, HOME=home, USERPROFILE=home,
                       LOGNAME=user, USER=user, USERNAME=user,
                       QT_QPA_PLATFORM="offscreen")
            for key in ("DISPLAY", "WAYLAND_DISPLAY", "XDG_SESSION_TYPE"):
                env.pop(key, None)
            cfg_dir = Path(home) / ".config" / "lunahr"
            cfg_dir.mkdir(parents=True)
            import json
            cfg = dict(appmod.DEFAULT_CONFIG, source="osc_input", osc_input_host="127.0.0.1",
                       discord_rpc_enabled=False)
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as output:
                output.bind(("127.0.0.1", 0))
                output.settimeout(0.15)
                cfg["osc_ports"] = [output.getsockname()[1]]
                cfg["osc_input_port"] = free_port()
                (cfg_dir / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
                log_path = Path(home) / ".local" / "share" / "LunaHR" / "logs" / "lunahr.log"
                def logs():
                    return log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""

                # Invalid Qt platform guarantees GUI creation would fail even on Windows.
                headless = dict(env, QT_QPA_PLATFORM="lunahr-test-no-such-platform")
                def invoke(*flags, environment=headless):
                    return subprocess.run([sys.executable, str(SOURCE), *flags], env=environment,
                                          capture_output=True, text=True, timeout=30)

                result = invoke("--quit")
                self.assertEqual(result.returncode, 0, result.stderr + logs())
                self.assertNotIn("LunaHR started.", logs())
                if sys.platform.startswith("linux"):
                    no_display = dict(env)
                    no_display.pop("QT_QPA_PLATFORM", None)
                    result = invoke("--connect", environment=no_display)
                    self.assertEqual(result.returncode, 1, result.stderr + logs())
                    self.assertIn("no graphical display available", result.stderr)

                # A cold start must successfully replace QCoreApplication with QApplication.
                with tempfile.TemporaryFile() as primary_output:
                    primary = subprocess.Popen([sys.executable, str(SOURCE)], env=env,
                                               stdout=primary_output, stderr=subprocess.STDOUT)
                    try:
                        self.assertTrue(eventually(lambda: "Single-instance command server listening" in logs()
                                                   or "Removed stale single-instance socket and listening" in logs()
                                                   or primary.poll() is not None, timeout=30), logs())
                        self.assertIsNone(primary.poll(), logs())
                        for flags in (("--connect", "--minimized"), ("--connect", "--minimized"), ("--show",), ()):
                            result = invoke(*flags)
                            self.assertEqual(result.returncode, 0, result.stderr + logs())
                            self.assertIsNone(primary.poll(), logs())
                        self.assertTrue(eventually(lambda: "Connect command ignored: OSC receiver is already listening." in logs(),
                                                   timeout=10), logs())
                        # Confirm that forwarded --connect activated the existing process's
                        # OSC pipeline; the secondary never made a second MainWindow.
                        client = SimpleUDPClient("127.0.0.1", cfg["osc_input_port"])
                        try:
                            def receives_hr():
                                client.send_message(HR, 91)
                                try:
                                    data = output.recv(65535)
                                except socket.timeout:
                                    return False
                                return any(x.message.address == "/avatar/parameters/hr/heart_rate"
                                           and x.message.params == [91] for x in OscPacket(data).messages)
                            self.assertTrue(eventually(receives_hr, timeout=10), logs())
                        finally:
                            client.close()
                        self.assertEqual(logs().count("LunaHR started."), 1, logs())
                        self.assertIn("Received commands from secondary LunaHR invocation: ['show']", logs())
                        result = invoke("--quit")
                        self.assertEqual(result.returncode, 0, result.stderr + logs())
                        self.assertEqual(primary.wait(timeout=15), 0, logs())
                    finally:
                        if primary.poll() is None:
                            primary.terminate()
                            try:
                                primary.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                primary.kill()
                                primary.wait(timeout=5)
                        if primary.returncode != 0:
                            primary_output.seek(0)
                            print(primary_output.read().decode(errors="replace"), file=sys.stderr)


if __name__ == "__main__":
    try:
        unittest.main(verbosity=2)
    finally:
        # Windows cannot remove the temporary log while its handler is open.
        # Close the imported application's handlers before deleting its test home.
        for handler in list(appmod.logger.handlers):
            appmod.logger.removeHandler(handler)
            handler.close()
        TEMP.cleanup()

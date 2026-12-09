import sys
import os
import argparse
import asyncio
import time
import logging
import traceback
import json
import getpass
import threading
import socket
import ipaddress
from importlib.metadata import version as package_version, PackageNotFoundError
from datetime import datetime
from pathlib import Path
from logging.handlers import RotatingFileHandler


# -----------------------
# Qt / desktop environment bootstrap
# -----------------------
def prepare_qt_environment():
    """Make Qt startup resilient when LunaHR is launched by another GUI app or service.

    Launchers built with Qt (or packaged applications) can leak their own Qt plugin
    paths into child processes. Mixing those paths with PySide6's Qt installation can
    produce the classic "platform plugin was found but could not be loaded" error.
    Clean those inherited plugin-path overrides before importing PySide6.
    """
    notes = []

    for name in ("QT_PLUGIN_PATH", "QT_QPA_PLATFORM_PLUGIN_PATH"):
        old = os.environ.pop(name, None)
        if old:
            notes.append(f"cleared inherited {name}={old}")

    if sys.platform.startswith("linux"):
        # Some automation launchers don't propagate XDG_RUNTIME_DIR even though the
        # user's Wayland socket still lives in the standard systemd runtime directory.
        if not os.environ.get("XDG_RUNTIME_DIR") and hasattr(os, "getuid"):
            runtime_dir = Path(f"/run/user/{os.getuid()}")
            if runtime_dir.is_dir():
                os.environ["XDG_RUNTIME_DIR"] = str(runtime_dir)
                notes.append(f"restored XDG_RUNTIME_DIR={runtime_dir}")

        wayland_session = bool(os.environ.get("WAYLAND_DISPLAY")) or (
            os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland"
        )
        requested_platform = os.environ.get("QT_QPA_PLATFORM", "").strip().lower()

        if wayland_session and requested_platform in ("", "wayland", "xcb"):
            # Qt accepts a semicolon-separated preference list. Prefer native Wayland,
            # but allow XWayland fallback when a launcher provides a broken environment.
            os.environ["QT_QPA_PLATFORM"] = "wayland;xcb"
            notes.append("QT_QPA_PLATFORM=wayland;xcb")
        elif not requested_platform and os.environ.get("DISPLAY"):
            os.environ["QT_QPA_PLATFORM"] = "xcb"
            notes.append("QT_QPA_PLATFORM=xcb")

    return notes


_QT_ENV_NOTES = prepare_qt_environment()

from PySide6.QtWidgets import (
    QApplication, QMainWindow, QPushButton, QLabel,
    QVBoxLayout, QHBoxLayout, QWidget, QMessageBox,
    QDialog, QFormLayout, QLineEdit, QComboBox, QDialogButtonBox,
    QSystemTrayIcon, QMenu, QCheckBox, QSpinBox
)
from PySide6.QtCore import QCoreApplication, QThread, Signal, Slot, Qt, QTimer, QUrl
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtGui import QDesktopServices, QIcon, QAction

from bleak import BleakScanner, BleakClient
from pythonosc.udp_client import SimpleUDPClient
from pythonosc.osc_packet import OscPacket
from pythonosc.osc_bundle import OscBundle

import pyqtgraph as pg
from pyqtgraph.graphicsItems.DateAxisItem import DateAxisItem

# Pulsoid source (explicitly use the modern asyncio API; websockets 17 switched top-level aliases)
from websockets.asyncio.client import connect as websocket_connect

try:
    from pypresence import Presence
    from pypresence.types import StatusDisplayType
except ImportError:
    Presence = None
    StatusDisplayType = None


# -----------------------
# Constants
# -----------------------
HR_CHAR_UUID = "00002a37-0000-1000-8000-00805f9b34fb"
PULSOID_WS_URL = "wss://dev.pulsoid.net/api/v1/data/real_time?access_token={token}"

# Reconnect / DBus churn controls
RECONNECT_COOLDOWN_SECONDS = 15       # prevents rapid retry storms
STREAMING_ICON_TIMEOUT_SECONDS = 5     # tray turns inactive if HR packets stop
DISCORD_UPDATE_INTERVAL_SECONDS = 15   # pypresence/Discord RPC update cadence
DISCORD_RETRY_INTERVAL_SECONDS = 30
OSC_INPUT_TIMEOUT_SECONDS = 15
OSC_INPUT_DEFAULT_PORT = 9011
OSC_INPUT_HR_PATH = "/avatar/parameters/HR"
OSC_INPUT_CONNECTED_PATH = "/avatar/parameters/isHRConnected"
OSC_INPUT_EXTRA_PATHS = ("/avatar/parameters/HeartBeatToggle", "/avatar/parameters/isHRBeat")
NATIVE_HR_OSC_PATHS = frozenset({
    "/avatar/parameters/hr/ones_hr", "/avatar/parameters/hr/tens_hr",
    "/avatar/parameters/hr/hundreds_hr", "/avatar/parameters/hr/heart_rate",
})
SOURCE_NAMES = {"polar": "Polar H10", "pulsoid": "Pulsoid", "osc_input": "OSC Input / Relay"}
DEFAULT_DISCORD_APPLICATION_ID = "1579509463457599571"   # Public LunaHR Discord Application ID


# -----------------------
# Paths / Config
# -----------------------
APP_CONFIG_DIR = Path.home() / ".config" / "lunahr"
APP_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
CONFIG_FILE = APP_CONFIG_DIR / "config.json"

LOG_DIR = Path.home() / ".local/share/LunaHR/logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)
LOG_FILE = LOG_DIR / "lunahr.log"

DEFAULT_CONFIG = {
    "source": "polar",        # "polar", "pulsoid", or "osc_input"
    "pulsoid_token": "",
    "osc_host": "127.0.0.1",
    "osc_ports": [9000],      # list of ints
    "osc_input_host": "0.0.0.0",  # IPv4 listener; LAN enabled only when this source starts
    "osc_input_port": OSC_INPUT_DEFAULT_PORT,
    "osc_input_sender": "",     # optional allowed phone IP; otherwise pin first valid sender
    "osc_input_hr_path": OSC_INPUT_HR_PATH,
    "osc_input_connected_path": OSC_INPUT_CONNECTED_PATH,
    "osc_input_extra_paths": list(OSC_INPUT_EXTRA_PATHS),
    "osc_input_relay": True,
    "theme": "dark",          # "dark" or "light"
    "discord_rpc_enabled": True,
    "discord_application_id": DEFAULT_DISCORD_APPLICATION_ID,
}


def resource_path(filename: str) -> Path:
    """Resolve bundled/source/package assets across PyInstaller, AppImage, and native installs."""
    candidates = []

    bundle_dir = getattr(sys, "_MEIPASS", None)
    if bundle_dir:
        candidates.append(Path(bundle_dir) / filename)

    try:
        candidates.append(Path(__file__).resolve().parent / filename)
    except NameError:
        pass

    candidates.extend([
        Path("/usr/share/lunahr") / filename,
        Path("/usr/share/icons/hicolor/128x128/apps") / filename,
    ])

    for candidate in candidates:
        if candidate.exists():
            return candidate

    return candidates[0] if candidates else Path(filename)


def valid_osc_path(path: str) -> bool:
    """Exact OSC address, not an address pattern."""
    return (isinstance(path, str) and path.startswith("/") and len(path) > 1
            and not any(c.isspace() or c in "*?[]{},#\x00" for c in path))


def parse_output_ports(value):
    if isinstance(value, str):
        value = [part.strip() for part in value.split(",")]
    elif type(value) is int:
        value = [value]
    if not isinstance(value, (list, tuple)) or not value:
        raise ValueError("Enter one or more OSC output ports (1–65535), separated by commas.")
    ports = []
    for part in value:
        if type(part) is not int and not (isinstance(part, str) and part.isascii() and part.isdigit()):
            raise ValueError("OSC output ports must be whole numbers from 1 to 65535.")
        port = int(part)
        if not 1 <= port <= 65535:
            raise ValueError("OSC output ports must be between 1 and 65535.")
        if port not in ports:
            ports.append(port)
    return ports


def validate_osc_input_config(cfg):
    """Reject invalid IPv4 settings and feedback-prone input/output port overlap."""
    try:
        bind_ip = ipaddress.IPv4Address(cfg["osc_input_host"])
        sender_text = cfg.get("osc_input_sender", "")
        sender_ip = ipaddress.IPv4Address(sender_text) if sender_text else None
    except (ValueError, TypeError, KeyError) as exc:
        raise ValueError("OSC listen address and optional sender must be IPv4 addresses.") from exc
    if bind_ip.is_multicast or str(bind_ip) == "255.255.255.255":
        raise ValueError("OSC listen address must be a local IPv4 address or 0.0.0.0.")
    if sender_ip is not None and (sender_ip.is_unspecified or sender_ip.is_multicast or str(sender_ip) == "255.255.255.255"):
        raise ValueError("Allowed sender must be a specific IPv4 address (such as your phone's IP).")
    port = cfg.get("osc_input_port")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("OSC listen port must be between 1 and 65535.")
    if port in parse_output_ports(cfg.get("osc_ports", [9000])):
        raise ValueError("OSC listen and output ports must be different to prevent feedback loops.")
    hr_path = cfg.get("osc_input_hr_path")
    connected_path = cfg.get("osc_input_connected_path", "")
    if not valid_osc_path(hr_path):
        raise ValueError("Enter an exact OSC heart-rate address starting with /.")
    if connected_path and (not valid_osc_path(connected_path) or connected_path == hr_path or connected_path in NATIVE_HR_OSC_PATHS):
        raise ValueError("The optional connection-status address must be an exact OSC address different from heart-rate output addresses.")
    extra = cfg.get("osc_input_extra_paths", [])
    if not isinstance(extra, (list, tuple)) or any(not valid_osc_path(path) for path in extra):
        raise ValueError("Extra relay addresses must be exact OSC addresses separated by commas.")


def load_config() -> dict:
    if not CONFIG_FILE.exists():
        save_config(DEFAULT_CONFIG)
        return dict(DEFAULT_CONFIG)

    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        cfg = dict(DEFAULT_CONFIG)
        cfg.update(data or {})

        try:
            cfg["osc_ports"] = parse_output_ports(cfg.get("osc_ports", [9000]))
        except ValueError:
            cfg["osc_ports"] = [9000]
        for key in ("osc_host", "osc_input_host", "osc_input_sender", "osc_input_hr_path", "osc_input_connected_path"):
            if not isinstance(cfg.get(key), str):
                cfg[key] = DEFAULT_CONFIG[key]
            cfg[key] = cfg[key].strip()
        cfg["osc_host"] = cfg["osc_host"] or "127.0.0.1"
        cfg["osc_input_host"] = cfg["osc_input_host"] or "0.0.0.0"
        if type(cfg.get("osc_input_port")) is not int or not 1 <= cfg["osc_input_port"] <= 65535:
            cfg["osc_input_port"] = OSC_INPUT_DEFAULT_PORT
        if not valid_osc_path(cfg["osc_input_hr_path"]):
            cfg["osc_input_hr_path"] = OSC_INPUT_HR_PATH
        if not isinstance(cfg.get("osc_input_extra_paths"), list) or any(not valid_osc_path(path) for path in cfg["osc_input_extra_paths"]):
            cfg["osc_input_extra_paths"] = list(OSC_INPUT_EXTRA_PATHS)
        cfg["osc_input_relay"] = bool(cfg.get("osc_input_relay", True))

        if cfg.get("theme") not in ("dark", "light"):
            cfg["theme"] = "dark"
        if cfg.get("source") not in SOURCE_NAMES:
            cfg["source"] = "polar"
        if not isinstance(cfg.get("pulsoid_token", ""), str):
            cfg["pulsoid_token"] = ""
        cfg["discord_rpc_enabled"] = bool(cfg.get("discord_rpc_enabled", True))
        if not isinstance(cfg.get("discord_application_id", ""), str) or not cfg.get("discord_application_id", "").strip():
            # Migrate older configs that stored an empty development/test App ID.
            cfg["discord_application_id"] = DEFAULT_DISCORD_APPLICATION_ID

        return cfg
    except Exception:
        return dict(DEFAULT_CONFIG)


def save_config(cfg: dict) -> None:
    safe = dict(DEFAULT_CONFIG)
    safe.update(cfg or {})
    APP_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(json.dumps(safe, indent=2), encoding="utf-8")


# -----------------------
# Logging (rotating logs)
# -----------------------
logger = logging.getLogger("lunahr")
logger.setLevel(logging.INFO)

if not logger.handlers:
    handler = RotatingFileHandler(
        str(LOG_FILE),
        maxBytes=5 * 1024 * 1024,  # 5 MB
        backupCount=2,             # keep 3 total logs: lunahr.log, .1, .2
        encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    logger.addHandler(handler)

logger.propagate = False

for _note in _QT_ENV_NOTES:
    logger.info("Qt environment bootstrap: %s", _note)


# -----------------------
# Graph Axis: HH:MM:SS
# -----------------------
class TimeAxis(DateAxisItem):
    def tickStrings(self, values, scale, spacing):
        out = []
        for v in values:
            try:
                out.append(datetime.fromtimestamp(v).strftime("%H:%M:%S"))
            except Exception:
                out.append("")
        return out


# -----------------------
# ViewBox with "user interacted" hook
# -----------------------
class LiveViewBox(pg.ViewBox):
    def __init__(self, on_user_interaction=None, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._on_user_interaction = on_user_interaction

    def _touch(self):
        if callable(self._on_user_interaction):
            self._on_user_interaction()

    def mouseDragEvent(self, ev, axis=None):
        self._touch()
        super().mouseDragEvent(ev, axis=axis)

    def wheelEvent(self, ev, axis=None):
        self._touch()
        super().wheelEvent(ev, axis=axis)

    def mouseClickEvent(self, ev):
        self._touch()
        super().mouseClickEvent(ev)

    def mouseDoubleClickEvent(self, ev):
        self._touch()
        super().mouseDoubleClickEvent(ev)


# -----------------------
# Worker thread: Polar BLE
# -----------------------
class PolarWorker(QThread):
    heart_rate_signal = Signal(int)
    status_signal = Signal(str)
    device_address_signal = Signal(str)
    discovery_rssi_signal = Signal(object)  # int or None; RSSI captured during discovery only

    def __init__(self):
        super().__init__()
        self.loop = None
        self.task = None
        self.running = True

    def run(self):
        if not self.running:
            return
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self.task = self.loop.create_task(self.run_ble())
        if not self.running:
            self.task.cancel()
        try:
            self.loop.run_until_complete(self.task)
        except asyncio.CancelledError:
            # Expected when the GUI stops/restarts the worker.
            logger.info("Polar worker task cancelled.")
        except Exception as exc:
            if self.running:
                logger.exception("Polar worker error.")
                self.status_signal.emit(f"Connection error: {exc}")
        finally:
            try:
                pending = asyncio.all_tasks(loop=self.loop)
                for task in pending:
                    task.cancel()
                if pending:
                    self.loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            except Exception:
                pass
            self.task = None
            try:
                self.loop.close()
            except Exception:
                pass
            self.loop = None

    async def run_ble(self):
        self.status_signal.emit("Searching for Polar H10...")
        logger.info("Searching for Polar H10...")

        device, discovery_rssi = await self.find_polar()
        if not device:
            self.status_signal.emit("Polar H10 not found.")
            logger.error("Polar H10 not found.")
            return

        self.device_address_signal.emit(device.address)
        self.discovery_rssi_signal.emit(discovery_rssi)

        self.status_signal.emit(f"Connecting to {device.name}...")
        logger.info(f"Connecting to {device.name} ({device.address})")

        disconnected = asyncio.Event()
        running_loop = asyncio.get_running_loop()

        def handle_disconnect(_client):
            # Bleak may invoke this from backend callback code; schedule safely onto this worker loop.
            try:
                running_loop.call_soon_threadsafe(disconnected.set)
            except RuntimeError:
                pass

        client = BleakClient(device, timeout=20.0, disconnected_callback=handle_disconnect)
        try:
            await client.connect()
            self.status_signal.emit("Connected. Streaming heart rate...")
            logger.info("Connected. Starting HR notifications.")

            def handle_hr(_, data: bytearray):
                # Bluetooth Heart Rate Measurement characteristic, per the GATT flags byte.
                # Bit 0 = 0 -> uint8 HR; bit 0 = 1 -> uint16 little-endian HR.
                if len(data) < 2:
                    return
                flags = data[0]
                if flags & 0x01:
                    if len(data) < 3:
                        return
                    hr_value = int.from_bytes(data[1:3], byteorder="little", signed=False)
                else:
                    hr_value = int(data[1])
                self.heart_rate_signal.emit(hr_value)

            await client.start_notify(HR_CHAR_UUID, handle_hr)

            # Cancellation from stop() interrupts this immediately. A real BLE disconnect wakes it too.
            await disconnected.wait()
            if self.running:
                logger.warning("Polar H10 disconnected unexpectedly.")
                self.status_signal.emit("Connection error: Polar H10 disconnected")

        except asyncio.CancelledError:
            logger.info("Polar worker cancelled (reconnect/shutdown).")
            raise
        except TimeoutError:
            logger.exception("Timed out connecting to Polar H10.")
            self.status_signal.emit("Connection error: timed out connecting to Polar H10")
        except Exception as e:
            tb = traceback.format_exc()
            logger.error(f"Connection error: {e}\n{tb}")
            self.status_signal.emit(f"Connection error: {e}")
        finally:
            if client.is_connected:
                try:
                    await client.disconnect()
                except Exception:
                    logger.exception("Error while disconnecting Polar H10 during worker cleanup.")

    async def find_polar(self):
        matched_rssi = None

        def polar_filter(device, advertisement_data):
            nonlocal matched_rssi
            name = advertisement_data.local_name or device.name or ""
            if name.startswith("Polar H10"):
                matched_rssi = advertisement_data.rssi
                return True
            return False

        device = await BleakScanner.find_device_by_filter(polar_filter, timeout=10.0)
        return device, matched_rssi

    def stop(self):
        self.running = False
        loop = self.loop
        task = self.task
        if loop is not None and task is not None and not task.done():
            try:
                loop.call_soon_threadsafe(task.cancel)
            except RuntimeError:
                pass


# -----------------------
# Worker thread: Pulsoid (WebSocket)
# -----------------------
class PulsoidWorker(QThread):
    heart_rate_signal = Signal(int)
    status_signal = Signal(str)

    def __init__(self, token: str):
        super().__init__()
        self.loop = None
        self.task = None
        self.running = True
        self.token = token.strip()

    def run(self):
        if not self.running:
            return
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self.task = self.loop.create_task(self.run_ws())
        if not self.running:
            self.task.cancel()
        try:
            self.loop.run_until_complete(self.task)
        except asyncio.CancelledError:
            logger.info("Pulsoid worker task cancelled.")
        finally:
            try:
                pending = asyncio.all_tasks(loop=self.loop)
                for task in pending:
                    task.cancel()
                if pending:
                    self.loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            except Exception:
                pass
            self.task = None
            try:
                self.loop.close()
            except Exception:
                pass
            self.loop = None

    def stop(self):
        self.running = False
        loop = self.loop
        task = self.task
        if loop is not None and task is not None and not task.done():
            try:
                loop.call_soon_threadsafe(task.cancel)
            except RuntimeError:
                pass

    async def run_ws(self):
        if not self.token:
            self.status_signal.emit("Pulsoid token not set (open Settings).")
            logger.error("Pulsoid token not set.")
            return

        url = PULSOID_WS_URL.format(token=self.token)
        self.status_signal.emit("Connecting to Pulsoid...")
        logger.info("Connecting to Pulsoid WebSocket...")

        try:
            async with websocket_connect(url, ping_interval=20, ping_timeout=20, open_timeout=15) as ws:
                self.status_signal.emit("Connected. Streaming heart rate (Pulsoid)...")
                logger.info("Pulsoid connected. Listening for HR...")

                while self.running:
                    msg = await ws.recv()

                    bpm = None
                    try:
                        data = json.loads(msg)
                        bpm = data.get("data", {}).get("heart_rate", None)
                        if bpm is None and "heart_rate" in data:
                            bpm = data.get("heart_rate")
                    except Exception:
                        try:
                            bpm = int(str(msg).strip())
                        except Exception:
                            bpm = None

                    if bpm is not None:
                        try:
                            self.heart_rate_signal.emit(int(bpm))
                        except (TypeError, ValueError):
                            logger.warning("Pulsoid returned a non-integer heart-rate value: %r", bpm)

        except asyncio.CancelledError:
            logger.info("Pulsoid worker cancelled (reconnect/shutdown).")
            raise
        except Exception as e:
            tb = traceback.format_exc()
            logger.error(f"Pulsoid connection error: {e}\n{tb}")
            self.status_signal.emit(f"Connection error: {e}")



# -----------------------
# Worker thread: OSC input / relay (UDP)
# -----------------------
def decode_osc_input(data: bytes, hr_path: str, connected_path: str, extra_paths):
    """Return validated events and relay objects. Never relay unlisted addresses.

    The default paths match HeartOSC. Pure allowed bundles are kept intact; mixed
    bundles are filtered down to their allowed messages. Native LunaHR addresses
    are generated from BPM instead, avoiding duplicate output.
    """
    if not data or len(data) > 16384:
        return [], [], False
    try:
        messages = [timed.message for timed in OscPacket(data).messages]
        if not messages or len(messages) > 128:
            return [], [], False
        events = []
        relay = []
        accepted = False
        extra = set(extra_paths)
        for message in messages:
            address = message.address
            args = message.params
            if address == hr_path:
                # Integer BPM, or an integral OSC float. bool, NaN, negative and
                # implausible readings must not contaminate the graph or Discord.
                if len(args) != 1 or type(args[0]) not in (int, float):
                    continue
                value = args[0]
                if not 0 <= value <= 300 or int(value) != value:
                    continue
                events.append(("hr", int(value)) if value else ("disconnected", None))
            elif connected_path and address == connected_path:
                if len(args) != 1 or not (type(args[0]) is bool or (type(args[0]) is int and args[0] in (0, 1))):
                    continue
                events.append(("connected" if args[0] else "disconnected", None))
            elif address not in extra:
                continue
            accepted = True
            if address not in NATIVE_HR_OSC_PATHS:
                relay.append(message)
        if relay and len(relay) == len(messages) and OscBundle.dgram_is_bundle(data):
            relay = [OscBundle(data)]
        return events, relay, accepted
    except Exception:
        # A UDP listener sees arbitrary bytes. A malformed OSC datagram must not
        # stop the worker (or fill the rotating log with remote-controlled spam).
        return [], [], False


class OscInputWorker(QThread):
    heart_rate_signal = Signal(int)
    status_signal = Signal(str)
    relay_signal = Signal(object)
    stream_lost_signal = Signal(str)

    def __init__(self, cfg, timeout_seconds=OSC_INPUT_TIMEOUT_SECONDS):
        super().__init__()
        self.host = cfg["osc_input_host"]
        self.port = cfg["osc_input_port"]
        self.allowed_sender = cfg.get("osc_input_sender", "")
        self.hr_path = cfg["osc_input_hr_path"]
        self.connected_path = cfg.get("osc_input_connected_path", "")
        self.extra_paths = tuple(cfg.get("osc_input_extra_paths", []))
        self.timeout_seconds = timeout_seconds
        self._stop_event = threading.Event()

    def stop(self):
        self._stop_event.set()

    def run(self):
        if self._stop_event.is_set():
            return
        pinned_sender = None
        last_valid = None
        streaming = False
        announced_connected = False
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as listener:
                # No SO_REUSEADDR: an existing listener is an error, not a second
                # consumer. Windows also offers explicit exclusive binding.
                if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                    listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                listener.bind((self.host, self.port))
                listener.settimeout(0.25)
                self.status_signal.emit(f"Listening for OSC on {self.host}:{self.port} (waiting for HR)")
                while not self._stop_event.is_set():
                    # Only valid BPM refreshes a live stream. Heartbeat toggles or
                    # unrelated LAN traffic cannot keep a dead stream alive.
                    if last_valid is not None and time.monotonic() - last_valid >= self.timeout_seconds:
                        if streaming or announced_connected:
                            streaming = False
                            announced_connected = False
                            self.stream_lost_signal.emit("No OSC heart rate received; waiting for sender")
                        pinned_sender = None
                        last_valid = None
                    try:
                        data, peer = listener.recvfrom(65535)
                    except socket.timeout:
                        continue
                    if self._stop_event.is_set():
                        break
                    sender = peer[0]
                    if self.allowed_sender and sender != self.allowed_sender:
                        continue
                    if pinned_sender and sender != pinned_sender:
                        continue
                    events, relay, accepted = decode_osc_input(
                        data, self.hr_path, self.connected_path, self.extra_paths)
                    if not accepted:
                        continue
                    if pinned_sender is None:
                        pinned_sender = sender
                        last_valid = time.monotonic()
                    for packet in relay:
                        self.relay_signal.emit(packet)
                    for kind, bpm in events:
                        if kind == "hr":
                            last_valid = time.monotonic()
                            if not streaming:
                                streaming = True
                                self.status_signal.emit(f"Connected. Receiving OSC from {sender}")
                            self.heart_rate_signal.emit(bpm)
                        elif kind == "connected":
                            announced_connected = True
                        elif streaming or announced_connected:
                            streaming = False
                            announced_connected = False
                            self.stream_lost_signal.emit("OSC sender disconnected; waiting for HR")
                    # Explicit disconnect keeps the socket listening; the sender
                    # pin expires naturally if no further HR arrives.
        except OSError as exc:
            if not self._stop_event.is_set():
                logger.error("OSC listener error on %s:%s: %s", self.host, self.port, exc)
                self.status_signal.emit(f"OSC listener error on {self.host}:{self.port}: {exc}")
        finally:
            logger.info("OSC listener stopped (%s:%s).", self.host, self.port)


# -----------------------
# Worker thread: Discord Rich Presence
# -----------------------
class DiscordPresenceWorker(QThread):
    status_signal = Signal(str)

    def __init__(self, application_id: str):
        super().__init__()
        self.application_id = application_id.strip()
        self.running = True
        self._lock = threading.Lock()
        self._latest_bpm = None
        self._source = "polar"
        self._rpc = None
        # Wake the worker immediately when a stream starts/stops. Routine BPM changes
        # remain rate-limited to DISCORD_UPDATE_INTERVAL_SECONDS.
        self._presence_event = threading.Event()

    def set_heart_rate(self, bpm: int, source: str):
        with self._lock:
            stream_was_idle = self._latest_bpm is None
            self._latest_bpm = int(bpm)
            self._source = source
        if stream_was_idle:
            self._presence_event.set()

    def clear_heart_rate(self):
        with self._lock:
            had_heart_rate = self._latest_bpm is not None
            self._latest_bpm = None
        if had_heart_rate:
            self._presence_event.set()

    def stop(self):
        self.running = False
        self._presence_event.set()

    def _snapshot(self):
        with self._lock:
            return self._latest_bpm, self._source

    def run(self):
        if Presence is None:
            logger.warning("Discord Rich Presence disabled: pypresence is not installed.")
            self.status_signal.emit("unavailable")
            return
        if not self.application_id:
            logger.info("Discord Rich Presence disabled: no Discord Application ID configured.")
            self.status_signal.emit("unconfigured")
            return

        while self.running:
            try:
                self._rpc = Presence(self.application_id)
                self._rpc.connect()
                logger.info("Discord Rich Presence connected.")
                self.status_signal.emit("connected")

                last_payload = None
                while self.running:
                    bpm, source = self._snapshot()
                    if bpm is not None:
                        source_name = SOURCE_NAMES.get(source, source)
                        payload = (bpm, source_name)
                        if payload != last_payload:
                            update_args = {
                                "details": f"Heart Rate: {bpm} BPM",
                                "state": source_name,
                                "large_image": "lunahr",
                                "large_text": "LunaHR",
                            }
                            if StatusDisplayType is not None:
                                update_args["status_display_type"] = StatusDisplayType.DETAILS
                            self._rpc.update(**update_args)
                            last_payload = payload
                            logger.info("Discord Rich Presence updated: %s BPM (%s)", bpm, source_name)
                    elif last_payload is not None:
                        self._rpc.clear()
                        last_payload = None
                        logger.info("Discord Rich Presence cleared because heart-rate streaming stopped.")
                    # Wait for the normal Discord cadence, but wake immediately if
                    # heart-rate streaming starts/stops. This gives a fast first presence
                    # update without sending every individual BPM change to Discord.
                    self._presence_event.wait(DISCORD_UPDATE_INTERVAL_SECONDS)
                    self._presence_event.clear()

            except Exception as e:
                logger.info("Discord Rich Presence unavailable: %s", e)
                self.status_signal.emit("disconnected")
                self._close_rpc(clear=False)
                for _ in range(DISCORD_RETRY_INTERVAL_SECONDS * 10):
                    if not self.running:
                        break
                    time.sleep(0.1)
            finally:
                self._close_rpc(clear=self.running is False)

    def _close_rpc(self, clear: bool):
        rpc = self._rpc
        self._rpc = None
        if rpc is None:
            return
        if clear:
            try:
                rpc.clear()
            except Exception:
                pass
        try:
            rpc.close()
        except Exception:
            pass



# -----------------------
# Settings dialog
# -----------------------
class SettingsDialog(QDialog):
    def __init__(self, parent, cfg: dict):
        super().__init__(parent)
        self.setWindowTitle("LunaHR Settings")
        self.resize(520, 240)
        self.cfg = dict(cfg)

        form = QFormLayout()

        self.source_combo = QComboBox()
        self.source_combo.addItem("Polar H10 (BLE)", "polar")
        self.source_combo.addItem("Pulsoid (WebSocket)", "pulsoid")
        self.source_combo.addItem("OSC Input / Relay (HeartOSC, etc.)", "osc_input")
        self.source_combo.setCurrentIndex(max(0, self.source_combo.findData(self.cfg.get("source"))))

        self.pulsoid_token = QLineEdit()
        self.pulsoid_token.setPlaceholderText("Pulsoid access token (data:heart_rate:read)")
        self.pulsoid_token.setText(self.cfg.get("pulsoid_token", ""))
        self.pulsoid_token.setEchoMode(QLineEdit.Password)

        self.osc_host = QLineEdit()
        self.osc_host.setText(self.cfg.get("osc_host", "127.0.0.1"))

        self.osc_ports = QLineEdit()
        ports = self.cfg.get("osc_ports", [9000])
        ports_str = ",".join(str(p) for p in ports) if isinstance(ports, list) else str(ports)
        self.osc_ports.setText(ports_str)
        self.osc_ports.setPlaceholderText("9000  (or 9000,9001,9002)")

        self.osc_input_host = QLineEdit(self.cfg.get("osc_input_host", "0.0.0.0"))
        self.osc_input_host.setToolTip("0.0.0.0 listens on all IPv4 interfaces; 127.0.0.1 is local-only.")
        self.osc_input_port = QSpinBox()
        self.osc_input_port.setRange(1, 65535)
        self.osc_input_port.setValue(self.cfg.get("osc_input_port", OSC_INPUT_DEFAULT_PORT))
        self.osc_input_sender = QLineEdit(self.cfg.get("osc_input_sender", ""))
        self.osc_input_sender.setPlaceholderText("Optional: phone IP (e.g. 192.168.1.20)")
        self.osc_input_sender.setToolTip("Restrict input to this IPv4 address; blank accepts the first valid sender until timeout.")
        self.osc_input_hr_path = QLineEdit(self.cfg.get("osc_input_hr_path", OSC_INPUT_HR_PATH))
        self.osc_input_connected_path = QLineEdit(self.cfg.get("osc_input_connected_path", OSC_INPUT_CONNECTED_PATH))
        self.osc_input_connected_path.setPlaceholderText("Optional connection-status address")
        self.osc_input_extra_paths = QLineEdit(", ".join(self.cfg.get("osc_input_extra_paths", OSC_INPUT_EXTRA_PATHS)))
        self.osc_input_extra_paths.setToolTip("Comma-separated exact addresses to relay in addition to HR and connection status.")
        self.osc_input_relay = QCheckBox("Relay incoming heart-rate OSC to output")
        self.osc_input_relay.setChecked(self.cfg.get("osc_input_relay", True))
        self.osc_input_hint = QLabel("Point the phone at this computer's LAN IP and the listen port. "
                                     "Use a different port for VRChat output (normally 9000). "
                                     "Allow inbound UDP on trusted networks only.")
        self.osc_input_hint.setWordWrap(True)
        self.osc_input_hint.setMaximumWidth(430)

        self.theme_combo = QComboBox()
        self.theme_combo.addItem("Dark", "dark")
        self.theme_combo.addItem("Light", "light")
        self.theme_combo.setCurrentIndex(0 if self.cfg.get("theme") == "dark" else 1)

        self.discord_rpc_enabled = QCheckBox("Share current heart rate on Discord")
        self.discord_rpc_enabled.setChecked(bool(self.cfg.get("discord_rpc_enabled", True)))

        self.discord_application_id = QLineEdit()
        self.discord_application_id.setText(self.cfg.get("discord_application_id", DEFAULT_DISCORD_APPLICATION_ID))
        self.discord_application_id.setPlaceholderText("Discord Application ID")

        form.addRow("Data source", self.source_combo)
        form.addRow("Pulsoid token", self.pulsoid_token)
        form.addRow("OSC output host", self.osc_host)
        form.addRow("OSC output port(s)", self.osc_ports)
        form.addRow("OSC listen address", self.osc_input_host)
        form.addRow("OSC listen port", self.osc_input_port)
        form.addRow("Allowed sender IP", self.osc_input_sender)
        form.addRow("Heart-rate address", self.osc_input_hr_path)
        form.addRow("Connected address", self.osc_input_connected_path)
        form.addRow("Extra relay addresses", self.osc_input_extra_paths)
        form.addRow("Relay", self.osc_input_relay)
        form.addRow(self.osc_input_hint)
        self._form = form
        form.addRow("Theme", self.theme_combo)
        form.addRow("Discord", self.discord_rpc_enabled)
        form.addRow("Discord App ID", self.discord_application_id)

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._validate_and_accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout()
        layout.addLayout(form)
        layout.addWidget(buttons)
        self.setLayout(layout)

        self.source_combo.currentIndexChanged.connect(self._update_enabled)
        self.discord_rpc_enabled.toggled.connect(self._update_enabled)
        self._update_enabled()

    def _update_enabled(self):
        src = self.source_combo.currentData()
        self.pulsoid_token.setEnabled(src == "pulsoid")
        for widget in (self.osc_input_host, self.osc_input_port, self.osc_input_sender,
                       self.osc_input_hr_path, self.osc_input_connected_path,
                       self.osc_input_extra_paths, self.osc_input_relay, self.osc_input_hint):
            self._form.setRowVisible(widget, src == "osc_input")
        self.discord_application_id.setEnabled(self.discord_rpc_enabled.isChecked())
        self.adjustSize()

    def _validate_and_accept(self):
        try:
            cfg = self.get_config()
            if cfg["source"] == "osc_input":
                validate_osc_input_config(cfg)
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid settings", str(exc))
            return
        self.accept()

    def get_config(self) -> dict:
        cfg = dict(self.cfg)
        cfg["source"] = self.source_combo.currentData()
        cfg["pulsoid_token"] = self.pulsoid_token.text().strip()
        cfg["osc_host"] = self.osc_host.text().strip() or "127.0.0.1"

        cfg["osc_ports"] = parse_output_ports(self.osc_ports.text().strip() or "9000")
        cfg["osc_input_host"] = self.osc_input_host.text().strip() or "0.0.0.0"
        cfg["osc_input_port"] = self.osc_input_port.value()
        cfg["osc_input_sender"] = self.osc_input_sender.text().strip()
        cfg["osc_input_hr_path"] = self.osc_input_hr_path.text().strip()
        cfg["osc_input_connected_path"] = self.osc_input_connected_path.text().strip()
        cfg["osc_input_extra_paths"] = list(dict.fromkeys(
            path.strip() for path in self.osc_input_extra_paths.text().split(",") if path.strip()))
        cfg["osc_input_relay"] = self.osc_input_relay.isChecked()

        cfg["theme"] = self.theme_combo.currentData()
        cfg["discord_rpc_enabled"] = self.discord_rpc_enabled.isChecked()
        cfg["discord_application_id"] = self.discord_application_id.text().strip() or DEFAULT_DISCORD_APPLICATION_ID
        return cfg


# -----------------------
# Main Window
# -----------------------
class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("LunaHR - HR to OSC")
        self.resize(900, 600)

        self.cfg = load_config()
        logger.info("LunaHR started.")

        # Theme
        self.dark_mode = (self.cfg.get("theme") == "dark")

        # OSC clients
        self.osc_clients = []
        self._build_osc_clients()

        # Worker state
        self.worker = None
        self.current_source = self.cfg.get("source", "polar")

        # Discord Rich Presence runs independently from BLE/WebSocket I/O.
        self.discord_worker = None

        # HR / watchdog state
        self.last_hr_time = None
        self.last_hr_value = None
        self.reconnect_timeout = 30
        self.reconnecting = False
        self._reconnect_scheduled = False
        self._reconnect_generation = 0
        self._shutdown_started = False
        self.reconnect_delay_seconds = 5
        self.reconnect_max_seconds = 180
        self.reconnect_started_at = None

        # reconnect cooldown bookkeeping
        self.last_reconnect_attempt_at = None

        self._start_discord_presence()

        # Polar discovery metadata. We deliberately do not run extra scans while connected;
        # concurrent discovery was a likely source of BlueZ/D-Bus churn.
        self.device_address = None
        self.discovery_rssi = None

        # Tray state
        self.tray_icon = None
        self.tray_active_icon = QIcon(str(resource_path("lunahr-tray-active.png")))
        self.tray_inactive_icon = QIcon(str(resource_path("lunahr-tray-inactive.png")))
        self.tray_show_hide_action = None
        self.tray_connect_action = None
        self._last_status_text = "Idle"
        self._tray_streaming = False

        # Graph live-follow behavior
        self.window_seconds = 30 * 60
        self.follow_live = True
        self.last_user_interaction = None
        self.snap_back_seconds = 30
        self._programmatic_range_change = False

        # Buttons (top row)
        self.connect_btn = QPushButton("Connect")
        self.connect_btn.clicked.connect(self.on_connect_clicked)

        self.settings_btn = QPushButton("⚙ Settings")
        self.settings_btn.clicked.connect(self.open_settings)

        self.open_logs_btn = QPushButton("📂 Open Logs")
        self.open_logs_btn.setToolTip(str(LOG_DIR))
        self.open_logs_btn.clicked.connect(self.open_log_dir)

        top_row = QHBoxLayout()
        top_row.addWidget(self.connect_btn)
        top_row.addStretch(1)
        top_row.addWidget(self.settings_btn)
        top_row.addWidget(self.open_logs_btn)

        # Live button (same row as HR, right aligned)
        self.live_btn = QPushButton("🔴 Live")
        self.live_btn.setToolTip("Snap back to live tracking")
        self.live_btn.clicked.connect(self.snap_to_live)

        # Status
        self.status_label = QLabel("Status: Idle")

        # Heart rate label
        self.hr_label = QLabel("Heart Rate: -- bpm")
        self.hr_label.setAlignment(Qt.AlignLeft)
        self.hr_label.setStyleSheet("font-size: 24px; font-weight: bold;")

        hr_row = QHBoxLayout()
        hr_row.addWidget(self.hr_label)
        hr_row.addStretch(1)
        hr_row.addWidget(self.live_btn)

        # Graph
        time_axis = TimeAxis(orientation="bottom")
        self.viewbox = LiveViewBox(on_user_interaction=self.on_user_interaction)
        self.plot = pg.PlotWidget(viewBox=self.viewbox, axisItems={"bottom": time_axis})
        self.plot.showGrid(x=True, y=True)
        self.plot.setLabel("left", "BPM")
        self.plot.setLabel("bottom", "Time (HH:MM:SS)")
        self.viewbox.setMouseEnabled(x=True, y=False)

        self.x_data = []
        self.y_data = []
        self.curve = self.plot.plot([], [], pen=pg.mkPen(width=2))

        layout = QVBoxLayout()
        layout.addLayout(top_row)
        layout.addWidget(self.status_label)
        layout.addLayout(hr_row)
        layout.addWidget(self.plot)

        container = QWidget()
        container.setLayout(layout)
        self.setCentralWidget(container)

        self.apply_theme()
        self.update_live_button()
        self._setup_tray()

        # Timers
        self.watchdog = QTimer()
        self.watchdog.timeout.connect(self.check_heartbeat_timeout)
        self.watchdog.start(5000)

        self.heartbeat_timer = QTimer()
        self.heartbeat_timer.timeout.connect(self.log_heartbeat_status)
        self.heartbeat_timer.start(60000)

        self.snapback_timer = QTimer()
        self.snapback_timer.timeout.connect(self.check_snapback)
        self.snapback_timer.start(1000)

        self.tray_state_timer = QTimer()
        self.tray_state_timer.timeout.connect(self._refresh_tray_state)
        self.tray_state_timer.start(1000)
        self._refresh_tray_state()

    # ---------------------------
    # Discord Rich Presence
    # ---------------------------
    def _start_discord_presence(self):
        self._stop_discord_presence()
        if not self.cfg.get("discord_rpc_enabled", True):
            logger.info("Discord Rich Presence disabled in settings.")
            return
        application_id = self.cfg.get("discord_application_id", "").strip()
        if not application_id:
            logger.info("Discord Rich Presence enabled but no Application ID is configured.")
            return
        self.discord_worker = DiscordPresenceWorker(application_id)
        self.discord_worker.status_signal.connect(self._on_discord_status)
        if self.last_hr_time is not None and self.last_hr_value is not None:
            self.discord_worker.set_heart_rate(self.last_hr_value, self.current_source)
        self.discord_worker.start()

    def _stop_discord_presence(self):
        worker = getattr(self, "discord_worker", None)
        if worker is None:
            return
        worker.stop()
        if not worker.wait(3000):
            logger.warning("Discord Rich Presence worker did not stop within 3 seconds.")
        self.discord_worker = None

    @Slot(str)
    def _on_discord_status(self, status: str):
        logger.info("Discord Rich Presence status: %s", status)

    # ---------------------------
    # Tray
    # ---------------------------
    def _setup_tray(self):
        if not QSystemTrayIcon.isSystemTrayAvailable():
            logger.warning("No system tray is available; tray controls disabled.")
            return

        self.tray_icon = QSystemTrayIcon(self)
        if not self.tray_inactive_icon.isNull():
            self.tray_icon.setIcon(self.tray_inactive_icon)
        else:
            logger.warning("Inactive tray icon asset was not found.")

        menu = QMenu(self)

        self.tray_show_hide_action = QAction("Hide LunaHR", self)
        self.tray_show_hide_action.triggered.connect(self.toggle_window_visibility)
        menu.addAction(self.tray_show_hide_action)

        self.tray_connect_action = QAction("Connect", self)
        self.tray_connect_action.triggered.connect(self.on_connect_clicked)
        menu.addAction(self.tray_connect_action)

        menu.addSeparator()
        quit_action = QAction("Quit", self)
        quit_action.triggered.connect(self.quit_application)
        menu.addAction(quit_action)

        self.tray_icon.setContextMenu(menu)
        self.tray_icon.activated.connect(self._on_tray_activated)
        self.tray_icon.setToolTip("LunaHR — Idle")
        self.tray_icon.show()
        logger.info("System tray icon initialized.")

    def _on_tray_activated(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.toggle_window_visibility()

    def toggle_window_visibility(self):
        if self.isVisible():
            self.hide_to_tray()
        else:
            self.show_window()

    def _update_tray_menu_text(self):
        if self.tray_show_hide_action is not None:
            self.tray_show_hide_action.setText("Hide LunaHR" if self.isVisible() else "Show LunaHR")

    def _is_streaming(self) -> bool:
        return (
            self.last_hr_time is not None
            and (time.time() - self.last_hr_time) <= STREAMING_ICON_TIMEOUT_SECONDS
        )

    def _refresh_tray_state(self):
        if self.tray_icon is None:
            return

        streaming = self._is_streaming()
        if streaming != self._tray_streaming:
            self._tray_streaming = streaming
            icon = self.tray_active_icon if streaming else self.tray_inactive_icon
            if not icon.isNull():
                self.tray_icon.setIcon(icon)

        if streaming and self.last_hr_value is not None:
            tooltip = f"LunaHR — Streaming • {self.last_hr_value} bpm"
        else:
            tooltip = f"LunaHR — {self._last_status_text}"
        self.tray_icon.setToolTip(tooltip)

        if self.tray_connect_action is not None:
            if self.current_source == "osc_input":
                listening = isinstance(self.worker, OscInputWorker) and self.worker.isRunning()
                self.tray_connect_action.setEnabled(True)
                self.tray_connect_action.setText("Stop listening" if listening else "Start listening")
            else:
                self.tray_connect_action.setEnabled(not streaming)
                self.tray_connect_action.setText("Reconnect" if self.worker else "Connect")

        self._update_tray_menu_text()

    def show_window(self):
        if self.isVisible() and not self.isMinimized():
            self.raise_()
            self.activateWindow()
            return
        self.showNormal()
        self.raise_()
        self.activateWindow()
        self._update_tray_menu_text()

    def hide_to_tray(self):
        if self.tray_icon is not None:
            self.hide()
        else:
            # Keep --minimized useful on desktops without a tray implementation.
            self.showMinimized()
        self._update_tray_menu_text()

    def request_connect(self):
        # A waiting OSC receiver is already connected in the automation sense.
        if isinstance(self.worker, OscInputWorker) and self.worker.isRunning():
            logger.info("Connect command ignored: OSC receiver is already listening.")
            return
        # Idempotent command semantics for automation: already connected/connecting is success.
        if self._is_streaming():
            logger.info("Connect command ignored: LunaHR is already streaming.")
            return
        if self.reconnecting or self._reconnect_scheduled:
            logger.info("Connect command ignored: reconnect is already in progress.")
            return
        if self.worker is not None and not self.connect_btn.isEnabled():
            logger.info("Connect command ignored: connection attempt is already in progress.")
            return
        self.on_connect_clicked()

    def apply_commands(self, commands):
        for command in commands:
            if command == "connect":
                self.request_connect()
            elif command == "minimized":
                self.hide_to_tray()
            elif command == "show":
                self.show_window()
            elif command == "quit":
                self.quit_application()
                break

    def quit_application(self):
        logger.info("Quit requested from tray.")
        self.shutdown()
        QApplication.instance().quit()

    def shutdown(self):
        if getattr(self, "_shutdown_started", False):
            return
        self._shutdown_started = True
        logger.info("LunaHR shutting down.")
        self._reset_reconnect_state()
        for timer_name in ("watchdog", "heartbeat_timer", "snapback_timer", "tray_state_timer"):
            timer = getattr(self, timer_name, None)
            if timer is not None:
                timer.stop()
        self.stop_worker()
        self._stop_discord_presence()
        for client in self.osc_clients:
            client.close()
        self.osc_clients = []
        if self.tray_icon is not None:
            self.tray_icon.hide()

    # ---------------------------
    # Live button state
    # ---------------------------
    def update_live_button(self):
        self.live_btn.setText("🔴 Live" if self.follow_live else "🟡 Live")

    # ---------------------------
    # Config / Settings
    # ---------------------------
    def _make_osc_clients(self, cfg):
        clients = []
        try:
            for port in parse_output_ports(cfg.get("osc_ports", [9000])):
                clients.append(SimpleUDPClient(cfg.get("osc_host", "127.0.0.1"), port))
        except Exception:
            for client in clients:
                client.close()
            raise
        return clients

    def _replace_osc_clients(self, clients):
        old_clients, self.osc_clients = self.osc_clients, clients
        for client in old_clients:
            client.close()
        logger.info("OSC target: %s:%s", self.cfg["osc_host"], self.cfg["osc_ports"])

    def _build_osc_clients(self):
        try:
            self._replace_osc_clients(self._make_osc_clients(self.cfg))
        except Exception as exc:
            logger.error("Unable to configure OSC output: %s", exc)

    def _source_settings_changed(self, new_cfg):
        source = new_cfg["source"]
        if source != self.cfg["source"]:
            return True
        keys = ()
        if source == "pulsoid":
            keys = ("pulsoid_token",)
        elif source == "osc_input":
            keys = ("osc_input_host", "osc_input_port", "osc_input_sender",
                    "osc_input_hr_path", "osc_input_connected_path", "osc_input_extra_paths",
                    "osc_input_relay", "osc_host", "osc_ports")
        return any(self.cfg.get(key) != new_cfg.get(key) for key in keys)

    def open_settings(self):
        dlg = SettingsDialog(self, self.cfg)
        if dlg.exec() != QDialog.Accepted:
            return
        new_cfg = dlg.get_config()
        try:
            clients = self._make_osc_clients(new_cfg)
        except Exception as exc:
            QMessageBox.warning(self, "OSC output", f"Unable to configure output: {exc}")
            return

        source_changed = self._source_settings_changed(new_cfg)
        was_active = ((self.worker is not None and self.worker.isRunning())
                      or self.reconnecting or self._reconnect_scheduled)
        discord_changed = any(new_cfg.get(key) != self.cfg.get(key)
                              for key in ("discord_rpc_enabled", "discord_application_id"))
        if source_changed:
            self._reset_reconnect_state()
            if not self.stop_worker():
                for client in clients:
                    client.close()
                QMessageBox.warning(self, "Source", "Previous source is still stopping. Please try again.")
                return

        self.cfg = new_cfg
        save_config(self.cfg)
        self.dark_mode = self.cfg.get("theme") == "dark"
        self.apply_theme()
        self._replace_osc_clients(clients)
        self.current_source = self.cfg["source"]
        if discord_changed:
            self._start_discord_presence()
        if source_changed:
            self._last_status_text = "Idle"
            self.status_label.setText(f"Status: Idle (source: {SOURCE_NAMES[self.current_source]})")
            self._set_connect_button("Connect", True)
            if was_active:
                self.start_worker()
        self._refresh_tray_state()
        logger.info("Settings saved. Source: %s", self.current_source)

    # ---------------------------
    # Helpers: reconnect cycle
    # ---------------------------
    def _reset_reconnect_state(self):
        self._reconnect_generation += 1
        self.reconnecting = False
        self._reconnect_scheduled = False
        self.reconnect_started_at = None
        self.last_reconnect_attempt_at = None

    def _schedule_reconnect(self, delay_ms, callback):
        generation = self._reconnect_generation
        def run_if_current():
            if (generation == self._reconnect_generation and self.reconnecting
                    and not self._shutdown_started):
                callback()
        QTimer.singleShot(delay_ms, run_if_current)

    def _enter_reconnect_cycle(self):
        if not self.reconnect_started_at:
            self.reconnect_started_at = time.time()
            logger.info(f"Reconnect cycle started (max {self.reconnect_max_seconds}s).")

    def _reconnect_time_exceeded(self) -> bool:
        if not self.reconnect_started_at:
            return False
        return (time.time() - self.reconnect_started_at) >= self.reconnect_max_seconds

    def _set_connect_button(self, text: str, enabled: bool):
        """Update the Connect button immediately so Bluetooth work never feels like a dead click."""
        self.connect_btn.setText(text)
        self.connect_btn.setEnabled(enabled)

    def _exit_reconnect_cycle_to_idle(self, reason: str):
        self._reset_reconnect_state()
        self._clear_live_heart_rate()
        self._last_status_text = f"Idle ({reason})"
        self.status_label.setText(f"Status: Idle ({reason})")
        logger.warning(f"Reconnect cycle ended → Idle ({reason})")
        self._set_connect_button("Connect", True)

        self.stop_worker()

    def _can_attempt_reconnect_now(self) -> bool:
        if self.last_reconnect_attempt_at is None:
            return True
        return (time.time() - self.last_reconnect_attempt_at) >= RECONNECT_COOLDOWN_SECONDS

    def _remaining_reconnect_cooldown(self) -> float:
        if self.last_reconnect_attempt_at is None:
            return 0.0
        rem = RECONNECT_COOLDOWN_SECONDS - (time.time() - self.last_reconnect_attempt_at)
        return rem if rem > 0 else 0.0

    # ---------------------------
    # Open logs dir
    # ---------------------------
    def open_log_dir(self):
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(LOG_DIR)))

    # ---------------------------
    # Explore/live tracking
    # ---------------------------
    def on_user_interaction(self):
        if self._programmatic_range_change:
            return
        if self.follow_live:
            self.follow_live = False
            self.update_live_button()
            logger.info("Graph set to explore mode (live-follow paused).")
        self.last_user_interaction = time.time()

    def snap_to_live(self):
        self.follow_live = True
        self.last_user_interaction = None
        self.update_live_button()
        self.update_live_view()

    def check_snapback(self):
        if self.follow_live:
            return
        if not self.last_user_interaction:
            return
        if (time.time() - self.last_user_interaction) >= self.snap_back_seconds:
            logger.info("Snap-back timer triggered; returning to live-follow.")
            self.snap_to_live()

    def update_live_view(self):
        if not self.follow_live or not self.x_data:
            return
        now = self.x_data[-1]
        start = now - self.window_seconds
        self._programmatic_range_change = True
        try:
            self.plot.setXRange(start, now, padding=0.0)
        finally:
            self._programmatic_range_change = False

    # ---------------------------
    # Theme
    # ---------------------------
    def apply_theme(self):
        pink = "#ff4fd8"

        if self.dark_mode:
            self.setStyleSheet("""
                QWidget { background-color: #121212; color: #EAEAEA; }
                QPushButton { background-color: #2A2A2A; border: 1px solid #444; padding: 6px 10px; }
                QPushButton:hover { background-color: #333; }
            """)
            self.plot.setBackground("#121212")
            self.plot.getAxis("left").setPen(pg.mkPen("#EAEAEA"))
            self.plot.getAxis("bottom").setPen(pg.mkPen("#EAEAEA"))
            self.plot.getAxis("left").setTextPen(pg.mkPen("#EAEAEA"))
            self.plot.getAxis("bottom").setTextPen(pg.mkPen("#EAEAEA"))
        else:
            self.setStyleSheet("""
                QWidget { background-color: #FFFFFF; color: #111111; }
                QPushButton { background-color: #F0F0F0; border: 1px solid #CCC; padding: 6px 10px; }
                QPushButton:hover { background-color: #E6E6E6; }
            """)
            self.plot.setBackground("w")
            self.plot.getAxis("left").setPen(pg.mkPen("#111111"))
            self.plot.getAxis("bottom").setPen(pg.mkPen("#111111"))
            self.plot.getAxis("left").setTextPen(pg.mkPen("#111111"))
            self.plot.getAxis("bottom").setTextPen(pg.mkPen("#111111"))

        self.curve.setPen(pg.mkPen(pink, width=2))

    # ---------------------------
    # Worker start/stop
    # ---------------------------
    def _clear_live_heart_rate(self):
        self.last_hr_time = None
        self.last_hr_value = None
        self.hr_label.setText("Heart Rate: -- bpm")
        if self.discord_worker is not None:
            self.discord_worker.clear_heart_rate()
        self._refresh_tray_state()

    def _is_current_worker_signal(self):
        sender = self.sender()
        return not self._shutdown_started and self.worker is not None and sender is self.worker

    def stop_worker(self):
        worker = self.worker
        if not worker:
            return True
        # All workers implement stop(); asyncio workers cancel their task, while
        # the UDP worker wakes at most 250 ms later and closes its socket.
        try:
            worker.stop()
            if not worker.wait(5000):
                logger.error("Worker did not stop within 5 seconds; refusing overlapping work.")
                return False
        except Exception:
            logger.exception("Error while stopping worker.")
            return False

        if self.worker is worker:
            if isinstance(worker, OscInputWorker):
                self._send_osc_input_connected(False)
            self.worker = None
            self._clear_live_heart_rate()
        return True

    def on_connect_clicked(self):
        if isinstance(self.worker, OscInputWorker) and self.worker.isRunning():
            self._reset_reconnect_state()
            if self.stop_worker():
                self._last_status_text = "Idle"
                self.status_label.setText("Status: Idle (OSC listener stopped)")
                self._set_connect_button("Connect", True)
                self._refresh_tray_state()
            return
        self._reset_reconnect_state()
        self.start_worker()

    def start_worker(self):
        if self._shutdown_started:
            return
        if self.worker and not self.stop_worker():
            self.status_label.setText("Status: Waiting for previous worker to stop…")
            self._set_connect_button("Connect", True)
            return

        src = self.cfg.get("source", "polar")
        self.current_source = src
        self._clear_live_heart_rate()
        starting = "Reconnecting…" if self.reconnecting else ("Starting…" if src == "osc_input" else "Searching…")
        self._set_connect_button(starting, False)
        self._last_status_text = starting
        self.status_label.setText(f"Status: {starting}")

        if src == "polar":
            self.worker = PolarWorker()
            self.worker.device_address_signal.connect(self.on_device_address)
            self.worker.discovery_rssi_signal.connect(self.on_discovery_rssi)
        elif src == "pulsoid":
            self.worker = PulsoidWorker(token=self.cfg.get("pulsoid_token", ""))
        elif src == "osc_input":
            try:
                validate_osc_input_config(self.cfg)
            except ValueError as exc:
                self._handle_source_status(f"OSC settings error: {exc}")
                return
            self.worker = OscInputWorker(self.cfg)
            self.worker.relay_signal.connect(self.on_osc_relay)
            self.worker.stream_lost_signal.connect(self.on_osc_stream_lost)
        else:
            self._handle_source_status("Source error: unknown data source")
            return

        self.worker.heart_rate_signal.connect(self.on_hr_update)
        self.worker.status_signal.connect(self.on_status_update)
        self.worker.finished.connect(self.on_source_finished)
        self.worker.start()
        self._refresh_tray_state()
        logger.info("Worker started (source=%s).", src)

    @Slot()
    def on_source_finished(self):
        if not self._is_current_worker_signal() or self.worker is None:
            return
        if isinstance(self.worker, OscInputWorker):
            self._send_osc_input_connected(False)
        # finished is delivered to the GUI thread; wait for final thread cleanup
        # before dropping the last Python reference to the QThread.
        self.worker.wait()
        self.worker = None
        self._clear_live_heart_rate()
        if self.reconnecting:
            if not self._reconnect_scheduled:
                self.reconnect()
            return
        self._set_connect_button("Connect", True)
        if self._last_status_text.lower().startswith(("connected.", "listening for osc", "starting source", "searching for", "connecting to")):
            self._last_status_text = "Idle (source stopped)"
            self.status_label.setText(f"Status: {self._last_status_text}")
        self._refresh_tray_state()

    @Slot(str)
    def on_device_address(self, addr: str):
        if not self._is_current_worker_signal():
            return
        self.device_address = addr
        logger.info(f"Polar device address: {addr}")

    @Slot(object)
    def on_discovery_rssi(self, rssi):
        if not self._is_current_worker_signal():
            return
        self.discovery_rssi = rssi if isinstance(rssi, int) else None
        if self.discovery_rssi is None:
            logger.info("Polar discovery RSSI: n/a")
        else:
            logger.info(f"Polar discovery RSSI: {self.discovery_rssi} dBm")

    # ---------------------------
    # HR updates
    # ---------------------------
    @Slot(int)
    def on_hr_update(self, bpm: int):
        if not self._is_current_worker_signal():
            return
        if self.reconnecting:
            self._reset_reconnect_state()
            logger.info("Reconnected successfully (HR received).")

        first_hr = self.last_hr_time is None
        self.last_hr_time = time.time()
        self.last_hr_value = bpm

        self.hr_label.setText(f"Heart Rate: {bpm} bpm")

        now_ts = time.time()
        self.x_data.append(now_ts)
        self.y_data.append(bpm)
        self.curve.setData(self.x_data, self.y_data)

        logger.info(f"HR {bpm} bpm (source={self.current_source})")

        self.update_live_view()
        self.send_heart_rate_osc(bpm)
        if first_hr and self.current_source == "osc_input":
            self._send_osc_input_connected(True)
        if self.discord_worker is not None:
            self.discord_worker.set_heart_rate(bpm, self.current_source)
        self._refresh_tray_state()

    # ---------------------------
    # OSC
    # ---------------------------
    def send_heart_rate_osc(self, heart_rate: int):
        ones_hr = heart_rate % 10
        tens_hr = (heart_rate // 10) % 10
        hundreds_hr = (heart_rate // 100) % 10
        for client in self.osc_clients:
            try:
                client.send_message("/avatar/parameters/hr/ones_hr", ones_hr)
                client.send_message("/avatar/parameters/hr/tens_hr", tens_hr)
                client.send_message("/avatar/parameters/hr/hundreds_hr", hundreds_hr)
                client.send_message("/avatar/parameters/hr/heart_rate", heart_rate)
            except Exception as exc:
                logger.error("Error sending OSC: %s", exc)

    @Slot(object)
    def on_osc_relay(self, packet):
        if not self._is_current_worker_signal() or not self.cfg.get("osc_input_relay", True):
            return
        for client in self.osc_clients:
            try:
                client.send(packet)
            except Exception as exc:
                logger.error("Error relaying OSC: %s", exc)

    def _send_osc_input_connected(self, connected):
        if not self.cfg.get("osc_input_relay", True):
            return
        path = self.cfg.get("osc_input_connected_path", "")
        if path:
            for client in self.osc_clients:
                try:
                    client.send_message(path, bool(connected))
                except Exception as exc:
                    logger.error("Error sending OSC connection state: %s", exc)

    @Slot(str)
    def on_osc_stream_lost(self, reason):
        if not self._is_current_worker_signal():
            return
        self._send_osc_input_connected(False)
        self._clear_live_heart_rate()
        self._last_status_text = reason
        self.status_label.setText(f"Status: {reason}")
        self._set_connect_button("Stop listening", True)
        self._refresh_tray_state()
        logger.info("%s", reason)

    # ---------------------------
    # Status updates
    # ---------------------------
    @Slot(str)
    def on_status_update(self, text: str):
        if not self._is_current_worker_signal():
            return
        self._handle_source_status(text)

    def _handle_source_status(self, text: str):
        self.status_label.setText(f"Status: {text}")
        logger.info(f"Status: {text}")
        self._last_status_text = text.splitlines()[0].strip() or "Idle"
        self._refresh_tray_state()

        lower = text.lower()

        if self.current_source == "osc_input":
            if lower.startswith(("listening for osc", "connected.")):
                self._set_connect_button("Stop listening", True)
            elif "error" in lower:
                if isinstance(self.worker, OscInputWorker):
                    self._send_osc_input_connected(False)
                self._clear_live_heart_rate()
                self._set_connect_button("Connect", True)
                # A listener bind failure is actionable; do not enter a BLE-style reconnect cycle.
                QMessageBox.warning(self, "OSC Input / Relay", text)
            return

        # Mirror the asynchronous BLE/WebSocket phase on the button itself.
        if lower.startswith("searching for polar"):
            self._set_connect_button("Searching…", False)
        elif lower.startswith("connecting to") or lower.startswith("connecting to pulsoid"):
            self._set_connect_button("Connecting…", False)
        elif lower.startswith("connected."):
            self._set_connect_button("Connected", False)

        if "connection error" in lower:
            if not self.reconnecting:
                self.reconnecting = True
                self._enter_reconnect_cycle()

            if self._reconnect_time_exceeded():
                self._exit_reconnect_cycle_to_idle("reconnect timeout")
                return

            self._clear_live_heart_rate()
            logger.warning("Connection error reported; initiating reconnect.")
            self.reconnect()
            return

        if ("error" in lower or "not found" in lower or "failed" in lower or "token not set" in lower) and not self.reconnecting:
            self._clear_live_heart_rate()
            QMessageBox.warning(self, "Source", text)
            self._set_connect_button("Connect", True)

    # ---------------------------
    # Watchdog reconnect
    # ---------------------------
    def check_heartbeat_timeout(self):
        # OSC is a passive listener; the receiver handles silence and resumes
        # automatically, with no reconnect timer or three-minute cutoff.
        if self.current_source == "osc_input":
            return
        # If we're already reconnecting/scheduled, just check timeout cutoff
        if self.reconnecting or self._reconnect_scheduled:
            if self.reconnecting and self._reconnect_time_exceeded():
                self._exit_reconnect_cycle_to_idle("reconnect timeout")
            return

        if not self.worker or not self.last_hr_time:
            return

        elapsed = time.time() - self.last_hr_time
        if elapsed > self.reconnect_timeout:
            self.reconnecting = True
            self._enter_reconnect_cycle()

            self._clear_live_heart_rate()

            msg = f"No HR received for {int(elapsed)}s → Reconnecting..."
            self.status_label.setText(f"Status: {msg}")
            self._set_connect_button("Reconnecting…", False)
            logger.warning(msg)

            if self._reconnect_time_exceeded():
                self._exit_reconnect_cycle_to_idle("reconnect timeout")
                return

            self.reconnect()

    def reconnect(self):
        if self._shutdown_started or self.current_source == "osc_input" or not self.reconnecting:
            return
        if self._reconnect_scheduled:
            return
        if self.reconnecting and self._reconnect_time_exceeded():
            self._exit_reconnect_cycle_to_idle("reconnect timeout")
            return

        # Cooldown to avoid thrashing DBus and triggering dbus_fast cleanup races
        if not self._can_attempt_reconnect_now():
            rem = self._remaining_reconnect_cooldown()
            self._reconnect_scheduled = True
            logger.info(f"Reconnect cooldown active; retrying in {rem:.1f}s...")
            self._schedule_reconnect(int(max(rem, 0.5) * 1000), self._restart_connection)
            return

        self.last_reconnect_attempt_at = time.time()

        self._reconnect_scheduled = True
        if not self.stop_worker():
            self._reconnect_scheduled = False
            logger.warning("Previous worker is still stopping; reconnect will be retried shortly.")
            self._schedule_reconnect(1000, self.reconnect)
            return

        logger.info(f"Attempting reconnect in {self.reconnect_delay_seconds} seconds...")
        self._schedule_reconnect(int(self.reconnect_delay_seconds * 1000), self._restart_connection)

    def _restart_connection(self):
        if self._shutdown_started or not self.reconnecting or self.current_source == "osc_input":
            return
        self._reconnect_scheduled = False

        if self.reconnecting and self._reconnect_time_exceeded():
            self._exit_reconnect_cycle_to_idle("reconnect timeout")
            return

        self.status_label.setText("Status: Reconnecting…")
        self._set_connect_button("Reconnecting…", False)
        self.start_worker()

    # ---------------------------
    # Heartbeat log
    # ---------------------------
    def log_heartbeat_status(self):
        if self.last_hr_time and self.last_hr_value is not None:
            last_hr_ts = datetime.fromtimestamp(self.last_hr_time).strftime("%H:%M:%S")
            rssi_part = ""
            if self.current_source == "polar" and self.discovery_rssi is not None:
                rssi_part = f", discovery RSSI: {self.discovery_rssi} dBm"
            logger.info(
                f"Still connected, last HR at {last_hr_ts} ({self.last_hr_value} bpm)"
                f"{rssi_part}, source={self.current_source}"
            )
        elif self.worker and self.current_source == "osc_input":
            logger.info("OSC listener is waiting for incoming heart rate.")
        elif self.worker:
            logger.warning(f"Worker is running, but no heart rate received yet. source={self.current_source}")

    def closeEvent(self, event):
        self.shutdown()
        event.accept()
        QApplication.instance().quit()


def log_runtime_versions():
    logger.info("Python %s", sys.version.split()[0])
    for package in ("bleak", "dbus-fast", "PySide6", "pyqtgraph", "python-osc", "websockets", "pypresence"):
        try:
            logger.info("Dependency %s=%s", package, package_version(package))
        except PackageNotFoundError:
            logger.warning("Dependency %s version unavailable", package)


def parse_args(argv):
    parser = argparse.ArgumentParser(description="LunaHR — heart rate to VRChat OSC")
    parser.add_argument(
        "--connect",
        action="store_true",
        help="Ensure the configured heart-rate connection is active.",
    )
    parser.add_argument(
        "--minimized", "--tray",
        dest="minimized",
        action="store_true",
        help="Ensure LunaHR is hidden in the system tray. --tray is an alias.",
    )
    parser.add_argument(
        "--show",
        action="store_true",
        help="Ensure the LunaHR window is visible.",
    )
    parser.add_argument(
        "--quit",
        action="store_true",
        help="Ask an already-running LunaHR instance to exit.",
    )
    return parser.parse_known_args(argv)


def command_sequence(argv):
    """Preserve CLI order so contradictory visibility flags use last-one-wins semantics."""
    commands = []
    for arg in argv:
        if arg == "--connect":
            commands.append("connect")
        elif arg in ("--minimized", "--tray"):
            commands.append("minimized")
        elif arg == "--show":
            commands.append("show")
        elif arg == "--quit":
            commands.append("quit")
    return commands


def instance_server_name():
    user = getpass.getuser() or "user"
    safe_user = "".join(c if c.isalnum() or c in "-_" else "_" for c in user)
    return f"lunahr-{safe_user}"


def forward_to_existing_instance(commands) -> bool:
    # Blocking local IPC works with QCoreApplication; no display or GUI is needed.
    client = QLocalSocket()
    try:
        client.connectToServer(instance_server_name())
        if (client.state() != QLocalSocket.LocalSocketState.ConnectedState
                and not client.waitForConnected(250)):
            # Only an absent/stale endpoint means it is safe to try starting a GUI.
            if client.error() in (QLocalSocket.LocalSocketError.ServerNotFoundError,
                                  QLocalSocket.LocalSocketError.ConnectionRefusedError):
                return False
            raise RuntimeError(f"Could not contact LunaHR: {client.errorString()}")

        payload = json.dumps({"commands": commands or ["show"]}).encode("utf-8") + b"\n"
        if client.write(payload) != len(payload):
            raise RuntimeError(f"Could not write LunaHR commands: {client.errorString()}")
        client.flush()
        deadline = time.monotonic() + 1.0
        while client.bytesToWrite() > 0:
            remaining = int((deadline - time.monotonic()) * 1000)
            if remaining <= 0 or not client.waitForBytesWritten(remaining):
                if client.bytesToWrite() > 0:
                    raise RuntimeError(f"Could not send LunaHR commands: {client.errorString()}")
        client.disconnectFromServer()
        logger.info("Forwarded commands to existing LunaHR instance: %s", commands or ["show"])
        return True
    finally:
        client.close()


class InstanceCommandServer(QLocalServer):
    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self.newConnection.connect(self._on_new_connection)

    def start(self):
        name = instance_server_name()
        if self.listen(name):
            logger.info("Single-instance command server listening as %s", name)
            return True
        QLocalServer.removeServer(name)
        if self.listen(name):
            logger.info("Removed stale single-instance socket and listening as %s", name)
            return True
        logger.error("Unable to start single-instance command server: %s", self.errorString())
        return False

    def _on_new_connection(self):
        while self.hasPendingConnections():
            client = self.nextPendingConnection()
            client.readyRead.connect(lambda s=client: self._read_commands(s))
            client.disconnected.connect(client.deleteLater)
            if client.bytesAvailable():
                self._read_commands(client)
            if client.state() == QLocalSocket.LocalSocketState.UnconnectedState:
                client.deleteLater()

    def _read_commands(self, client):
        # QLocalSocket is a stream: a readyRead signal may contain only part of
        # a JSON message. The sender already uses newline-delimited frames.
        while client.canReadLine():
            raw = bytes(client.readLine()).decode("utf-8", errors="replace").strip()
            try:
                payload = json.loads(raw)
                commands = payload["commands"]
                if not isinstance(commands, list) or not all(
                    isinstance(c, str) and c in ("connect", "minimized", "show", "quit") for c in commands
                ):
                    raise ValueError("invalid command list")
            except (ValueError, KeyError, TypeError):
                logger.warning("Ignoring malformed single-instance command payload: %r", raw)
                continue
            logger.info("Received commands from secondary LunaHR invocation: %s", commands)
            self.window.apply_commands(commands)
            if "quit" in commands:
                return


def main():
    raw_argv = sys.argv[1:]
    args, qt_args = parse_args(raw_argv)
    commands = command_sequence(raw_argv)
    log_runtime_versions()

    # Secondary invocations are command clients, not graphical applications.
    # QCoreApplication supplies Qt's local-socket infrastructure without loading
    # a platform plugin. Destroy it before creating the real QApplication.
    core_app = QCoreApplication([sys.argv[0]])
    try:
        if forward_to_existing_instance(commands):
            return 0
    except RuntimeError as exc:
        logger.error("%s", exc)
        print(f"LunaHR: {exc}", file=sys.stderr)
        return 1
    finally:
        core_app.shutdown()

    # A quit request never needs to start a new GUI.
    if args.quit:
        logger.info("--quit requested but LunaHR is not running; nothing to do.")
        return 0

    # Starting the first instance still requires a desktop session on Linux.
    # Preserve explicitly selected non-desktop platforms (e.g. CI's offscreen).
    if sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        explicit_platform_arg = any(arg == "-platform" or arg.startswith("-platform=") for arg in qt_args)
        platforms = os.environ.get("QT_QPA_PLATFORM", "").split(";")
        desktop_platforms = {"", "xcb", "wayland", "wayland-egl", "wayland-brcm"}
        if not explicit_platform_arg and all(p.split(":", 1)[0].strip().lower() in desktop_platforms for p in platforms):
            message = ("No running LunaHR instance and no graphical display available. "
                       "Launch LunaHR from your desktop session or import its display environment into the service.")
            logger.error(message)
            print(f"LunaHR: {message}", file=sys.stderr)
            return 1

    app = QApplication([sys.argv[0], *qt_args])
    app.setApplicationName("LunaHR")
    app.setDesktopFileName("lunahr")
    app.setQuitOnLastWindowClosed(False)

    win = MainWindow()
    app.aboutToQuit.connect(win.shutdown)

    server = InstanceCommandServer(win)
    server.start()
    win._instance_server = server

    # Normal startup shows the UI unless the requested final visibility state is minimized.
    visibility = "show"
    for command in commands:
        if command == "minimized":
            visibility = "minimized"
        elif command == "show":
            visibility = "show"

    if visibility == "minimized":
        win.hide_to_tray()
        logger.info("Started minimized to system tray.")
    else:
        win.show_window()

    # Apply state-changing commands after construction. Visibility was already applied above.
    startup_commands = [c for c in commands if c not in ("show", "minimized")]
    if startup_commands:
        QTimer.singleShot(250, lambda: win.apply_commands(startup_commands))

    return app.exec()


if __name__ == "__main__":
    sys.exit(main())

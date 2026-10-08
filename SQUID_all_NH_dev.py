#!/usr/bin/env python3
"""SQUID all-in-one lab monitor (NH): EverCool watchdog + WP810 + Camera Gauge.

One Tk window with three tabs, in the style of Transport_all_NH_dev.py:

  EverCool   MPMS 3 EverCool compressor half-hour watchdog (Windows UI
             automation; read-only unless automatic recovery is armed).
  WP810      WP810 flow / cooling-water temperature monitor (Modbus RTU),
             CSV history, WP810-style trend, ServerChan notifications.
  Camera     FACILITY INLET gauge temperature read from the Microsoft Camera
             preview: open Camera, wait for the live picture, read the black
             needle, append CSV, minimize Camera.  The monitor window itself
             is never hidden, raised or minimized during a check.

The three pages keep the logic of the standalone programs (WP810_dev.py,
EverCool.py and Camera_Gauge.py); only window ownership changed so they can
share one root.  Each page keeps its own files beside this script:
WP810_history.csv, EverCool_logs/, Camera_Gauge_settings.json,
Camera_Gauge_history.csv and Camera_Gauge_last_frame.png.

Run (Windows lab PC):   py -3.13 SQUID_all_NH_dev.py
Dependencies:           py -3.13 -m pip install pyserial pywinauto pywin32 comtypes numpy pillow mss
Offline self-test:      py -3.13 SQUID_all_NH_dev.py --self-test [--self-test-log FILE]
Camera frame check:     py -3.13 SQUID_all_NH_dev.py --image frame.png [--overlay out.png]
EverCool command line:  py -3.13 SQUID_all_NH_dev.py evercool inspect|monitor|scheduled ...
"""

from __future__ import annotations

import argparse
import csv
import ctypes
import json
import logging
import math
import os
import queue
import re
import struct
import sys
import tempfile
import threading
import time
import tkinter as tk
import zlib
from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from types import SimpleNamespace
from typing import Callable, Protocol, Sequence
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest

try:  # Camera Gauge page needs numpy + Pillow; the other pages do not.
    import numpy as np
    from PIL import Image, ImageDraw, ImageFont, ImageTk
    CAMERA_GAUGE_IMPORT_ERROR = ""
except ImportError as exc:  # pragma: no cover
    np = Image = ImageDraw = ImageFont = ImageTk = None
    CAMERA_GAUGE_IMPORT_ERROR = str(exc)

APP_NAME = "SQUID Monitor NH"
APP_VERSION = "1.0.0"


# =============================================================================
# Section 1: WP810 flow / temperature monitor (from WP810_dev.py)
# =============================================================================

class ModbusError(RuntimeError):
    """Raised for a serial timeout, malformed frame, or Modbus exception."""


def crc16_modbus(data: bytes) -> int:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def build_read_request(slave: int, function: int, address: int, count: int) -> bytes:
    body = struct.pack(">BBHH", slave, function, address, count)
    return body + struct.pack("<H", crc16_modbus(body))


def validate_response(frame: bytes, slave: int, function: int) -> bytes:
    if len(frame) < 5:
        raise ModbusError(f"Response is too short: {frame.hex(' ')}")
    expected_crc = int.from_bytes(frame[-2:], "little")
    if crc16_modbus(frame[:-2]) != expected_crc:
        raise ModbusError(f"CRC error: {frame.hex(' ')}")
    if frame[0] != slave:
        raise ModbusError(
            f"Device address mismatch: received {frame[0]}, expected {slave}"
        )
    if frame[1] == (function | 0x80):
        descriptions = {
            1: "unsupported function code",
            2: "invalid register address",
            3: "invalid data value",
            4: "device internal failure",
            6: "device busy",
        }
        code = frame[2]
        raise ModbusError(
            f"Modbus exception {code}: {descriptions.get(code, 'unknown exception')}"
        )
    if frame[1] != function:
        raise ModbusError(f"Function code mismatch: 0x{frame[1]:02X}")
    byte_count = frame[2]
    if len(frame) != 3 + byte_count + 2:
        raise ModbusError(f"Response length error: {frame.hex(' ')}")
    return frame[3 : 3 + byte_count]


class RTUMaster:
    """Minimal read-only Modbus RTU master using pyserial."""

    def __init__(
        self,
        port: str,
        baud: int = 9600,
        parity: str = "N",
        stopbits: int = 1,
        timeout: float = 0.35,
    ) -> None:
        try:
            import serial  # type: ignore
        except ImportError as exc:
            raise RuntimeError(
                "pyserial is not installed. Run: python -m pip install pyserial"
            ) from exc
        self.serial_module = serial
        self.port = port
        self.baud = baud
        self.parity = parity
        self.stopbits = stopbits
        self.timeout = timeout
        self.serial = None

    def __enter__(self) -> "RTUMaster":
        self.serial = self.serial_module.Serial(
            port=self.port,
            baudrate=self.baud,
            bytesize=8,
            parity=self.parity,
            stopbits=self.stopbits,
            timeout=self.timeout,
            write_timeout=self.timeout,
        )
        return self

    def __exit__(self, *_: object) -> None:
        if self.serial is not None:
            self.serial.close()

    def read_registers(
        self, slave: int, function: int, address: int, count: int
    ) -> list[int]:
        if self.serial is None:
            raise ModbusError("Serial port is not open")
        request = build_read_request(slave, function, address, count)
        self.serial.reset_input_buffer()
        self.serial.write(request)
        self.serial.flush()

        header = self.serial.read(3)
        if not header:
            raise ModbusError("Timeout: the device did not respond")
        if len(header) < 3:
            raise ModbusError(f"Response is too short: {header.hex(' ')}")
        remaining = 2 if header[1] & 0x80 else header[2] + 2
        frame = header + self.serial.read(remaining)
        payload = validate_response(frame, slave, function)
        if len(payload) != count * 2:
            raise ModbusError(
                f"Register count mismatch: received {len(payload) // 2}, expected {count}"
            )
        return list(struct.unpack(">" + "H" * count, payload))


# Serial port detection.  "Auto" takes the COM port of the WP810's USB-RS485
# adapter by its hardware ID, read from Windows' device list (nothing is
# opened to find it), then checks it with the monitor's own read-only request
# (FC03, flow and temperature).  No other serial port is ever opened: on the
# lab PC, COM1 and COM3 (Intel AMT Serial-over-LAN) belong to other devices,
# and opening them raised an Apex One Device Control violation.  If the WP810
# stops answering, Auto keeps checking the adapter and carries on when it does.
AUTO_PORT = "Auto"
# (USB vendor ID, product ID): the Prolific PL2303GR, Hardware ID
# USB\VID_067B&PID_23A3, as listed on the lab PC on 2026-10-08.
WP810_ADAPTER_IDS = ((0x067B, 0x23A3),)
AUTO_SEARCH_RETRY_SECONDS = 5.0
PROBE_TIMEOUT_SECONDS = 0.3
PROBE_ATTEMPTS = 2
# Another Modbus device answering at the same address is not taken for the
# WP810 unless its "temperature" is one cooling water can have.
PROBE_TEMPERATURE_RANGE_C = (-10.0, 150.0)


def read_flow_temperature(master: "RTUMaster", config: dict[str, object]) -> tuple[int, int]:
    """Raw flow and temperature registers (FC03); one request when adjacent."""
    slave = int(config["slave"])
    flow_register = int(config["register"])
    temperature_register = int(config["temperature_register"])
    if temperature_register == flow_register + 1:
        raw_flow, raw_temperature = master.read_registers(slave, 3, flow_register, 2)
    else:
        raw_flow = master.read_registers(slave, 3, flow_register, 1)[0]
        raw_temperature = master.read_registers(slave, 3, temperature_register, 1)[0]
    return raw_flow, raw_temperature


def _port_number(name: str) -> tuple[int, str]:
    digits = re.sub(r"\D", "", name)
    return (int(digits) if digits else 1_000_000, name)


def serial_port_candidates(preferred: str = "", ports: list[object] | None = None) -> list[str]:
    """The COM ports of WP810 adapters (WP810_ADAPTER_IDS), by COM number,
    ``preferred`` (where the WP810 last answered) first.  Every other serial
    port is left out, so it is never opened.  ``ports``: list_ports.comports()
    entries (Windows' device list; listing opens nothing), read when None."""
    if ports is None:
        from serial.tools import list_ports  # type: ignore

        ports = list(list_ports.comports())
    adapters = [
        str(item.device)
        for item in ports
        if getattr(item, "device", "")
        and (getattr(item, "vid", None), getattr(item, "pid", None)) in WP810_ADAPTER_IDS
    ]
    ordered = sorted(adapters, key=_port_number)
    if preferred in ordered:
        ordered.remove(preferred)
        ordered.insert(0, preferred)
    return ordered


def probe_wp810(port: str, config: dict[str, object], master_factory=None) -> tuple[int, int] | None:
    """The raw flow and temperature if a WP810 answers on ``port``, else None
    (no answer, a busy or missing port, or an implausible temperature)."""
    if master_factory is None:
        def master_factory(name: str) -> RTUMaster:
            return RTUMaster(name, int(config["baud"]), timeout=PROBE_TIMEOUT_SECONDS)
    try:
        with master_factory(port) as master:
            for _attempt in range(PROBE_ATTEMPTS):
                try:
                    raw_flow, raw_temperature = read_flow_temperature(master, config)
                except ModbusError:
                    continue
                temperature = raw_temperature * float(config["temperature_scale"])
                low, high = PROBE_TEMPERATURE_RANGE_C
                return (raw_flow, raw_temperature) if low <= temperature <= high else None
    except (OSError, ValueError, ModbusError):  # SerialException is an OSError
        return None
    return None


def find_wp810_port(
    config: dict[str, object], ports: list[str], master_factory=None, stopped=lambda: False
) -> tuple[str, tuple[int, int]] | None:
    """The first port in ``ports`` where a WP810 answers, with its raw values."""
    for port in ports:
        if stopped():
            return None
        values = probe_wp810(port, config, master_factory)
        if values is not None:
            return port, values
    return None


def search_for_wp810(
    config: dict[str, object],
    preferred: str,
    stop_event: threading.Event,
    report,
    candidates=None,
    finder=None,
) -> str | None:
    """Search all serial ports until a WP810 answers; its port, or None once
    ``stop_event`` is set.  ``report(ports)`` is called before each pass."""
    candidates = candidates or serial_port_candidates
    finder = finder or find_wp810_port
    while not stop_event.is_set():
        ports = candidates(preferred)
        report(ports)
        found = finder(config, ports, stopped=stop_event.is_set)
        if found is not None:
            return found[0]
        stop_event.wait(AUTO_SEARCH_RETRY_SECONDS)
    return None


# ServerChan SendKeys for the MPMS 3 lab notifications (two recipients).
# A SendKey lets whoever holds it push messages to that recipient, so it is a
# secret and is kept out of the source.  Keys are taken from the
# SERVERCHAN_SENDKEY and SERVERCHAN_SENDKEY_2 environment variables, and
# otherwise from serverchan_sendkeys.txt beside this script: one key per line,
# "#" starts a comment.  See serverchan_sendkeys.example.txt.
SERVERCHAN_SENDKEY_FILENAME = "serverchan_sendkeys.txt"


def load_serverchan_sendkeys() -> tuple[str, ...]:
    """Configured SendKeys in order, or an empty tuple when none is set."""
    try:
        text = (Path(__file__).resolve().parent / SERVERCHAN_SENDKEY_FILENAME).read_text(
            encoding="utf-8"
        )
    except OSError:
        return ()
    keys = []
    for line in text.splitlines():
        entry = line.split("#", 1)[0].strip()
        if entry:
            keys.append(entry)
    return tuple(keys)


DEFAULT_SERVERCHAN_SENDKEYS = load_serverchan_sendkeys()


def default_serverchan_sendkey(index: int) -> str:
    """One configured SendKey, or "" when that recipient is not configured."""
    keys = DEFAULT_SERVERCHAN_SENDKEYS
    return keys[index] if 0 <= index < len(keys) else ""


def serverchan_url(sendkey: str) -> str:
    """Return the ServerChan endpoint without logging the secret key."""
    key = sendkey.strip()
    if key.startswith("SCT"):
        return f"https://sctapi.ftqq.com/{urlparse.quote(key, safe='')}.send"
    match = re.fullmatch(r"sctp(\d+)t.+", key)
    if match:
        uid = match.group(1)
        return f"https://{uid}.push.ft07.com/send/{urlparse.quote(key, safe='')}.send"
    raise ValueError("Invalid SendKey format; it must start with SCT or sctp")


def post_serverchan(sendkey: str, title: str, description: str) -> str:
    """Send one ServerChan message using only the Python standard library."""
    endpoint = serverchan_url(sendkey)
    form = urlparse.urlencode(
        {
            "title": title.replace("\r", " ").replace("\n", " ")[:128],
            "desp": description,
        }
    ).encode("utf-8")
    request = urlrequest.Request(
        endpoint,
        data=form,
        headers={"Content-Type": "application/x-www-form-urlencoded; charset=utf-8"},
        method="POST",
    )
    try:
        with urlrequest.urlopen(request, timeout=10) as response:
            payload = response.read().decode("utf-8", errors="replace")
    except urlerror.HTTPError as exc:
        raise RuntimeError(f"ServerChan returned HTTP {exc.code}") from exc
    except urlerror.URLError as exc:
        raise RuntimeError(f"Could not connect to ServerChan: {exc.reason}") from exc
    try:
        result = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise RuntimeError("ServerChan returned unrecognized data") from exc
    if int(result.get("code", -1)) != 0:
        message = result.get("message") or result.get("msg") or "unknown error"
        raise RuntimeError(
            f"ServerChan notification failed (code={result.get('code')}): {message}"
        )
    return "Sent successfully"


CSV_FIELDS = (
    "timestamp",
    "flow_L_min",
    "temperature_C",
    "raw_flow_register",
    "raw_temperature_register",
)
CSV_WRITE_INTERVAL_SECONDS = 60.0
CSV_RETENTION_DAYS = 30
CSV_PRUNE_INTERVAL_SECONDS = 24 * 60 * 60
TREND_HISTORY_SECONDS = 24 * 60 * 60
TREND_MIN_SECONDS = 60.0
TREND_MAX_SECONDS = float(TREND_HISTORY_SECONDS)
TREND_PRESETS = (
    "2 min",
    "10 min",
    "30 min",
    "1 h",
    "2 h",
    "6 h",
    "12 h",
    "24 h",
    "All CSV",
)
HISTORY_LINE_GAP_SECONDS = 5 * 60.0


def parse_duration_seconds(text: str) -> float:
    """Parse a compact duration such as ``90 min``, ``2 h`` or ``12 hours``."""
    match = re.fullmatch(
        r"\s*(\d+(?:\.\d+)?)\s*(s|sec|secs|second|seconds|m|min|mins|minute|minutes|h|hr|hrs|hour|hours)?\s*",
        text,
        flags=re.IGNORECASE,
    )
    if match is None:
        raise ValueError("Use a duration such as 30 min, 2 h, or 12 hours.")
    value = float(match.group(1))
    unit = (match.group(2) or "min").lower()
    if unit.startswith("h"):
        multiplier = 3600.0
    elif unit.startswith("s"):
        multiplier = 1.0
    else:
        multiplier = 60.0
    seconds = value * multiplier
    if not TREND_MIN_SECONDS <= seconds <= TREND_MAX_SECONDS:
        raise ValueError("View range must be between 1 minute and 24 hours.")
    return seconds


def format_duration(seconds: float) -> str:
    """Format a duration for the trend selector and time-axis labels."""
    if seconds >= 3600:
        return f"{seconds / 3600:g} h"
    if seconds >= 60:
        return f"{seconds / 60:g} min"
    return f"{seconds:g} s"


def parse_history_timestamp(text: str) -> datetime:
    """Parse one CSV timestamp and supply the local zone when it is absent."""
    cleaned = text.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    timestamp = datetime.fromisoformat(cleaned)
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=datetime.now().astimezone().tzinfo)
    return timestamp


def format_axis_timestamp(epoch_seconds: float) -> str:
    """Format an absolute chart tick as ``DD-HH:MM``."""
    timestamp = datetime.fromtimestamp(epoch_seconds).astimezone()
    return timestamp.strftime("%d-%H:%M")


def downsample_history(
    records: list[tuple[float, float, float]], max_points: int
) -> list[tuple[float, float, float]]:
    """Uniformly limit chart points while preserving the newest sample."""
    if len(records) <= max_points:
        return records
    stride = (len(records) + max_points - 1) // max_points
    reduced = records[::stride]
    if reduced[-1] != records[-1]:
        reduced.append(records[-1])
    return reduced


def downsample_history_segments(
    records: list[tuple[float, float, float]],
    max_points: int,
    gap_seconds: float,
) -> list[list[tuple[float, float, float]]]:
    """Split by real acquisition gaps, then downsample inside each segment.

    Segmenting first prevents low-rate CSV history from turning into isolated
    dots merely because uniform chart downsampling enlarged its point spacing.
    """
    if not records:
        return []
    segments: list[list[tuple[float, float, float]]] = []
    current = [records[0]]
    for item in records[1:]:
        if item[0] - current[-1][0] > gap_seconds:
            segments.append(current)
            current = []
        current.append(item)
    segments.append(current)
    if len(records) <= max_points:
        return segments

    total = len(records)
    reduced_segments: list[list[tuple[float, float, float]]] = []
    for segment in segments:
        budget = max(1, round(max_points * len(segment) / total))
        if len(segment) >= 2:
            budget = max(2, budget)
        reduced_segments.append(downsample_history(segment, budget))
    return reduced_segments


def load_csv_history(path: Path) -> tuple[list[tuple[float, float, float]], int]:
    """Read valid timestamp/flow/temperature records without modifying *path*."""
    records: list[tuple[float, float, float]] = []
    skipped = 0
    with path.open("r", newline="", encoding="utf-8-sig") as source:
        reader = csv.DictReader(source)
        required = {"timestamp", "flow_L_min", "temperature_C"}
        available = set(reader.fieldnames or ())
        missing = sorted(required - available)
        if missing:
            raise ValueError(
                "History CSV is missing columns: " + ", ".join(missing)
            )
        for row in reader:
            try:
                timestamp = parse_history_timestamp(row.get("timestamp", ""))
                flow = float(row.get("flow_L_min", ""))
                temperature = float(row.get("temperature_C", ""))
            except (TypeError, ValueError, OverflowError):
                skipped += 1
                continue
            records.append((timestamp.timestamp(), flow, temperature))
    records.sort(key=lambda item: item[0])
    if not records:
        raise ValueError("History CSV contains no valid flow/temperature records")
    return records, skipped


def parse_history_range_text(text: str, *, inclusive_end: bool = False) -> float:
    """Parse a local history-range entry and return epoch seconds.

    Accepted forms are ``YYYY-MM-DD``, ``YYYY-MM-DD HH:MM`` and
    ``YYYY-MM-DD HH:MM:SS``.  A minute-only end value includes that complete
    minute, which is less surprising when the CSV is recorded once per minute.
    """
    cleaned = text.strip().replace("T", " ")
    formats = (
        ("%Y-%m-%d %H:%M:%S", "second"),
        ("%Y-%m-%d %H:%M", "minute"),
        ("%Y-%m-%d", "day"),
    )
    parsed: datetime | None = None
    precision = ""
    for candidate, candidate_precision in formats:
        try:
            parsed = datetime.strptime(cleaned, candidate)
            precision = candidate_precision
            break
        except ValueError:
            continue
    if parsed is None:
        raise ValueError(
            "Use YYYY-MM-DD HH:MM, for example 2026-08-23 14:30."
        )
    if inclusive_end and precision == "minute":
        parsed += timedelta(minutes=1, microseconds=-1)
    elif inclusive_end and precision == "day":
        parsed += timedelta(days=1, microseconds=-1)
    local_zone = datetime.now().astimezone().tzinfo
    return parsed.replace(tzinfo=local_zone).timestamp()


def filter_history_range(
    records: list[tuple[float, float, float]],
    start_epoch: float,
    end_epoch: float,
) -> list[tuple[float, float, float]]:
    """Return the inclusive time slice selected by the user."""
    if start_epoch > end_epoch:
        raise ValueError("Start time must not be later than end time.")
    selected = [
        item for item in records if start_epoch <= item[0] <= end_epoch
    ]
    if not selected:
        raise ValueError("No valid history records were found in this time range.")
    return selected


def write_rgb_png(path: Path, width: int, height: int, rgb: bytes) -> None:
    """Write top-down 8-bit RGB pixels as PNG using only the standard library."""
    if width <= 0 or height <= 0 or len(rgb) != width * height * 3:
        raise ValueError("Invalid RGB image dimensions or pixel buffer")

    def chunk(kind: bytes, payload: bytes) -> bytes:
        checksum = zlib.crc32(kind + payload) & 0xFFFFFFFF
        return (
            struct.pack(">I", len(payload))
            + kind
            + payload
            + struct.pack(">I", checksum)
        )

    stride = width * 3
    scanlines = b"".join(
        b"\x00" + rgb[offset : offset + stride]
        for offset in range(0, len(rgb), stride)
    )
    payload = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(
            b"IHDR",
            struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0),
        )
        + chunk(b"IDAT", zlib.compress(scanlines, level=9))
        + chunk(b"IEND", b"")
    )
    path.write_bytes(payload)


def capture_windows_widget_png(widget: tk.Widget, path: Path) -> None:
    """Capture a visible Tk widget to PNG through Windows GDI.

    This keeps the application self-contained: Pillow, Ghostscript and an
    intermediate PostScript/SVG file are not required.
    """
    if sys.platform != "win32":
        raise RuntimeError("Direct plot capture is currently supported on Windows.")

    import ctypes
    from ctypes import wintypes

    class BitmapInfoHeader(ctypes.Structure):
        _fields_ = (
            ("biSize", wintypes.DWORD),
            ("biWidth", wintypes.LONG),
            ("biHeight", wintypes.LONG),
            ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", wintypes.LONG),
            ("biYPelsPerMeter", wintypes.LONG),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        )

    class RGBQuad(ctypes.Structure):
        _fields_ = (
            ("rgbBlue", ctypes.c_ubyte),
            ("rgbGreen", ctypes.c_ubyte),
            ("rgbRed", ctypes.c_ubyte),
            ("rgbReserved", ctypes.c_ubyte),
        )

    class BitmapInfo(ctypes.Structure):
        _fields_ = (
            ("bmiHeader", BitmapInfoHeader),
            ("bmiColors", RGBQuad * 1),
        )

    widget.update_idletasks()
    width = int(widget.winfo_width())
    height = int(widget.winfo_height())
    if width <= 1 or height <= 1:
        raise RuntimeError("The plot window is not visible or has no drawable area.")

    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    handle = ctypes.c_void_p
    user32.GetDC.argtypes = (handle,)
    user32.GetDC.restype = handle
    user32.ReleaseDC.argtypes = (handle, handle)
    user32.ReleaseDC.restype = ctypes.c_int
    gdi32.CreateCompatibleDC.argtypes = (handle,)
    gdi32.CreateCompatibleDC.restype = handle
    gdi32.CreateCompatibleBitmap.argtypes = (handle, ctypes.c_int, ctypes.c_int)
    gdi32.CreateCompatibleBitmap.restype = handle
    gdi32.SelectObject.argtypes = (handle, handle)
    gdi32.SelectObject.restype = handle
    gdi32.BitBlt.argtypes = (
        handle,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        handle,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.DWORD,
    )
    gdi32.BitBlt.restype = wintypes.BOOL
    gdi32.GetDIBits.argtypes = (
        handle,
        handle,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.c_void_p,
        ctypes.POINTER(BitmapInfo),
        wintypes.UINT,
    )
    gdi32.GetDIBits.restype = ctypes.c_int
    gdi32.DeleteObject.argtypes = (handle,)
    gdi32.DeleteObject.restype = wintypes.BOOL
    gdi32.DeleteDC.argtypes = (handle,)
    gdi32.DeleteDC.restype = wintypes.BOOL

    hwnd = handle(int(widget.winfo_id()))
    source_dc = user32.GetDC(hwnd)
    if not source_dc:
        raise RuntimeError("Windows could not access the plot window.")
    memory_dc = handle()
    bitmap = handle()
    old_object = handle()
    try:
        memory_dc = gdi32.CreateCompatibleDC(source_dc)
        bitmap = gdi32.CreateCompatibleBitmap(source_dc, width, height)
        if not memory_dc or not bitmap:
            raise RuntimeError("Windows could not create the plot image buffer.")
        old_object = gdi32.SelectObject(memory_dc, bitmap)
        if not old_object:
            raise RuntimeError("Windows could not select the plot image buffer.")
        if not gdi32.BitBlt(
            memory_dc,
            0,
            0,
            width,
            height,
            source_dc,
            0,
            0,
            0x00CC0020,
        ):
            raise RuntimeError("Windows could not copy the current plot.")

        gdi32.SelectObject(memory_dc, old_object)
        old_object = handle()
        info = BitmapInfo()
        info.bmiHeader.biSize = ctypes.sizeof(BitmapInfoHeader)
        info.bmiHeader.biWidth = width
        info.bmiHeader.biHeight = -height
        info.bmiHeader.biPlanes = 1
        info.bmiHeader.biBitCount = 32
        info.bmiHeader.biCompression = 0
        pixels = (ctypes.c_ubyte * (width * height * 4))()
        rows = gdi32.GetDIBits(
            memory_dc,
            bitmap,
            0,
            height,
            pixels,
            ctypes.byref(info),
            0,
        )
        if rows != height:
            raise RuntimeError("Windows returned an incomplete plot image.")
        bgra = bytes(pixels)
        rgb = bytearray(width * height * 3)
        target = 0
        for source in range(0, len(bgra), 4):
            rgb[target] = bgra[source + 2]
            rgb[target + 1] = bgra[source + 1]
            rgb[target + 2] = bgra[source]
            target += 3
        write_rgb_png(path, width, height, bytes(rgb))
    finally:
        if old_object and memory_dc:
            gdi32.SelectObject(memory_dc, old_object)
        if bitmap:
            gdi32.DeleteObject(bitmap)
        if memory_dc:
            gdi32.DeleteDC(memory_dc)
        user32.ReleaseDC(hwnd, source_dc)


def application_directory() -> Path:
    """Return a stable data directory for source and one-file EXE launches."""
    if "__compiled__" in globals() or getattr(sys, "frozen", False):
        # Match the accepted MOKE build: in Nuitka one-file mode sys.executable
        # may identify the temporary unpacked child, while argv[0] identifies
        # the persistent EXE that the user actually launched.
        return Path(sys.argv[0]).resolve().parent
    return Path(__file__).resolve().parent


def bundled_asset_path(filename: str) -> Path:
    """Locate an asset beside source or inside a Nuitka one-file payload."""
    return Path(__file__).resolve().parent / "assets" / filename


def prune_csv_history(path: Path, now: datetime | None = None) -> int:
    """Atomically retain only the latest 30 days of records in *path*."""
    if not path.exists() or path.stat().st_size == 0:
        return 0
    current = now or datetime.now().astimezone()
    cutoff = current - timedelta(days=CSV_RETENTION_DAYS)
    kept: list[dict[str, str]] = []
    removed = 0
    with path.open("r", newline="", encoding="utf-8-sig") as source:
        reader = csv.DictReader(source)
        if not reader.fieldnames or "timestamp" not in reader.fieldnames:
            return 0
        for row in reader:
            timestamp_text = (row.get("timestamp") or "").strip()
            try:
                timestamp = datetime.fromisoformat(timestamp_text)
                if timestamp.tzinfo is None:
                    timestamp = timestamp.replace(tzinfo=current.tzinfo)
            except ValueError:
                # Preserve unrecognized rows instead of silently losing data.
                kept.append({field: row.get(field, "") for field in CSV_FIELDS})
                continue
            if timestamp >= cutoff:
                kept.append({field: row.get(field, "") for field in CSV_FIELDS})
            else:
                removed += 1
    if removed == 0:
        return 0

    temporary = path.with_name(path.name + ".prune.tmp")
    try:
        with temporary.open("w", newline="", encoding="utf-8-sig") as target:
            writer = csv.DictWriter(target, fieldnames=CSV_FIELDS)
            writer.writeheader()
            writer.writerows(kept)
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()
    return removed


APP_BG = "#f4f6f8"
PANEL_BG = "#ffffff"
TEXT = "#17212b"
MUTED = "#66717e"
ACCENT = "#087f5b"
ACCENT_DARK = "#066649"
TEMPERATURE_COLOR = "#1c6dd0"
ERROR = "#c92a2a"
WARNING = "#d97706"
GRID = "#dce2e8"


class FlowGUI:
    """WP810 flow/temperature monitor page (unchanged logic; hosted in a tab)."""

    def __init__(self, root: tk.Tk, parent: tk.Misc | None = None) -> None:
        self.root = root
        self.container = parent if parent is not None else root
        if parent is None:
            self.root.title("WP810 Flow Monitor")
            self.root.geometry("960x720")
            self.root.minsize(820, 620)
            self.root.configure(bg=APP_BG)

        self.events: queue.Queue[tuple[str, object]] = queue.Queue()
        self.stop_event = threading.Event()
        self.worker: threading.Thread | None = None
        # Keep acquisition data separate from the historical slice currently
        # shown on the chart.  Serial reads, alerts, and CSV writes continue
        # while the user reviews an older range.
        self.live_history: deque[tuple[float, float, float]] = deque()
        self.history: deque[tuple[float, float, float]] = deque()
        self.chart_mode = "history"
        self.history_all_mode = False
        self.timed_view_window_seconds = 120.0
        self.session_values: list[float] = []
        self.session_temperature_values: list[float] = []
        self.connected = False
        self.notify_window: tk.Toplevel | None = None
        self.history_window: tk.Toplevel | None = None
        self.alert_config: dict[str, object] = {}
        self.alarm_signature: tuple[str, ...] = ()
        self.last_alarm_notice = 0.0
        self.csv_warning_text = ""

        self.port_var = tk.StringVar(value=AUTO_PORT)
        self.baud_var = tk.StringVar(value="9600")
        self.slave_var = tk.StringVar(value="1")
        self.register_var = tk.StringVar(value="0")
        self.scale_var = tk.StringVar(value="0.1")
        self.interval_var = tk.StringVar(value="1.0")
        self.view_duration_var = tk.StringVar(value="2 min")
        self.chart_mode_var = tk.StringVar(value="History View")
        self.view_window_seconds = 120.0
        self.csv_enabled_var = tk.BooleanVar(value=True)
        self.csv_path_var = tk.StringVar(
            value=str(application_directory() / "WP810_history.csv")
        )
        self.flow_var = tk.StringVar(value="--.-")
        self.temperature_var = tk.StringVar(value="--.-")
        self.status_var = tk.StringVar(value="Disconnected")
        self.detail_var = tk.StringVar(value="Ready to connect to COM4")
        self.min_var = tk.StringVar(value="--.-")
        self.max_var = tk.StringVar(value="--.-")
        self.avg_var = tk.StringVar(value="--.-")
        self.temperature_min_var = tk.StringVar(value="--.-")
        self.temperature_max_var = tk.StringVar(value="--.-")
        self.temperature_avg_var = tk.StringVar(value="--.-")
        self.notify_enabled_var = tk.BooleanVar(value=False)
        # Lab default recipients; the environment variables still override them.
        self.sendkey1_var = tk.StringVar(
            value=os.environ.get("SERVERCHAN_SENDKEY") or default_serverchan_sendkey(0)
        )
        self.sendkey2_var = tk.StringVar(
            value=os.environ.get("SERVERCHAN_SENDKEY_2") or default_serverchan_sendkey(1)
        )
        self.flow_low_var = tk.StringVar(value="16")
        self.temperature_high_var = tk.StringVar(value="20")
        self.reminder_minutes_var = tk.StringVar(value="30")
        self.notify_status_var = tk.StringVar(value="Notifications disabled")

        self._build_styles()
        self._build_ui()
        self.refresh_ports()
        self.root.after(250, self.auto_load_history)
        self.root.after(100, self.process_events)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    def _build_styles(self) -> None:
        style = ttk.Style()
        try:
            style.theme_use("vista")
        except tk.TclError:
            pass
        style.configure("TFrame", background=APP_BG)
        style.configure("Panel.TFrame", background=PANEL_BG)
        style.configure(
            "TLabel", background=APP_BG, foreground=TEXT, font=("Segoe UI", 10)
        )
        style.configure(
            "Panel.TLabel",
            background=PANEL_BG,
            foreground=TEXT,
            font=("Segoe UI", 10),
        )
        style.configure(
            "Heading.TLabel",
            background=APP_BG,
            foreground=TEXT,
            font=("Segoe UI", 18, "bold"),
        )
        style.configure("TButton", font=("Segoe UI", 10), padding=(12, 7))
        style.configure("Accent.TButton", font=("Segoe UI", 10, "bold"))
        style.configure("TCheckbutton", background=PANEL_BG, font=("Segoe UI", 10))

    def _build_ui(self) -> None:
        outer = ttk.Frame(self.container, padding=(18, 10))
        outer.pack(fill="both", expand=True)

        header = ttk.Frame(outer)
        header.pack(fill="x", pady=(0, 8))
        ttk.Label(header, text="WP810 Flow Monitor", style="Heading.TLabel").pack(
            side="left"
        )
        self.status_label = tk.Label(
            header,
            textvariable=self.status_var,
            bg="#e9ecef",
            fg=MUTED,
            font=("Segoe UI", 10, "bold"),
            padx=12,
            pady=5,
        )
        self.status_label.pack(side="right")
        self.notify_settings_button = ttk.Button(
            header, text="Notification Settings", command=self.open_notification_settings
        )
        self.notify_settings_button.pack(side="right", padx=(0, 12))
        self.notify_header_label = tk.Label(
            header,
            textvariable=self.notify_status_var,
            bg=APP_BG,
            fg=MUTED,
            font=("Segoe UI", 9),
            anchor="e",
        )
        self.notify_header_label.pack(side="right", padx=(0, 10))

        connection = ttk.Frame(outer, style="Panel.TFrame", padding=(14, 10))
        connection.pack(fill="x", pady=(0, 10))

        ttk.Label(connection, text="Serial Port", style="Panel.TLabel").grid(
            row=0, column=0, sticky="w"
        )
        self.port_combo = ttk.Combobox(
            connection, textvariable=self.port_var, width=10, state="normal"
        )
        self.port_combo.grid(row=1, column=0, padx=(0, 8), pady=(4, 0), sticky="ew")
        self.refresh_button = ttk.Button(connection, text="Refresh", command=self.refresh_ports)
        self.refresh_button.grid(row=1, column=1, padx=(0, 16), pady=(4, 0))

        fields = (
            ("Baud Rate", self.baud_var, 9),
            ("Device ID", self.slave_var, 7),
            ("Flow Register", self.register_var, 9),
            ("Scale", self.scale_var, 7),
            ("Interval (s)", self.interval_var, 7),
        )
        self.setting_widgets: list[tk.Widget] = [self.port_combo, self.refresh_button]
        for index, (label, variable, width) in enumerate(fields, start=2):
            ttk.Label(connection, text=label, style="Panel.TLabel").grid(
                row=0, column=index, sticky="w"
            )
            if label == "Flow Register":
                entry = ttk.Combobox(
                    connection,
                    textvariable=variable,
                    values=("0", "2"),
                    width=width,
                    state="normal",
                )
                entry.bind("<<ComboboxSelected>>", self.apply_register_profile)
                entry.bind("<Return>", self.apply_register_profile)
                entry.bind("<FocusOut>", self.apply_register_profile)
                self.register_combo = entry
            else:
                entry = ttk.Entry(connection, textvariable=variable, width=width)
            entry.grid(row=1, column=index, padx=(0, 12), pady=(4, 0), sticky="ew")
            self.setting_widgets.append(entry)

        self.connect_button = ttk.Button(
            connection, text="Connect", style="Accent.TButton", command=self.toggle_connection
        )
        self.connect_button.grid(row=1, column=7, padx=(8, 0), pady=(4, 0), sticky="ew")
        connection.columnconfigure(7, weight=1)

        value_panel = ttk.Frame(outer, style="Panel.TFrame", padding=(20, 8))
        value_panel.pack(fill="x", pady=(0, 10))

        value_left = ttk.Frame(value_panel, style="Panel.TFrame")
        value_left.pack(side="left", fill="both", expand=True)
        ttk.Label(value_left, text="Current Flow", style="Panel.TLabel").pack(anchor="w")
        value_row = ttk.Frame(value_left, style="Panel.TFrame")
        value_row.pack(anchor="w", pady=(2, 0))
        self.flow_label = tk.Label(
            value_row,
            textvariable=self.flow_var,
            bg=PANEL_BG,
            fg=ACCENT,
            font=("Segoe UI", 48, "bold"),
        )
        self.flow_label.pack(side="left")
        tk.Label(
            value_row,
            text=" L/min",
            bg=PANEL_BG,
            fg=MUTED,
            font=("Segoe UI", 18),
            pady=18,
        ).pack(side="left", anchor="s")
        ttk.Label(value_left, textvariable=self.detail_var, style="Panel.TLabel").pack(
            anchor="w", pady=(2, 0)
        )

        temperature_box = ttk.Frame(value_panel, style="Panel.TFrame", padding=(18, 0))
        temperature_box.pack(side="left", fill="y", padx=(10, 20))
        ttk.Label(temperature_box, text="Cooling Water Temperature", style="Panel.TLabel").pack(anchor="w")
        temperature_row = ttk.Frame(temperature_box, style="Panel.TFrame")
        temperature_row.pack(anchor="w", pady=(2, 0))
        self.temperature_label = tk.Label(
            temperature_row,
            textvariable=self.temperature_var,
            bg=PANEL_BG,
            fg=TEMPERATURE_COLOR,
            font=("Segoe UI", 48, "bold"),
        )
        self.temperature_label.pack(side="left")
        tk.Label(
            temperature_row,
            text=" °C",
            bg=PANEL_BG,
            fg=MUTED,
            font=("Segoe UI", 18),
            pady=18,
        ).pack(side="left", anchor="s")

        stats = ttk.Frame(value_panel, style="Panel.TFrame")
        stats.pack(side="right", padx=(20, 0))
        for column, (label, flow_variable, temperature_variable) in enumerate(
            (
                ("Minimum", self.min_var, self.temperature_min_var),
                ("Average", self.avg_var, self.temperature_avg_var),
                ("Maximum", self.max_var, self.temperature_max_var),
            )
        ):
            box = ttk.Frame(stats, style="Panel.TFrame", padding=(10, 4))
            box.grid(row=0, column=column)
            ttk.Label(box, text=label, style="Panel.TLabel").pack()
            for variable, unit, color in (
                (flow_variable, "L/min", TEXT),
                (temperature_variable, "°C", TEMPERATURE_COLOR),
            ):
                row = ttk.Frame(box, style="Panel.TFrame")
                row.pack(anchor="center", pady=(2, 0))
                tk.Label(
                    row,
                    textvariable=variable,
                    bg=PANEL_BG,
                    fg=color,
                    font=("Segoe UI", 15, "bold"),
                ).pack(side="left")
                ttk.Label(row, text=f" {unit}", style="Panel.TLabel").pack(
                    side="left", anchor="s"
                )

        chart_panel = ttk.Frame(outer, style="Panel.TFrame", padding=(12, 8))
        chart_panel.pack(fill="both", expand=True)
        chart_header = ttk.Frame(chart_panel, style="Panel.TFrame")
        chart_header.pack(fill="x")
        ttk.Label(chart_header, text="Trend History", style="Panel.TLabel").pack(
            side="left"
        )
        self.chart_mode_label = tk.Label(
            chart_header,
            textvariable=self.chart_mode_var,
            bg=PANEL_BG,
            fg=TEMPERATURE_COLOR,
            font=("Segoe UI", 9, "bold"),
            padx=8,
        )
        self.chart_mode_label.pack(side="left")
        ttk.Button(
            chart_header,
            text="Apply",
            command=self.apply_view_duration,
        ).pack(side="right", padx=(6, 0))
        self.view_duration_combo = ttk.Combobox(
            chart_header,
            textvariable=self.view_duration_var,
            values=TREND_PRESETS,
            width=9,
            state="normal",
        )
        self.view_duration_combo.pack(side="right")
        self.view_duration_combo.bind(
            "<<ComboboxSelected>>", self.apply_view_duration
        )
        self.view_duration_combo.bind("<Return>", self.apply_view_duration)
        ttk.Label(chart_header, text="View range:", style="Panel.TLabel").pack(
            side="right", padx=(0, 6)
        )
        self.save_plot_button = ttk.Button(
            chart_header,
            text="Save Plot PNG",
            command=self.save_plot_png,
        )
        self.save_plot_button.pack(side="right", padx=(0, 12))
        self.history_button = ttk.Button(
            chart_header,
            text="Load History",
            command=self.open_history_loader,
        )
        self.history_button.pack(side="right", padx=(0, 8))
        self.live_display_button = ttk.Button(
            chart_header,
            text="Live Display",
            command=self.show_live_display,
        )
        self.live_display_button.pack(side="right", padx=(0, 8))
        self.canvas = tk.Canvas(
            chart_panel,
            bg=PANEL_BG,
            highlightthickness=0,
            height=180,
        )
        self.canvas.pack(fill="both", expand=True, pady=(4, 0))
        self.canvas.bind("<Configure>", lambda _event: self.draw_chart())

        logging_panel = ttk.Frame(outer, style="Panel.TFrame", padding=(12, 8))
        # Packed ahead of the expanding chart: on a short screen the chart
        # shrinks instead of the CSV bar being clipped off the window.
        logging_panel.pack(side="bottom", fill="x", pady=(10, 0), before=chart_panel)
        self.csv_check = ttk.Checkbutton(
            logging_panel,
            text="Save CSV every minute (rolling 30-day history)",
            variable=self.csv_enabled_var,
        )
        self.csv_check.pack(side="left")
        self.csv_entry = ttk.Entry(logging_panel, textvariable=self.csv_path_var)
        self.csv_entry.pack(side="left", fill="x", expand=True, padx=10)
        self.csv_button = ttk.Button(logging_panel, text="Choose File", command=self.choose_csv)
        self.csv_button.pack(side="right")
        self.setting_widgets.extend(
            [self.csv_check, self.csv_entry, self.csv_button]
        )

    def apply_view_duration(self, _event: object | None = None) -> None:
        requested = self.view_duration_var.get().strip()
        if requested.casefold() == "all csv":
            # "All CSV" is a file-history command, not a duration applied to
            # the currently active plot buffer.  In particular, the live
            # buffer is intentionally capped at 24 hours, so using it here
            # silently truncated longer CSV files.  Reload the selected file
            # to include rows written since the previous history load, then
            # switch only the chart to the full historical data set.
            csv_text = self.csv_path_var.get().strip()
            if csv_text:
                csv_path = Path(csv_text).expanduser()
                if csv_path.is_file() and self.load_history_path(
                    csv_path,
                    show_errors=True,
                    show_all=True,
                    announce=False,
                ):
                    return
            if not self.history:
                messagebox.showwarning(
                    "No History Data",
                    "Load a history CSV before selecting All CSV.",
                )
                self.view_duration_var.set(
                    format_duration(self.timed_view_window_seconds)
                )
                return
            self.set_chart_mode("history")
            self.history_all_mode = True
            self.view_window_seconds = max(
                self.history[-1][0] - self.history[0][0], TREND_MIN_SECONDS
            )
            self.view_duration_var.set("All CSV")
            self.draw_chart()
            return
        try:
            seconds = parse_duration_seconds(requested)
        except ValueError as exc:
            messagebox.showwarning("Invalid View Range", str(exc))
            self.view_duration_var.set(
                "All CSV"
                if self.history_all_mode
                else format_duration(self.timed_view_window_seconds)
            )
            return
        self.history_all_mode = False
        self.view_window_seconds = seconds
        self.timed_view_window_seconds = seconds
        self.view_duration_var.set(format_duration(seconds))
        self.draw_chart()

    def active_chart_records(self) -> deque[tuple[float, float, float]]:
        """Return only the data source currently assigned to the plot."""
        return self.live_history if self.chart_mode == "live" else self.history

    def set_chart_mode(self, mode: str) -> None:
        """Switch the trend data source without changing acquisition state."""
        self.chart_mode = mode
        if mode == "live":
            self.chart_mode_var.set("Live View")
            self.chart_mode_label.configure(fg=ACCENT)
        else:
            self.chart_mode_var.set("History View")
            self.chart_mode_label.configure(fg=TEMPERATURE_COLOR)

    def _set_history_summary(
        self, records: list[tuple[float, float, float]], source_path: Path
    ) -> None:
        flows = [flow for _stamp, flow, _temperature in records]
        temperatures = [temperature for _stamp, _flow, temperature in records]
        last_stamp, last_flow, last_temperature = records[-1]
        self.session_values = flows
        self.session_temperature_values = temperatures
        self.flow_var.set(f"{last_flow:.1f}")
        self.temperature_var.set(f"{last_temperature:.1f}")
        self.min_var.set(f"{min(flows):.1f}")
        self.max_var.set(f"{max(flows):.1f}")
        self.avg_var.set(f"{sum(flows) / len(flows):.1f}")
        self.temperature_min_var.set(f"{min(temperatures):.1f}")
        self.temperature_max_var.set(f"{max(temperatures):.1f}")
        self.temperature_avg_var.set(
            f"{sum(temperatures) / len(temperatures):.1f}"
        )
        first_text = datetime.fromtimestamp(records[0][0]).astimezone().strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        last_text = datetime.fromtimestamp(last_stamp).astimezone().strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        self.detail_var.set(
            f"Loaded {len(records)} rows · {first_text} to {last_text} · "
            f"{source_path.name}"
        )

    def _install_history_records(
        self,
        records: list[tuple[float, float, float]],
        source_path: Path,
        *,
        skipped: int,
        show_all: bool,
        announce: bool,
    ) -> None:
        self.history.clear()
        self.history.extend(records)
        self.set_chart_mode("history")
        # While connected, historical review changes the chart only.  The
        # current-value panel and session statistics remain live.
        if not self.connected:
            self._set_history_summary(records, source_path)
        if show_all:
            self.history_all_mode = True
            self.view_window_seconds = max(
                records[-1][0] - records[0][0], TREND_MIN_SECONDS
            )
            self.view_duration_var.set("All CSV")
        else:
            self.history_all_mode = False
            self.view_window_seconds = self.timed_view_window_seconds
            self.view_duration_var.set(format_duration(self.view_window_seconds))
        if skipped and not self.connected:
            self.detail_var.set(
                self.detail_var.get() + f" · Skipped {skipped} invalid rows"
            )
        if announce and not self.connected:
            self.set_status("History Loaded", TEMPERATURE_COLOR)
        self.draw_chart()

    def load_history_path(
        self,
        path: Path,
        *,
        show_errors: bool,
        show_all: bool,
        announce: bool,
    ) -> bool:
        try:
            records, skipped = load_csv_history(path)
        except (OSError, csv.Error, ValueError) as exc:
            if show_errors:
                messagebox.showerror("History CSV Error", str(exc))
            return False

        self._install_history_records(
            records,
            path,
            skipped=skipped,
            show_all=show_all,
            announce=announce,
        )
        return True

    def open_history_loader(self) -> None:
        if self.history_window is not None and self.history_window.winfo_exists():
            self.history_window.deiconify()
            self.history_window.lift()
            self.history_window.focus_force()
            return

        text = self.csv_path_var.get().strip()
        if not text:
            messagebox.showwarning("History CSV", "Choose a CSV file first.")
            return
        path = Path(text).expanduser()
        try:
            records, skipped = load_csv_history(path)
        except (OSError, csv.Error, ValueError) as exc:
            messagebox.showerror("History CSV Error", str(exc))
            return

        window = tk.Toplevel(self.root)
        self.history_window = window
        window.title("Load History Range")
        window.geometry("680x245")
        window.minsize(600, 225)
        window.configure(bg=APP_BG)
        window.transient(self.root)

        start_var = tk.StringVar()
        end_var = tk.StringVar()
        available_start = datetime.fromtimestamp(records[0][0]).astimezone()
        available_end = datetime.fromtimestamp(records[-1][0]).astimezone()

        def fill_complete_range() -> None:
            start_var.set(available_start.strftime("%Y-%m-%d %H:%M"))
            end_var.set(available_end.strftime("%Y-%m-%d %H:%M"))

        def close_window() -> None:
            self.history_window = None
            window.destroy()

        def load_selected_range() -> None:
            try:
                start_epoch = parse_history_range_text(start_var.get())
                end_epoch = parse_history_range_text(
                    end_var.get(), inclusive_end=True
                )
                selected = filter_history_range(records, start_epoch, end_epoch)
            except ValueError as exc:
                messagebox.showwarning("Invalid History Range", str(exc), parent=window)
                return
            self._install_history_records(
                selected,
                path,
                skipped=skipped,
                show_all=True,
                announce=True,
            )
            close_window()

        # Put the action bar at the bottom first so it remains visible on the
        # instrument computer's short, high-DPI display.
        buttons = ttk.Frame(window, padding=(12, 6))
        buttons.pack(side="bottom", fill="x")
        ttk.Button(buttons, text="Full Range", command=fill_complete_range).pack(
            side="left"
        )
        ttk.Button(buttons, text="Close", command=close_window).pack(side="right")
        ttk.Button(
            buttons,
            text="Load Selected",
            style="Accent.TButton",
            command=load_selected_range,
        ).pack(side="right", padx=(0, 8))

        body = ttk.Frame(window, padding=(14, 10))
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="History CSV").grid(row=0, column=0, sticky="w")
        path_entry = ttk.Entry(body)
        path_entry.grid(row=0, column=1, columnspan=3, sticky="ew", padx=(10, 0))
        path_entry.insert(0, str(path))
        path_entry.configure(state="readonly")
        ttk.Label(body, text="Available").grid(
            row=1, column=0, sticky="w", pady=(10, 0)
        )
        ttk.Label(
            body,
            text=(
                f"{available_start:%Y-%m-%d %H:%M:%S}  to  "
                f"{available_end:%Y-%m-%d %H:%M:%S}  "
                f"({len(records)} rows)"
            ),
        ).grid(row=1, column=1, columnspan=3, sticky="w", padx=(10, 0), pady=(10, 0))
        ttk.Label(body, text="Start").grid(row=2, column=0, sticky="w", pady=(12, 0))
        ttk.Entry(body, textvariable=start_var, width=20).grid(
            row=2, column=1, sticky="w", padx=(10, 20), pady=(12, 0)
        )
        ttk.Label(body, text="End").grid(row=2, column=2, sticky="w", pady=(12, 0))
        ttk.Entry(body, textvariable=end_var, width=20).grid(
            row=2, column=3, sticky="w", padx=(10, 0), pady=(12, 0)
        )
        ttk.Label(
            body,
            text=(
                "Format: YYYY-MM-DD HH:MM · End minute included · "
                "Live acquisition and CSV logging continue."
            ),
            foreground=MUTED,
        ).grid(row=3, column=0, columnspan=4, sticky="w", pady=(10, 0))
        body.columnconfigure(1, weight=1)
        body.columnconfigure(3, weight=1)
        fill_complete_range()
        window.protocol("WM_DELETE_WINDOW", close_window)
        window.bind("<Return>", lambda _event: load_selected_range())

    def show_live_display(self) -> None:
        if not self.live_history:
            messagebox.showinfo(
                "Live Display",
                "No live samples are available yet. Connect and wait for the first reading.",
            )
            return
        self.set_chart_mode("live")
        self.history_all_mode = False
        self.view_window_seconds = self.timed_view_window_seconds
        self.view_duration_var.set(format_duration(self.view_window_seconds))
        self.draw_chart()

    def save_plot_png(self) -> None:
        if not self.active_chart_records():
            messagebox.showwarning(
                "No Plot Data", "Load history data or connect before saving the plot."
            )
            return
        csv_text = self.csv_path_var.get().strip()
        initial_directory = application_directory()
        if csv_text:
            candidate = Path(csv_text).expanduser().parent
            if candidate.is_dir():
                initial_directory = candidate
        filename = filedialog.asksaveasfilename(
            title="Save Current Trend Plot",
            defaultextension=".png",
            filetypes=(("PNG Image", "*.png"), ("All Files", "*.*")),
            initialdir=str(initial_directory),
            initialfile=datetime.now().strftime("WP810_trend_%Y%m%d_%H%M.png"),
        )
        if not filename:
            return
        destination = Path(filename)
        try:
            self.draw_chart()
            self.root.update_idletasks()
            capture_windows_widget_png(self.canvas, destination)
        except (OSError, RuntimeError, ValueError, tk.TclError) as exc:
            messagebox.showerror("Save Plot Error", str(exc))
            return
        self.set_status("Plot Saved", ACCENT)
        self.detail_var.set(f"Saved current trend plot · {destination}")

    def auto_load_history(self) -> None:
        text = self.csv_path_var.get().strip()
        if not text:
            return
        path = Path(text).expanduser()
        if path.is_file():
            self.load_history_path(
                path,
                show_errors=False,
                show_all=True,
                announce=True,
            )

    def refresh_ports(self) -> None:
        try:
            from serial.tools import list_ports

            ports = [item.device for item in list_ports.comports()]
        except Exception as exc:  # display driver/import failures in the UI
            messagebox.showerror("Serial Port Error", str(exc))
            return
        # Auto first: it finds the WP810 whatever COM number Windows gave it.
        self.port_combo["values"] = [AUTO_PORT, *ports]
        if self.port_var.get().strip() not in (AUTO_PORT, *ports):
            self.port_var.set(AUTO_PORT)

    def choose_csv(self) -> None:
        filename = filedialog.asksaveasfilename(
            title="Save Flow and Temperature History",
            defaultextension=".csv",
            filetypes=(("CSV Files", "*.csv"), ("All Files", "*.*")),
            initialfile="WP810_history.csv",
        )
        if filename:
            self.csv_path_var.set(filename)

    def open_notification_settings(self) -> None:
        if self.notify_window is not None and self.notify_window.winfo_exists():
            self.notify_window.deiconify()
            self.notify_window.lift()
            self.notify_window.focus_force()
            return

        window = tk.Toplevel(self.root)
        self.notify_window = window
        window.title("Notification Settings")
        window.geometry("700x350")
        window.minsize(600, 320)
        window.configure(bg=APP_BG)
        window.transient(self.root)

        def close_window() -> None:
            self.notify_window = None
            window.destroy()

        # Pack the button bar first at the bottom so it remains visible even
        # on the instrument computer's short, high-DPI screen.
        buttons = ttk.Frame(window, padding=(10, 6))
        buttons.pack(side="bottom", fill="x")
        ttk.Button(buttons, text="Test Notification", command=self.test_notification).pack(
            side="left"
        )
        ttk.Button(
            buttons,
            text="Apply Settings",
            style="Accent.TButton",
            command=self.apply_alert_settings,
        ).pack(side="right")
        ttk.Button(buttons, text="Close", command=close_window).pack(
            side="right", padx=(0, 8)
        )

        body = ttk.Frame(window, padding=(12, 8))
        body.pack(fill="both", expand=True)
        ttk.Label(
            body,
            text="ServerChan dual-key notifications (lab keys prefilled; edits apply to this session only)",
        ).pack(anchor="w", pady=(0, 5))

        enable = ttk.Checkbutton(
            body, text="Enable flow/temperature limit notifications", variable=self.notify_enabled_var
        )
        enable.pack(anchor="w", pady=(0, 5))

        keys_panel = ttk.Frame(body, style="Panel.TFrame", padding=5)
        keys_panel.pack(fill="x", pady=(0, 6))
        key_entries: list[ttk.Entry] = []
        for row, (label, variable) in enumerate(
            (("ServerChan SendKey 1", self.sendkey1_var), ("ServerChan SendKey 2", self.sendkey2_var))
        ):
            ttk.Label(keys_panel, text=label, style="Panel.TLabel", width=19).grid(
                row=row, column=0, sticky="w", pady=1
            )
            entry = ttk.Entry(keys_panel, textvariable=variable, show="●")
            entry.grid(row=row, column=1, sticky="ew", padx=(6, 6), pady=1)
            key_entries.append(entry)
        keys_panel.columnconfigure(1, weight=1)
        show_key_var = tk.BooleanVar(value=False)

        def toggle_key_visibility() -> None:
            for entry in key_entries:
                entry.configure(show="" if show_key_var.get() else "●")

        ttk.Checkbutton(
            keys_panel,
            text="Show Keys",
            variable=show_key_var,
            command=toggle_key_visibility,
        ).grid(row=0, column=2, rowspan=2, sticky="w")

        limits = ttk.LabelFrame(
            body,
            text="Alarm conditions: low flow or high temperature (blank disables a limit)",
            padding=6,
        )
        limits.pack(fill="x", pady=(0, 5))
        limit_fields = (
            ("Flow lower limit", self.flow_low_var, "L/min"),
            ("Temperature upper limit", self.temperature_high_var, "°C"),
            ("Repeat active alarm", self.reminder_minutes_var, "min"),
        )
        for index, (label, variable, unit) in enumerate(limit_fields):
            row, column = divmod(index, 2)
            field = ttk.Frame(limits)
            field.grid(row=row, column=column, padx=(0, 20), pady=2, sticky="w")
            ttk.Label(field, text=label, width=15).pack(side="left")
            ttk.Entry(field, textvariable=variable, width=9).pack(side="left")
            ttk.Label(field, text=unit).pack(side="left", padx=(4, 0))
        limits.columnconfigure(0, weight=1)
        limits.columnconfigure(1, weight=1)

        ttk.Label(body, textvariable=self.notify_status_var).pack(anchor="w", pady=(2, 0))

        window.protocol("WM_DELETE_WINDOW", close_window)
        key_entries[0].focus_set()

    def apply_alert_settings(self) -> None:
        try:
            config = self.collect_alert_config()
        except ValueError as exc:
            messagebox.showwarning("Notification Settings Error", str(exc), parent=self.notify_window)
            return
        self.alert_config = config
        self.alarm_signature = ()
        self.last_alarm_notice = 0.0
        if config.get("enabled"):
            count = len(config.get("sendkeys", []))
            self.notify_status_var.set(
                f"Notification monitoring enabled ({count} recipients)"
            )
        else:
            self.notify_status_var.set("Notifications disabled")
        messagebox.showinfo(
            "Settings Applied", self.notify_status_var.get(), parent=self.notify_window
        )

    @staticmethod
    def optional_number(text: str, label: str) -> float | None:
        value = text.strip()
        if not value:
            return None
        try:
            return float(value)
        except ValueError as exc:
            raise ValueError(f"{label} must be a number or blank") from exc

    def collect_alert_config(self) -> dict[str, object]:
        enabled = bool(self.notify_enabled_var.get())
        if not enabled:
            return {"enabled": False}
        sendkeys = self.collect_sendkeys()
        flow_low = self.optional_number(self.flow_low_var.get(), "Flow lower limit")
        temperature_high = self.optional_number(
            self.temperature_high_var.get(), "Temperature upper limit"
        )
        if flow_low is None and temperature_high is None:
            raise ValueError(
                "Set a flow lower limit or temperature upper limit before enabling notifications"
            )
        try:
            reminder_minutes = float(self.reminder_minutes_var.get())
        except ValueError as exc:
            raise ValueError("Repeat interval must be a number") from exc
        if reminder_minutes < 1:
            raise ValueError("Repeat interval cannot be shorter than 1 minute")
        return {
            "enabled": True,
            "sendkeys": sendkeys,
            "flow_low": flow_low,
            "temperature_high": temperature_high,
            "reminder_seconds": reminder_minutes * 60.0,
        }

    def collect_sendkeys(self) -> list[str]:
        entered = [self.sendkey1_var.get().strip(), self.sendkey2_var.get().strip()]
        sendkeys: list[str] = []
        for index, sendkey in enumerate(entered, start=1):
            if not sendkey:
                continue
            try:
                serverchan_url(sendkey)
            except ValueError as exc:
                raise ValueError(f"SendKey {index}：{exc}") from exc
            if sendkey not in sendkeys:
                sendkeys.append(sendkey)
        if not sendkeys:
            raise ValueError("Enter at least one ServerChan SendKey")
        return sendkeys

    def queue_notification(
        self,
        title: str,
        description: str,
        sendkeys: list[str] | None = None,
    ) -> None:
        if sendkeys is None:
            try:
                sendkeys = self.collect_sendkeys()
            except ValueError as exc:
                self.notify_status_var.set(str(exc))
                return
        else:
            sendkeys = list(sendkeys)
        self.notify_status_var.set(f"Sending to {len(sendkeys)} recipients...")

        def sender() -> None:
            success = 0
            failures: list[str] = []
            for index, sendkey in enumerate(sendkeys, start=1):
                try:
                    post_serverchan(sendkey, title, description)
                    success += 1
                except Exception as exc:
                    # post_serverchan deliberately keeps secret keys out of errors.
                    failures.append(f"Recipient {index}: {exc}")
            self.events.put(
                ("notify_result", (success, len(sendkeys), tuple(failures)))
            )

        threading.Thread(target=sender, daemon=True).start()

    def test_notification(self) -> None:
        timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
        description = (
            "WP810 notification test succeeded.\n\n"
            f"Current flow: {self.flow_var.get()} L/min\n\n"
            f"Current temperature: {self.temperature_var.get()} °C\n\n"
            f"Time: {timestamp}"
        )
        self.queue_notification("WP810 Monitor Test", description)

    def evaluate_alerts(self, flow: float, temperature: float, timestamp: str) -> None:
        config = self.alert_config
        if not config.get("enabled"):
            return
        reasons: list[str] = []
        alarm_codes: list[str] = []
        flow_low = config.get("flow_low")
        temperature_high = config.get("temperature_high")
        if flow_low is not None and flow < float(flow_low):
            alarm_codes.append("flow_low")
            reasons.append(
                f"Low flow: {flow:.2f} L/min < limit {float(flow_low):g} L/min"
            )
        if temperature_high is not None and temperature > float(temperature_high):
            alarm_codes.append("temperature_high")
            reasons.append(
                f"High temperature: {temperature:.2f} °C > limit {float(temperature_high):g} °C"
            )

        signature = tuple(alarm_codes)
        now = time.monotonic()
        if signature:
            is_new_alarm = not self.alarm_signature or signature != self.alarm_signature
            repeat_due = (
                self.last_alarm_notice == 0.0
                or now - self.last_alarm_notice >= float(config["reminder_seconds"])
            )
            self.notify_status_var.set("Alarm: " + "; ".join(reasons))
            if is_new_alarm or repeat_due:
                title = "WP810 Limit Alarm" if is_new_alarm else "WP810 Active Alarm"
                description = (
                    "Alarm reason:\n\n"
                    + "\n\n".join(f"- {reason}" for reason in reasons)
                    + f"\n\nCurrent flow: {flow:.2f} L/min"
                    + f"\n\nCurrent temperature: {temperature:.2f} °C"
                    + f"\n\nTime: {timestamp}"
                )
                self.queue_notification(
                    title, description, list(config.get("sendkeys", []))
                )
                self.last_alarm_notice = now
            self.alarm_signature = signature
        else:
            if self.alarm_signature:
                description = (
                    "Flow is no longer below its limit and temperature is no longer above its limit."
                    f"\n\nCurrent flow: {flow:.2f} L/min"
                    f"\n\nCurrent temperature: {temperature:.2f} °C"
                    f"\n\nTime: {timestamp}"
                )
                self.queue_notification(
                    "WP810 Parameters Back to Normal",
                    description,
                    list(config.get("sendkeys", [])),
                )
            self.alarm_signature = ()
            self.notify_status_var.set("Notification monitoring normal")

    def apply_register_profile(self, _event: object | None = None) -> None:
        """Apply the confirmed scale for the selected flow register."""
        profiles = {
            "0": ("0.1", "Register 0: display resolution 0.1 L/min"),
            "2": ("0.01", "Register 2: higher resolution 0.01 L/min"),
        }
        register = self.register_var.get().strip()
        profile = profiles.get(register)
        if profile is not None:
            scale, description = profile
            self.scale_var.set(scale)
            if not self.connected:
                self.detail_var.set(description)

    def toggle_connection(self) -> None:
        if self.connected:
            self.disconnect()
        else:
            self.connect()

    def connect(self) -> None:
        try:
            alert_config = self.collect_alert_config()
            config = {
                "port": self.port_var.get().strip(),
                "baud": int(self.baud_var.get()),
                "slave": int(self.slave_var.get()),
                "register": int(self.register_var.get()),
                "scale": float(self.scale_var.get()),
                # Probe result: register 1 returned 167 while the water was
                # near room temperature, consistent with 16.7 degrees C.
                "temperature_register": 1,
                "temperature_scale": 0.1,
                "interval": float(self.interval_var.get()),
                "csv_enabled": bool(self.csv_enabled_var.get()),
                "csv_path": self.csv_path_var.get().strip(),
            }
            if not config["port"]:
                raise ValueError("Select a serial port, or Auto")
            config["auto"] = str(config["port"]).casefold() == AUTO_PORT.casefold()
            if not 1 <= config["slave"] <= 247:
                raise ValueError("Device ID must be between 1 and 247")
            if not 0 <= config["register"] <= 65535:
                raise ValueError("Register address must be between 0 and 65535")
            if config["interval"] < 0.2:
                raise ValueError("Read interval cannot be shorter than 0.2 seconds")
            if config["csv_enabled"] and not config["csv_path"]:
                raise ValueError("Choose a CSV file")
        except ValueError as exc:
            messagebox.showwarning("Settings Error", str(exc))
            return

        self.stop_event.clear()
        self.live_history.clear()
        self.session_values.clear()
        self.session_temperature_values.clear()
        self.set_chart_mode("live")
        self.history_all_mode = False
        self.view_window_seconds = self.timed_view_window_seconds
        self.view_duration_var.set(format_duration(self.view_window_seconds))
        csv_text = str(config["csv_path"]).strip()
        if csv_text:
            csv_history_path = Path(csv_text).expanduser()
            if csv_history_path.is_file():
                try:
                    records, _skipped = load_csv_history(csv_history_path)
                    newest = records[-1][0]
                    cutoff = newest - TREND_HISTORY_SECONDS
                    self.live_history.extend(
                        item for item in records if item[0] >= cutoff
                    )
                except (OSError, csv.Error, ValueError):
                    # A missing/malformed prior file must not prevent live
                    # acquisition; the worker will retry CSV output normally.
                    pass
        self.alert_config = alert_config
        self.alarm_signature = ()
        self.last_alarm_notice = 0.0
        self.csv_warning_text = ""
        if alert_config.get("enabled"):
            count = len(alert_config.get("sendkeys", []))
            self.notify_status_var.set(
                f"Notification monitoring started ({count} recipients)"
            )
        else:
            self.notify_status_var.set("Notifications disabled")
        self.draw_chart()
        self.set_controls_enabled(False)
        self.connect_button.configure(text="Disconnect")
        self.set_status("Connecting", WARNING)
        self.detail_var.set(
            "Searching the serial ports for the WP810..."
            if config["auto"] else f"Opening {config['port']}..."
        )
        self.lost_port = ""
        self.connected = True
        self.worker = threading.Thread(
            target=self.read_worker, args=(config,), daemon=True
        )
        self.worker.start()

    def disconnect(self) -> None:
        self.stop_event.set()
        self.connected = False
        self.connect_button.configure(text="Connect")
        self.set_controls_enabled(True)
        self.set_status("Disconnected", MUTED)
        self.detail_var.set("Serial port released")
        if self.alert_config.get("enabled"):
            self.notify_status_var.set("Notification monitoring stopped")

    def set_controls_enabled(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        for widget in self.setting_widgets:
            try:
                widget.configure(state=state)
            except tk.TclError:
                pass

    def set_status(self, text: str, color: str) -> None:
        self.status_var.set(text)
        self.status_label.configure(fg=color)

    def read_worker(self, config: dict[str, object]) -> None:
        csv_handle = None
        writer = None
        csv_output: Path | None = None
        last_csv_write: float | None = None
        last_csv_prune = time.monotonic()
        last_csv_retry = 0.0

        def open_csv_append() -> None:
            nonlocal csv_handle, writer
            assert csv_output is not None
            new_file = not csv_output.exists() or csv_output.stat().st_size == 0
            csv_handle = csv_output.open("a", newline="", encoding="utf-8-sig")
            writer = csv.writer(csv_handle)
            if new_file:
                writer.writerow(CSV_FIELDS)
                csv_handle.flush()

        def close_csv() -> None:
            nonlocal csv_handle, writer
            if csv_handle is not None:
                csv_handle.close()
            csv_handle = None
            writer = None

        try:
            if config["csv_enabled"]:
                csv_output = Path(str(config["csv_path"]))
                try:
                    removed = prune_csv_history(csv_output)
                    open_csv_append()
                    if removed:
                        self.events.put(
                            ("csv_info", f"Removed {removed} CSV rows older than 30 days")
                        )
                except (OSError, csv.Error) as exc:
                    close_csv()
                    self.events.put(("csv_warning", f"CSV is temporarily unavailable: {exc}"))

            auto = bool(config.get("auto"))
            port = str(config["port"])
            while not self.stop_event.is_set():
                if auto:
                    found_port = search_for_wp810(
                        config,
                        "" if port == AUTO_PORT else port,
                        self.stop_event,
                        lambda ports: self.events.put(("searching", ports)),
                    )
                    if found_port is None:
                        break  # Disconnected while searching.
                    port = found_port
                try:
                    with RTUMaster(port, int(config["baud"])) as master:
                        self.events.put(("connected", dict(config, port=port)))
                        failures = 0
                        while not self.stop_event.is_set():
                            timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
                            try:
                                raw_flow, raw_temperature = read_flow_temperature(master, config)
                                flow = float(raw_flow) * float(config["scale"])
                                temperature = float(raw_temperature) * float(
                                    config["temperature_scale"]
                                )
                                sample_time = time.monotonic()

                                if (
                                    csv_output is not None
                                    and sample_time - last_csv_prune
                                    >= CSV_PRUNE_INTERVAL_SECONDS
                                ):
                                    close_csv()
                                    try:
                                        removed = prune_csv_history(csv_output)
                                        open_csv_append()
                                        if removed:
                                            self.events.put(
                                                (
                                                    "csv_info",
                                                    f"Removed {removed} CSV rows older than 30 days",
                                                )
                                            )
                                    except (OSError, csv.Error) as exc:
                                        close_csv()
                                        self.events.put(
                                            ("csv_warning", f"CSV rolling cleanup failed temporarily: {exc}")
                                        )
                                    last_csv_prune = sample_time
                                    last_csv_retry = sample_time

                                if (
                                    csv_output is not None
                                    and writer is None
                                    and sample_time - last_csv_retry
                                    >= CSV_WRITE_INTERVAL_SECONDS
                                ):
                                    try:
                                        open_csv_append()
                                    except (OSError, csv.Error) as exc:
                                        close_csv()
                                        self.events.put(
                                            ("csv_warning", f"CSV is still unavailable: {exc}")
                                        )
                                    last_csv_retry = sample_time

                                csv_write_due = (
                                    last_csv_write is None
                                    or sample_time - last_csv_write
                                    >= CSV_WRITE_INTERVAL_SECONDS
                                )
                                if writer is not None and csv_write_due:
                                    try:
                                        writer.writerow(
                                            [
                                                timestamp,
                                                f"{flow:.9g}",
                                                f"{temperature:.9g}",
                                                f"0x{raw_flow:04X}",
                                                f"0x{raw_temperature:04X}",
                                            ]
                                        )
                                        assert csv_handle is not None
                                        csv_handle.flush()
                                        last_csv_write = sample_time
                                        self.events.put(("csv_ok", None))
                                    except (OSError, csv.Error) as exc:
                                        close_csv()
                                        last_csv_retry = sample_time
                                        self.events.put(
                                            ("csv_warning", f"CSV write failed; automatic retry scheduled: {exc}")
                                        )
                                self.events.put(
                                    (
                                        "reading",
                                        (
                                            sample_time,
                                            timestamp,
                                            flow,
                                            temperature,
                                            raw_flow,
                                            raw_temperature,
                                        ),
                                    )
                                )
                                failures = 0
                            except ModbusError as exc:
                                failures += 1
                                self.events.put(("read_error", (failures, str(exc))))
                                if failures >= 5:
                                    raise ModbusError(
                                        "Five consecutive reads failed; connection stopped"
                                    ) from exc
                            self.stop_event.wait(float(config["interval"]))
                except (ModbusError, OSError) as exc:
                    # An unplugged or renumbered adapter raises SerialException
                    # (an OSError).  A fixed port stops as before; Auto searches
                    # every serial port again and carries on where it answers.
                    if not auto or self.stop_event.is_set():
                        raise
                    self.events.put(("lost", (port, str(exc))))
        except Exception as exc:
            if not self.stop_event.is_set():
                self.events.put(("fatal", str(exc)))
        finally:
            close_csv()
            self.events.put(("worker_stopped", None))

    def process_events(self) -> None:
        try:
            while True:
                event, payload = self.events.get_nowait()
                if event == "connected":
                    config = payload  # type: ignore[assignment]
                    self.set_status("Connected", ACCENT)
                    found = " (found automatically)" if config.get("auto") else ""
                    again = (
                        f" · reconnected; was {self.lost_port}"
                        if self.__dict__.get("lost_port") else ""
                    )
                    self.lost_port = ""
                    self.detail_var.set(
                        f"{config['port']}{found} · {config['baud']} 8N1 · "
                        f"ID {config['slave']} · FC03 · Flow register {config['register']}{again}"
                    )
                elif event == "searching":
                    ports = ", ".join(payload) or (  # type: ignore[arg-type]
                        "no WP810 adapter (Prolific PL2303GR, USB VID_067B PID_23A3) plugged in"
                    )
                    if self.__dict__.get("lost_port"):
                        self.set_status("Communication Error", ERROR)
                        self.detail_var.set(
                            f"WP810 lost on {self.lost_port} at {self.lost_at}; "
                            f"searching {ports} (every {AUTO_SEARCH_RETRY_SECONDS:g} s)..."
                        )
                    else:
                        self.set_status("Searching", WARNING)
                        self.detail_var.set(f"Searching for the WP810 on {ports}...")
                elif event == "lost":
                    port, error_text = payload  # type: ignore[misc]
                    self.lost_port = str(port)
                    self.lost_at = datetime.now().strftime("%H:%M:%S")
                    self.flow_label.configure(fg=ERROR)
                    self.set_status("Communication Error", ERROR)
                    self.detail_var.set(
                        f"WP810 stopped answering on {port} ({error_text}); searching all serial ports..."
                    )
                elif event == "reading":
                    (
                        monotonic_time,
                        timestamp,
                        flow,
                        temperature,
                        raw_flow,
                        raw_temperature,
                    ) = payload  # type: ignore[misc]
                    try:
                        wall_time = parse_history_timestamp(str(timestamp)).timestamp()
                    except (ValueError, OverflowError):
                        wall_time = time.time()
                    self.live_history.append(
                        (wall_time, float(flow), float(temperature))
                    )
                    history_cutoff = wall_time - TREND_HISTORY_SECONDS
                    while (
                        self.live_history
                        and self.live_history[0][0] < history_cutoff
                    ):
                        self.live_history.popleft()
                    self.session_values.append(float(flow))
                    self.session_temperature_values.append(float(temperature))
                    self.flow_var.set(f"{float(flow):.1f}")
                    self.temperature_var.set(f"{float(temperature):.1f}")
                    self.flow_label.configure(fg=ACCENT)
                    clock = str(timestamp).split("T", 1)[-1].split("+", 1)[0]
                    self.detail_var.set(
                        f"Last update {clock} · Flow 0x{int(raw_flow):04X} · "
                        f"Temperature 0x{int(raw_temperature):04X}"
                    )
                    self.min_var.set(f"{min(self.session_values):.1f}")
                    self.max_var.set(f"{max(self.session_values):.1f}")
                    self.avg_var.set(
                        f"{sum(self.session_values) / len(self.session_values):.1f}"
                    )
                    self.temperature_min_var.set(
                        f"{min(self.session_temperature_values):.1f}"
                    )
                    self.temperature_max_var.set(
                        f"{max(self.session_temperature_values):.1f}"
                    )
                    self.temperature_avg_var.set(
                        f"{sum(self.session_temperature_values) / len(self.session_temperature_values):.1f}"
                    )
                    if self.csv_warning_text:
                        self.set_status("CSV Error", WARNING)
                        self.detail_var.set(
                            self.detail_var.get() + " · CSV retrying in background"
                        )
                    else:
                        self.set_status("Normal", ACCENT)
                    self.evaluate_alerts(
                        float(flow), float(temperature), str(timestamp)
                    )
                    if self.chart_mode == "live":
                        self.draw_chart()
                elif event == "read_error":
                    failures, error_text = payload  # type: ignore[misc]
                    self.set_status("Read Retry", WARNING)
                    self.detail_var.set(f"Read failure {failures}: {error_text}")
                elif event == "csv_warning":
                    self.csv_warning_text = str(payload)
                    self.set_status("CSV Error", WARNING)
                    self.detail_var.set(str(payload))
                elif event == "csv_ok":
                    self.csv_warning_text = ""
                elif event == "csv_info":
                    self.detail_var.set(str(payload))
                elif event == "fatal":
                    self.flow_label.configure(fg=ERROR)
                    self.set_status("Communication Error", ERROR)
                    self.detail_var.set(str(payload))
                    messagebox.showerror("WP810 Communication Error", str(payload))
                elif event == "notify_result":
                    success, total, failures = payload  # type: ignore[misc]
                    clock = datetime.now().strftime("%H:%M:%S")
                    if int(success) == int(total):
                        self.notify_status_var.set(
                            f"Notifications sent {success}/{total} · {clock}"
                        )
                    else:
                        details = "; ".join(str(item) for item in failures)
                        self.notify_status_var.set(
                            f"Notifications completed {success}/{total}; {details}"
                        )
                elif event == "worker_stopped":
                    if self.connected:
                        self.disconnect()
        except queue.Empty:
            pass
        self.root.after(100, self.process_events)

    def draw_chart(self) -> None:
        canvas = self.canvas
        canvas.delete("all")
        # Draw into the canvas's real size: when the window is shorter than the
        # requested layout the canvas shrinks, and a fixed minimum height would
        # push the time axis below the visible area.
        width = canvas.winfo_width()
        height = canvas.winfo_height()
        if width <= 1 or height <= 1:  # not mapped yet; <Configure> redraws later
            width = int(float(canvas.cget("width")) or 600)
            height = int(float(canvas.cget("height")) or 180)
        width = max(width, 300)
        left, right = 68, width - 15
        overall_top, overall_bottom = 10, height - 32
        gap = 30 if height >= 220 else 22
        plot_height = (overall_bottom - overall_top - gap) / 2
        flow_top, flow_bottom = overall_top, overall_top + plot_height
        temperature_top = flow_bottom + gap
        temperature_bottom = overall_bottom
        if right <= left or plot_height < 24:
            return

        window_seconds = self.view_window_seconds
        max_chart_points = max(int(right - left), 300)
        line_gap_seconds = max(
            HISTORY_LINE_GAP_SECONDS,
            window_seconds / max_chart_points * 3,
        )
        chart_records = self.active_chart_records()
        if chart_records:
            now = chart_records[-1][0]
            visible_reversed: list[tuple[float, float, float]] = []
            cutoff = now - window_seconds
            for item in reversed(chart_records):
                if item[0] < cutoff:
                    break
                visible_reversed.append(item)
            visible = list(reversed(visible_reversed))
            record_segments = downsample_history_segments(
                visible, max_chart_points, line_gap_seconds
            )
            flow_series = [
                [(stamp, flow) for stamp, flow, _temperature in segment]
                for segment in record_segments
            ]
            temperature_series = [
                [
                    (stamp, temperature)
                    for stamp, _flow, temperature in segment
                ]
                for segment in record_segments
            ]
        else:
            now = time.time()
            flow_series = []
            temperature_series = []
        window_start = now - window_seconds

        def draw_subplot(
            series: list[list[tuple[float, float]]],
            top: float,
            bottom: float,
            color: str,
            title: str,
            unit: str,
        ) -> None:
            canvas.create_rectangle(left, top, right, bottom, outline=MUTED, width=1)
            for fraction in (0.25, 0.5, 0.75):
                y = top + (bottom - top) * fraction
                canvas.create_line(left, y, right, y, fill=GRID, dash=(3, 4))
            canvas.create_text(
                left + 8,
                top + 7,
                text=title,
                anchor="nw",
                fill=color,
                font=("Segoe UI", 9, "bold"),
            )
            try:
                canvas.create_text(
                    14,
                    (top + bottom) / 2,
                    text=unit,
                    fill=MUTED,
                    font=("Segoe UI", 9),
                    angle=90,
                )
            except tk.TclError:
                # Older Tk builds do not support rotated Canvas text.
                canvas.create_text(
                    18,
                    (top + bottom) / 2,
                    text=unit,
                    fill=MUTED,
                    font=("Segoe UI", 9),
                )
            if not series:
                canvas.create_text(
                    (left + right) / 2,
                    (top + bottom) / 2,
                    text="Load a history CSV or connect to show the trend",
                    fill=MUTED,
                    font=("Segoe UI", 10),
                )
                return

            values = [value for segment in series for _, value in segment]
            low, high = min(values), max(values)
            padding = max(
                (high - low) * 0.15,
                max(abs(low), abs(high), 1.0) * 0.02,
                0.2,
            )
            y_min, y_max = low - padding, high + padding
            labels = (
                (y_max, top),
                ((y_max + y_min) / 2, (top + bottom) / 2),
                (y_min, bottom),
            )
            for value, y in labels:
                canvas.create_text(
                    left - 7,
                    y,
                    text=f"{value:.1f}",
                    anchor="e",
                    fill=MUTED,
                    font=("Segoe UI", 9),
                )

            def draw_segment(segment: list[tuple[float, float]]) -> None:
                points: list[float] = []
                for stamp, value in segment:
                    x = left + (
                        (stamp - window_start) / window_seconds
                    ) * (right - left)
                    y = bottom - (
                        (value - y_min) / (y_max - y_min)
                    ) * (bottom - top)
                    points.extend((x, y))
                if len(points) >= 4:
                    canvas.create_line(*points, fill=color, width=2, smooth=False)
                elif points:
                    x, y = points
                    canvas.create_oval(
                        x - 3,
                        y - 3,
                        x + 3,
                        y + 3,
                        fill=color,
                        outline="",
                    )

            for segment in series:
                draw_segment(segment)

        draw_subplot(
            flow_series, flow_top, flow_bottom, ACCENT, "Flow vs. Time", "L/min"
        )
        draw_subplot(
            temperature_series,
            temperature_top,
            temperature_bottom,
            TEMPERATURE_COLOR,
            "Temperature vs. Time",
            "°C",
        )
        axis_labels = tuple(
            (
                fraction,
                format_axis_timestamp(window_start + fraction * window_seconds),
            )
            for fraction in (0.0, 0.5, 1.0)
        )
        for fraction, label in axis_labels:
            x = left + fraction * (right - left)
            anchor = "w" if fraction == 0 else "e" if fraction == 1 else "center"
            canvas.create_text(
                x,
                height - 12,
                text=label,
                anchor=anchor,
                fill=MUTED,
                font=("Segoe UI", 9),
            )

    def on_close(self) -> None:
        self.stop_event.set()
        self.root.after(150, self.root.destroy)

    def shutdown(self) -> None:
        """Stop acquisition without destroying the shared root window."""
        self.stop_event.set()


def wp810_run_self_test(log_path: Path | None = None) -> int:
    """Run offline checks used to accept a compiled Windows executable."""
    destination = log_path or application_directory() / "WP810_self_test.txt"
    lines = ["WP810 compiled application offline self-test"]
    success = False
    try:
        import serial  # type: ignore

        serial_version = getattr(serial, "VERSION", "unknown")
        lines.append(f"pyserial: {serial_version}")

        request = build_read_request(1, 3, 0, 2)
        if request.hex() != "010300000002c40b":
            raise AssertionError(f"unexpected Modbus request: {request.hex()}")
        response = bytes.fromhex("01030400bd00aaea68")
        values = struct.unpack(">HH", validate_response(response, 1, 3))
        if values != (189, 170):
            raise AssertionError(f"unexpected decoded registers: {values}")
        lines.append("Modbus CRC/frame check: PASS")

        if parse_duration_seconds("2 h") != 7200.0:
            raise AssertionError("2-hour trend duration check failed")
        if parse_duration_seconds("12 hours") != 43200.0:
            raise AssertionError("12-hour trend duration check failed")
        range_start = parse_history_range_text("2026-08-23 14:30")
        range_end = parse_history_range_text(
            "2026-08-23 14:30", inclusive_end=True
        )
        local_zone = datetime.now().astimezone().tzinfo
        axis_stamp = datetime(
            2026, 8, 23, 12, 40, tzinfo=local_zone
        ).timestamp()
        if format_axis_timestamp(axis_stamp) != "23-12:40":
            raise AssertionError("numeric axis timestamp check failed")
        if not 59.0 < range_end - range_start < 60.0:
            raise AssertionError("inclusive history end-minute check failed")
        range_records = [
            (range_start - 1.0, 18.0, 17.0),
            (range_start, 18.1, 17.1),
            (range_end, 18.2, 17.2),
            (range_end + 1.0, 18.3, 17.3),
        ]
        if len(filter_history_range(range_records, range_start, range_end)) != 2:
            raise AssertionError("history range filtering check failed")
        test_history = [(float(index), 18.0, 17.0) for index in range(5000)]
        reduced_history = downsample_history(test_history, 500)
        if len(reduced_history) > 501 or reduced_history[-1] != test_history[-1]:
            raise AssertionError("trend downsampling check failed")
        minute_history = [
            (float(index * 60), 18.0, 17.0) for index in range(120)
        ]
        minute_segments = downsample_history_segments(
            minute_history, 20, HISTORY_LINE_GAP_SECONDS
        )
        if len(minute_segments) != 1 or len(minute_segments[0]) < 2:
            raise AssertionError("continuous history segmentation check failed")
        gapped_history = minute_history[:60] + [
            (item[0] + 600.0, item[1], item[2])
            for item in minute_history[60:]
        ]
        if len(
            downsample_history_segments(
                gapped_history, 20, HISTORY_LINE_GAP_SECONDS
            )
        ) != 2:
            raise AssertionError("real acquisition gap segmentation check failed")
        lines.append("Trend duration/downsampling check: PASS")

        current = datetime.now().astimezone()
        with tempfile.TemporaryDirectory(prefix="wp810_self_test_") as directory:
            csv_path = Path(directory) / "history.csv"
            with csv_path.open("w", newline="", encoding="utf-8-sig") as handle:
                writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
                writer.writeheader()
                writer.writerow(
                    {
                        "timestamp": (current - timedelta(days=31)).isoformat(),
                        "flow_L_min": "18.8",
                        "temperature_C": "17.0",
                        "raw_flow_register": "0x00BC",
                        "raw_temperature_register": "0x00AA",
                    }
                )
                writer.writerow(
                    {
                        "timestamp": current.isoformat(),
                        "flow_L_min": "18.9",
                        "temperature_C": "17.1",
                        "raw_flow_register": "0x00BD",
                        "raw_temperature_register": "0x00AB",
                    }
                )
            if prune_csv_history(csv_path, current) != 1:
                raise AssertionError("30-day CSV retention check failed")
            with csv_path.open("r", newline="", encoding="utf-8-sig") as handle:
                if len(list(csv.DictReader(handle))) != 1:
                    raise AssertionError("unexpected retained CSV row count")
            loaded, skipped = load_csv_history(csv_path)
            if len(loaded) != 1 or skipped != 0:
                raise AssertionError("CSV history load check failed")
            png_path = Path(directory) / "self_test.png"
            write_rgb_png(
                png_path,
                2,
                1,
                bytes((255, 0, 0, 0, 128, 255)),
            )
            if not png_path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"):
                raise AssertionError("PNG encoder check failed")
        lines.append("CSV retention check: PASS")
        lines.append("CSV history load check: PASS")
        lines.append("History range/PNG encoder check: PASS")

        if not serverchan_url("SCT_SELF_TEST").endswith("SCT_SELF_TEST.send"):
            raise AssertionError("ServerChan endpoint check failed")
        for sendkey in DEFAULT_SERVERCHAN_SENDKEYS:  # format check only, no request
            serverchan_url(sendkey)
        lines.append(f"Default SendKeys: {len(DEFAULT_SERVERCHAN_SENDKEYS)} valid (not printed)")
        lines.append("ServerChan URL check (no network request): PASS")

        class ListedPort:
            def __init__(
                self, device: str, description: str, hwid: str, vid: int | None, pid: int | None
            ) -> None:
                self.device, self.description, self.hwid = device, description, hwid
                self.vid, self.pid = vid, pid

        # The lab PC's ports on 2026-10-08, plus a second PL2303GR and an FTDI.
        listed = [
            ListedPort("COM3", "Intel(R) Active Management Technology - SOL (COM3)",
                       "PCI\\VEN_8086&DEV_43E3", None, None),
            ListedPort("COM1", "Communications Port (COM1)", "ACPI\\PNP0501\\2", None, None),
            ListedPort("COM4", "Prolific PL2303GR USB Serial COM Port (COM4)",
                       "USB VID:PID=067B:23A3", 0x067B, 0x23A3),
            ListedPort("COM12", "Prolific PL2303GR USB Serial COM Port (COM12)",
                       "USB VID:PID=067B:23A3", 0x067B, 0x23A3),
            ListedPort("COM7", "USB Serial Port (COM7)", "USB VID:PID=0403:6001", 0x0403, 0x6001),
        ]
        if serial_port_candidates("", listed) != ["COM4", "COM12"]:
            raise AssertionError("only the WP810 adapter's ports may be searched")
        if serial_port_candidates("COM12", listed) != ["COM12", "COM4"]:
            raise AssertionError("last-port-first search order check failed")

        class ProbeMaster:
            def __init__(self, reply: object) -> None:
                self.reply = reply

            def __enter__(self) -> "ProbeMaster":
                if self.reply == "busy":
                    raise OSError("could not open port (in use)")
                return self

            def __exit__(self, *_: object) -> None:
                pass

            def read_registers(self, slave: int, function: int, address: int, count: int) -> list[int]:
                if self.reply is None:
                    raise ModbusError("Timeout: the device did not respond")
                return list(self.reply)[address : address + count]  # type: ignore[arg-type]

        # No answer, busy, an answer with an impossible 250.0 degrees C, the WP810.
        replies = {"COM7": None, "COM10": "busy", "COM1": (186, 2500), "COM12": (186, 163)}
        probe_config = {
            "baud": 9600, "slave": 1, "register": 0,
            "temperature_register": 1, "temperature_scale": 0.1,
        }
        found = find_wp810_port(
            probe_config, list(replies), lambda port: ProbeMaster(replies[port])
        )
        if found != ("COM12", (186, 163)):
            raise AssertionError(f"serial port auto-detect check failed: {found}")
        lines.append("Serial port auto-detect check: PASS")
        lines.append("RESULT: PASS")
        success = True
    except Exception as exc:
        lines.append(f"RESULT: FAIL - {type(exc).__name__}: {exc}")

    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError:
        return 1
    return 0 if success else 1


def self_test_log_path_from_args(arguments: list[str]) -> Path | None:
    """Return an explicitly requested self-test log path, if present."""
    if "--self-test-log" not in arguments:
        return None
    index = arguments.index("--self-test-log")
    if index + 1 >= len(arguments) or arguments[index + 1].startswith("--"):
        raise ValueError("--self-test-log requires a file path")
    return Path(arguments[index + 1]).expanduser().resolve()


# =============================================================================
# Section 2: MPMS 3 EverCool compressor watchdog (from EverCool.py)
# =============================================================================

EVERCOOL_LOG_DIR = application_directory() / "EverCool_logs"

EVERCOOL_VERSION = "0.2.5"
DEFAULT_TITLE_RE = r"(?i)^Evercool System$"
DEFAULT_MULTIVU_TITLE_RE = r"(?i).*MPMS\s*3\s+MultiVu.*"
RUNNING_STATE = "running"


@dataclass(frozen=True)
class EverCoolSnapshot:
    timestamp_utc: str
    compressor_state: str
    enable_button_enabled: bool
    backend: str
    window_title: str


@dataclass
class ScheduledCheckRecord:
    scheduled_local: str
    checked_local: str
    user_idle_seconds: str = ""
    window_opened: bool = False
    compressor_state: str = ""
    enable_button_enabled: str = ""
    action: str = "none"
    verification_state: str = ""
    result: str = ""
    error: str = ""


class EverCoolInterface(Protocol):
    def window_exists(self) -> bool: ...

    def open_from_multivu_status(self) -> None: ...

    def read_snapshot(self) -> EverCoolSnapshot: ...

    def enable_compressor(self) -> None: ...

    # Optional: implementations without it are simply not minimized.
    # def minimize_window(self) -> bool: ...


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalize_state(value: str) -> str:
    return re.sub(r"\s+", " ", value.strip()).casefold()


def local_now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def next_half_hour_boundary(now: datetime) -> datetime:
    """Return the next local HH:00 or HH:30 boundary strictly after ``now``."""

    base = now.replace(second=0, microsecond=0)
    if now.minute < 30:
        candidate = base.replace(minute=30)
    else:
        candidate = (base.replace(minute=0) + timedelta(hours=1))
    if candidate <= now:
        candidate += timedelta(minutes=30)
    return candidate


def windows_idle_seconds() -> float:
    """Seconds since the last physical Windows keyboard/mouse input."""

    if os.name != "nt":
        raise RuntimeError("keyboard/mouse idle detection is available only on Windows")

    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

    info = LASTINPUTINFO()
    info.cbSize = ctypes.sizeof(info)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
        raise ctypes.WinError()
    current_tick = ctypes.windll.kernel32.GetTickCount()
    elapsed_ms = (current_tick - info.dwTime) & 0xFFFFFFFF
    return elapsed_ms / 1000.0


class RestartGuard:
    """State machine that decides when a compressor enable attempt is allowed."""

    def __init__(
        self,
        confirmations: int = 3,
        cooldown_seconds: float = 600.0,
        max_attempts_per_hour: int = 2,
    ) -> None:
        if confirmations < 1:
            raise ValueError("confirmations must be at least 1")
        if cooldown_seconds < 0:
            raise ValueError("cooldown_seconds cannot be negative")
        if max_attempts_per_hour < 1:
            raise ValueError("max_attempts_per_hour must be at least 1")
        self.confirmations = confirmations
        self.cooldown_seconds = cooldown_seconds
        self.max_attempts_per_hour = max_attempts_per_hour
        self.consecutive_non_running = 0
        self.last_attempt_monotonic: float | None = None
        self.attempt_times: deque[float] = deque()

    def observe(self, state: str, now_monotonic: float) -> tuple[bool, str]:
        normalized = normalize_state(state)
        if not normalized:
            self.consecutive_non_running = 0
            return False, "empty state is not actionable"
        if normalized == RUNNING_STATE:
            self.consecutive_non_running = 0
            return False, "compressor is running"

        self.consecutive_non_running += 1
        if self.consecutive_non_running < self.confirmations:
            return False, (
                f"non-running confirmation {self.consecutive_non_running}/"
                f"{self.confirmations}"
            )

        while self.attempt_times and now_monotonic - self.attempt_times[0] >= 3600:
            self.attempt_times.popleft()
        if len(self.attempt_times) >= self.max_attempts_per_hour:
            return False, "hourly restart-attempt limit reached; manual inspection required"
        if (
            self.last_attempt_monotonic is not None
            and now_monotonic - self.last_attempt_monotonic < self.cooldown_seconds
        ):
            remaining = self.cooldown_seconds - (
                now_monotonic - self.last_attempt_monotonic
            )
            return False, f"restart cooldown active ({remaining:.0f} s remaining)"
        return True, "confirmed non-running state"

    def record_attempt(self, now_monotonic: float) -> None:
        self.last_attempt_monotonic = now_monotonic
        self.attempt_times.append(now_monotonic)
        self.consecutive_non_running = 0


def _inside(inner, outer) -> bool:
    return (
        inner.left >= outer.left
        and inner.top >= outer.top
        and inner.right <= outer.right
        and inner.bottom <= outer.bottom
    )


class PywinautoEverCool:
    """Locate the compressor group using labels and its screen rectangle."""

    def __init__(
        self,
        title_re: str,
        backend: str = "auto",
        multivu_title_re: str = DEFAULT_MULTIVU_TITLE_RE,
    ) -> None:
        self.title_re = title_re
        self.multivu_title_re = multivu_title_re
        self.backend_preference = backend
        self._resolved_backend: str | None = None

    @staticmethod
    def _desktop(backend: str):
        try:
            from pywinauto import Desktop
        except ImportError as exc:
            raise RuntimeError(
                "pywinauto is not installed; run: py -3.11 -m pip install "
                "-r requirements.txt"
            ) from exc
        return Desktop(backend=backend)

    def _window(self):
        backends = (
            (self._resolved_backend,)
            if self._resolved_backend
            else (("win32", "uia") if self.backend_preference == "auto" else (self.backend_preference,))
        )
        errors: list[str] = []
        for backend in backends:
            try:
                window = self._desktop(backend).window(title_re=self.title_re)
                window.wait("exists visible", timeout=2)
                self._resolved_backend = backend
                return window, backend
            except Exception as exc:  # pywinauto has backend-specific errors
                errors.append(f"{backend}: {exc}")
        raise RuntimeError("Evercool window not found (" + "; ".join(errors) + ")")

    def window_exists(self) -> bool:
        backends = (
            (self._resolved_backend,)
            if self._resolved_backend
            else (("win32", "uia") if self.backend_preference == "auto" else (self.backend_preference,))
        )
        for backend in backends:
            try:
                window = self._desktop(backend).window(title_re=self.title_re)
                # A dialog minimized after the previous check is still open.
                if window.exists(timeout=0.5) and (window.is_visible() or window.is_minimized()):
                    self._resolved_backend = backend
                    return True
            except Exception:
                continue
        return False

    @staticmethod
    def _activate_window(window) -> None:
        """Restore a minimized window and bring it forward before input."""
        window.wait("exists", timeout=3)
        if window.is_minimized():
            window.restore()
        window.set_focus()
        window.wait("exists visible ready", timeout=3)

    def _activate_existing_evercool(self, backend: str) -> bool:
        window = self._desktop(backend).window(title_re=self.title_re)
        if not window.exists(timeout=0.5):
            return False
        self._activate_window(window)
        self._resolved_backend = backend
        return True

    @staticmethod
    def _message_click(control) -> None:
        """Invoke/click a control without moving the user's physical mouse."""

        invoke = getattr(control, "invoke", None)
        if callable(invoke):
            try:
                invoke()
                return
            except Exception:
                pass
        click = getattr(control, "click", None)
        if callable(click):
            click()
            return
        raise RuntimeError("control has no non-invasive invoke/click method")

    @staticmethod
    def _status_entry_kind(text: str) -> str | None:
        text = normalize_state(text)
        if text == "recirculating":
            return "Recirculating"
        if re.fullmatch(r"comp\.?\s*off", text):
            return "Comp. off"
        match = re.match(r"^(b[12])(?:\b|(?=supply|empty|error|full))", text)
        return match.group(1).upper() if match else None

    @classmethod
    def _status_entries(cls, main, kind: str):
        """Match only visible controls in the main window's bottom-right area."""
        bounds = main.rectangle()
        width = bounds.right - bounds.left
        height = bounds.bottom - bounds.top
        matches = []
        for ctrl in main.descendants():
            try:
                if not ctrl.is_visible() or cls._status_entry_kind(ctrl.window_text()) != kind:
                    continue
                rect = ctrl.rectangle()
                if (
                    rect.right > rect.left and rect.bottom > rect.top
                    and bounds.left <= rect.left and rect.right <= bounds.right
                    and bounds.top <= rect.top and rect.bottom <= bounds.bottom
                    and (rect.left + rect.right) / 2 >= bounds.left + width * 0.5
                    and (rect.top + rect.bottom) / 2 >= bounds.top + height * 0.75
                ):
                    matches.append(ctrl)
            except Exception:
                continue
        return matches

    def open_from_multivu_status(self) -> None:
        backends = (
            ("win32", "uia")
            if self.backend_preference == "auto"
            else (self.backend_preference,)
        )
        errors: list[str] = []
        for backend in backends:
            try:
                if self._activate_existing_evercool(backend):
                    return
                main = self._desktop(backend).window(title_re=self.multivu_title_re)
                self._activate_window(main)
                for kind in ("Recirculating", "Comp. off", "B1", "B2"):
                    if self._activate_existing_evercool(backend):
                        return
                    self._activate_window(main)
                    matches = self._status_entries(main, kind)
                    if len(matches) != 1:
                        errors.append(f"{backend}/{kind}: expected one bottom-right control, found {len(matches)}")
                        continue
                    try:
                        # This custom status panel did not respond to message
                        # clicks. Use actual input only after activating MultiVu.
                        matches[0].click_input()
                        deadline = time.monotonic() + 8.0
                        while time.monotonic() < deadline:
                            if self._activate_existing_evercool(backend):
                                logging.info("Opened Evercool System using %s (%s)", kind, backend)
                                return
                            time.sleep(0.25)
                        errors.append(f"{backend}/{kind}: Evercool System did not open within 8 s")
                    except Exception as exc:
                        errors.append(f"{backend}/{kind}: {exc}")
            except Exception as exc:
                errors.append(f"{backend}: {exc}")
        raise RuntimeError(
            "could not open Evercool System from MultiVu status ("
            + "; ".join(errors)
            + ")"
        )

    @staticmethod
    def _compressor_controls(window):
        descendants = window.descendants()
        groups = [
            ctrl
            for ctrl in descendants
            if "compressor control" in normalize_state(ctrl.window_text())
        ]
        if len(groups) != 1:
            raise RuntimeError(
                f"expected one 'Compressor Control' group/label, found {len(groups)}"
            )
        group = groups[0]
        group_rect = group.rectangle()
        candidates = [
            ctrl
            for ctrl in descendants
            if ctrl.handle != group.handle and _inside(ctrl.rectangle(), group_rect)
        ]
        if not candidates:
            # Some Win32 group boxes do not geometrically contain their controls by
            # one or two pixels. Use a conservative horizontal band fallback.
            candidates = [
                ctrl
                for ctrl in descendants
                if ctrl.handle != group.handle
                and ctrl.rectangle().top >= group_rect.top
                and ctrl.rectangle().bottom <= group_rect.bottom + 4
                and ctrl.rectangle().left >= group_rect.left - 4
                and ctrl.rectangle().right <= group_rect.right + 4
            ]
        buttons = [
            ctrl
            for ctrl in candidates
            if normalize_state(ctrl.window_text()) in {"enable", "disable"}
        ]
        enable_buttons = [
            ctrl for ctrl in buttons if normalize_state(ctrl.window_text()) == "enable"
        ]
        if len(enable_buttons) != 1:
            raise RuntimeError(
                f"expected one compressor Enable button, found {len(enable_buttons)}"
            )

        ignored = {"compressor control", "enable", "disable"}
        state_controls = [
            ctrl
            for ctrl in candidates
            if normalize_state(ctrl.window_text()) not in ignored
            and normalize_state(ctrl.window_text())
        ]
        if len(state_controls) != 1:
            details = [ctrl.window_text() for ctrl in state_controls]
            raise RuntimeError(
                "compressor status control was not unique; candidates=" + repr(details)
            )
        return state_controls[0], enable_buttons[0]

    def read_snapshot(self) -> EverCoolSnapshot:
        window, backend = self._window()
        status, enable = self._compressor_controls(window)
        return EverCoolSnapshot(
            timestamp_utc=utc_now_iso(),
            compressor_state=status.window_text().strip(),
            enable_button_enabled=bool(enable.is_enabled()),
            backend=backend,
            window_title=window.window_text(),
        )

    def enable_compressor(self) -> None:
        window, _backend = self._window()
        _status, enable = self._compressor_controls(window)
        if not enable.is_enabled():
            raise RuntimeError("compressor Enable button is disabled")
        self._message_click(enable)

    def minimize_window(self) -> bool:
        """Minimize the Evercool System dialog after a check; never clicks controls.

        Returns True when the dialog was minimized (or already was).  The next
        check restores it through ``open_from_multivu_status`` before reading.
        """
        backends = (
            (self._resolved_backend,)
            if self._resolved_backend
            else (("win32", "uia") if self.backend_preference == "auto" else (self.backend_preference,))
        )
        for backend in backends:
            try:
                window = self._desktop(backend).window(title_re=self.title_re)
                if not window.exists(timeout=0.5):
                    continue
                if window.is_minimized():
                    return True
                try:
                    window.minimize()
                except Exception:
                    handle = window.handle  # plain Win32 fallback: SW_MINIMIZE
                    ctypes.windll.user32.ShowWindow(handle, 6)
                return True
            except Exception:
                continue
        return False

    def inspect_controls(self, output: Path) -> None:
        window, backend = self._window()
        output.parent.mkdir(parents=True, exist_ok=True)
        window.print_control_identifiers(filename=str(output))
        print(f"Control tree ({backend}) written to {output}")


class AuditLog:
    def __init__(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        self.jsonl = directory / "evercool_watchdog.jsonl"
        self.csv_path = directory / "evercool_status.csv"
        self.scheduled_csv_path = directory / "evercool_half_hour_checks.csv"

    def event(self, event: str, **payload) -> None:
        record = {"timestamp_utc": utc_now_iso(), "event": event, **payload}
        with self.jsonl.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")

    def snapshot(self, snap: EverCoolSnapshot) -> None:
        new_file = not self.csv_path.exists()
        with self.csv_path.open("a", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(asdict(snap)))
            if new_file:
                writer.writeheader()
            writer.writerow(asdict(snap))

    def scheduled_check(self, record: ScheduledCheckRecord) -> None:
        new_file = not self.scheduled_csv_path.exists()
        with self.scheduled_csv_path.open("a", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(asdict(record)))
            if new_file:
                writer.writeheader()
            writer.writerow(asdict(record))


def perform_scheduled_check(
    interface: EverCoolInterface,
    audit: AuditLog,
    *,
    scheduled_for: datetime,
    armed: bool,
    required_idle_seconds: float,
    verify_delay: float,
    idle_reader: Callable[[], float] = windows_idle_seconds,
) -> ScheduledCheckRecord:
    """Perform exactly one half-hour check and always append one CSV record."""

    record = ScheduledCheckRecord(
        scheduled_local=scheduled_for.astimezone().isoformat(timespec="seconds"),
        checked_local=local_now_iso(),
    )
    try:
        # Legacy idle arguments are accepted for caller compatibility only.
        # Do not query keyboard/mouse activity for checks or Enable actions.
        window_was_open = interface.window_exists()
        interface.open_from_multivu_status()
        record.window_opened = not window_was_open

        snap = interface.read_snapshot()
        audit.snapshot(snap)
        record.compressor_state = snap.compressor_state
        record.enable_button_enabled = str(snap.enable_button_enabled)
        if normalize_state(snap.compressor_state) == RUNNING_STATE:
            record.result = "running"
            audit.event(
                "scheduled_check_running",
                scheduled_local=record.scheduled_local,
                window_opened=record.window_opened,
            )
            return record

        if not snap.compressor_state.strip():
            raise RuntimeError("compressor state is blank; Enable was not invoked")
        if not armed:
            record.action = "read_only_would_enable"
            record.result = "non_running_read_only"
            audit.event(
                "scheduled_restart_suppressed_read_only",
                compressor_state=snap.compressor_state,
            )
            return record
        if not snap.enable_button_enabled:
            record.action = "blocked"
            record.result = "non_running_enable_button_disabled"
            audit.event(
                "scheduled_restart_blocked_button_disabled",
                compressor_state=snap.compressor_state,
            )
            return record

        interface.enable_compressor()
        record.action = "enable_invoked"
        audit.event(
            "scheduled_restart_invoked",
            compressor_state=snap.compressor_state,
            scheduled_local=record.scheduled_local,
        )
        time.sleep(verify_delay)
        verified = interface.read_snapshot()
        audit.snapshot(verified)
        record.verification_state = verified.compressor_state
        if normalize_state(verified.compressor_state) == RUNNING_STATE:
            record.result = "enable_verified_running"
        else:
            record.result = "enable_not_verified_running"
        audit.event(
            "scheduled_restart_verified",
            result=record.result,
            compressor_state=verified.compressor_state,
        )
        return record
    except Exception as exc:
        record.result = "error_no_further_action"
        record.error = str(exc)
        audit.event(
            "scheduled_check_error",
            scheduled_local=record.scheduled_local,
            error=str(exc),
        )
        logging.exception("Scheduled check failed; no further action: %s", exc)
        return record
    finally:
        # After the status has been read (and any Enable verified), minimize the
        # Evercool System dialog so it does not stay on top of the desktop.
        minimize = getattr(interface, "minimize_window", None)
        if callable(minimize):
            try:
                if not minimize():
                    audit.event("evercool_window_not_minimized", reason="window not found")
            except Exception as exc:  # never turn a completed check into an error
                audit.event("evercool_window_minimize_failed", error=str(exc))
        audit.scheduled_check(record)


def scheduled_monitor(
    interface: EverCoolInterface,
    audit: AuditLog,
    *,
    armed: bool,
    required_idle_seconds: float,
    verify_delay: float,
    run_now: bool,
    once: bool,
) -> int:
    audit.event(
        "half_hour_watchdog_started",
        version=EVERCOOL_VERSION,
        auto_restart_armed=armed,
        required_idle_seconds=required_idle_seconds,
    )
    logging.info(
        "Half-hour watchdog %s; auto-restart=%s; legacy idle argument (ignored)=%.0f",
        EVERCOOL_VERSION,
        armed,
        required_idle_seconds,
    )
    if run_now:
        record = perform_scheduled_check(
            interface,
            audit,
            scheduled_for=datetime.now().astimezone(),
            armed=armed,
            required_idle_seconds=required_idle_seconds,
            verify_delay=verify_delay,
        )
        logging.info("Immediate check result: %s", record.result)
        if once:
            return 0 if not record.error else 2

    while True:
        boundary = next_half_hour_boundary(datetime.now().astimezone())
        logging.info("Next check: %s", boundary.isoformat(timespec="minutes"))
        try:
            while True:
                remaining = (boundary - datetime.now().astimezone()).total_seconds()
                if remaining <= 0:
                    break
                time.sleep(min(5.0, remaining))
            record = perform_scheduled_check(
                interface,
                audit,
                scheduled_for=boundary,
                armed=armed,
                required_idle_seconds=required_idle_seconds,
                verify_delay=verify_delay,
            )
            logging.info(
                "Scheduled check: state=%s action=%s result=%s",
                record.compressor_state or "not read",
                record.action,
                record.result,
            )
            if once:
                return 0 if not record.error else 2
        except KeyboardInterrupt:
            audit.event("half_hour_watchdog_stopped", reason="keyboard_interrupt")
            return 0


def monitor(
    interface: EverCoolInterface,
    audit: AuditLog,
    guard: RestartGuard,
    *,
    interval: float,
    armed: bool,
    verify_delay: float,
    once: bool,
) -> int:
    logging.info("EverCool watchdog %s; auto-restart=%s", EVERCOOL_VERSION, armed)
    audit.event("watchdog_started", version=EVERCOOL_VERSION, auto_restart_armed=armed)
    while True:
        try:
            snap = interface.read_snapshot()
            audit.snapshot(snap)
            logging.info(
                "Compressor=%s; Enable button=%s; backend=%s",
                snap.compressor_state,
                "enabled" if snap.enable_button_enabled else "disabled",
                snap.backend,
            )
            should_restart, reason = guard.observe(
                snap.compressor_state, time.monotonic()
            )
            audit.event(
                "state_observed",
                compressor_state=snap.compressor_state,
                enable_button_enabled=snap.enable_button_enabled,
                decision=reason,
            )
            if should_restart:
                if not armed:
                    logging.warning("DRY RUN: would enable compressor (%s)", reason)
                    audit.event("restart_suppressed_read_only", reason=reason)
                elif not snap.enable_button_enabled:
                    logging.error("Enable button is disabled; no click performed")
                    audit.event("restart_blocked_button_disabled")
                else:
                    attempt_time = time.monotonic()
                    interface.enable_compressor()
                    guard.record_attempt(attempt_time)
                    logging.warning("Compressor Enable invoked; verifying status")
                    audit.event("restart_invoked")
                    time.sleep(verify_delay)
                    verified = interface.read_snapshot()
                    audit.snapshot(verified)
                    success = normalize_state(verified.compressor_state) == RUNNING_STATE
                    audit.event(
                        "restart_verified",
                        success=success,
                        compressor_state=verified.compressor_state,
                    )
                    if success:
                        logging.info("Compressor reports Running after enable")
                    else:
                        logging.error(
                            "Enable did not produce Running state; attempts remain limited"
                        )
        except KeyboardInterrupt:
            audit.event("watchdog_stopped", reason="keyboard_interrupt")
            return 0
        except Exception as exc:
            # A read/identification failure must never be converted into a click.
            logging.exception("Read/control failure; no action taken: %s", exc)
            audit.event("read_or_control_failure", error=str(exc))
            if once:
                return 2
        if once:
            return 0
        time.sleep(interval)


def evercool_build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="SQUID_all_NH_dev.py evercool",
        description="Guarded MPMS 3 EverCool compressor window monitor",
    )
    parser.add_argument("--version", action="version", version=EVERCOOL_VERSION)
    subparsers = parser.add_subparsers(dest="command", required=True)

    inspect_cmd = subparsers.add_parser(
        "inspect", help="write the Evercool window control tree; never clicks"
    )
    inspect_cmd.add_argument("--window-title-re", default=DEFAULT_TITLE_RE)
    inspect_cmd.add_argument("--backend", choices=("auto", "win32", "uia"), default="auto")
    inspect_cmd.add_argument("--output", type=Path, default=Path("evercool_controls.txt"))

    monitor_cmd = subparsers.add_parser("monitor", help="monitor compressor state")
    monitor_cmd.add_argument("--window-title-re", default=DEFAULT_TITLE_RE)
    monitor_cmd.add_argument("--backend", choices=("auto", "win32", "uia"), default="auto")
    monitor_cmd.add_argument("--interval", type=float, default=10.0)
    monitor_cmd.add_argument("--confirmations", type=int, default=3)
    monitor_cmd.add_argument("--cooldown", type=float, default=600.0)
    monitor_cmd.add_argument("--max-attempts-per-hour", type=int, default=2)
    monitor_cmd.add_argument("--verify-delay", type=float, default=10.0)
    monitor_cmd.add_argument("--log-dir", type=Path, default=Path("logs"))
    monitor_cmd.add_argument("--once", action="store_true")
    monitor_cmd.add_argument(
        "--arm-auto-restart",
        action="store_true",
        help="allow guarded Enable clicks; omitted means read-only",
    )

    scheduled_cmd = subparsers.add_parser(
        "scheduled", help="check at every local HH:00 and HH:30"
    )
    scheduled_cmd.add_argument("--window-title-re", default=DEFAULT_TITLE_RE)
    scheduled_cmd.add_argument("--multivu-title-re", default=DEFAULT_MULTIVU_TITLE_RE)
    scheduled_cmd.add_argument(
        "--backend", choices=("auto", "win32", "uia"), default="auto"
    )
    scheduled_cmd.add_argument(
        "--required-idle-seconds",
        type=float,
        default=60.0,
        help="deprecated compatibility option; ignored (no user-activity checks)",
    )
    scheduled_cmd.add_argument("--verify-delay", type=float, default=10.0)
    scheduled_cmd.add_argument("--log-dir", type=Path, default=Path("logs"))
    scheduled_cmd.add_argument(
        "--run-now", action="store_true", help="also perform one immediate check"
    )
    scheduled_cmd.add_argument(
        "--once", action="store_true", help="exit after the first performed check"
    )
    scheduled_cmd.add_argument(
        "--arm-auto-restart",
        action="store_true",
        help="allow one Enable invocation at a scheduled check",
    )
    return parser


def evercool_cli_main(argv: Sequence[str] | None = None) -> int:
    args = evercool_build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    interface = PywinautoEverCool(
        args.window_title_re,
        args.backend,
        getattr(args, "multivu_title_re", DEFAULT_MULTIVU_TITLE_RE),
    )
    if args.command == "inspect":
        interface.inspect_controls(args.output)
        return 0
    if args.command == "scheduled":
        if args.required_idle_seconds < 0 or args.verify_delay < 0:
            raise SystemExit(
                "required-idle-seconds and verify-delay must be >= 0"
            )
        return scheduled_monitor(
            interface,
            AuditLog(args.log_dir),
            armed=args.arm_auto_restart,
            required_idle_seconds=args.required_idle_seconds,
            verify_delay=args.verify_delay,
            run_now=args.run_now,
            once=args.once,
        )
    if args.interval <= 0 or args.verify_delay < 0:
        raise SystemExit("interval must be > 0 and verify-delay must be >= 0")
    guard = RestartGuard(
        confirmations=args.confirmations,
        cooldown_seconds=args.cooldown,
        max_attempts_per_hour=args.max_attempts_per_hour,
    )
    return monitor(
        interface,
        AuditLog(args.log_dir),
        guard,
        interval=args.interval,
        armed=args.arm_auto_restart,
        verify_delay=args.verify_delay,
        once=args.once,
    )


class WatchdogGUI:
    """MPMS 3 EverCool compressor watchdog page (unchanged logic; hosted in a tab)."""

    def __init__(self, root: tk.Tk, parent: tk.Misc | None = None) -> None:
        self.root = root
        self.container = parent if parent is not None else root
        if parent is None:
            self.root.title("MPMS 3 EverCool Watchdog")
            self.root.geometry("1100x560")
            self.root.minsize(860, 430)

        self.audit = AuditLog(EVERCOOL_LOG_DIR)
        self.interface = PywinautoEverCool(
            DEFAULT_TITLE_RE,
            "auto",
            DEFAULT_MULTIVU_TITLE_RE,
        )
        self.next_boundary = next_half_hour_boundary(datetime.now().astimezone())
        self.check_in_progress = False
        self.schedule_enabled = True
        self.closed = False

        self.auto_restart_var = tk.BooleanVar(value=False)
        self.verify_delay_var = tk.StringVar(value="10")
        self.mode_var = tk.StringVar(value="READ-ONLY")
        self.next_var = tk.StringVar()
        self.last_var = tk.StringVar(value="No check has run in this session")
        self.clock_var = tk.StringVar()

        self._build_ui()
        self._load_history()
        self._update_header()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(500, self._timer_tick)

    def _build_ui(self) -> None:
        style = ttk.Style()
        style.configure("Title.TLabel", font=("Segoe UI", 18, "bold"))
        style.configure("State.TLabel", font=("Segoe UI", 12, "bold"))

        outer = ttk.Frame(self.container, padding=14)
        outer.pack(fill="both", expand=True)

        header = ttk.Frame(outer)
        header.pack(fill="x")
        ttk.Label(header, text="EverCool Compressor Watchdog", style="Title.TLabel").pack(
            side="left"
        )
        ttk.Label(header, textvariable=self.clock_var).pack(side="right")

        status = ttk.LabelFrame(outer, text="Half-hour schedule", padding=10)
        status.pack(fill="x", pady=(12, 10))

        ttk.Label(status, text="Mode:").grid(row=0, column=0, sticky="w")
        self.mode_label = ttk.Label(status, textvariable=self.mode_var, style="State.TLabel")
        self.mode_label.grid(row=0, column=1, sticky="w", padx=(6, 30))
        ttk.Label(status, text="Next check:").grid(row=0, column=2, sticky="w")
        ttk.Label(status, textvariable=self.next_var, style="State.TLabel").grid(
            row=0, column=3, sticky="w", padx=(6, 30)
        )
        ttk.Label(status, text="Last result:").grid(row=1, column=0, sticky="w", pady=(8, 0))
        ttk.Label(status, textvariable=self.last_var).grid(
            row=1, column=1, columnspan=5, sticky="w", padx=(6, 0), pady=(8, 0)
        )

        controls = ttk.Frame(outer)
        controls.pack(fill="x", pady=(0, 10))
        ttk.Checkbutton(
            controls,
            text="Enable automatic compressor recovery",
            variable=self.auto_restart_var,
            command=self._update_mode,
        ).pack(side="left")
        ttk.Label(controls, text="Verify delay (s):").pack(side="left", padx=(16, 5))
        ttk.Entry(controls, textvariable=self.verify_delay_var, width=7).pack(side="left")
        self.pause_button = ttk.Button(
            controls, text="Pause Schedule", command=self._toggle_schedule
        )
        self.pause_button.pack(side="right")
        ttk.Button(
            controls, text="Check Now", command=self._read_now
        ).pack(side="right", padx=(0, 8))

        columns = (
            "scheduled",
            "checked",
            "state",
            "opened",
            "action",
            "result",
        )
        table_frame = ttk.Frame(outer)
        table_frame.pack(fill="both", expand=True)
        self.table = ttk.Treeview(table_frame, columns=columns, show="headings", height=14)
        self.table.tag_configure("enable_invoked", foreground="#b42318", background="#fff0f0")
        headings = {
            "scheduled": "Scheduled",
            "checked": "Checked",
            "state": "Compressor",
            "opened": "Window opened",
            "action": "Action",
            "result": "Result",
        }
        widths = {
            "scheduled": 145,
            "checked": 145,
            "state": 105,
            "opened": 105,
            "action": 145,
            "result": 245,
        }
        self._heading_labels = headings
        self._sort_column = None
        self._sort_descending = False
        self._record_items = []
        for column in columns:
            self.table.heading(
                column, text=headings[column],
                command=lambda col=column: self._sort_by_column(col),
            )
            self.table.column(column, width=widths[column], minwidth=70, anchor="center")
        yscroll = ttk.Scrollbar(table_frame, orient="vertical", command=self.table.yview)
        self.table.configure(yscrollcommand=yscroll.set)
        self.table.pack(side="left", fill="both", expand=True)
        yscroll.pack(side="right", fill="y")

        footer = ttk.Frame(outer)
        footer.pack(fill="x", pady=(8, 0))
        ttk.Label(
            footer,
            text="CSV: " + str(self.audit.scheduled_csv_path),
        ).pack(side="left")
        ttk.Button(footer, text="Inspect Controls", command=self._inspect).pack(side="right")

    @staticmethod
    def _short_time(value: str) -> str:
        if not value:
            return ""
        try:
            return datetime.fromisoformat(value).astimezone().strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            return value

    def _insert_record(self, record: ScheduledCheckRecord) -> None:
        values = (
            self._short_time(record.scheduled_local),
            self._short_time(record.checked_local),
            record.compressor_state or "Not read",
            "Yes" if record.window_opened else "No",
            record.action,
            record.result,
        )
        tags = ("enable_invoked",) if record.action == "enable_invoked" else ()
        item = self.table.insert("", 0, values=values, tags=tags)
        self._record_items.append(item)
        # Keep the latest 200 received records, regardless of display sorting.
        while len(self._record_items) > 200:
            self.table.delete(self._record_items.pop(0))
        if self._sort_column is not None:
            self._apply_sort()

    def _sort_by_column(self, column: str) -> None:
        if self._sort_column == column:
            self._sort_descending = not self._sort_descending
        else:
            self._sort_column = column
            self._sort_descending = False
        self._apply_sort()

    def _apply_sort(self) -> None:
        column = self._sort_column
        if column is None:
            return

        def sort_key(item):
            value = str(self.table.set(item, column)).strip()
            if column in {"scheduled", "checked"}:
                try:
                    return (0, datetime.fromisoformat(value))
                except ValueError:
                    return (1, value.casefold())
            return value.casefold()

        items = sorted(
            self.table.get_children(),
            key=sort_key,
            reverse=self._sort_descending,
        )
        for index, item in enumerate(items):
            self.table.move(item, "", index)
        for name, label in self._heading_labels.items():
            suffix = (" ▼" if self._sort_descending else " ▲") if name == column else ""
            self.table.heading(name, text=label + suffix)

    def _load_history(self) -> None:
        path = self.audit.scheduled_csv_path
        if not path.exists():
            return
        try:
            with path.open("r", encoding="utf-8-sig", newline="") as stream:
                rows = deque(csv.DictReader(stream), maxlen=200)
            for row in rows:
                record = ScheduledCheckRecord(
                    scheduled_local=row.get("scheduled_local", ""),
                    checked_local=row.get("checked_local", ""),
                    user_idle_seconds=row.get("user_idle_seconds", ""),
                    window_opened=row.get("window_opened", "False") == "True",
                    compressor_state=row.get("compressor_state", ""),
                    enable_button_enabled=row.get("enable_button_enabled", ""),
                    action=row.get("action", ""),
                    verification_state=row.get("verification_state", ""),
                    result=row.get("result", ""),
                    error=row.get("error", ""),
                )
                self._insert_record(record)
        except Exception as exc:
            self.last_var.set(f"Could not load prior CSV: {exc}")

    def _validated_settings(self) -> float | None:
        try:
            verify_delay = float(self.verify_delay_var.get())
            if verify_delay < 0:
                raise ValueError
            return verify_delay
        except ValueError:
            messagebox.showerror(
                "Invalid settings", "Verify delay must be >= 0."
            )
            return None

    def _update_mode(self) -> None:
        if self.auto_restart_var.get():
            self.mode_var.set("ARMED")
            self.mode_label.configure(foreground="#027a48")
        else:
            self.mode_var.set("READ-ONLY")
            self.mode_label.configure(foreground="#027a48")

    def _update_header(self) -> None:
        now = datetime.now().astimezone()
        self.clock_var.set(now.strftime("%Y-%m-%d %H:%M:%S"))
        if self.schedule_enabled:
            self.next_var.set(self.next_boundary.strftime("%Y-%m-%d %H:%M"))
        else:
            self.next_var.set("Paused")

    def _toggle_schedule(self) -> None:
        self.schedule_enabled = not self.schedule_enabled
        if self.schedule_enabled:
            self.next_boundary = next_half_hour_boundary(datetime.now().astimezone())
            self.pause_button.configure(text="Pause Schedule")
        else:
            self.pause_button.configure(text="Resume Schedule")
        self._update_header()

    def _timer_tick(self) -> None:
        if self.closed:
            return
        now = datetime.now().astimezone()
        if (
            self.schedule_enabled
            and not self.check_in_progress
            and now >= self.next_boundary
        ):
            scheduled_for = self.next_boundary
            self.next_boundary = next_half_hour_boundary(now)
            self._start_check(scheduled_for)
        self._update_header()
        self.root.after(500, self._timer_tick)

    def _read_now(self) -> None:
        if self.check_in_progress:
            return
        self._start_check(datetime.now().astimezone())

    def _start_check(self, scheduled_for: datetime) -> None:
        settings = self._validated_settings()
        if settings is None:
            return
        verify_delay = settings
        self.check_in_progress = True
        self.last_var.set("Checking...")
        armed = self.auto_restart_var.get()

        def worker() -> None:
            if hasattr(ctypes, "windll"):
                ctypes.windll.ole32.CoInitialize(None)
            try:
                record = perform_scheduled_check(
                    self.interface,
                    self.audit,
                    scheduled_for=scheduled_for,
                    armed=armed,
                    required_idle_seconds=0.0,
                    verify_delay=verify_delay,
                )
            finally:
                if hasattr(ctypes, "windll"):
                    ctypes.windll.ole32.CoUninitialize()
            if not self.closed:
                self.root.after(0, self._finish_check, record)

        threading.Thread(target=worker, name="EverCoolCheck", daemon=True).start()

    def _finish_check(self, record: ScheduledCheckRecord) -> None:
        self.check_in_progress = False
        self._insert_record(record)
        state = record.compressor_state or "Not read"
        self.last_var.set(f"{state} | {record.action} | {record.result}")

    def _inspect(self) -> None:
        if self.check_in_progress:
            return
        output = application_directory() / "evercool_controls.txt"
        try:
            self.interface.inspect_controls(output)
            messagebox.showinfo("Control inspection", f"Saved to:\n{output}")
        except Exception as exc:
            messagebox.showerror("Control inspection failed", str(exc))

    def _on_close(self) -> None:
        self.closed = True
        self.root.destroy()

    def shutdown(self) -> None:
        """Stop timers/threads without destroying the shared root window."""
        self.closed = True


def evercool_run_self_test(log_path: Path) -> int:
    lines = [
        "EverCool Watchdog compiled application self-test",
        f"EverCool core version: {EVERCOOL_VERSION}",
    ]
    try:
        if "__compiled__" in globals():
            import comtypes  # noqa: F401
            import pywinauto  # noqa: F401
            import win32api  # noqa: F401
            import win32gui  # noqa: F401

            lines.append("Windows UI automation dependencies: PASS")
        now = datetime.fromisoformat("2026-09-14T03:00:00+08:00")
        expected = datetime.fromisoformat("2026-09-14T03:30:00+08:00")
        if next_half_hour_boundary(now) != expected:
            raise AssertionError("half-hour scheduler check failed")
        with tempfile.TemporaryDirectory() as directory:
            audit = AuditLog(Path(directory))
            record = ScheduledCheckRecord(
                scheduled_local=now.isoformat(),
                checked_local=now.isoformat(),
                compressor_state="Running",
                result="running",
            )
            audit.scheduled_check(record)
            if not audit.scheduled_csv_path.exists():
                raise AssertionError("scheduled CSV self-test failed")
        lines.append("Scheduler and CSV checks: PASS")

        class FakeEverCool:
            def __init__(self, state: str | None) -> None:
                self.state, self.calls = state, []

            def window_exists(self) -> bool:
                self.calls.append("exists"); return True

            def open_from_multivu_status(self) -> None:
                self.calls.append("open")

            def read_snapshot(self) -> EverCoolSnapshot:
                self.calls.append("read")
                if self.state is None:
                    raise RuntimeError("simulated read failure")
                return EverCoolSnapshot(utc_now_iso(), self.state, True, "fake", "Evercool System")

            def enable_compressor(self) -> None:
                self.calls.append("enable")

            def minimize_window(self) -> bool:
                self.calls.append("minimize"); return True

        logging.disable(logging.CRITICAL)  # the simulated failure logs a traceback
        with tempfile.TemporaryDirectory() as directory:
            audit = AuditLog(Path(directory))
            for state, expected in (("Running", "running"), ("Off", "non_running_read_only"), (None, "error_no_further_action")):
                fake = FakeEverCool(state)
                record = perform_scheduled_check(fake, audit, scheduled_for=now, armed=False,
                                                 required_idle_seconds=0.0, verify_delay=0.0)
                if record.result != expected or fake.calls[-1] != "minimize" or "enable" in fake.calls:
                    raise AssertionError(f"minimize-after-check failed: {state} {record.result} {fake.calls}")
        logging.disable(logging.NOTSET)
        lines.append("Minimize Evercool System after each check: PASS")
        lines.append("RESULT: PASS")
        result = 0
    except Exception as exc:
        lines.append(f"ERROR: {type(exc).__name__}: {exc}")
        lines.append("RESULT: FAIL")
        result = 1
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return result


# =============================================================================
# Section 3: Camera Gauge monitor, FACILITY INLET temperature (from Camera_Gauge.py)
# =============================================================================

GAUGE_BASE = application_directory()
GAUGE_SETTINGS_PATH = GAUGE_BASE / 'Camera_Gauge_settings.json'
GAUGE_DEFAULT_CSV_PATH = GAUGE_BASE / 'Camera_Gauge_history.csv'
GAUGE_LAST_FRAME_PATH = GAUGE_BASE / 'Camera_Gauge_last_frame.png'

GAUGE_COLOR = '#0078cb'          # temperature series / readout
GAUGE_ALERT = '#b42318'
GAUGE_LIVE_COLOR = '#087f5b'

GAUGE_TEMPERATURE_VALUES = [0.0, 30.0, 60.0, 90.0, 120.0]
GAUGE_DEFAULT_CALIBRATION = {
    # Normalized to the located dial face: ((x - cx) / R, (y - cy) / R).
    'frame': 'ring',
    # Measured on the 2026-09-22 lab frame (test_frames/): grey hub centre and the
    # 0/30/60/90/120 °C tick directions, placed 0.8 R from the hub.
    'pivot': [0.032, -0.082],
    'ticks': [[-0.765, -0.146], [-0.484, -0.693], [0.045, -0.882], [0.593, -0.653], [0.831, -0.039]],
    'values': GAUGE_TEMPERATURE_VALUES,
    'inner': 0.25,
    'outer': 0.80,
    'flank': 0.15,
    'min_coverage': 0.60,
    'note': 'default measured on the 2026-09-22 lab camera frame; verify against the dial',
}
GAUGE_DEFAULT_SETTINGS = {
    'interval_minutes': 15.0,
    'settle_seconds': 2.0,
    'preview_timeout_seconds': 30.0,
    'camera_open_timeout_seconds': 45.0,
    'camera_relaunch_seconds': 15.0,
    'csv_path': '',
}

GAUGE_CSV_FIELDS = ('timestamp', 'inlet_temperature_C', 'quality', 'status',
              'dial_center_x', 'dial_center_y', 'dial_radius', 'error')
# Older versions of this program wrote the temperature under 'value' (single
# dial) or as one row per channel (two-dial version).  Both stay readable.
LEGACY_VALUE_FIELDS = ('inlet_temperature_C', 'value')

GAUGE_TREND_PRESETS = ('2 h', '6 h', '12 h', '24 h', '3 d', '7 d', '30 d', 'All CSV')
GAUGE_TREND_MIN_SECONDS = 60.0
GAUGE_TREND_MAX_SECONDS = float(CSV_RETENTION_DAYS * 24 * 3600)
GAUGE_DEFAULT_VIEW_SECONDS = 24 * 3600.0
GAUGE_LINE_GAP_MIN_SECONDS = 5 * 60.0
GAUGE_LINE_GAP_MAX_SECONDS = 6 * 3600.0
GAUGE_LIVE_BUFFER_POINTS = 20000


# ----------------------------------------------------------------------------
# Settings and CSV history (WP810 conventions)
# ----------------------------------------------------------------------------

LEGACY_DEFAULT_TIMING = (10.0, 5.0)  # interval (min), preview wait (s) before 2026-09-22


def is_builtin_calibration(calibration: dict) -> bool:
    """True for a stored copy of any built-in default (not a user calibration).

    Earlier versions saved the whole default calibration into the settings
    file, which would pin an outdated scale after an upgrade.
    """
    note = str(calibration.get('note', ''))
    return (note.startswith('approximate default')
            or note.startswith('default measured on')
            or calibration == GAUGE_DEFAULT_CALIBRATION)


def gauge_load_config(path: Path = GAUGE_SETTINGS_PATH) -> dict:
    config = {'settings': dict(GAUGE_DEFAULT_SETTINGS), 'calibration': dict(GAUGE_DEFAULT_CALIBRATION)}
    if path.exists():
        try:
            stored = json.loads(path.read_text(encoding='utf-8'))
            stored_settings = dict(stored.get('settings', {}))
            # Earlier versions always saved the then-default 10 min / 5 s pair when
            # Start was pressed; that exact pair is a stale default, not a choice.
            try:
                legacy_pair = (float(stored_settings.get('interval_minutes', -1)),
                               float(stored_settings.get('settle_seconds', -1))) == LEGACY_DEFAULT_TIMING
            except (TypeError, ValueError):
                legacy_pair = False
            if legacy_pair:
                stored_settings.pop('interval_minutes', None)
                stored_settings.pop('settle_seconds', None)
            config['settings'].update(stored_settings)
            # Older versions saved every default; a stored timeout shorter than the
            # current default is such a stale copy, so the default wins.
            for key in ('camera_open_timeout_seconds', 'preview_timeout_seconds'):
                try:
                    config['settings'][key] = max(float(config['settings'][key]), float(GAUGE_DEFAULT_SETTINGS[key]))
                except (TypeError, ValueError):
                    config['settings'][key] = GAUGE_DEFAULT_SETTINGS[key]
            calibration = stored.get('calibration') or {}
            if calibration and not is_builtin_calibration(calibration):
                config['calibration'].update(calibration)  # a deliberate site calibration
        except (OSError, ValueError):
            pass
    return config


def gauge_save_config(config: dict, path: Path = GAUGE_SETTINGS_PATH) -> None:
    """Save only settings that differ from the defaults, so a later default change applies.

    The calibration is stored only when it is not a built-in default.
    """
    data = {'settings': {key: value for key, value in config['settings'].items()
                         if value != GAUGE_DEFAULT_SETTINGS.get(key)}}
    if not is_builtin_calibration(config.get('calibration', {})):
        data['calibration'] = config['calibration']
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding='utf-8')


def gauge_local_timestamp(epoch_seconds: float | None = None) -> str:
    when = datetime.now() if epoch_seconds is None else datetime.fromtimestamp(epoch_seconds)
    return when.astimezone().isoformat(timespec='seconds')


def gauge_csv_row(now: float, result: dict | None, error: str = '') -> dict:
    """One CSV record (keyed by GAUGE_CSV_FIELDS) for a reading attempt."""
    result = result or {}
    dial, value = result.get('dial'), result.get('value')
    return {
        'timestamp': gauge_local_timestamp(now),
        'inlet_temperature_C': '' if value is None else f'{value:.2f}',
        'quality': f"{result.get('quality', 0.0):.3f}",
        'status': result.get('status', ''),
        'dial_center_x': '' if not dial else f'{dial[0]:.1f}',
        'dial_center_y': '' if not dial else f'{dial[1]:.1f}',
        'dial_radius': '' if not dial else f'{dial[2]:.1f}',
        'error': error,
    }


def gauge_append_csv_row(path: Path, row: dict) -> None:
    new_file = not path.exists() or path.stat().st_size == 0
    with path.open('a', newline='', encoding='utf-8-sig') as handle:
        writer = csv.DictWriter(handle, fieldnames=GAUGE_CSV_FIELDS)
        if new_file:
            writer.writeheader()
        writer.writerow({field: row.get(field, '') for field in GAUGE_CSV_FIELDS})
        handle.flush()


def csv_value_field(fieldnames) -> str:
    """Name of the temperature column in a current or legacy history CSV."""
    names = list(fieldnames or [])
    if 'timestamp' not in names:
        raise ValueError('History CSV is missing columns: timestamp')
    for candidate in LEGACY_VALUE_FIELDS:
        if candidate in names:
            return candidate
    raise ValueError('History CSV is missing columns: inlet_temperature_C')


def normalize_csv_row(row: dict, value_field: str) -> dict | None:
    """Map a current or legacy CSV row onto GAUGE_CSV_FIELDS; None for rows of other channels."""
    if 'channel' in row and (row.get('channel') or '').strip() not in ('', '1'):
        return None  # two-dial legacy file: keep the first (temperature) channel only
    record = {field: row.get(field, '') or '' for field in GAUGE_CSV_FIELDS}
    record['inlet_temperature_C'] = (row.get(value_field) or '').strip()
    if not record['status'] and row.get('name'):
        record['status'] = f"legacy {row.get('name')}"
    return record


def gauge_load_csv_history(path: Path) -> tuple[list[tuple[float, float | None, str]], int]:
    """Return [(epoch, value_or_None, status)] and the number of skipped rows.

    Accepts the current columns and the two earlier layouts of this program.
    """
    records, skipped = [], 0
    with path.open('r', newline='', encoding='utf-8-sig') as source:
        reader = csv.DictReader(source)
        value_field = csv_value_field(reader.fieldnames)
        for row in reader:
            record = normalize_csv_row(row, value_field)
            if record is None:
                continue
            try:
                stamp = parse_history_timestamp(record['timestamp'])
                text = record['inlet_temperature_C']
                value = float(text) if text else None
            except ValueError:
                skipped += 1
                continue
            records.append((stamp.timestamp(), value, record['status']))
    # Time order, as in WP810: rows appended after a clock change or from a
    # merged file would otherwise draw lines backwards across the trend.
    records.sort(key=lambda item: item[0])
    return records, skipped


def gauge_prune_csv_history(path: Path, now: datetime | None = None) -> int:
    """Atomically retain only the latest 30 days of records in *path*."""
    if not path.exists() or path.stat().st_size == 0:
        return 0
    current = now or datetime.now().astimezone()
    cutoff = current - timedelta(days=CSV_RETENTION_DAYS)
    kept, removed = [], 0
    with path.open('r', newline='', encoding='utf-8-sig') as source:
        reader = csv.DictReader(source)
        try:
            value_field = csv_value_field(reader.fieldnames)
        except ValueError:
            return 0
        legacy_header = list(reader.fieldnames) != list(GAUGE_CSV_FIELDS)
        for row in reader:
            record = normalize_csv_row(row, value_field)
            if record is None:
                removed += 1  # other channels of the two-dial legacy file
                continue
            try:
                timestamp = parse_history_timestamp(record['timestamp'])
            except ValueError:
                kept.append(record)  # never silently lose unreadable rows
                continue
            if timestamp >= cutoff:
                kept.append(record)
            else:
                removed += 1
    if removed == 0 and not legacy_header:
        return 0
    # A legacy header is rewritten to the current columns (values preserved).
    temporary = path.with_name(path.name + '.prune.tmp')
    try:
        with temporary.open('w', newline='', encoding='utf-8-sig') as target:
            writer = csv.DictWriter(target, fieldnames=GAUGE_CSV_FIELDS)
            writer.writeheader()
            writer.writerows(kept)
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()
    return removed


# ----------------------------------------------------------------------------
# Trend history helpers (same behaviour as WP810_dev.py)
# ----------------------------------------------------------------------------

_GAUGE_DURATION_RE = re.compile(
    r'\s*(\d+(?:\.\d+)?)\s*(s|sec|secs|second|seconds|m|min|mins|minute|minutes|'
    r'h|hr|hrs|hour|hours|d|day|days)?\s*', re.IGNORECASE)


def gauge_parse_duration_seconds(text: str) -> float:
    """Parse ``90 min``, ``2 h``, ``3 d`` or ``12 hours`` into seconds."""
    match = _GAUGE_DURATION_RE.fullmatch(text)
    if match is None:
        raise ValueError('Use a duration such as 30 min, 2 h, 3 d or 12 hours.')
    unit = (match.group(2) or 'min').lower()
    multiplier = {'d': 86400.0, 'h': 3600.0, 's': 1.0}.get(unit[0], 60.0)
    seconds = float(match.group(1)) * multiplier
    if not GAUGE_TREND_MIN_SECONDS <= seconds <= GAUGE_TREND_MAX_SECONDS:
        raise ValueError(f'View range must be between 1 minute and {CSV_RETENTION_DAYS} days.')
    return seconds


def gauge_format_duration(seconds: float) -> str:
    if seconds >= 2 * 86400 and seconds % 3600 == 0:
        return f'{seconds / 86400:g} d'
    if seconds >= 3600:
        return f'{seconds / 3600:g} h'
    if seconds >= 60:
        return f'{seconds / 60:g} min'
    return f'{seconds:g} s'


def line_gap_seconds(records: list) -> float:
    """Gap above which consecutive samples are not joined.

    Derived from the data (2.5 x the median sample spacing) so history
    recorded at another check interval is still drawn as a line, while a
    real outage stays broken.
    """
    stamps = [item[0] for item in records[-500:]]
    if len(stamps) < 3:
        return GAUGE_LINE_GAP_MIN_SECONDS
    spacing = sorted(b - a for a, b in zip(stamps, stamps[1:]) if b > a)
    if not spacing:
        return GAUGE_LINE_GAP_MIN_SECONDS
    median = spacing[len(spacing) // 2]
    return min(GAUGE_LINE_GAP_MAX_SECONDS, max(GAUGE_LINE_GAP_MIN_SECONDS, 2.5 * median))


class PilPainter:
    """Draw the trend chart into a Pillow image (Save Plot PNG, any platform)."""

    _FONT_FILES = {
        False: ('segoeui.ttf', 'arial.ttf', '/System/Library/Fonts/Supplemental/Arial.ttf',
                '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf'),
        True: ('segoeuib.ttf', 'arialbd.ttf', '/System/Library/Fonts/Supplemental/Arial Bold.ttf',
               '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf'),
    }
    _ANCHORS = {'nw': 'la', 'w': 'lm', 'e': 'rm', 'center': 'mm', 'n': 'ma', 's': 'ms', 'sw': 'ls', 'se': 'rs'}

    def __init__(self, width: int, height: int) -> None:
        self.image = Image.new('RGB', (int(width), int(height)), PANEL_BG)
        self.draw = ImageDraw.Draw(self.image)
        self._fonts: dict = {}

    def font(self, size: int, bold: bool = False):
        key = (size, bold)
        if key not in self._fonts:
            font = None
            for name in self._FONT_FILES[bold]:
                try:
                    font = ImageFont.truetype(name, int(size * 1.3))
                    break
                except OSError:
                    continue
            self._fonts[key] = font or ImageFont.load_default()
        return self._fonts[key]

    def rectangle(self, x0, y0, x1, y1, outline) -> None:
        self.draw.rectangle([x0, y0, x1, y1], outline=outline)

    def line(self, points, fill, width: int = 1, dash=None) -> None:
        if not dash:
            self.draw.line(list(points), fill=fill, width=width)
            return
        x0, y0, x1, y1 = points
        length = math.hypot(x1 - x0, y1 - y0)
        if length == 0:
            return
        on, off = dash
        pos = 0.0
        while pos < length:
            end = min(length, pos + on)
            self.draw.line([x0 + (x1 - x0) * pos / length, y0 + (y1 - y0) * pos / length,
                            x0 + (x1 - x0) * end / length, y0 + (y1 - y0) * end / length], fill=fill, width=width)
            pos += on + off

    def oval(self, x0, y0, x1, y1, fill) -> None:
        self.draw.ellipse([x0, y0, x1, y1], fill=fill)

    def text(self, x, y, text, anchor='nw', fill='black', size=9, bold=False, angle=0) -> None:
        font = self.font(size, bold)
        if not angle:
            self.draw.text((x, y), text, font=font, fill=fill, anchor=self._ANCHORS.get(anchor, 'la'))
            return
        box = self.draw.textbbox((0, 0), text, font=font)
        tile = Image.new('RGBA', (box[2] - box[0] + 4, box[3] - box[1] + 4), (0, 0, 0, 0))
        ImageDraw.Draw(tile).text((2 - box[0], 2 - box[1]), text, font=font, fill=fill)
        tile = tile.rotate(angle, expand=True)
        self.image.paste(tile, (int(x - tile.width / 2), int(y - tile.height / 2)), tile)


class CanvasPainter:
    """Same drawing interface on a Tk canvas."""

    def __init__(self, canvas) -> None:
        self.canvas = canvas

    def rectangle(self, x0, y0, x1, y1, outline) -> None:
        self.canvas.create_rectangle(x0, y0, x1, y1, outline=outline, width=1)

    def line(self, points, fill, width: int = 1, dash=None) -> None:
        if dash:
            self.canvas.create_line(*points, fill=fill, width=width, dash=dash)
        else:
            self.canvas.create_line(*points, fill=fill, width=width, smooth=False)

    def oval(self, x0, y0, x1, y1, fill) -> None:
        self.canvas.create_oval(x0, y0, x1, y1, fill=fill, outline='')

    def text(self, x, y, text, anchor='nw', fill='black', size=9, bold=False, angle=0) -> None:
        font = ('Segoe UI', size, 'bold') if bold else ('Segoe UI', size)
        try:
            self.canvas.create_text(x, y, text=text, anchor=anchor, fill=fill, font=font, angle=angle)
        except Exception:  # older Tk without rotated text
            self.canvas.create_text(x + 4, y, text=text, anchor=anchor, fill=fill, font=font)


def render_gauge_trend(painter, width: int, height: int, records: list, window_seconds: float,
                 gap_seconds: float | None = None, title: str = 'Facility inlet temperature vs. Time') -> None:
    """Draw one WP810-style subplot of ``(epoch, value)`` records (newest last)."""
    left, right = 68, width - 15
    top, bottom = 10, height - 32
    if right <= left or bottom - top < 30:
        return
    valid = [(t, v) for t, v in records if v is not None]
    max_points = max(int(right - left), 300)
    if gap_seconds is None:
        gap_seconds = line_gap_seconds(valid)
    line_gap = max(gap_seconds, window_seconds / max_points * 3)
    if valid:
        now = valid[-1][0]
        visible = [item for item in valid if item[0] >= now - window_seconds]
        segments = downsample_history_segments(visible, max_points, line_gap)
    else:
        now, segments = time.time(), []
    window_start = now - window_seconds

    painter.rectangle(left, top, right, bottom, outline=MUTED)
    for fraction in (0.25, 0.5, 0.75):
        y = top + (bottom - top) * fraction
        painter.line((left, y, right, y), fill=GRID, dash=(3, 4))
    painter.text(left + 8, top + 7, title, anchor='nw', fill=GAUGE_COLOR, size=9, bold=True)
    painter.text(14, (top + bottom) / 2, '°C', anchor='center', fill=MUTED, size=9, angle=90)
    if segments:
        values = [v for segment in segments for _, v in segment]
        low, high = min(values), max(values)
        padding = max((high - low) * 0.15, max(abs(low), abs(high), 1.0) * 0.02, 0.2)
        y_min, y_max = low - padding, high + padding
        for value, y in ((y_max, top), ((y_max + y_min) / 2, (top + bottom) / 2), (y_min, bottom)):
            painter.text(left - 7, y, f'{value:.1f}', anchor='e', fill=MUTED, size=9)
        x_scale = (right - left) / window_seconds
        y_scale = (bottom - top) / (y_max - y_min)
        for segment in segments:
            points = []
            for stamp, value in segment:
                points.extend((left + (stamp - window_start) * x_scale, bottom - (value - y_min) * y_scale))
            if len(points) >= 4:
                painter.line(points, fill=GAUGE_COLOR, width=2)
            else:
                painter.oval(points[0] - 3, points[1] - 3, points[0] + 3, points[1] + 3, fill=GAUGE_COLOR)
    else:
        painter.text((left + right) / 2, (top + bottom) / 2, 'Load a history CSV or start reading to show the trend',
                     anchor='center', fill=MUTED, size=10)
    for fraction, anchor in ((0.0, 'w'), (0.5, 'center'), (1.0, 'e')):
        painter.text(left + fraction * (right - left), height - 12,
                     format_axis_timestamp(window_start + fraction * window_seconds), anchor=anchor, fill=MUTED, size=9)


# ----------------------------------------------------------------------------
# Image analysis
# ----------------------------------------------------------------------------

def to_rgb(image) -> np.ndarray:
    """HxWx3 uint8 RGB array from a PIL image or array."""
    if hasattr(image, 'convert'):
        return np.asarray(image.convert('RGB'), dtype=np.uint8)
    array = np.asarray(image)
    if array.ndim != 3 or array.shape[2] < 3:
        raise ValueError('frame must be an RGB image')
    return np.ascontiguousarray(array[:, :, :3], dtype=np.uint8)


@lru_cache(maxsize=64)
def _ring_template(radius: float, ring_width: float = 0.32):
    """Zero-mean unit-norm template: +1 on the face annulus, -1 on the bezel, 0 elsewhere.

    The face centre (hubs, needle base) and the face/bezel transition are
    left out so needle position, hub size and blur do not bias the match.
    """
    outer = int(math.ceil(radius * (1 + ring_width) + 1))
    size = 2 * outer + 1
    ys, xs = np.ogrid[:size, :size]
    d = np.sqrt((xs - outer) ** 2 + (ys - outer) ** 2)
    template = np.zeros((size, size), dtype=np.float64)
    template[(d >= 0.40 * radius) & (d <= 0.86 * radius)] = 1.0
    template[(d >= 1.04 * radius) & (d <= (1 + ring_width) * radius)] = -1.0
    support = template != 0
    template[support] -= template[support].mean()
    template /= max(1e-6, float(np.sqrt((template ** 2).sum())))
    return template, support.astype(np.float64)


def _correlate(image: np.ndarray, kernel: np.ndarray) -> np.ndarray:
    """'Same'-size linear correlation through FFT."""
    ih, iw = image.shape
    kh, kw = kernel.shape
    fh, fw = ih + kh - 1, iw + kw - 1
    spectrum = np.fft.rfft2(image, s=(fh, fw)) * np.fft.rfft2(kernel[::-1, ::-1], s=(fh, fw))
    full = np.fft.irfft2(spectrum, s=(fh, fw))
    oy, ox = kh // 2, kw // 2
    return full[oy:oy + ih, ox:ox + iw]


def register_dial_candidates(gray: np.ndarray, min_radius_fraction=0.035, max_radius_fraction=0.28,
                             min_score=0.35, per_scale=3) -> list:
    """Multi-scale normalized cross-correlation with the ring template.

    Returns up to ``per_scale`` non-overlapping peaks per template radius as
    ``(cx, cy, face_radius, score)`` in ``gray`` coordinates, best first.
    Each window is normalised by its own mean and standard deviation, so
    exposure and reflections only lower the score.  Several candidates are
    kept because other round bright objects (the Camera app's shutter button)
    can outscore a low-contrast gauge; ``locate_dial_gray`` validates them.
    """
    height, width = gray.shape
    image = gray.astype(np.float64)
    squared = image ** 2
    r_min = max(4.0, min_radius_fraction * width)
    r_max = max(r_min + 1, max_radius_fraction * width)
    steps = max(6, int(round(math.log(r_max / r_min) / math.log(1.12))) + 1)
    candidates = []
    ys, xs = np.ogrid[:height, :width]
    for radius in np.geomspace(r_min, r_max, steps):
        template, support = _ring_template(round(float(radius), 1))
        if template.shape[0] >= min(height, width):
            break
        count = float(support.sum())
        numerator = _correlate(image, template)
        local_sum = _correlate(image, support)
        local_sq = _correlate(squared, support)
        # Flat windows have ~zero variance; FFT rounding noise divided by it
        # would give fake scores, so the local std is floored at 4 grey levels.
        variance = np.maximum(local_sq - local_sum ** 2 / count, count * 16.0)
        score = numerator / np.sqrt(variance)
        margin = template.shape[0] // 2
        score[:margin, :] = score[-margin:, :] = score[:, :margin] = score[:, -margin:] = -1
        for _ in range(per_scale):
            index = int(np.argmax(score))
            value = float(score.flat[index])
            if value < min_score:
                break
            cx, cy = index % width, index // width
            candidates.append((cx, cy, float(radius), value))
            score[(xs - cx) ** 2 + (ys - cy) ** 2 <= (1.2 * radius) ** 2] = -1  # suppress this peak
    candidates.sort(key=lambda c: c[3], reverse=True)
    return candidates


def register_dial(gray: np.ndarray, min_radius_fraction=0.035, max_radius_fraction=0.28, min_score=0.45):
    """Best single ring match ``(cx, cy, face_radius, score)`` or ``None`` (no validation)."""
    candidates = register_dial_candidates(gray, min_radius_fraction, max_radius_fraction, min_score, per_scale=1)
    return candidates[0] if candidates else None


def preview_box(gray: np.ndarray, chrome_level: float = 45.0, chrome_fraction: float = 0.75):
    """Bounding box ``(x0, y0, x1, y1)`` of the live video inside the Camera window.

    The Camera app letterboxes the video in near-black chrome that also holds
    its round shutter button.  Scanning inward from each edge, rows/columns
    that are almost entirely dark are chrome; the first mostly non-dark
    row/column marks the video edge.  Dark objects inside the video (the
    gauge bezel, the pipe flange) therefore cannot split the box.  Returns
    ``None`` when no letterbox is present.
    """
    height, width = gray.shape
    dark = gray <= chrome_level
    col_dark = dark.mean(axis=0) > chrome_fraction
    row_dark = dark.mean(axis=1) > chrome_fraction

    def inner_span(chrome):
        video = np.flatnonzero(~chrome)
        return (int(video[0]), int(video[-1]) + 1) if video.size else (0, 0)

    x0, x1 = inner_span(col_dark)
    y0, y1 = inner_span(row_dark)
    if x1 - x0 < 0.3 * width or y1 - y0 < 0.3 * height:
        return None
    if x0 == 0 and y0 == 0 and x1 == width and y1 == height:
        return None  # no letterbox: the whole frame is video
    return x0, y0, x1, y1


def dial_levels(gray: np.ndarray, cx: float, cy: float, radius: float) -> tuple[float, float, float]:
    """Median grey level of the face annulus, the bezel ring and the area just outside it."""
    r_out = 1.8 * radius
    x0, x1 = max(0, int(cx - r_out)), min(gray.shape[1], int(cx + r_out) + 1)
    y0, y1 = max(0, int(cy - r_out)), min(gray.shape[0], int(cy + r_out) + 1)
    patch = gray[y0:y1, x0:x1]
    ys, xs = np.ogrid[y0:y1, x0:x1]
    d = np.sqrt((xs - cx) ** 2 + (ys - cy) ** 2)

    def median(r0, r1):
        values = patch[(d >= r0 * radius) & (d <= r1 * radius)]
        return float(np.median(values)) if values.size else float('nan')

    return median(0.45, 0.80), median(1.08, 1.30), median(1.45, 1.80)


def plausible_gauge(gray: np.ndarray, cx: float, cy: float, radius: float, box=None) -> tuple[bool, str]:
    """Reject ring matches that are not the gauge.

    The gauge's dark bezel is surrounded by a brighter rim/panel, while the
    shutter button (and similar UI discs) sits in dark chrome, so the area
    outside the ring must be clearly brighter than the ring itself.
    """
    if box is not None:
        x0, y0, x1, y1 = box
        pad = 0.01 * gray.shape[1]
        if not (x0 - pad <= cx <= x1 + pad and y0 - pad <= cy <= y1 + pad):
            return False, 'outside the video preview'
    face, bezel, surround = dial_levels(gray, cx, cy, radius)
    if not (face - bezel >= 20):
        return False, f'face/bezel contrast too low ({face:.0f}/{bezel:.0f})'
    if not (surround - bezel >= 0.45 * (face - bezel)):
        return False, f'surroundings not brighter than the bezel ({surround:.0f} vs {bezel:.0f})'
    return True, 'ok'


def _refine_dial(gray: np.ndarray, cx: float, cy: float, outer: float, dark_threshold: float):
    """Refine centre/face radius from the inner bezel edge along 24 rays."""
    height, width = gray.shape
    count = 24
    angles = np.linspace(0, 2 * np.pi, count, endpoint=False)
    cos, sin = np.cos(angles), np.sin(angles)
    radius = None
    for _ in range(3):
        edges = {}
        radial = np.arange(0.35 * outer, 1.15 * outer, 1.0)
        run = max(3, int(0.08 * outer))
        for ray in range(count):
            xs = np.rint(cx + cos[ray] * radial).astype(int)
            ys = np.rint(cy + sin[ray] * radial).astype(int)
            valid = (xs >= 0) & (xs < width) & (ys >= 0) & (ys < height)
            if valid.sum() < run + 2:
                continue
            profile = gray[ys[valid], xs[valid]]
            is_dark = profile < dark_threshold
            r_valid = radial[valid]
            # Inner bezel edge: a bright sample followed by a dark run clearly
            # longer than a tick mark or the needle width, and only in the
            # outer part of the face (``outer`` = registered radius x 1.2).
            for index in range(1, len(profile) - run):
                if not is_dark[index - 1] and r_valid[index] > 0.7 * outer and is_dark[index:index + run].all():
                    edges[ray] = float(r_valid[index])
                    break
        if len(edges) < 8:
            return None
        radius = float(np.median(list(edges.values())))
        keep = {ray: r for ray, r in edges.items() if abs(r - radius) < 0.12 * radius}
        if len(keep) < 7:
            return None
        radius = float(np.median(list(keep.values())))
        # Centre from opposite-ray pairs (robust to a few missing rays).
        mid_x, mid_y = [], []
        for ray in range(count // 2):
            other = ray + count // 2
            if ray in keep and other in keep:
                mid_x.append(cx + (cos[ray] * keep[ray] + cos[other] * keep[other]) / 2)
                mid_y.append(cy + (sin[ray] * keep[ray] + sin[other] * keep[other]) / 2)
        if len(mid_x) < 3:
            return None
        cx, cy = float(np.median(mid_x)), float(np.median(mid_y))
        outer = radius * 1.2
    return cx, cy, radius


def locate_dial_candidates(gray: np.ndarray, limit: int = 3) -> list:
    """Validated gauge-face locations ``(cx, cy, face_radius)``, most likely first."""
    height, width = gray.shape
    if width < 80 or height < 80:
        return []
    scale = max(1, int(round(width / 400.0)))
    if scale > 1:
        # Box-average instead of decimating so thin bezels are not lost.
        h2, w2 = (height // scale) * scale, (width // scale) * scale
        small = gray[:h2, :w2].reshape(h2 // scale, scale, w2 // scale, scale).mean(axis=(1, 3))
    else:
        small = gray
    box = preview_box(gray)
    found = []
    for hx, hy, hr, _score in register_dial_candidates(small)[:15]:
        cx, cy, radius = (hx + 0.5) * scale, (hy + 0.5) * scale, hr * scale
        if any(math.hypot(cx - fx, cy - fy) < 0.8 * max(radius, fr) for fx, fy, fr in found):
            continue
        ok, _reason = plausible_gauge(gray, cx, cy, radius, box)
        if not ok:
            continue
        face_level, bezel_level, _ = dial_levels(gray, cx, cy, radius)
        refined = _refine_dial(gray, cx, cy, radius * 1.2, bezel_level + 0.4 * (face_level - bezel_level))
        if refined is not None:
            rcx, rcy, rr = refined
            if abs(rr - radius) <= 0.25 * radius and math.hypot(rcx - cx, rcy - cy) <= 0.25 * radius:
                cx, cy, radius = refined  # otherwise refinement wandered; keep the registration
        found.append((cx, cy, radius))
        if len(found) >= limit:
            break
    return found


def locate_dial_gray(gray: np.ndarray):
    """Find the gauge face in a float grey image -> (cx, cy, face_radius) or None."""
    candidates = locate_dial_candidates(gray, limit=1)
    return candidates[0] if candidates else None


def locate_dial(frame):
    return locate_dial_gray(to_rgb(frame).astype(np.float32).mean(axis=2))


def geometry(points):
    """Pivot plus ticks (low to high) -> angular interpolation table."""
    p = np.asarray(points, dtype=float)
    if p.ndim != 2 or p.shape[1] != 2 or len(p) < 4:
        raise ValueError('A pivot and at least three scale ticks are required.')
    delta = p[1:] - p[0]
    radii = np.linalg.norm(delta, axis=1)
    if radii.min() < 8:
        raise ValueError('Scale ticks must be at least 8 pixels from the pivot.')
    a = np.arctan2(delta[:, 1], delta[:, 0])
    span = (a[-1] - a[0]) % (2 * math.pi)
    mid = (a[1] - a[0]) % (2 * math.pi)
    direction = 1 if 0 < mid < span else -1
    offsets = ((a - a[0]) * direction) % (2 * math.pi)
    if not np.all(np.diff(offsets) > .04) or offsets[-1] > 5.8:
        raise ValueError('Invalid tick order: ticks must go from the lowest to the highest value.')
    return p[0], a[0], direction, offsets, radii


def detect(frame, calibration: dict):
    """Radial dark-line contrast with explicit red masking and ambiguity rejection.

    ``calibration`` needs absolute ``points`` (pivot first), ``values``,
    ``inner``, ``outer`` and optional ``flank`` / ``min_coverage``.
    Returns (value, quality, tip_xy, status); value None when not found.
    """
    center, start, direction, offsets, radii = geometry(calibration['points'])
    n = max(181, int(offsets[-1] * 180 / math.pi * 3))
    steps = np.linspace(0, offsets[-1], n)
    angles = start + direction * steps
    tick_radius = np.interp(steps, offsets, radii)
    r = tick_radius[:, None] * np.linspace(calibration['inner'], calibration['outer'], 90)
    x = np.rint(center[0] + np.cos(angles)[:, None] * r).astype(int)
    y = np.rint(center[1] + np.sin(angles)[:, None] * r).astype(int)
    rgb = to_rgb(frame).astype(np.float32)
    h, w = rgb.shape[:2]
    if x.min() < 0 or y.min() < 0 or x.max() >= w or y.max() >= h:
        return None, 0.0, None, 'Calibration outside captured image'
    gray = rgb.mean(axis=2)
    red = (rgb[:, :, 0] > rgb[:, :, 1] * 1.22) & (rgb[:, :, 0] > rgb[:, :, 2] * 1.22) & (rgb[:, :, 0] > 65)
    signal = gray[y, x]
    flank = calibration.get('flank', .15)
    sides = []
    for side in (-flank, flank):
        sx = np.clip(np.rint(center[0] + np.cos(angles + side)[:, None] * r).astype(int), 0, w - 1)
        sy = np.clip(np.rint(center[1] + np.sin(angles + side)[:, None] * r).astype(int), 0, h - 1)
        sides.append(gray[sy, sx])
    contrast = np.maximum(0, np.minimum(*sides) - signal)
    contrast[red[y, x]] = 0
    coverage = (contrast > 12).mean(axis=1)
    score = np.minimum(contrast, 100).mean(axis=1) * coverage
    best = int(np.argmax(score))
    rivals = score.copy()
    rivals[np.abs(steps - steps[best]) < 0.18] = 0
    quality = float(min(1, score[best] / 30) * max(0, 1 - rivals.max() / max(score[best], 1)))
    if score[best] < 8 or coverage[best] < calibration.get('min_coverage', .35) or quality < 0.18:
        return None, quality, None, 'Uncertain / black needle not found'
    value = float(np.interp(steps[best], offsets, calibration['values']))
    tip = (float(center[0] + math.cos(angles[best]) * tick_radius[best] * calibration['outer']),
           float(center[1] + math.sin(angles[best]) * tick_radius[best] * calibration['outer']))
    return value, quality, tip, 'Optical estimate'


def absolute_points(calibration: dict, dial) -> list:
    """Resolve stored (normalized or absolute) calibration to frame pixels."""
    pivot, ticks = calibration['pivot'], calibration['ticks']
    if calibration.get('frame', 'ring') == 'absolute':
        return [list(pivot)] + [list(t) for t in ticks]
    if dial is None:
        raise ValueError('Gauge dial not located in the camera image')
    cx, cy, radius = dial
    return [[cx + pivot[0] * radius, cy + pivot[1] * radius]] + [[cx + t[0] * radius, cy + t[1] * radius] for t in ticks]


def read_inlet(frame, calibration: dict | None = None) -> dict:
    """Read the FACILITY INLET black temperature needle from one frame.

    Returns dict(value, quality, status, dial, tip, points).
    """
    calibration = dict(GAUGE_DEFAULT_CALIBRATION, **(calibration or {}))
    rgb = to_rgb(frame)
    dials = [None]
    if calibration.get('frame', 'ring') != 'absolute':
        dials = locate_dial_candidates(rgb.astype(np.float32).mean(axis=2)) or [None]
    first = None
    for dial in dials:
        result = dict(value=None, quality=0.0, status='', dial=dial, tip=None, points=None)
        try:
            points = absolute_points(calibration, dial)
            value, quality, tip, status = detect(rgb, dict(calibration, points=points))
        except ValueError as exc:
            result['status'] = str(exc)
        else:
            result.update(value=value, quality=quality, tip=tip, status=status, points=points)
        if result['value'] is not None:
            return result
        first = first or result
    return first


def preview_is_live(before, after) -> bool:
    """A live preview shows sensor noise; identical or blank frames mean no video yet."""
    a, b = to_rgb(before).astype(np.int16), to_rgb(after).astype(np.int16)
    if a.shape != b.shape:
        return True
    if float(a.std()) < 4.0:
        return False
    return float(np.abs(a - b).mean()) > 0.05


def render_camera_window(video, width: int):
    """Wrap a frame in Microsoft-Camera-like black chrome with a white round shutter button."""
    height = round(width * 0.706)
    scene = Image.new('RGB', (width, height), (26, 26, 28))
    bx0, by0, bx1, by1 = int(0.045 * width), int(0.18 * height), int(0.91 * width), int(0.87 * height)
    fit = min((bx1 - bx0) / video.width, (by1 - by0) / video.height)  # keep aspect, like the Camera app
    vw, vh = max(1, int(video.width * fit)), max(1, int(video.height * fit))
    scene.paste(video.resize((vw, vh)), (bx0 + (bx1 - bx0 - vw) // 2, by0 + (by1 - by0 - vh) // 2))
    draw = ImageDraw.Draw(scene)
    cx, cy, r = 0.95 * width, 0.53 * height, 0.034 * width
    draw.ellipse([cx - r * 1.12, cy - r * 1.12, cx + r * 1.12, cy + r * 1.12], outline=(70, 140, 230), width=max(2, int(r * 0.08)))
    draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(245, 245, 245))
    draw.rectangle([cx - 0.25 * r, cy - 0.18 * r, cx + 0.2 * r, cy + 0.18 * r], outline=(40, 40, 40), width=max(1, int(r * 0.06)))
    for k, dy in enumerate((-2.6, 1.6, 2.6)):
        draw.ellipse([cx - 0.18 * r, cy + dy * r - 0.18 * r, cx + 0.18 * r, cy + dy * r + 0.18 * r], outline=(200, 200, 200), width=2)
    return scene


def draw_overlay(frame, result: dict, size: int = 600):
    """Annotated PIL image: dial circle, calibration points, detected needle."""
    image = Image.fromarray(to_rgb(frame))
    draw = ImageDraw.Draw(image)
    dial, points, tip = result.get('dial'), result.get('points'), result.get('tip')
    if dial:
        cx, cy, r = dial
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], outline=(0, 160, 255), width=2)
    if points:
        px, py = points[0]
        draw.ellipse([px - 4, py - 4, px + 4, py + 4], outline=(255, 200, 0), width=2)
        for tx, ty in points[1:]:
            draw.ellipse([tx - 3, ty - 3, tx + 3, ty + 3], outline=(255, 200, 0), width=2)
        if tip:
            draw.line([px, py, tip[0], tip[1]], fill=(0, 220, 60), width=3)
    if dial:
        cx, cy, r = dial
        box = 1.4 * r
        image = image.crop((int(cx - box), int(cy - box), int(cx + box), int(cy + box)))
    image.thumbnail((size, size))
    return image


def render_synthetic_gauge(temperature_c: float, pressure_bar: float = 2.0, size=(640, 420), dial=None):
    """Draw a test image resembling the FACILITY INLET combined gauge."""
    cx, cy, radius = dial or (330, 220, 130)
    image = Image.new('RGB', size, (198, 202, 196))
    draw = ImageDraw.Draw(image)
    draw.rectangle([0, 0, int(0.12 * size[0]), size[1]], fill=(28, 26, 24))
    ring = radius * 1.32
    draw.ellipse([cx - ring, cy - ring, cx + ring, cy + ring], fill=(24, 24, 24))
    draw.ellipse([cx - radius, cy - radius, cx + radius, cy + radius], fill=(240, 240, 238))
    pivot = (cx + GAUGE_DEFAULT_CALIBRATION['pivot'][0] * radius, cy + GAUGE_DEFAULT_CALIBRATION['pivot'][1] * radius)
    ticks = [(cx + t[0] * radius, cy + t[1] * radius) for t in GAUGE_DEFAULT_CALIBRATION['ticks']]
    _, start, direction, offsets, radii = geometry([pivot] + ticks)
    for value, offset, tick_r in zip(GAUGE_TEMPERATURE_VALUES, offsets, radii):
        angle = start + direction * offset
        draw.line([pivot[0] + math.cos(angle) * tick_r * 0.9, pivot[1] + math.sin(angle) * tick_r * 0.9,
                   pivot[0] + math.cos(angle) * tick_r * 1.05, pivot[1] + math.sin(angle) * tick_r * 1.05],
                  fill=(30, 30, 30), width=3)
        draw.text((pivot[0] + math.cos(angle) * radius * 0.55 - 8, pivot[1] + math.sin(angle) * radius * 0.55 - 6),
                  str(int(value)), fill=(40, 40, 40))
    angle = start + direction * float(np.interp(temperature_c, GAUGE_TEMPERATURE_VALUES, offsets))
    tip_r = float(np.interp(temperature_c, GAUGE_TEMPERATURE_VALUES, radii))
    needle_width = max(3, int(radius * 0.04))
    draw.line([pivot[0], pivot[1], pivot[0] + math.cos(angle) * tip_r, pivot[1] + math.sin(angle) * tip_r],
              fill=(20, 20, 20), width=needle_width)
    draw.ellipse([pivot[0] - 12, pivot[1] - 12, pivot[0] + 12, pivot[1] + 12], fill=(90, 92, 90))
    red_pivot = (cx, cy + 0.30 * radius)
    red_angle = math.pi - math.radians(180 - pressure_bar * 18.0)
    draw.line([red_pivot[0], red_pivot[1], red_pivot[0] + math.cos(red_angle) * radius * 0.6,
               red_pivot[1] + math.sin(red_angle) * radius * 0.6], fill=(232, 40, 30), width=needle_width)
    draw.ellipse([red_pivot[0] - 12, red_pivot[1] - 12, red_pivot[0] + 12, red_pivot[1] + 12], fill=(232, 40, 30))
    return image


# ----------------------------------------------------------------------------
# Self-test
# ----------------------------------------------------------------------------

def camera_gauge_self_test() -> None:
    import tempfile

    # Needle detector on a plain dial; red needle and blank frames rejected.
    cal = dict(points=[[160, 160], [50, 160], [160, 50], [270, 160]], values=[0, 60, 120], inner=.25, outer=.70)
    for value in (10, 30, 60, 90, 110):
        im = Image.new('RGB', (320, 320), 'white')
        d = ImageDraw.Draw(im)
        angle = math.pi + math.pi * value / 120
        d.line((160, 160, 160 + 92 * math.cos(angle), 160 + 92 * math.sin(angle)), fill='black', width=4)
        d.line((160, 160, 230, 110), fill='red', width=5)
        result = detect(np.asarray(im), cal)
        assert result[0] is not None and abs(result[0] - value) < 3, (value, result)
    assert detect(np.full((320, 320, 3), 255, dtype=np.uint8), cal)[0] is None
    im = Image.new('RGB', (320, 320), 'white')
    ImageDraw.Draw(im).line((160, 160, 160, 65), fill='red', width=5)
    assert detect(np.asarray(im), cal)[0] is None

    # Dial registration plus default calibration on synthetic inlet gauges.
    worst = 0.0
    for expected in (3, 7, 20, 45, 60, 95, 118):
        for dial in ((330, 220, 130), (400, 250, 170), (300, 200, 90)):
            r = read_inlet(render_synthetic_gauge(expected, size=(800, 500), dial=dial))
            assert r['value'] is not None, (expected, dial, r['status'])
            assert math.hypot(r['dial'][0] - dial[0], r['dial'][1] - dial[1]) < 3, (dial, r['dial'])
            worst = max(worst, abs(r['value'] - expected))
    assert worst < 3, worst
    assert read_inlet(Image.new('RGB', (640, 420), (0, 0, 0)))['value'] is None
    # Camera app scene: gauge inside the video, white round shutter button in the black chrome.
    for width in (1055, 1920, 2560):
        scene = render_camera_window(render_synthetic_gauge(20, size=(800, 500), dial=(300, 250, 90)), width)
        r = read_inlet(scene)
        assert r['value'] is not None and abs(r['value'] - 20) < 3, (width, r['status'], r['dial'])
        assert r['dial'][0] < 0.85 * width, ('shutter button chosen', width, r['dial'])
    # Real lab frame (if the fixture is shipped alongside): the gauge, not the shutter, is read.
    real = Path(__file__).resolve().parent / 'test_frames' / 'facility_inlet_camera_2026-09-22.jpg'
    if real.exists():
        frame = Image.open(real).convert('RGB')
        for width in (frame.width, 1440, 1920):
            scaled = frame.resize((width, round(frame.height * width / frame.width)), Image.BICUBIC)
            r = read_inlet(scaled)
            assert r['value'] is not None and 4.0 <= r['value'] <= 10.5, (width, r['value'], r['status'])
            assert 0.45 < r['dial'][0] / width < 0.62, ('wrong object located', width, r['dial'])
    blank = Image.new('RGB', (64, 48), (0, 0, 0))
    assert not preview_is_live(blank, blank)
    live = render_synthetic_gauge(20, size=(64, 48), dial=(32, 24, 12))
    assert preview_is_live(live, live.point(lambda v: min(255, v + 1)))

    # CSV conventions: header, append, load, and 30-day prune.
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / 'history.csv'
        old = datetime.now().astimezone() - timedelta(days=CSV_RETENTION_DAYS + 1)
        gauge_append_csv_row(path, gauge_csv_row(old.timestamp(), dict(value=11.0, quality=0.9, status='old')))
        gauge_append_csv_row(path, gauge_csv_row(time.time(), dict(value=12.5, quality=0.95, status='Optical estimate', dial=(1.0, 2.0, 3.0))))
        gauge_append_csv_row(path, gauge_csv_row(time.time(), None, error='Camera check failed'))
        assert path.read_text(encoding='utf-8-sig').splitlines()[0] == ','.join(GAUGE_CSV_FIELDS)
        records, skipped = gauge_load_csv_history(path)
        assert len(records) == 3 and skipped == 0 and records[1][1] == 12.5 and records[2][1] is None
        assert gauge_prune_csv_history(path) == 1
        assert len(gauge_load_csv_history(path)[0]) == 2
        legacy = Path(directory) / 'legacy.csv'
        legacy.write_text('timestamp,value,unit,quality,status,dial_center_x,dial_center_y,dial_radius,error\n'
                          f'{gauge_local_timestamp(time.time() - 60)},7.5,°C,0.9,Optical estimate,1,2,3,\n'
                          f'{gauge_local_timestamp(time.time())},7.7,°C,0.9,Optical estimate,1,2,3,\n', encoding='utf-8-sig')
        loaded, skipped = gauge_load_csv_history(legacy)
        assert [v for _, v, _ in loaded] == [7.5, 7.7] and skipped == 0
        assert gauge_prune_csv_history(legacy) == 0  # nothing old, but header migrated
        assert legacy.read_text(encoding='utf-8-sig').splitlines()[0] == ','.join(GAUGE_CSV_FIELDS)
        assert [v for _, v, _ in gauge_load_csv_history(legacy)[0]] == [7.5, 7.7]
        two_dial = Path(directory) / 'two_dial.csv'
        two_dial.write_text('timestamp,channel,name,value,unit,quality,status\n'
                            f'{gauge_local_timestamp(time.time())},1,Upper Temperature,8.1,°C,0.8,Auto\n'
                            f'{gauge_local_timestamp(time.time())},2,Upper Pressure,2.0,scale,0.8,Auto\n', encoding='utf-8-sig')
        assert [v for _, v, _ in gauge_load_csv_history(two_dial)[0]] == [8.1]
        shuffled = Path(directory) / 'shuffled.csv'
        for t, v in ((time.time(), 3.0), (time.time() - 600, 1.0), (time.time() - 300, 2.0)):
            gauge_append_csv_row(shuffled, gauge_csv_row(t, {'value': v, 'quality': 1.0, 'status': 'ok'}))
        assert [v for _, v, _ in gauge_load_csv_history(shuffled)[0]] == [1.0, 2.0, 3.0]

    # Settings: an old built-in calibration stored by an earlier version is ignored.
    with tempfile.TemporaryDirectory() as directory:
        cfg_path = Path(directory) / 'settings.json'
        cfg_path.write_text(json.dumps({'settings': {'interval_minutes': 5},
                                        'calibration': {'pivot': [0.0, -0.10], 'ticks': [[-0.8, -0.12]] * 5,
                                                        'note': 'approximate default from one reference frame; verify against the dial'}}),
                            encoding='utf-8')
        cfg = gauge_load_config(cfg_path)
        assert cfg['settings']['interval_minutes'] == 5 and cfg['calibration'] == GAUGE_DEFAULT_CALIBRATION
        cfg_path.write_text(json.dumps({'settings': {'interval_minutes': 10.0, 'settle_seconds': 5.0}}), encoding='utf-8')
        migrated = gauge_load_config(cfg_path)['settings']
        assert (migrated['interval_minutes'], migrated['settle_seconds']) == (15.0, 2.0), migrated
        cfg_path.write_text(json.dumps({'settings': {'interval_minutes': 20.0, 'settle_seconds': 5.0}}), encoding='utf-8')
        chosen = gauge_load_config(cfg_path)['settings']
        assert (chosen['interval_minutes'], chosen['settle_seconds']) == (20.0, 5.0), chosen
        gauge_save_config({'settings': dict(GAUGE_DEFAULT_SETTINGS), 'calibration': dict(GAUGE_DEFAULT_CALIBRATION)}, cfg_path)
        assert json.loads(cfg_path.read_text(encoding='utf-8')) == {'settings': {}}
        cfg_path.write_text(json.dumps({'settings': {'camera_open_timeout_seconds': 20.0}}), encoding='utf-8')
        assert gauge_load_config(cfg_path)['settings']['camera_open_timeout_seconds'] == GAUGE_DEFAULT_SETTINGS['camera_open_timeout_seconds']
        custom = dict(GAUGE_DEFAULT_CALIBRATION, pivot=[0.01, -0.05], note='site calibration 2026-09-30')
        gauge_save_config({'settings': cfg['settings'], 'calibration': custom}, cfg_path)
        assert gauge_load_config(cfg_path)['calibration']['pivot'] == [0.01, -0.05]
        gauge_save_config({'settings': cfg['settings'], 'calibration': dict(GAUGE_DEFAULT_CALIBRATION)}, cfg_path)
        assert 'calibration' not in json.loads(cfg_path.read_text(encoding='utf-8'))

    # Trend helpers and PNG rendering.
    assert gauge_parse_duration_seconds('2 h') == 7200 and gauge_parse_duration_seconds('3 d') == 3 * 86400
    assert gauge_parse_duration_seconds('90 min') == 5400
    for bad in ('0.5 min', '31 d', 'abc'):
        try:
            gauge_parse_duration_seconds(bad)
            raise AssertionError(bad)
        except ValueError:
            pass
    assert gauge_format_duration(7200) == '2 h' and gauge_format_duration(3 * 86400) == '3 d'
    base = time.time()
    records = [(base + i * 600, 20.0 + (i % 5)) for i in range(50)]
    records += [(base + 50 * 600 + 7200 + i * 600, 22.0) for i in range(10)]
    assert 1400 <= line_gap_seconds(records) <= 1600
    segments = downsample_history_segments(records, 20, line_gap_seconds(records))
    assert len(segments) == 2 and sum(len(seg) for seg in segments) <= 22
    start = parse_history_range_text(datetime.fromtimestamp(base).strftime('%Y-%m-%d %H:%M'))
    end = parse_history_range_text(datetime.fromtimestamp(base + 3000).strftime('%Y-%m-%d %H:%M'), inclusive_end=True)
    assert len(filter_history_range(records, start, end)) == 6
    painter = PilPainter(900, 300)
    render_gauge_trend(painter, 900, 300, records, 24 * 3600)
    assert painter.image.size == (900, 300)
    print(f'Camera Gauge PASS: needle detector; dial registered and read on 21 synthetic frames (max error {worst:.1f} °C); '
          'shutter button rejected in Camera-window scenes; real lab frame read; blank frame rejected; '
          'preview liveness; CSV; trend helpers and PNG rendering.')


# ----------------------------------------------------------------------------
# Windows Camera app control (activate / minimize only)
# ----------------------------------------------------------------------------

class WindowsCamera:
    """Only activate/minimize Camera; never interact with any instrument controls."""

    PACKAGE_FAMILY = 'microsoft.windowscamera_8wekyb3d8bbwe'

    def __init__(self) -> None:
        if sys.platform != 'win32':
            raise RuntimeError('Scheduled Camera opening requires Windows.')
        import ctypes
        from ctypes import wintypes
        self.ct, self.wintypes = ctypes, wintypes
        u = self.u = ctypes.windll.user32
        self.callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        u.EnumWindows.argtypes = [self.callback_type, wintypes.LPARAM]
        u.IsWindowVisible.argtypes = [wintypes.HWND]
        u.IsWindow.argtypes = [wintypes.HWND]
        u.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        u.SetForegroundWindow.argtypes = [wintypes.HWND]
        u.GetForegroundWindow.restype = wintypes.HWND
        u.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        u.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
        u.EnumChildWindows.argtypes = [wintypes.HWND, self.callback_type, wintypes.LPARAM]
        u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        u.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        u.GetAncestor.restype = wintypes.HWND
        u.IsIconic.argtypes = [wintypes.HWND]
        k = self.k = ctypes.windll.kernel32
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.OpenProcess.restype = wintypes.HANDLE
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        k.GetPackageFamilyName.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.UINT), wintypes.LPWSTR]
        k.GetPackageFamilyName.restype = wintypes.LONG
        self.dwm = ctypes.windll.dwmapi
        self.dwm.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        self.dwm.DwmGetWindowAttribute.restype = wintypes.LONG
        self.hwnd = None

    def camera_process(self, hwnd, cache: dict) -> bool:
        """True only for the Microsoft Camera package (no title-based guess)."""
        pid = self.wintypes.DWORD()
        self.u.GetWindowThreadProcessId(hwnd, self.ct.byref(pid))
        if pid.value in cache:
            return cache[pid.value]
        camera = False
        handle = self.k.OpenProcess(0x1000, False, pid.value)
        if handle:
            try:
                size = self.wintypes.UINT(0)
                if self.k.GetPackageFamilyName(handle, self.ct.byref(size), None) == 122 and 0 < size.value < 4096:
                    buf = self.ct.create_unicode_buffer(size.value)
                    if self.k.GetPackageFamilyName(handle, self.ct.byref(size), buf) == 0:
                        camera = buf.value.casefold() == self.PACKAGE_FAMILY
            finally:
                self.k.CloseHandle(handle)
        cache[pid.value] = camera
        return camera

    @staticmethod
    def choose_window(candidates: list, foreground, previous):
        """Prefer active/remembered app surface, then a visible main window."""
        eligible = [c for c in candidates if not c['cloaked'] or c['iconic']]
        if not eligible:
            return None
        chosen = max(eligible, key=lambda c: (c['hwnd'] == foreground, c['hwnd'] == previous,
                                              not c['iconic'], c['area'], -c['hwnd']))
        return chosen['hwnd']

    def find(self):
        matches, cache = {}, {}

        def visit(hwnd, _param):
            if not self.u.IsWindowVisible(hwnd):
                return True
            owned = [self.camera_process(hwnd, cache)]
            if not owned[0]:
                def child(ch, _arg):
                    if self.camera_process(ch, cache):
                        owned[0] = True
                    return not owned[0]
                self.u.EnumChildWindows(hwnd, self.callback_type(child), 0)
            if not owned[0]:
                return True
            rect = self.wintypes.RECT()
            if not self.u.GetClientRect(hwnd, self.ct.byref(rect)):
                return True
            area = max(0, rect.right - rect.left) * max(0, rect.bottom - rect.top)
            iconic = bool(self.u.IsIconic(hwnd))
            if area < 10000 and not iconic:
                return True
            cloaked = self.wintypes.DWORD(0)
            self.dwm.DwmGetWindowAttribute(hwnd, 14, self.ct.byref(cloaked), self.ct.sizeof(cloaked))
            matches[hwnd] = dict(hwnd=hwnd, area=area, iconic=iconic, cloaked=bool(cloaked.value))
            return True

        self.u.EnumWindows(self.callback_type(visit), 0)
        foreground = self.u.GetForegroundWindow()
        foreground = self.u.GetAncestor(foreground, 2) or foreground
        self.hwnd = self.choose_window(list(matches.values()), foreground, self.hwnd)
        return self.hwnd

    def launch(self) -> None:
        if not self.find():
            os.startfile('microsoft.windows.camera:')

    def show(self) -> bool:
        if not self.find():
            return False
        self.u.ShowWindow(self.hwnd, 9)  # SW_RESTORE
        self.u.ShowWindow(self.hwnd, 3)  # SW_MAXIMIZE keeps enough pixels on the dial
        self.u.SetForegroundWindow(self.hwnd)
        return True

    def foreground(self) -> bool:
        active = self.u.GetForegroundWindow()
        return bool(self.hwnd and (self.u.GetAncestor(active, 2) or active) == self.hwnd)

    def minimize(self) -> None:
        if self.hwnd and self.u.IsWindow(self.hwnd):
            self.u.ShowWindow(self.hwnd, 6)  # SW_MINIMIZE

    def capture_region(self) -> dict:
        if not self.foreground():
            raise RuntimeError('Camera lost foreground; refusing desktop capture.')
        rect, origin = self.wintypes.RECT(), self.wintypes.POINT(0, 0)
        if not self.u.GetClientRect(self.hwnd, self.ct.byref(rect)) or not self.u.ClientToScreen(self.hwnd, self.ct.byref(origin)):
            raise RuntimeError('Cannot determine Camera client area.')
        width, height = rect.right - rect.left, rect.bottom - rect.top
        if width < 100 or height < 100:
            raise RuntimeError('Camera window is minimized or too small.')
        return dict(left=origin.x, top=origin.y, width=width, height=height)


# ----------------------------------------------------------------------------
# GUI
# ----------------------------------------------------------------------------


def gray_out_close_button(root) -> bool:
    """Disable and grey the title-bar X through the Windows system menu.

    Returns True when the button was greyed.  On other platforms only the
    WM_DELETE_WINDOW protocol guard applies.
    """
    if sys.platform != 'win32':
        return False
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetParent(root.winfo_id()) or root.winfo_id()
        menu = user32.GetSystemMenu(hwnd, False)
        if not menu:
            return False
        SC_CLOSE, MF_BYCOMMAND, MF_GRAYED, MF_DISABLED = 0xF060, 0x0000, 0x0001, 0x0002
        user32.EnableMenuItem(menu, SC_CLOSE, MF_BYCOMMAND | MF_GRAYED | MF_DISABLED)
        user32.DrawMenuBar(hwnd)
        return True
    except Exception:  # noqa: BLE001 - cosmetic; the protocol guard still applies
        return False


def install_guarded_exit(root, close_callback, app_name: str) -> None:
    """Make the window's X button grey and inert; exit only via Program > Exit."""
    def confirmed_exit() -> None:
        if messagebox.askyesno('Exit', f'Stop {app_name} and close the window?'):
            close_callback()

    root.protocol('WM_DELETE_WINDOW', lambda: None)  # Alt+F4 / X do nothing
    menubar = tk.Menu(root)
    program = tk.Menu(menubar, tearoff=0)
    program.add_command(label='Exit (confirm)', command=confirmed_exit)
    menubar.add_cascade(label='Program', menu=program)
    root.configure(menu=menubar)
    root.guarded_exit = confirmed_exit
    # The system menu exists only once the window is mapped; re-apply on
    # every map so a restore after minimize keeps the button grey.
    root.after(200, lambda: gray_out_close_button(root))
    root.bind('<Map>', lambda _e: gray_out_close_button(root), add='+')


class CameraGaugeApp:
    """Single-window monitor: live frame + readout on top, WP810-style trend below."""

    STAMP = '%Y-%m-%d %H:%M:%S'

    def __init__(self, root: tk.Tk, parent: tk.Misc | None = None) -> None:
        self.root = root
        self.container = parent if parent is not None else root
        if parent is None:
            root.title('Camera Gauge Monitor — Facility Inlet Temperature')
            root.geometry('1100x860')
            root.minsize(900, 680)
            root.configure(bg=APP_BG)
        try:
            import mss  # screen capture; imported here so the page reports a clear error
            self.capture = mss.mss()
            self.capture_error = ''
        except Exception as exc:  # noqa: BLE001 - shown when a check is started
            self.capture = None
            self.capture_error = f'mss is not installed ({exc}); run: py -3.13 -m pip install mss'
        self.config = gauge_load_config(GAUGE_SETTINGS_PATH)
        settings = self.config['settings']
        self.csv_path = Path(settings.get('csv_path') or GAUGE_DEFAULT_CSV_PATH).expanduser()
        self.last_csv_prune = time.monotonic()
        self.csv_notice = ''

        # Camera reading state
        self.frame = None            # last captured frame (numpy RGB)
        self.result: dict | None = None
        self.running = False
        self.one_shot = False
        self.camera = None
        self.camera_stage = None     # None | opening | warming | verifying | ready
        self.camera_started = 0.0
        self.camera_ready = 0.0
        self.camera_last_launch = 0.0
        self.next_camera = 0.0
        self.previous_preview = None

        # Trend state
        self.history: list = []                       # loaded CSV (epoch, value, status)
        self.live_history: deque = deque(maxlen=GAUGE_LIVE_BUFFER_POINTS)   # this session's (epoch, value)
        self.chart_mode = 'history'
        self.view_window_seconds = GAUGE_DEFAULT_VIEW_SECONDS
        self.timed_view_window_seconds = GAUGE_DEFAULT_VIEW_SECONDS
        self.history_all_mode = False
        self.history_window = None

        self.status = tk.StringVar(value='Press Start to open Camera, read the FACILITY INLET temperature and minimize Camera again.')
        self.chart_mode_var = tk.StringVar(value='History View')
        self.view_duration_var = tk.StringVar(value=gauge_format_duration(GAUGE_DEFAULT_VIEW_SECONDS))
        self.interval_var = tk.StringVar(value=f"{float(settings['interval_minutes']):g}")
        self.settle_var = tk.StringVar(value=f"{float(settings['settle_seconds']):g}")

        self._build_ui()
        try:
            removed = gauge_prune_csv_history(self.csv_path)
            if removed:
                self.csv_notice = f'Removed {removed} CSV rows older than {CSV_RETENTION_DAYS} days.'
        except (OSError, csv.Error) as exc:
            self.csv_notice = f'CSV prune skipped: {exc}'
        self._load_startup_history()
        if self.csv_notice:
            self.status.set(self.status.get() + ' | ' + self.csv_notice)
        # The title-bar close button is disabled so the monitor cannot be shut by
        # accident; exit only through the menu with confirmation.
        if parent is None:
            install_guarded_exit(root, self.close, 'Camera Gauge Monitor')
        self.tick()

    # ----- UI construction -----
    def _build_ui(self) -> None:
        root = self.container

        top = ttk.Frame(root, padding=10)
        top.pack(fill='x')
        ttk.Label(top, text='Facility Inlet Temperature', font=('Arial', 22, 'bold')).pack(side='left')
        for text, command in (('Start', self.start), ('Read Now', self.read_now), ('Stop', self.stop)):
            ttk.Button(top, text=text, command=command).pack(side='left', padx=5)
        ttk.Label(top, text='every').pack(side='left', padx=(12, 2))
        ttk.Entry(top, textvariable=self.interval_var, width=5).pack(side='left')
        ttk.Label(top, text='min   preview wait').pack(side='left', padx=2)
        ttk.Entry(top, textvariable=self.settle_var, width=4).pack(side='left')
        ttk.Label(top, text='s').pack(side='left', padx=(2, 0))

        body = ttk.Frame(root)
        body.pack(fill='both', expand=True, padx=10)
        monitor = ttk.Frame(body)
        monitor.pack(side='top', fill='both', expand=True)
        self.preview = tk.Canvas(monitor, bg='#20262e', highlightthickness=0)
        self.preview.pack(side='left', fill='both', expand=True)
        right = ttk.Frame(monitor, padding=12)
        right.pack(side='right', fill='y')
        ttk.Label(right, text='FACILITY INLET (black needle, °C)').pack(anchor='w', pady=(8, 0))
        self.readout = ttk.Label(right, text='--', font=('Arial', 44, 'bold'), foreground=GAUGE_COLOR)
        self.readout.pack(anchor='w')
        self.read_time = ttk.Label(right, text='No reading yet', font=('Arial', 11, 'bold'))
        self.read_time.pack(anchor='w')
        self.quality = ttk.Label(right, text='', font=('Arial', 9), wraplength=260)
        self.quality.pack(anchor='w')
        self.next_label = ttk.Label(right, text='', font=('Arial', 9))
        self.next_label.pack(anchor='w', pady=(6, 0))
        ttk.Label(right, wraplength=260, text=(
            'Each check: open Camera, wait for the\nlive preview, read the temperature,\n'
            'append CSV, minimize Camera.\nRed pressure needle is ignored.\n'
            'Optical estimate only.\nValue stays until the next check.')).pack(anchor='w', pady=12)

        chart_panel = ttk.Frame(body, padding=(0, 8, 0, 0))
        # Reserve the trend area before the expanding preview, so a short screen
        # shrinks the camera picture rather than clipping the chart's time axis.
        chart_panel.pack(side='bottom', fill='x', before=monitor)
        header = ttk.Frame(chart_panel)
        header.pack(fill='x')
        ttk.Label(header, text='Trend History').pack(side='left')
        self.chart_mode_label = tk.Label(header, textvariable=self.chart_mode_var, fg=GAUGE_COLOR, bg=APP_BG,
                                         font=('Segoe UI', 9, 'bold'), padx=8)
        self.chart_mode_label.pack(side='left')
        ttk.Button(header, text='Apply', command=self.apply_view_duration).pack(side='right', padx=(6, 0))
        combo = ttk.Combobox(header, textvariable=self.view_duration_var, values=GAUGE_TREND_PRESETS, width=9)
        combo.pack(side='right')
        combo.bind('<<ComboboxSelected>>', self.apply_view_duration)
        combo.bind('<Return>', self.apply_view_duration)
        ttk.Label(header, text='View range:').pack(side='right', padx=(0, 6))
        ttk.Button(header, text='Save Plot PNG', command=self.save_plot_png).pack(side='right', padx=(0, 12))
        ttk.Button(header, text='Load History', command=self.open_history_loader).pack(side='right', padx=(0, 8))
        ttk.Button(header, text='Live Display', command=self.show_live_display).pack(side='right', padx=(0, 8))
        self.plot = tk.Canvas(chart_panel, bg=PANEL_BG, highlightthickness=0, height=210)
        self.plot.pack(fill='x', pady=(4, 0))
        self.plot.bind('<Configure>', lambda _e: self.draw_chart())
        ttk.Label(root, textvariable=self.status, wraplength=1050, padding=8).pack(fill='x')

    # ----- settings -----
    def settings(self) -> dict:
        try:
            interval, settle = float(self.interval_var.get()), float(self.settle_var.get())
            if interval < 0.5 or settle < 0:
                raise ValueError
        except ValueError:
            raise ValueError('Interval must be >= 0.5 min and preview wait >= 0 s.') from None
        self.config['settings'].update(interval_minutes=interval, settle_seconds=settle)
        return self.config['settings']

    def persist(self) -> None:
        gauge_save_config(self.config, GAUGE_SETTINGS_PATH)

    # ----- trend history (WP810 behaviour) -----
    def active_chart_records(self) -> list:
        return list(self.live_history) if self.chart_mode == 'live' else [(t, v) for t, v, _ in self.history]

    def set_chart_mode(self, mode: str) -> None:
        self.chart_mode = mode
        live = mode == 'live'
        self.chart_mode_var.set('Live View' if live else 'History View')
        self.chart_mode_label.configure(fg=GAUGE_LIVE_COLOR if live else GAUGE_COLOR)

    def _load_startup_history(self) -> None:
        """Show the last logged value and the complete CSV history."""
        if not self.csv_path.exists():
            return
        if not self.load_history_path(self.csv_path, show_errors=False, show_all=True, announce=False):
            return
        last = next(((t, v, st) for t, v, st in reversed(self.history) if v is not None), None)
        if last:
            self.readout.configure(text=f'{last[1]:.1f} °C')
            self.read_time.configure(text=datetime.fromtimestamp(last[0]).strftime(self.STAMP) + ' (previous session)')
            self.quality.configure(text=last[2])

    def install_history_records(self, records: list, source_path: Path, *, skipped: int, show_all: bool, announce: bool) -> None:
        self.history = list(records)
        self.set_chart_mode('history')
        if show_all:
            self.history_all_mode = True
            self.view_window_seconds = max(records[-1][0] - records[0][0], GAUGE_TREND_MIN_SECONDS)
            self.view_duration_var.set('All CSV')
        else:
            self.history_all_mode = False
            self.view_window_seconds = self.timed_view_window_seconds
            self.view_duration_var.set(gauge_format_duration(self.view_window_seconds))
        if announce:
            first = datetime.fromtimestamp(records[0][0]).strftime(self.STAMP)
            last = datetime.fromtimestamp(records[-1][0]).strftime(self.STAMP)
            text = f'History loaded: {len(records)} rows, {first} to {last}, {source_path.name}'
            if skipped:
                text += f' (skipped {skipped} invalid rows)'
            self.status.set(text)
        self.draw_chart()

    def load_history_path(self, path: Path, *, show_errors: bool, show_all: bool, announce: bool) -> bool:
        try:
            records, skipped = gauge_load_csv_history(path)
            if not records:
                raise ValueError('History CSV contains no records')
        except (OSError, csv.Error, ValueError) as exc:
            if show_errors:
                messagebox.showerror('History CSV Error', str(exc))
            else:
                self.csv_notice = (self.csv_notice + ' | ' if self.csv_notice else '') + f'History CSV not loaded: {exc}'
            return False
        self.install_history_records(records, path, skipped=skipped, show_all=show_all, announce=announce)
        return True

    def apply_view_duration(self, _event=None) -> None:
        requested = self.view_duration_var.get().strip()
        if requested.casefold() == 'all csv':
            # Reload the file so rows written since the last load are included.
            if self.csv_path.is_file() and self.load_history_path(self.csv_path, show_errors=True, show_all=True, announce=False):
                return
            if not self.history:
                messagebox.showwarning('No History Data', 'No history CSV is available yet.')
                self.view_duration_var.set(gauge_format_duration(self.timed_view_window_seconds))
                return
            self.set_chart_mode('history')
            self.history_all_mode = True
            self.view_window_seconds = max(self.history[-1][0] - self.history[0][0], GAUGE_TREND_MIN_SECONDS)
            self.view_duration_var.set('All CSV')
            self.draw_chart()
            return
        try:
            seconds = gauge_parse_duration_seconds(requested)
        except ValueError as exc:
            messagebox.showwarning('Invalid View Range', str(exc))
            self.view_duration_var.set('All CSV' if self.history_all_mode else gauge_format_duration(self.timed_view_window_seconds))
            return
        self.history_all_mode = False
        self.view_window_seconds = self.timed_view_window_seconds = seconds
        self.view_duration_var.set(gauge_format_duration(seconds))
        self.draw_chart()

    def show_live_display(self) -> None:
        if not self.live_history:
            messagebox.showinfo('Live Display', 'No readings in this session yet. Press Start or Read Now and wait for the first reading.')
            return
        self.set_chart_mode('live')
        self.history_all_mode = False
        self.view_window_seconds = self.timed_view_window_seconds
        self.view_duration_var.set(gauge_format_duration(self.view_window_seconds))
        self.draw_chart()

    def open_history_loader(self) -> None:
        if self.history_window is not None and self.history_window.winfo_exists():
            self.history_window.deiconify()
            self.history_window.lift()
            self.history_window.focus_force()
            return
        try:
            records, skipped = gauge_load_csv_history(self.csv_path)
            if not records:
                raise ValueError('History CSV contains no records')
        except (OSError, csv.Error, ValueError) as exc:
            messagebox.showerror('History CSV Error', str(exc))
            return
        window = tk.Toplevel(self.root)
        self.history_window = window
        window.title('Load History Range')
        window.geometry('680x245')
        window.minsize(600, 225)
        window.transient(self.root)
        start_var, end_var = tk.StringVar(), tk.StringVar()
        available_start = datetime.fromtimestamp(records[0][0]).astimezone()
        available_end = datetime.fromtimestamp(records[-1][0]).astimezone()

        def fill_complete_range() -> None:
            start_var.set(available_start.strftime('%Y-%m-%d %H:%M'))
            end_var.set(available_end.strftime('%Y-%m-%d %H:%M'))

        def close_window() -> None:
            self.history_window = None
            window.destroy()

        def load_selected_range() -> None:
            try:
                start_epoch = parse_history_range_text(start_var.get())
                end_epoch = parse_history_range_text(end_var.get(), inclusive_end=True)
                selected = filter_history_range(records, start_epoch, end_epoch)
            except ValueError as exc:
                messagebox.showwarning('Invalid History Range', str(exc), parent=window)
                return
            self.install_history_records(selected, self.csv_path, skipped=skipped, show_all=True, announce=True)
            close_window()

        buttons = ttk.Frame(window, padding=(12, 6))
        buttons.pack(side='bottom', fill='x')
        ttk.Button(buttons, text='Full Range', command=fill_complete_range).pack(side='left')
        ttk.Button(buttons, text='Close', command=close_window).pack(side='right')
        ttk.Button(buttons, text='Load Selected', command=load_selected_range).pack(side='right', padx=(0, 8))
        form = ttk.Frame(window, padding=(14, 10))
        form.pack(fill='both', expand=True)
        ttk.Label(form, text='History CSV').grid(row=0, column=0, sticky='w')
        path_entry = ttk.Entry(form)
        path_entry.grid(row=0, column=1, columnspan=3, sticky='ew', padx=(10, 0))
        path_entry.insert(0, str(self.csv_path))
        path_entry.configure(state='readonly')
        ttk.Label(form, text='Available').grid(row=1, column=0, sticky='w', pady=(10, 0))
        ttk.Label(form, text=f'{available_start:%Y-%m-%d %H:%M:%S}  to  {available_end:%Y-%m-%d %H:%M:%S}  ({len(records)} rows)'
                  ).grid(row=1, column=1, columnspan=3, sticky='w', padx=(10, 0), pady=(10, 0))
        ttk.Label(form, text='Start').grid(row=2, column=0, sticky='w', pady=(12, 0))
        ttk.Entry(form, textvariable=start_var, width=20).grid(row=2, column=1, sticky='w', padx=(10, 20), pady=(12, 0))
        ttk.Label(form, text='End').grid(row=2, column=2, sticky='w', pady=(12, 0))
        ttk.Entry(form, textvariable=end_var, width=20).grid(row=2, column=3, sticky='w', padx=(10, 0), pady=(12, 0))
        ttk.Label(form, foreground=MUTED, text='Format: YYYY-MM-DD HH:MM · End minute included · Camera checks and CSV logging continue.'
                  ).grid(row=3, column=0, columnspan=4, sticky='w', pady=(10, 0))
        form.columnconfigure(1, weight=1)
        form.columnconfigure(3, weight=1)
        fill_complete_range()
        window.protocol('WM_DELETE_WINDOW', close_window)
        window.bind('<Return>', lambda _e: load_selected_range())

    def save_plot_png(self) -> None:
        if not self.active_chart_records():
            messagebox.showwarning('No Plot Data', 'Load history data or take a reading before saving the plot.')
            return
        filename = filedialog.asksaveasfilename(
            title='Save Current Trend Plot', defaultextension='.png',
            filetypes=(('PNG Image', '*.png'), ('All Files', '*.*')), initialdir=str(self.csv_path.parent),
            initialfile=datetime.now().strftime('Camera_Gauge_trend_%Y%m%d_%H%M.png'))
        if not filename:
            return
        try:
            self.render_plot_png(Path(filename))
        except (OSError, ValueError) as exc:
            messagebox.showerror('Save Plot Error', str(exc))
            return
        self.status.set(f'Saved current trend plot: {filename}')

    def render_plot_png(self, destination: Path) -> None:
        width, height = max(self.plot.winfo_width(), 900), max(self.plot.winfo_height(), 300)
        painter = PilPainter(width, height)
        render_gauge_trend(painter, width, height, self.active_chart_records(), self.view_window_seconds)
        painter.image.save(destination)

    def draw_chart(self) -> None:
        self.plot.delete('all')
        width, height = self.plot.winfo_width(), self.plot.winfo_height()
        if width <= 1 or height <= 1:  # not mapped yet; <Configure> redraws later
            width, height = int(float(self.plot.cget('width')) or 600), int(float(self.plot.cget('height')) or 210)
        width = max(width, 300)
        render_gauge_trend(CanvasPainter(self.plot), width, height, self.active_chart_records(), self.view_window_seconds)

    # ----- CSV -----
    def append_csv(self, now: float, result: dict | None, error: str = '') -> None:
        try:
            gauge_append_csv_row(self.csv_path, gauge_csv_row(now, result, error))
            if time.monotonic() - self.last_csv_prune >= CSV_PRUNE_INTERVAL_SECONDS:
                self.last_csv_prune = time.monotonic()
                removed = gauge_prune_csv_history(self.csv_path)
                if removed:
                    self.status.set(self.status.get() + f' | Removed {removed} CSV rows older than {CSV_RETENTION_DAYS} days.')
        except (OSError, csv.Error) as exc:
            self.status.set(self.status.get() + ' | CSV error: ' + str(exc))

    # ----- scheduling -----
    def _prepare_start(self, title: str) -> bool:
        try:
            self.settings()
            if self.capture is None:
                raise RuntimeError(self.capture_error)
            if self.camera is None:
                self.camera = WindowsCamera()
        except Exception as exc:  # noqa: BLE001 - shown to the user
            messagebox.showerror(title, str(exc))
            return False
        self.persist()
        return True

    def start(self) -> None:
        if not self._prepare_start('Start'):
            return
        self.running, self.one_shot, self.next_camera = True, False, 0.0
        self.status.set('Scheduled: open Camera, wait for the preview, read and log, then minimize. First check now.')

    def read_now(self) -> None:
        if self.camera_stage or not self._prepare_start('Read Now'):
            return
        self.one_shot = not self.running
        self.running, self.next_camera = True, 0.0

    def stop(self) -> None:
        self.running = self.one_shot = False
        if self.camera_stage:
            self.finish_camera()
        self.status.set('Stopped. Displayed reading is not live.')

    # ----- camera cycle -----
    def grab(self) -> np.ndarray:
        region = self.camera.capture_region()
        shot = self.capture.grab(region)
        if not self.camera.foreground():
            raise RuntimeError('Camera lost foreground during capture; frame discarded.')
        return np.asarray(Image.frombytes('RGB', shot.size, shot.rgb))

    def prepare_camera(self) -> bool:
        """State machine: opening -> warming -> verifying live preview -> ready."""
        now = time.monotonic()
        settings = self.config['settings']
        if self.camera_stage is None:
            if now < self.next_camera:
                return False
            self.camera_started = now
            self.camera_last_launch = now
            self.camera_stage = 'opening'
            self.camera.launch()  # the host window is left where it is
        if self.camera_stage == 'opening':
            if self.camera.show():
                self.camera_stage = 'warming'
                self.camera_ready = now + float(settings['settle_seconds'])
                return False
            waited = now - self.camera_started
            if waited > float(settings.get('camera_open_timeout_seconds', 45.0)):
                raise RuntimeError(f'Windows Camera window was not found within {waited:.0f} s. '
                                   'Open Camera manually once and grant camera permission.')
            if now - self.camera_last_launch >= float(settings.get('camera_relaunch_seconds', 15.0)):
                self.camera_last_launch = now  # a slow or crashed Camera gets another start request
                self.camera.launch()
            return False
        if self.camera_stage == 'warming':
            if now < self.camera_ready:
                return False
            if not self.camera.foreground():
                raise RuntimeError('Camera is not in the foreground; no reading taken.')
            self.previous_preview = self.grab()
            self.camera_stage = 'verifying'
            return False
        if self.camera_stage == 'verifying':
            current = self.grab()
            if preview_is_live(self.previous_preview, current):
                self.camera_stage = 'ready'
                return True
            self.previous_preview = current
            if now - self.camera_ready > float(settings.get('preview_timeout_seconds', 30.0)):
                raise RuntimeError('Camera preview stayed blank or frozen; no reading taken.')
            return False
        return True

    def finish_camera(self) -> None:
        try:
            if self.camera:
                self.camera.minimize()
        finally:
            self.camera_stage = None
            self.previous_preview = None
            interval = float(self.config['settings']['interval_minutes']) * 60
            self.next_camera = max(time.monotonic(), self.camera_started + interval)
            if self.one_shot:
                self.one_shot = self.running = False
                self.next_label.configure(text='Next check: not scheduled (press Start)')
            else:
                self._update_next_label()

    def _update_next_label(self) -> None:
        remaining = max(0.0, self.next_camera - time.monotonic())
        self.next_label.configure(text='Next check: ' + datetime.fromtimestamp(time.time() + remaining).strftime(self.STAMP))

    def take_reading(self) -> None:
        self.frame = self.grab()
        try:
            Image.fromarray(self.frame).save(GAUGE_LAST_FRAME_PATH)  # for offline diagnosis (--image)
        except OSError:
            pass
        now = time.time()
        self.result = read_inlet(self.frame, self.config['calibration'])
        self.live_history.append((now, self.result['value']))
        self.show_result(now, self.result)
        self.append_csv(now, self.result)

    def camera_failure(self, exc: Exception) -> None:
        now = time.time()
        self.result = None
        self.live_history.append((now, None))
        self.readout.configure(text='--', foreground=GAUGE_ALERT)
        self.read_time.configure(text=datetime.fromtimestamp(now).strftime(self.STAMP) + ' (no reading)')
        self.quality.configure(text=str(exc))
        self.status.set('Camera check failed: ' + str(exc))
        self.append_csv(now, None, error=str(exc))

    def show_result(self, now: float, result: dict) -> None:
        value = result['value']
        stamp = datetime.fromtimestamp(now).strftime(self.STAMP)
        if value is None:
            self.readout.configure(text='--', foreground=GAUGE_ALERT)
            self.read_time.configure(text=stamp + ' (no reading)')
            self.quality.configure(text=(f"{result['status']}. Frame saved as {GAUGE_LAST_FRAME_PATH.name}; diagnose with: "
                                         f'py -3.13 Camera_Gauge.py --image {GAUGE_LAST_FRAME_PATH.name} --overlay check.png'))
            self.status.set('No reading: ' + result['status'])
        else:
            self.readout.configure(text=f'{value:.1f} °C', foreground=GAUGE_COLOR)
            self.read_time.configure(text=stamp)
            self.quality.configure(text=f"{result['status']} | confidence {result['quality']:.2f}")
            self.status.set(f'Facility inlet {value:.1f} °C at {stamp} (optical estimate).')

    # ----- drawing -----
    def draw_preview(self) -> None:
        if self.frame is None or ImageTk is None:
            return
        canvas = self.preview
        w, h = max(1, canvas.winfo_width()), max(1, canvas.winfo_height())
        ih, iw = self.frame.shape[:2]
        s = min(w / iw, h / ih)
        image = Image.fromarray(self.frame).resize((max(1, int(iw * s)), max(1, int(ih * s))))
        canvas.photo = ImageTk.PhotoImage(image)
        canvas.delete('all')
        x, y = (w - image.width) / 2, (h - image.height) / 2
        canvas.create_image(x, y, image=canvas.photo, anchor='nw')
        r = self.result or {}
        if r.get('dial'):
            cx, cy, rad = r['dial']
            canvas.create_oval(x + s * (cx - rad), y + s * (cy - rad), x + s * (cx + rad), y + s * (cy + rad), outline='#00a0ff', width=2)
        if r.get('points'):
            for px, py in r['points']:
                canvas.create_oval(x + s * px - 3, y + s * py - 3, x + s * px + 3, y + s * py + 3, outline='#ffd400', width=2)
            if r.get('tip'):
                px, py = r['points'][0]
                canvas.create_line(x + s * px, y + s * py, x + s * r['tip'][0], y + s * r['tip'][1], fill='#00e650', width=3)

    # ----- main loop -----
    def tick(self) -> None:
        if not self.root.winfo_exists():
            return
        if self.running:
            try:
                ready = self.prepare_camera()
            except Exception as exc:  # noqa: BLE001 - any camera problem ends this check
                self.camera_failure(exc)
                self.finish_camera()
                ready = False
            if ready:
                try:
                    self.take_reading()
                except Exception as exc:  # noqa: BLE001
                    self.camera_failure(exc)
                finally:
                    self.finish_camera()
                    self.draw_chart()
        elif self.camera_stage:
            self.finish_camera()
        if self.running and self.camera_stage is None and self.next_camera:
            self._update_next_label()
        self.draw_preview()
        self.root.after(1000, self.tick)

    def shutdown(self) -> None:
        """Minimize Camera if a check is running and release the screen capture."""
        self.running = False
        if self.camera_stage and self.camera:
            try:
                self.camera.minimize()
            except Exception:  # noqa: BLE001
                pass
        self.camera_stage = None
        if self.capture is not None:
            self.capture.close()

    def close(self) -> None:
        self.shutdown()
        self.root.destroy()


def read_image_command(argv: list[str]) -> int:
    """Offline: read one saved camera frame, print JSON, optionally save an overlay PNG."""
    path = Path(argv[argv.index('--image') + 1])
    frame = Image.open(path).convert('RGB')
    result = read_inlet(frame, gauge_load_config()['calibration'])
    dial = result['dial']
    print(json.dumps(dict(image=str(path), value=None if result['value'] is None else round(result['value'], 2),
                          quality=round(result['quality'], 3), status=result['status'],
                          dial=None if not dial else [round(v, 1) for v in dial])))
    if '--overlay' in argv:
        draw_overlay(frame, result).save(argv[argv.index('--overlay') + 1])
    return 0 if result['value'] is not None else 1


# =============================================================================
# Section 4: combined window, self-test and command line
# =============================================================================

def maximize_main_window(root: tk.Tk) -> None:
    """Fill the desktop at startup without hiding normal window controls (as Transport_all_NH).

    Native maximization is used on Windows (the lab PC).  Elsewhere the window
    is sized to the screen instead: the macOS system Tk 8.5 can hang in
    ``update()`` after ``state('zoomed')``.
    """
    if sys.platform == "win32":
        try:
            root.state("zoomed")
            return
        except tk.TclError:
            pass
    width, height = root.winfo_screenwidth(), root.winfo_screenheight()
    root.geometry(f"{width}x{max(600, height - 80)}+0+0")


class SquidMonitorApp:
    """One root window; each page owns its own timers, threads and files."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        root.title(f"{APP_NAME} {APP_VERSION}")
        # Normal-state size fits the work area; the window is maximized below.
        root.geometry(f"{min(1280, root.winfo_screenwidth() - 40)}x{min(900, root.winfo_screenheight() - 120)}+10+10")
        root.minsize(900, 600)
        root.configure(bg=APP_BG)
        for icon in ("SQUID_monitor_icon.ico", "WP810_flowmeter_icon.ico"):
            try:
                root.iconbitmap(default=str(bundled_asset_path(icon)))
                break
            except tk.TclError:
                continue
        self.notebook = ttk.Notebook(root, padding=(3, 3, 3, 0))
        self.notebook.pack(fill="both", expand=True)
        self.evercool_tab = ttk.Frame(self.notebook)
        self.wp810_tab = ttk.Frame(self.notebook)
        self.camera_tab = ttk.Frame(self.notebook)
        self.notebook.add(self.evercool_tab, text="EverCool")
        self.notebook.add(self.wp810_tab, text="WP810")
        self.notebook.add(self.camera_tab, text="Camera Gauge")

        # WP810 first: its _build_styles() defines the shared ttk styles.
        self.wp810 = FlowGUI(root, self.wp810_tab)
        self.evercool = WatchdogGUI(root, self.evercool_tab)
        self.evercool._update_mode()
        self.camera_gauge = None
        if np is None:
            ttk.Label(
                self.camera_tab,
                text="Camera Gauge page unavailable: numpy/Pillow missing "
                f"({CAMERA_GAUGE_IMPORT_ERROR}).\nRun: py -3.13 -m pip install numpy pillow mss",
                padding=20,
            ).pack(anchor="nw")
        else:
            self.camera_gauge = CameraGaugeApp(root, self.camera_tab)
        # The title-bar X is disabled; the program exits only via Program > Exit.
        install_guarded_exit(root, self.on_close, APP_NAME)
        maximize_main_window(root)

    def on_close(self) -> None:
        for page in (self.evercool, self.camera_gauge, self.wp810):
            if page is None:
                continue
            try:
                page.shutdown()
            except Exception:  # noqa: BLE001 - closing must not be blocked
                pass
        self.root.after(150, self.root.destroy)


def run_combined_self_test(log_path: Path | None = None) -> int:
    """Run the three offline self-tests and write one combined log."""
    destination = log_path or application_directory() / "SQUID_all_NH_self_test.txt"
    lines = [f"{APP_NAME} {APP_VERSION} offline self-test"]
    overall = 0
    with tempfile.TemporaryDirectory(prefix="squid_all_self_test_") as directory:
        wp_log = Path(directory) / "wp810.txt"
        ec_log = Path(directory) / "evercool.txt"
        wp_code = wp810_run_self_test(wp_log)
        lines += ["", "[WP810]"] + wp_log.read_text(encoding="utf-8").splitlines()
        ec_code = evercool_run_self_test(ec_log)
        lines += ["", "[EverCool]"] + ec_log.read_text(encoding="utf-8").splitlines()
        overall = max(wp_code, ec_code)
    lines += ["", "[Camera Gauge]"]
    if np is None:
        lines.append(f"SKIPPED: numpy/Pillow missing ({CAMERA_GAUGE_IMPORT_ERROR})")
    else:
        try:
            import io
            import contextlib
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                camera_gauge_self_test()
            lines += buffer.getvalue().splitlines()
        except Exception as exc:  # noqa: BLE001
            lines.append(f"RESULT: FAIL - {type(exc).__name__}: {exc}")
            overall = 1
    lines += ["", "OVERALL RESULT: " + ("PASS" if overall == 0 else "FAIL")]
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError:
        return 1
    print("\n".join(lines))
    return overall


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if "--self-test" in arguments:
        try:
            log_path = self_test_log_path_from_args(arguments)
        except ValueError:
            return 2
        return run_combined_self_test(log_path)
    if "--image" in arguments:
        if np is None:
            print(f"numpy/Pillow missing: {CAMERA_GAUGE_IMPORT_ERROR}", file=sys.stderr)
            return 2
        return read_image_command(arguments)
    if arguments and arguments[0] == "evercool":
        return evercool_cli_main(arguments[1:])
    root = tk.Tk()
    SquidMonitorApp(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

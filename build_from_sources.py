"""Assemble SQUID_all_NH_dev.py from WP810_dev.py, EverCool.py and Camera_Gauge.py."""
import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "SQUID_all_NH"
OUT = OUT_DIR / "SQUID_all_NH_dev.py"
wp = (ROOT / "WP810/WP810_dev.py").read_text(encoding="utf-8")
ec = (ROOT / "EverCool_Watchdog/EverCool.py").read_text(encoding="utf-8")
cg = (ROOT / "Camera_Gauge/Camera_Gauge.py").read_text(encoding="utf-8")


def rep(text, old, new, count=1):
    assert text.count(old) == count, (text.count(old), old[:80])
    return text.replace(old, new)


def cut(text, start_marker, end_marker=None):
    a = text.index(start_marker)
    b = text.index(end_marker, a) if end_marker else len(text)
    return text[a:b]


def drop_defs(text, names):
    """Remove top-level function/assignment definitions by name (ast ranges)."""
    tree = ast.parse(text)
    lines = text.splitlines(keepends=True)
    spans = []
    for node in tree.body:
        node_names = []
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            node_names = [node.name]
        elif isinstance(node, ast.Assign):
            node_names = [t.id for t in node.targets if isinstance(t, ast.Name)]
        if any(n in names for n in node_names):
            start = node.lineno - 1
            if getattr(node, "decorator_list", None):
                start = node.decorator_list[0].lineno - 1
            spans.append((start, node.end_lineno))
    for start, end in sorted(spans, reverse=True):
        # also strip trailing blank lines left behind
        del lines[start:end]
    return "".join(lines)


def rename(text, mapping):
    for old, new in mapping.items():
        text = re.sub(rf"\b{re.escape(old)}\b", new, text)
    return text


# ---------------------------------------------------------------- WP810 ----
wp_body = cut(wp, "class ModbusError(RuntimeError):", "def self_test_log_path_from_args")
wp_body = rep(wp_body, "def run_self_test(log_path: Path | None = None) -> int:", "def wp810_run_self_test(log_path: Path | None = None) -> int:")
wp_body = rep(wp_body, '''class FlowGUI:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("WP810 Flow Monitor")
        try:
            self.root.iconbitmap(
                default=str(bundled_asset_path("WP810_flowmeter_icon.ico"))
            )
        except tk.TclError:
            # Some non-Windows Tk builds cannot load Windows ICO resources.
            pass
        self.root.geometry("960x720")
        self.root.minsize(820, 620)
        self.root.configure(bg=APP_BG)
''', '''class FlowGUI:
    """WP810 flow/temperature monitor page (unchanged logic; hosted in a tab)."""

    def __init__(self, root: tk.Tk, parent: tk.Misc | None = None) -> None:
        self.root = root
        self.container = parent if parent is not None else root
        if parent is None:
            self.root.title("WP810 Flow Monitor")
            self.root.geometry("960x720")
            self.root.minsize(820, 620)
            self.root.configure(bg=APP_BG)
''')
wp_body = rep(wp_body, "        outer = ttk.Frame(self.root, padding=(18, 10))\n", "        outer = ttk.Frame(self.container, padding=(18, 10))\n")
wp_body = rep(wp_body, '''    def on_close(self) -> None:
        self.stop_event.set()
        self.root.after(150, self.root.destroy)
''', '''    def on_close(self) -> None:
        self.stop_event.set()
        self.root.after(150, self.root.destroy)

    def shutdown(self) -> None:
        """Stop acquisition without destroying the shared root window."""
        self.stop_event.set()
''')
shared_self_test_log = cut(wp, "def self_test_log_path_from_args", "def main() -> None:")

# -------------------------------------------------------------- EverCool ----
ec_core = cut(ec, 'APP_VERSION = "0.2.5"', "# Standalone GUI entry point; no sibling Python module is required.")
ec_core = rename(ec_core, {"APP_VERSION": "EVERCOOL_VERSION", "build_parser": "evercool_build_parser"})
ec_core = rep(ec_core, "def main(argv: Sequence[str] | None = None) -> int:", "def evercool_cli_main(argv: Sequence[str] | None = None) -> int:")
ec_core = rep(ec_core, "    args = evercool_build_parser().parse_args(argv)", "    args = evercool_build_parser().parse_args(argv)")
ec_core = rep(ec_core, '''    parser = argparse.ArgumentParser(
        description="Guarded MPMS 3 EverCool compressor window monitor"
    )
    parser.add_argument("--version", action="version", version=EVERCOOL_VERSION)''', '''    parser = argparse.ArgumentParser(
        prog="SQUID_all_NH_dev.py evercool",
        description="Guarded MPMS 3 EverCool compressor window monitor",
    )
    parser.add_argument("--version", action="version", version=EVERCOOL_VERSION)''')
ec_gui = cut(ec, "class WatchdogGUI:", "def self_test_log_path_from_args")
ec_gui = ec_gui.replace("core.", "")
ec_gui = rep(ec_gui, '''class WatchdogGUI:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("MPMS 3 EverCool Watchdog")
        self.root.geometry("1100x560")
        self.root.minsize(860, 430)
        icon_path = RESOURCE_DIR / "assets" / "EverCool_watchdog_icon.ico"
        if icon_path.exists():
            try:
                self.root.iconbitmap(default=str(icon_path))
            except tk.TclError:
                pass

        self.audit = AuditLog(LOG_DIR)''', '''class WatchdogGUI:
    """MPMS 3 EverCool compressor watchdog page (unchanged logic; hosted in a tab)."""

    def __init__(self, root: tk.Tk, parent: tk.Misc | None = None) -> None:
        self.root = root
        self.container = parent if parent is not None else root
        if parent is None:
            self.root.title("MPMS 3 EverCool Watchdog")
            self.root.geometry("1100x560")
            self.root.minsize(860, 430)

        self.audit = AuditLog(EVERCOOL_LOG_DIR)''')
ec_gui = rep(ec_gui, "        outer = ttk.Frame(self.root, padding=14)\n", "        outer = ttk.Frame(self.container, padding=14)\n")
ec_gui = rep(ec_gui, '        output = APP_DIR / "evercool_controls.txt"', '        output = application_directory() / "evercool_controls.txt"')
ec_gui = rep(ec_gui, '''    def _on_close(self) -> None:
        self.closed = True
        self.root.destroy()
''', '''    def _on_close(self) -> None:
        self.closed = True
        self.root.destroy()

    def shutdown(self) -> None:
        """Stop timers/threads without destroying the shared root window."""
        self.closed = True
''')
ec_selftest = cut(ec, "def run_self_test(log_path: Path) -> int:", "def main(argv: list[str] | None = None) -> int:")
ec_selftest = ec_selftest.replace("core.", "")
ec_selftest = rep(ec_selftest, "def run_self_test(log_path: Path) -> int:", "def evercool_run_self_test(log_path: Path) -> int:")
ec_selftest = rep(ec_selftest, '''        f"GUI/core version: {REQUIRED_CORE_VERSION}/{APP_VERSION}",
    ]
    try:
        verify_core_version()
        if "__compiled__" in globals():''', '''        f"EverCool core version: {EVERCOOL_VERSION}",
    ]
    try:
        if "__compiled__" in globals():''')
ec_selftest = rename(ec_selftest, {"APP_VERSION": "EVERCOOL_VERSION"})
assert "verify_core_version" not in ec_selftest and "verify_core_version" not in ec_gui

# ---------------------------------------------------------- Camera Gauge ----
cg_body = cut(cg, "BASE = Path(__file__).resolve().parent", "\ndef main() -> None:")
cg_body += "\n\n" + cut(cg, "def read_image_command", "if __name__ == '__main__':")
cg_body = drop_defs(cg_body, {
    "parse_history_timestamp", "format_axis_timestamp", "downsample_history", "downsample_history_segments",
    "parse_history_range_text", "filter_history_range", "APP_BG", "PANEL_BG", "MUTED", "GRID",
    "CSV_RETENTION_DAYS", "CSV_PRUNE_INTERVAL_SECONDS",
})
# shared tk import block (already imported at file top)
cg_body = rep(cg_body, '''try:  # Tk is only needed for the GUI; --self-test and --image stay headless.
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
    from PIL import ImageTk
except ImportError:  # pragma: no cover
    tk = filedialog = messagebox = ttk = ImageTk = None
''', "")
cg_body = rename(cg_body, {
    "BASE": "GAUGE_BASE", "SETTINGS_PATH": "GAUGE_SETTINGS_PATH", "DEFAULT_CSV_PATH": "GAUGE_DEFAULT_CSV_PATH",
    "LAST_FRAME_PATH": "GAUGE_LAST_FRAME_PATH", "COLOR": "GAUGE_COLOR", "ALERT": "GAUGE_ALERT",
    "LIVE_COLOR": "GAUGE_LIVE_COLOR", "TEMPERATURE_VALUES": "GAUGE_TEMPERATURE_VALUES",
    "DEFAULT_CALIBRATION": "GAUGE_DEFAULT_CALIBRATION", "DEFAULT_SETTINGS": "GAUGE_DEFAULT_SETTINGS",
    "CSV_FIELDS": "GAUGE_CSV_FIELDS", "TREND_PRESETS": "GAUGE_TREND_PRESETS",
    "TREND_MIN_SECONDS": "GAUGE_TREND_MIN_SECONDS", "TREND_MAX_SECONDS": "GAUGE_TREND_MAX_SECONDS",
    "DEFAULT_VIEW_SECONDS": "GAUGE_DEFAULT_VIEW_SECONDS", "LINE_GAP_MIN_SECONDS": "GAUGE_LINE_GAP_MIN_SECONDS",
    "LINE_GAP_MAX_SECONDS": "GAUGE_LINE_GAP_MAX_SECONDS", "LIVE_BUFFER_POINTS": "GAUGE_LIVE_BUFFER_POINTS",
    "_DURATION_RE": "_GAUGE_DURATION_RE", "parse_duration_seconds": "gauge_parse_duration_seconds",
    "format_duration": "gauge_format_duration", "load_csv_history": "gauge_load_csv_history",
    "prune_csv_history": "gauge_prune_csv_history", "load_config": "gauge_load_config",
    "save_config": "gauge_save_config", "local_timestamp": "gauge_local_timestamp",
    "csv_row": "gauge_csv_row", "append_csv_row": "gauge_append_csv_row", "render_trend": "render_gauge_trend",
    "self_test": "camera_gauge_self_test", "App": "CameraGaugeApp",
})
cg_body = rep(cg_body, "GAUGE_BASE = Path(__file__).resolve().parent", "GAUGE_BASE = application_directory()")
cg_body = rep(cg_body, '''    def __init__(self, root: tk.Tk) -> None:
        import mss  # screen capture; imported here so the GUI reports a clear error
        self.root = root
        root.title('Camera Gauge Monitor — Facility Inlet Temperature')
        root.geometry('1100x860')
        root.minsize(900, 680)
        root.configure(bg=APP_BG)
        self.capture = mss.mss()
''', '''    def __init__(self, root: tk.Tk, parent: tk.Misc | None = None) -> None:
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
''')
cg_body = rep(cg_body, '''        root = self.root
        style = ttk.Style()
        style.theme_use('clam')
        style.configure('TButton', padding=6)

        top = ttk.Frame(root, padding=10)
''', '''        root = self.container

        top = ttk.Frame(root, padding=10)
''')
cg_body = rep(cg_body, '''        try:
            self.settings()
            if self.camera is None:
                self.camera = WindowsCamera()
        except Exception as exc:  # noqa: BLE001 - shown to the user
            messagebox.showerror(title, str(exc))
            return False
''', '''        try:
            self.settings()
            if self.capture is None:
                raise RuntimeError(self.capture_error)
            if self.camera is None:
                self.camera = WindowsCamera()
        except Exception as exc:  # noqa: BLE001 - shown to the user
            messagebox.showerror(title, str(exc))
            return False
''')
# Do not hide/restore the host window around a camera check.
cg_body = rep(cg_body, '''            self.camera_started = now
            self.camera_last_launch = now
            self.camera_stage = 'opening'
            self.root_previous = self.root.state()
            self.root.iconify()
            self.camera.launch()
''', '''            self.camera_started = now
            self.camera_last_launch = now
            self.camera_stage = 'opening'
            self.camera.launch()  # the host window is left where it is
''')
cg_body = rep(cg_body, '''            self.next_camera = max(time.monotonic(), self.camera_started + interval)
            self.root.deiconify()
            if self.root_previous == 'zoomed':
                self.root.state('zoomed')
            if self.one_shot:''', '''            self.next_camera = max(time.monotonic(), self.camera_started + interval)
            if self.one_shot:''')
cg_body = rep(cg_body, "        self.root_previous = 'normal'\n", "")
cg_body = rep(cg_body, '''    def close(self) -> None:
        if self.camera_stage and self.camera:
            self.camera.minimize()
        self.capture.close()
        self.root.destroy()
''', '''    def shutdown(self) -> None:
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
''')
cg_body = rep(cg_body, "        install_guarded_exit(root, self.close, 'Camera Gauge Monitor')\n        self.tick()\n",
              "        if parent is None:\n            install_guarded_exit(root, self.close, 'Camera Gauge Monitor')\n        self.tick()\n")
cg_body = rep(cg_body, '''    def tick(self) -> None:
        if self.running:''', '''    def tick(self) -> None:
        if not self.root.winfo_exists():
            return
        if self.running:''')
cg_body = rep(cg_body, "    print(f'PASS: needle detector;", "    print(f'Camera Gauge PASS: needle detector;")
assert "root.iconify" not in cg_body and "root.deiconify" not in cg_body and "root_previous" not in cg_body

# ---------------------------------------------------------------- header ----
header = '''#!/usr/bin/env python3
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

'''

evercool_header = '''

# =============================================================================
# Section 2: MPMS 3 EverCool compressor watchdog (from EverCool.py)
# =============================================================================

EVERCOOL_LOG_DIR = application_directory() / "EverCool_logs"

'''

gauge_header = '''

# =============================================================================
# Section 3: Camera Gauge monitor, FACILITY INLET temperature (from Camera_Gauge.py)
# =============================================================================

'''

combined_app = '''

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
                f"({CAMERA_GAUGE_IMPORT_ERROR}).\\nRun: py -3.13 -m pip install numpy pillow mss",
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
        destination.write_text("\\n".join(lines) + "\\n", encoding="utf-8")
    except OSError:
        return 1
    print("\\n".join(lines))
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
'''

text = (header + wp_body.rstrip() + "\n\n\n" + shared_self_test_log.rstrip() + "\n"
        + evercool_header + ec_core.rstrip() + "\n\n\n" + ec_gui.rstrip() + "\n\n\n" + ec_selftest.rstrip() + "\n"
        + gauge_header + cg_body.rstrip() + "\n" + combined_app)
# tidy: collapse 4+ blank lines
text = re.sub(r"\n{4,}", "\n\n\n", text)
OUT_DIR.mkdir(exist_ok=True)
OUT.write_text(text, encoding="utf-8")
print("written", OUT, len(text.splitlines()), "lines")

# sanity: compile and check duplicate top-level names
tree = ast.parse(text)
seen = {}
dups = []
for node in tree.body:
    names = []
    if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
        names = [node.name]
    elif isinstance(node, ast.Assign):
        names = [t.id for t in node.targets if isinstance(t, ast.Name)]
    for n in names:
        if n in seen:
            dups.append((n, seen[n], node.lineno))
        seen[n] = node.lineno
print("duplicate top-level definitions:", dups)

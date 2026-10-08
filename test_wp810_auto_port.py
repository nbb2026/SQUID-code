"""WP810 Auto port: found at start, lost and found again on another COM
number, only ever opening the WP810's adapter, and a fixed port still
stopping as before.  No Tk, no serial port."""
import importlib.util
import queue
import sys
import threading
import time
import types
import unittest
from pathlib import Path

# The combined program beside this file, or another given first, such as
# ../WP810/WP810_dev.py:  python test_wp810_auto_port.py ../WP810/WP810_dev.py
PATH = Path(sys.argv.pop(1) if len(sys.argv) > 1 and sys.argv[1].endswith(".py") else
            Path(__file__).resolve().with_name("SQUID_all_NH_dev.py"))
spec = importlib.util.spec_from_file_location("wp810_under_test", PATH)
wp = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = wp
spec.loader.exec_module(wp)


class Bus:
    """Which COM ports exist and what answers on each."""

    def __init__(self):
        self.ports = {}          # name -> list of replies; each a tuple or None (timeout)
        self.others = {}         # other devices' ports (the lab PC's COM1 and COM3): never to be opened
        self.opened = []

    def master(self, port, baud=9600, timeout=0.35, **_):
        bus = self

        class Master:
            def __enter__(self):
                if port in bus.others:
                    bus.opened.append(port)
                    return self
                if port not in bus.ports:
                    raise OSError(f"could not open port '{port}': FileNotFoundError")
                bus.opened.append(port)
                return self

            def __exit__(self, *_):
                pass

            def read_registers(self, slave, function, address, count):
                script = bus.ports.get(port)
                if script is None:
                    raise OSError("ClearCommError failed (device removed)")
                reply = script.pop(0) if len(script) > 1 else script[0]
                if reply is None:
                    raise wp.ModbusError("Timeout: the device did not respond")
                return list(reply)[address:address + count]

        return Master()


class AutoPortTests(unittest.TestCase):
    def setUp(self):
        self.bus = Bus()
        self.saved = (wp.RTUMaster, wp.AUTO_SEARCH_RETRY_SECONDS)
        wp.RTUMaster = self.bus.master
        wp.AUTO_SEARCH_RETRY_SECONDS = 0.01
        # As on the lab PC: the WP810's Prolific PL2303GR, and other devices' ports.
        self.listing = lambda: [types.SimpleNamespace(device=name, description="Prolific PL2303GR USB Serial COM Port",
                                                      hwid="USB VID:PID=067B:23A3", vid=0x067B, pid=0x23A3)
                                for name in sorted(self.bus.ports)] + [
            types.SimpleNamespace(device=name, description=text, hwid="", vid=None, pid=None)
            for name, text in sorted(self.bus.others.items())]
        self.saved_candidates = wp.serial_port_candidates
        original = wp.serial_port_candidates
        wp.serial_port_candidates = lambda preferred="", ports=None: original(preferred, self.listing())
        self.worker = types.SimpleNamespace(events=queue.Queue(), stop_event=threading.Event())

    def tearDown(self):
        self.worker.stop_event.set()
        wp.RTUMaster, wp.AUTO_SEARCH_RETRY_SECONDS = self.saved
        wp.serial_port_candidates = self.saved_candidates

    def config(self, port):
        return {"port": port, "auto": port == wp.AUTO_PORT, "baud": 9600, "slave": 1, "register": 0,
                "scale": 0.1, "temperature_register": 1, "temperature_scale": 0.1,
                "interval": 0.01, "csv_enabled": False, "csv_path": ""}

    def run_worker(self, config, until, timeout=5.0):
        events = []
        thread = threading.Thread(target=wp.FlowGUI.read_worker, args=(self.worker, config), daemon=True)
        thread.start()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                events.append(self.worker.events.get(timeout=0.05))
            except queue.Empty:
                pass
            if until(events):
                break
        self.worker.stop_event.set()
        thread.join(5.0)
        while not self.worker.events.empty():
            events.append(self.worker.events.get())
        self.assertFalse(thread.is_alive(), "the worker ends on Disconnect")
        return events

    def test_auto_finds_the_wp810_whatever_its_com_number(self):
        self.bus.ports = {"COM5": [(186, 163)]}
        self.bus.others = {"COM3": "Intel(R) Active Management Technology - SOL (COM3)"}
        events = self.run_worker(self.config(wp.AUTO_PORT),
                                 lambda ev: sum(e[0] == "reading" for e in ev) >= 3)
        connected = [e[1]["port"] for e in events if e[0] == "connected"]
        self.assertEqual(connected, ["COM5"])
        self.assertEqual(events[0], ("searching", ["COM5"]))
        self.assertNotIn("COM3", self.bus.opened)
        reading = next(e[1] for e in events if e[0] == "reading")
        self.assertAlmostEqual(reading[2], 18.6)
        self.assertAlmostEqual(reading[3], 16.3)

    def test_a_renumbered_adapter_is_found_again_and_reading_goes_on(self):
        self.bus.ports = {"COM4": [(186, 163)] * 3 + [None]}

        def until(events):
            if any(e[0] == "lost" for e in events) and "COM9" not in self.bus.ports:
                del self.bus.ports["COM4"]          # Windows renumbers the adapter
                self.bus.ports["COM9"] = [(190, 165)]
            return any(e[0] == "connected" and e[1]["port"] == "COM9" for e in events) and \
                sum(e[0] == "reading" and abs(e[1][2] - 19.0) < 1e-9 for e in events) >= 2

        events = self.run_worker(self.config(wp.AUTO_PORT), until)
        kinds = [e[0] for e in events]
        self.assertEqual([e[1]["port"] for e in events if e[0] == "connected"], ["COM4", "COM9"])
        self.assertEqual(kinds.count("read_error"), 5)
        lost = next(e[1] for e in events if e[0] == "lost")
        self.assertEqual(lost[0], "COM4")
        self.assertIn("Five consecutive reads failed", lost[1])
        self.assertNotIn("fatal", kinds, "Auto never stops on a lost port")
        self.assertLess(kinds.index("lost"), max(i for i, k in enumerate(kinds) if k == "connected"))

    def test_an_unplugged_adapter_mid_read_is_searched_for(self):
        self.bus.ports = {"COM4": [(186, 163)]}

        def until(events):
            if sum(e[0] == "reading" for e in events) >= 2 and "COM4" in self.bus.ports:
                self.bus.ports.pop("COM4")       # read_registers now raises OSError
            if any(e[0] == "lost" for e in events) and "COM6" not in self.bus.ports:
                self.bus.ports["COM6"] = [(186, 163)]
            return any(e[0] == "connected" and e[1]["port"] == "COM6" for e in events)

        events = self.run_worker(self.config(wp.AUTO_PORT), until)
        self.assertEqual([e[1]["port"] for e in events if e[0] == "connected"], ["COM4", "COM6"])
        self.assertNotIn("fatal", [e[0] for e in events])

    def test_only_the_wp810_adapter_is_ever_opened(self):
        # The WP810 does not answer: Auto keeps checking its adapter, and
        # never opens COM1 or COM3 (on the lab PC, opening COM3, Intel AMT
        # Serial-over-LAN, raised an Apex One Device Control violation).
        self.bus.ports = {"COM4": [None]}
        self.bus.others = {"COM1": "Communications Port (COM1)",
                           "COM3": "Intel(R) Active Management Technology - SOL (COM3)"}
        events = self.run_worker(self.config(wp.AUTO_PORT),
                                 lambda ev: sum(e[0] == "searching" for e in ev) >= 3)
        self.assertEqual(set(self.bus.opened), {"COM4"})
        self.assertEqual([e[1] for e in events if e[0] == "searching"][:3], [["COM4"]] * 3)

    def test_no_adapter_plugged_in_opens_nothing(self):
        self.bus.others = {"COM1": "Communications Port (COM1)"}
        events = self.run_worker(self.config(wp.AUTO_PORT),
                                 lambda ev: sum(e[0] == "searching" for e in ev) >= 2)
        self.assertEqual(self.bus.opened, [])
        self.assertEqual([e[1] for e in events if e[0] == "searching"][:2], [[], []])

    def test_nothing_found_keeps_searching_until_disconnect(self):
        self.bus.ports = {"COM4": [None]}
        events = self.run_worker(self.config(wp.AUTO_PORT),
                                 lambda ev: sum(e[0] == "searching" for e in ev) >= 3)
        self.assertGreaterEqual([e[0] for e in events].count("searching"), 3)
        self.assertNotIn("connected", [e[0] for e in events])
        self.assertEqual(events[-1], ("worker_stopped", None))

    def test_a_fixed_port_still_stops_after_five_failures(self):
        self.bus.ports = {"COM4": [(186, 163)] * 2 + [None], "COM9": [(190, 165)]}
        events = self.run_worker(self.config("COM4"), lambda ev: any(e[0] == "fatal" for e in ev))
        kinds = [e[0] for e in events]
        self.assertEqual([e[1]["port"] for e in events if e[0] == "connected"], ["COM4"])
        self.assertIn("fatal", kinds)
        self.assertNotIn("searching", kinds)
        self.assertEqual(self.bus.opened, ["COM4"], "a fixed port never probes the others")

    def test_a_fixed_port_that_is_missing_reports_the_error(self):
        self.bus.ports = {"COM9": [(190, 165)]}
        events = self.run_worker(self.config("COM4"), lambda ev: any(e[0] == "fatal" for e in ev))
        self.assertIn("could not open port 'COM4'", next(e[1] for e in events if e[0] == "fatal"))


class Var:
    def __init__(self, value=""):
        self.value = value

    def set(self, value):
        self.value = value

    def get(self):
        return self.value


class StatusTextTests(unittest.TestCase):
    def test_lost_searching_and_reconnected_are_shown(self):
        from unittest import mock
        gui = wp.FlowGUI.__new__(wp.FlowGUI)
        gui.events = queue.Queue()
        gui.root = mock.Mock()
        gui.status_var, gui.detail_var = Var(), Var()
        gui.status_label, gui.flow_label = mock.Mock(), mock.Mock()
        gui.lost_port = ""
        config = {"port": "COM5", "auto": True, "baud": 9600, "slave": 1, "register": 0}
        shown = []
        for event in (("searching", ["COM3", "COM5"]), ("connected", config),
                      ("lost", ("COM5", "Five consecutive reads failed; connection stopped")),
                      ("searching", ["COM5", "COM9"]), ("connected", dict(config, port="COM9"))):
            gui.events.put(event)
            gui.process_events()
            shown.append((gui.status_var.get(), gui.detail_var.get()))
        self.assertEqual(shown[0], ("Searching", "Searching for the WP810 on COM3, COM5..."))
        self.assertEqual(shown[1][0], "Connected")
        self.assertTrue(shown[1][1].startswith("COM5 (found automatically) · 9600 8N1"))
        self.assertEqual(shown[2][0], "Communication Error")
        self.assertIn("stopped answering on COM5", shown[2][1])
        self.assertEqual(shown[3][0], "Communication Error")
        self.assertIn("WP810 lost on COM5 at ", shown[3][1])
        self.assertIn("searching COM5, COM9 (every 5 s)", shown[3][1])
        self.assertTrue(shown[4][1].startswith("COM9 (found automatically)"))
        self.assertTrue(shown[4][1].endswith("reconnected; was COM5"))
        self.assertEqual(gui.lost_port, "")


if __name__ == "__main__":
    unittest.main()

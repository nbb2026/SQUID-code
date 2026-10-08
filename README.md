# SQUID-code

Monitoring for the MPMS 3 support systems.

## SQUID_all_NH_dev.py

One Tk window with three tabs, in the style of `3-Transport-Code/Transport_all_NH_dev.py`:

| Tab | Source program | What it does |
|---|---|---|
| EverCool | `EverCool_Watchdog/EverCool.py` 0.2.4 | MPMS 3 EverCool compressor half-hour watchdog (Windows UI automation; read-only unless automatic recovery is armed) |
| WP810 | `WP810/WP810_dev.py` | WP810 flow / cooling-water temperature monitor, CSV history, trend, ServerChan notifications |
| Camera Gauge | `Camera_Gauge/Camera_Gauge.py` | FACILITY INLET gauge temperature from the Microsoft Camera preview; the monitor window is never hidden, raised or minimized during a check |

The page logic is unchanged; only window ownership was adapted so the pages share one root.
Files written beside the script: `WP810_history.csv`, `EverCool_logs/`, `Camera_Gauge_settings.json`,
`Camera_Gauge_history.csv`, `Camera_Gauge_last_frame.png`, `evercool_controls.txt`.

```powershell
py -3.13 -m pip install -r requirements.txt
py -3.13 SQUID_all_NH_dev.py
py -3.13 SQUID_all_NH_dev.py --self-test            # all three offline self-tests, one log
py -3.13 SQUID_all_NH_dev.py --image frame.png --overlay check.png
py -3.13 SQUID_all_NH_dev.py evercool inspect        # EverCool command line (inspect|monitor|scheduled)
```

## WP810 serial port

The WP810 tab's Serial Port list starts at **Auto**, the default. Auto takes
the COM port of the WP810's Prolific PL2303GR adapter (`USB\VID_067B&PID_23A3`)
from Windows' device list, whatever its COM number, and never opens any other
serial port. If the WP810 stops answering, it checks the adapter every 5 s and
carries on when the WP810 answers. Choosing a fixed port, such as COM4, keeps
the old behaviour. See `WP810/README.md`. `test_wp810_auto_port.py` checks it
with simulated ports, without a window or a serial port.

## ServerChan notifications

The WP810 page can push alerts through ServerChan. A SendKey is a secret:
anyone holding one can send messages to that recipient, so keys are not kept
in the source.

Put them in `serverchan_sendkeys.txt` beside the script, one per line. Copy
`serverchan_sendkeys.example.txt` to start. That file is gitignored. The
`SERVERCHAN_SENDKEY` and `SERVERCHAN_SENDKEY_2` environment variables
override it when set, and with neither configured the notification fields
simply start empty.

Keys live beside both this script and `WP810/WP810_dev.py`, since each reads
its own copy.

`build_from_sources.py` regenerates `SQUID_all_NH_dev.py` from the three standalone programs;
edit the standalone files and rerun it rather than editing the combined file by hand.

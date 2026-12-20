# SPDX-License-Identifier: GPL-3.0-or-later
"""python3 -m notifymotion [--config FILE] [--speakers] [--test zone|line|offline] [--verbose]"""
from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
import time
from pathlib import Path

from . import VERSION
from .config import config_dir, load, state_dir, write_default


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="notifymotion", description="Alarm sounds for Frigate zones and lines.")
    ap.add_argument("--config", type=Path, default=config_dir() / "config.toml")
    ap.add_argument("--speakers", action="store_true", help="list the audio outputs and which one would be used")
    ap.add_argument("--test", choices=("zone", "line", "offline"), help="play that sound once and exit")
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--version", action="version", version=VERSION)
    args = ap.parse_args(argv)

    stamp = "" if sys.stdout.isatty() is False else "%(asctime)s "
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format=stamp + "%(levelname)s %(name)s: %(message)s", datefmt="%H:%M:%S", stream=sys.stdout)
    log = logging.getLogger("notifymotion")

    if not args.config.exists():
        write_default(args.config)
        log.info("wrote the default config to %s (the control-page password is in it)", args.config)
    cfg = load(args.config)

    from .app import App
    from .audio import list_sinks, resolve

    if args.speakers:
        sinks = list_sinks()
        usb, laptop = resolve(cfg.audio.speaker, sinks), resolve(cfg.audio.laptop_speaker, sinks)
        for s in sinks:
            mark = "USB    →" if usb and s["name"] == usb["name"] else \
                "Laptop →" if laptop and s["name"] == laptop["name"] else "        "
            print(f"{mark} {s['name']}\n         {s['description']} ({s['state'].lower()})")
        if not usb:
            print(f"\naudio.speaker = {cfg.audio.speaker!r} matches nothing: USB alarms "
                  + ("ring on the laptop" if cfg.audio.usb_fallback else "are silent"))
        if not laptop:
            print(f"audio.laptop_speaker = {cfg.audio.laptop_speaker!r} matches nothing: laptop alarms use the "
                  "default output")
        return 0

    app = App(cfg, state_dir())
    if args.test:
        app.player.start()
        app.test_sound(args.test)
        time.sleep(0.3)
        while app.player.playing:
            time.sleep(0.2)
        app.player.close()
        return 0

    done = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: done.set())
    app.start()
    srv = None
    if cfg.web.enabled:
        from .web import serve
        try:
            srv = serve(app)
        except OSError as e:
            log.error("control page could not start on port %d: %s", cfg.web.port, e)
    done.wait()
    log.info("stopping")
    if srv:
        srv.shutdown()
    app.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())

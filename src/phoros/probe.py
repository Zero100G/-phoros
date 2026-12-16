"""Phase 1 check: connect, list modules, configure channels, take a few scans.

Run this first against real hardware:

    phoros-probe --config config.toml --scans 10

It prints the identity, the modules found in each slot, and a table of
readings, and exits non-zero on any error. It does not write any files.
"""

from __future__ import annotations

import argparse
import logging
import sys
import time

from .config import load
from .drivers import DaqError, create_driver


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Probe the configured DAQ")
    p.add_argument("--config", "-c")
    p.add_argument("--resource", help="override driver.resource (implies daq970a)")
    p.add_argument("--scans", type=int, default=5)
    p.add_argument("--debug", action="store_true")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.WARNING)

    cfg = load(args.config)
    if args.resource:
        cfg.driver.type, cfg.driver.resource = "daq970a", args.resource

    driver = create_driver(cfg.driver)
    try:
        print(f"Connecting ({cfg.driver.type}) {cfg.driver.resource} ...")
        driver.connect()
        info = driver.identify()
        print(f"Instrument: {info.manufacturer} {info.model}  s/n {info.serial}  fw {info.firmware}")
        if info.modules:
            for m in info.modules:
                print(f"  slot {m.slot}: {m.model:<10} {m.description}")
        else:
            print("  no modules found")
        driver.configure(cfg.channels)
        names = [c.name for c in cfg.channels]
        print("\n" + "time".ljust(10) + "".join(n.rjust(14) for n in names))
        units = [c.units for c in cfg.channels]
        print(" " * 10 + "".join(f"[{u}]".rjust(14) for u in units))
        for _ in range(args.scans):
            t0 = time.monotonic()
            vals = driver.read()
            dt = time.monotonic() - t0
            print(f"{dt*1000:7.0f}ms" + "".join(f"{v:14.6g}" for v in vals))
        print("\nOK")
        return 0
    except DaqError as exc:
        print(f"\nERROR: {exc}", file=sys.stderr)
        return 1
    finally:
        driver.close()


if __name__ == "__main__":
    sys.exit(main())

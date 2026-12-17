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
    p.add_argument("--check-scaling", action="store_true",
                   help="also test on-DAQ Mx+B scaling (gain 2, offset 1) on the first channel")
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
        if args.check_scaling:
            check_scaling(driver, cfg.channels[0])
        print("\nOK")
        return 0
    except DaqError as exc:
        print(f"\nERROR: {exc}", file=sys.stderr)
        return 1
    finally:
        driver.close()


def check_scaling(driver, ch) -> None:
    """Confirm the DAQ's Mx+B scaling reads gain * x + offset (the sign of offset)."""
    print(f"\nScaling check on {ch.name} ({ch.address}):")
    print("  setup:", driver.read_channel_setup(ch))
    i = 0
    raw = sum(driver.read()[i] for _ in range(3)) / 3
    driver.set_scaling(ch, 2.0, 1.0, "tst")
    print("  with scaling:", driver.read_channel_setup(ch))
    scaled = sum(driver.read()[i] for _ in range(3)) / 3
    driver.clear_scaling(ch)
    print(f"  raw {raw:.6g}, scaled {scaled:.6g}")
    for label, expect in (("2*x + 1", 2 * raw + 1), ("2*x - 1", 2 * raw - 1), ("2*(x - 1)", 2 * (raw - 1))):
        print(f"  {label:<10} = {expect:.6g}{'   <-- matches' if abs(scaled - expect) < 0.05 + 0.01 * abs(expect) else ''}")
    print("  Expected match: 2*x + 1. Anything else: report it so the driver can be fixed.")


if __name__ == "__main__":
    sys.exit(main())

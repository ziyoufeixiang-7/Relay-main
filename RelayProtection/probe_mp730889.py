"""Standalone MP730889 compatibility check. Never initializes the relay engine."""
import argparse
import math
import re

from logic.VisaWorker import ResourceManager


def probe(meter, resource, baud, ending, read):
    meter.timeout = 3000
    if resource.upper().startswith("ASRL"):
        meter.baud_rate = baud
    meter.write_termination = ending
    meter.read_termination = "\n"
    identity = meter.query("*IDN?").strip()
    print("IDN:", repr(identity))
    if not re.search(r"\bMP730889\b", identity, re.I):
        raise ValueError("MP730889 identity not confirmed")
    if read:
        # Operator selects the function and range on the front panel.
        for _ in range(3):
            raw = meter.query("MEAS1?").strip()
            print("MEAS1:", repr(raw))
            value = float(raw)
            if not math.isfinite(value) or abs(value) >= 1e30:
                raise ValueError("Invalid or overload response")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("resource", nargs="?", help="Exact VISA resource, omit to list")
    parser.add_argument("--baud", type=int, default=115200)
    parser.add_argument("--crlf", action="store_true")
    parser.add_argument("--read", action="store_true", help="Try MEAS1? three times after identification")
    args = parser.parse_args()
    manager = ResourceManager()
    try:
        if not args.resource:
            for bus in ("usb", "asrl"):
                for name in manager.call("list", bus=bus):
                    print(name)
            return
        meter = manager.open_resource(args.resource)
        try:
            probe(meter, args.resource, args.baud, "\r\n" if args.crlf else "\n", args.read)
        finally:
            meter.close()
    finally:
        manager.close()


if __name__ == "__main__":
    main()

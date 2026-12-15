#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Send a G-code file to cutbridge the way LightBurn does, to test without LightBurn.

    python3 send_gcode.py 192.168.1.50:23 tests/lightburn-sample.gc
"""
import socket
import sys
import time


def main():
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    host, _, port = sys.argv[1].rpartition(":")
    conn = socket.create_connection((host, int(port)), timeout=10)
    f = conn.makefile("rb")

    def reply():
        lines = []
        while True:
            line = f.readline().decode().strip()
            if not line:
                continue
            lines.append(line)
            if line == "ok" or line.startswith("error:") or line.startswith("<"):
                return lines

    print(f.readline().decode().strip() or f.readline().decode().strip())
    for line in open(sys.argv[2], encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        conn.sendall(line.encode() + b"\n")
        for r in reply():
            if r != "ok":
                print(f"{line}  ->  {r}")
    while True:
        conn.sendall(b"?")
        state = reply()[-1]
        print("\r" + state, end="", flush=True)
        if state.startswith(("<Idle", "<Alarm")):
            print()
            break
        time.sleep(1)


if __name__ == "__main__":
    main()

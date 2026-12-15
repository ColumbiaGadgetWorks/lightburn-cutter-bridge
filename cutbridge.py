#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""cutbridge: let LightBurn cut on a vinyl cutter plugged into a Raspberry Pi.

It answers on the network as a GRBL 1.1 laser (LightBurn: Devices > Create Manually > GRBL >
Ethernet/TCP, port 23). LightBurn's layers become cutter passes: a layer's power is the blade
force and its speed is the cutter speed. When the job ends (M2), the whole job is written to the
cutter's device file:

  cutter = "silhouette"  Silhouette Cameo 1 (and the GPGL Silhouettes before the Cameo 3),
                         usually /dev/usb/lp0
  cutter = "hpgl"        any HPGL cutter on a serial port or USB printer port
                         (/dev/ttyUSB0, /dev/usb/lp0); force and speed are set on its panel

Only the Python standard library is used. See README.md.

The Silhouette commands come from the Cameo 1 notes in ColumbiaGadgetWorks/cuthulhu
(docs/protocol/silhouette-cameo1.md), themselves ported from inkscape-silhouette's
silhouette/Graphtec.py (GPL-2.0-or-later).
"""

import argparse
import ipaddress
import math
import os
import queue
import re
import select
import socket
import stat
import sys
import threading
import time

VERSION = "0.1.0"

DEFAULTS = {
    "listen": "0.0.0.0:23",
    "cutter": "silhouette",
    "device": "/dev/usb/lp0",
    "baud": 9600,
    # The bed LightBurn is told about ($130/$131), in mm. Points outside it are refused.
    "width_mm": 295.0,
    "height_mm": 2999.0,
    # LightBurn power: S at s_max is full force; S below s_threshold never lowers the blade.
    "s_max": 1000,
    "s_threshold": 20,
    # Cutter force and speed ranges, and the feed (mm/min) per speed step.
    "max_force": 33,
    "max_speed": 10,
    "mm_per_min_per_speed": 600,
    # "blade" or "pen" (a pen gets no blade-offset correction).
    "tool": "blade",
    # Silhouette only: the strip at the media's left and top the carriage cannot reach.
    "offset_x_mm": 9.0,
    "offset_y_mm": 1.0,
    # HPGL only: flip across the width if the test cut comes out mirrored.
    "mirror": False,
    # Who may connect, e.g. "192.168.1.0/24, 10.0.0.5". Empty allows anyone.
    "allow": "",
}

HPGL_DEFAULTS = {"width_mm": 600.0, "height_mm": 2000.0, "offset_x_mm": 0.0, "offset_y_mm": 0.0}

ETX = b"\x03"
BANNER = b"\r\nGrbl 1.1h ['$' for help]\r\n"


def log(*args):
    print(time.strftime("%H:%M:%S"), *args, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------------------------
# Configuration: a flat "key = value" file (a subset of TOML); every key is optional.


def load_config(path):
    values = {}
    if path:
        with open(path, encoding="utf-8") as f:
            for n, raw in enumerate(f, 1):
                line = raw.split("#", 1)[0].strip()
                if not line:
                    continue
                if "=" not in line:
                    raise SystemExit(f"{path}:{n}: expected key = value")
                key, val = (s.strip() for s in line.split("=", 1))
                values[key] = parse_value(val)
    cfg = dict(DEFAULTS)
    if values.get("cutter") == "hpgl":
        cfg.update(HPGL_DEFAULTS)
    unknown = set(values) - set(cfg)
    if unknown:
        raise SystemExit(f"{path}: unknown setting(s): {', '.join(sorted(unknown))}")
    cfg.update(values)
    if cfg["cutter"] not in ("silhouette", "hpgl"):
        raise SystemExit('cutter must be "silhouette" or "hpgl"')
    return cfg


def parse_value(val):
    if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
        return val[1:-1]
    if val.lower() in ("true", "false"):
        return val.lower() == "true"
    try:
        return int(val)
    except ValueError:
        pass
    try:
        return float(val)
    except ValueError:
        raise SystemExit(f"cannot read value {val!r} (put text in quotes)")


# --------------------------------------------------------------------------------------------
# G-code: turn what LightBurn streams into passes of polylines.


class GcodeError(Exception):
    def __init__(self, code, text):
        super().__init__(text)
        self.code = code


WORD = re.compile(r"([A-Z])\s*([-+]?(?:\d+\.?\d*|\.\d+))")


class Pass:
    def __init__(self, force, speed):
        self.force = force
        self.speed = speed
        self.paths = []  # each a list of (x, y) in mm


class Job:
    """One LightBurn job: the passes it cuts, built line by line."""

    def __init__(self, cfg, pos=(0.0, 0.0)):
        self.cfg = cfg
        self.x, self.y = pos
        self.ox = self.oy = 0.0  # G92 offset
        self.absolute = True
        self.scale = 1.0  # 25.4 after G20
        self.motion = 0
        self.laser = False
        self.s = 0.0
        self.f = 0.0
        self.passes = []
        self.lines = 0
        self.ended = False

    def has_cuts(self):
        return any(p.paths for p in self.passes)

    def line(self, text):
        text = re.sub(r"\(.*?\)", "", text).split(";", 1)[0].strip().upper()
        if not text:
            return
        self.lines += 1
        words = WORD.findall(text)
        if not words or "".join(l + v for l, v in words).replace(" ", "") != re.sub(r"\s+", "", text):
            raise GcodeError(1, f"cannot read {text!r}")
        vals = {}
        gs, ms = [], []
        for letter, num in words:
            v = float(num)
            if letter == "G":
                gs.append(v)
            elif letter == "M":
                ms.append(v)
            else:
                vals[letter] = v
        for m in ms:
            if m in (3, 4):
                self.laser = True
            elif m == 5:
                self.laser = False
            elif m in (2, 30):
                self.ended = True
            elif m not in (0, 1, 7, 8, 9, 56):
                raise GcodeError(20, f"M{m:g} is not supported")
        if "S" in vals:
            self.s = vals["S"]
        if "F" in vals:
            self.f = vals["F"] * self.scale
        g92 = False
        for g in gs:
            if g in (0, 1, 2, 3):
                self.motion = int(g)
            elif g == 20:
                self.scale = 25.4
            elif g == 21:
                self.scale = 1.0
            elif g == 90:
                self.absolute = True
            elif g == 91:
                self.absolute = False
            elif g == 92:
                g92 = True
            elif g in (4, 17, 40, 49, 54, 80, 90.1, 91.1, 94):
                pass
            else:
                raise GcodeError(20, f"G{g:g} is not supported")
        if g92:
            if "X" in vals:
                self.ox = self.x - vals["X"] * self.scale
            if "Y" in vals:
                self.oy = self.y - vals["Y"] * self.scale
            return
        if "X" not in vals and "Y" not in vals:
            return
        tx, ty = self.target(vals)
        cutting = self.motion != 0 and self.laser and self.s >= self.cfg["s_threshold"]
        if self.motion in (2, 3):
            if "I" not in vals and "J" not in vals:
                raise GcodeError(20, "arcs need I/J (R is not supported)")
            pts = arc_points(self.x, self.y, tx, ty, vals.get("I", 0) * self.scale,
                             vals.get("J", 0) * self.scale, self.motion == 2)
        else:
            pts = [(tx, ty)]
        if cutting:
            self.cut(pts)
        self.x, self.y = tx, ty

    def target(self, vals):
        x, y = self.x, self.y
        if self.absolute:
            if "X" in vals:
                x = vals["X"] * self.scale + self.ox
            if "Y" in vals:
                y = vals["Y"] * self.scale + self.oy
        else:
            x += vals.get("X", 0) * self.scale
            y += vals.get("Y", 0) * self.scale
        return x, y

    def cut(self, pts):
        cfg = self.cfg
        force = clamp(half_up(self.s / cfg["s_max"] * cfg["max_force"]), 1, cfg["max_force"])
        speed = clamp(half_up(self.f / cfg["mm_per_min_per_speed"]), 1, cfg["max_speed"])
        if not self.passes or (self.passes[-1].force, self.passes[-1].speed) != (force, speed):
            self.passes.append(Pass(force, speed))
        paths = self.passes[-1].paths
        start = (self.x, self.y)
        if paths and same(paths[-1][-1], start):
            path = paths[-1]
        else:
            path = [start]
            paths.append(path)
        for p in pts:
            if not same(path[-1], p):
                path.append(p)

    def out_of_bounds(self):
        w, h = self.cfg["width_mm"], self.cfg["height_mm"]
        for p in self.passes:
            for path in p.paths:
                for x, y in path:
                    if x < -0.01 or y < -0.01 or x > w + 0.01 or y > h + 0.01:
                        return f"({x:.1f}, {y:.1f}) mm is outside the {w:g} x {h:g} mm bed"
        return None


def half_up(v):
    """Round halves up (50% power is force 17), where round() would round them to even."""
    return int(math.floor(v + 0.5))


def clamp(v, lo, hi):
    return max(lo, min(hi, v))


def same(a, b):
    return abs(a[0] - b[0]) < 1e-6 and abs(a[1] - b[1]) < 1e-6


def arc_points(x0, y0, x1, y1, i, j, clockwise, step_mm=0.2):
    cx, cy = x0 + i, y0 + j
    r = math.hypot(i, j)
    a0 = math.atan2(y0 - cy, x0 - cx)
    a1 = math.atan2(y1 - cy, x1 - cx)
    if clockwise and a1 >= a0 - 1e-9:
        a1 -= 2 * math.pi
    elif not clockwise and a1 <= a0 + 1e-9:
        a1 += 2 * math.pi
    sweep = a1 - a0
    n = max(1, math.ceil(abs(sweep) * r / step_mm))
    pts = [(cx + r * math.cos(a0 + sweep * k / n), cy + r * math.sin(a0 + sweep * k / n))
           for k in range(1, n)]
    pts.append((x1, y1))
    return pts


# --------------------------------------------------------------------------------------------
# Cutter languages. Each returns a list of byte chunks, written in order.


def encode_silhouette(passes, cfg):
    """GPGL for the Cameo 1: 20 units per mm, points sent as (y, x), every command ETX-ended."""

    def su(mm):
        return max(0, half_up(mm * 20))

    ox, oy = cfg["offset_x_mm"], cfg["offset_y_mm"]
    cmds = ["FY1", "FN0", "TB50,0", "FE0,0", "\\0,0",
            f"Z{su(cfg['height_mm'] + oy)},{su(cfg['width_mm'] + ox)}",
            "L0", "FE0,0", "FF0,0,0"]
    far = 0
    for p in passes:
        cmds += [f"!{p.speed}", f"FX{p.force}", "FC18" if cfg["tool"] == "blade" else "FC0"]
        for path in p.paths:
            if len(path) < 2:
                continue
            for n, (x, y) in enumerate(path):
                sx, sy = su(x + ox), su(y + oy)
                far = max(far, sy)
                cmds.append(f"{'M' if n == 0 else 'D'}{sy},{sx}")
    # Feed the media past the cut and make that the new origin, so the next job is on clean media.
    cmds += [f"M{far},0", "SO0"]
    return [b"\x1b\x04"] + [c.encode() + ETX for c in cmds]


def encode_hpgl(passes, cfg):
    """HPGL: 40 units per mm. X runs along the media (LightBurn's Y), Y across it."""

    def pu(mm):
        return half_up(mm * 40)

    w = cfg["width_mm"]
    out = ["IN;", "PA;", "SP1;"]
    for p in passes:
        for path in p.paths:
            if len(path) < 2:
                continue
            pts = [(pu(y), pu(w - x if cfg["mirror"] else x)) for x, y in path]
            out.append("PU%d,%d;" % pts[0])
            out.append("PD" + ",".join("%d,%d" % q for q in pts[1:]) + ";")
    out += ["PU0,0;", "SP0;"]
    return [s.encode() for s in out]


# --------------------------------------------------------------------------------------------
# The cutter: a device file, opened for each job.


class Device:
    def __init__(self, cfg):
        self.path = cfg["device"]
        self.baud = cfg["baud"]
        self.fd = None
        self.readable = False

    def __enter__(self):
        binary = getattr(os, "O_BINARY", 0)
        if self.path.startswith("/dev/") and not os.path.exists(self.path):
            raise NotCut(f"{self.path} not found: is the cutter plugged in and switched on?")
        if os.path.exists(self.path) and stat.S_ISCHR(os.stat(self.path).st_mode):
            self.fd = os.open(self.path, os.O_RDWR | getattr(os, "O_NOCTTY", 0) | binary)
            self.readable = True
            if os.isatty(self.fd):
                set_serial(self.fd, self.baud)
        else:  # a plain file: a dry run
            self.fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | binary, 0o644)
        return self

    def __exit__(self, *exc):
        os.close(self.fd)

    def write(self, data):
        view = memoryview(data)
        while view:
            view = view[os.write(self.fd, view):]

    def read(self, timeout):
        if not self.readable:
            return None
        try:
            ready, _, _ = select.select([self.fd], [], [], timeout)
            return os.read(self.fd, 64) if ready else b""
        except OSError:
            self.readable = False  # this device cannot report back
            return None


def set_serial(fd, baud):
    import termios
    speed = getattr(termios, f"B{baud}", None)
    if speed is None:
        raise SystemExit(f"unsupported baud rate {baud}")
    attrs = termios.tcgetattr(fd)
    attrs[0] = 0  # iflag: raw, no flow control
    attrs[1] = 0  # oflag
    attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
    attrs[3] = 0  # lflag
    attrs[4] = attrs[5] = speed
    termios.tcsetattr(fd, termios.TCSANOW, attrs)


def silhouette_status(dev):
    """'0' ready, '1' moving, '2' no media loaded, or None when the device cannot say."""
    if not dev.readable:
        return None
    dev.write(b"\x1b\x05")
    reply = b""
    deadline = time.monotonic() + 2
    while ETX not in reply and time.monotonic() < deadline:
        chunk = dev.read(0.25)
        if chunk is None:
            return None
        reply += chunk
    digits = [c for c in reply.split(ETX)[0].decode("ascii", "replace") if c.isdigit()]
    return digits[-1] if digits else None


class Stopped(Exception):
    pass


class NotCut(Exception):
    pass


def run_job(passes, cfg, cancel):
    """Send one job to the cutter. Raises NotCut if it never started, Stopped if cancelled."""
    silhouette = cfg["cutter"] == "silhouette"
    chunks = (encode_silhouette if silhouette else encode_hpgl)(passes, cfg)
    with Device(cfg) as dev:
        if silhouette:
            dev.write(chunks.pop(0))  # ESC EOT: initialise, then check it is ready
            waited = time.monotonic()
            while True:
                s = silhouette_status(dev)
                if s in (None, "0"):
                    break
                if s == "2":
                    raise NotCut("no media loaded: load it on the cutter, then Unlock and resend")
                if time.monotonic() - waited > 30:
                    raise NotCut(f"the cutter is not ready (status {s})")
                if cancel.wait(0.5):
                    raise Stopped()
        batch = b""
        for chunk in chunks:
            batch += chunk
            if len(batch) >= 512:
                if cancel.is_set():
                    raise Stopped()
                dev.write(batch)
                batch = b""
        dev.write(batch)
        if silhouette and dev.readable:
            while silhouette_status(dev) == "1":  # still cutting what it has buffered
                if cancel.wait(0.5):
                    raise Stopped()


# --------------------------------------------------------------------------------------------
# The GRBL side: what LightBurn talks to.


class Bridge:
    def __init__(self, cfg):
        self.cfg = cfg
        self.allow = [ipaddress.ip_network(a.strip(), strict=False)
                      for a in cfg["allow"].split(",") if a.strip()]
        self.client = None
        self.send_lock = threading.Lock()
        self.jobs = queue.Queue()
        self.busy = 0  # jobs queued or cutting
        self.busy_lock = threading.Lock()
        self.cancel = threading.Event()
        self.alarm = None
        self.job = Job(cfg)

    # -- network --

    def serve(self, sock):
        threading.Thread(target=self.cutter_loop, daemon=True).start()
        buf = b""
        while True:
            watch = [sock] + ([self.client] if self.client else [])
            ready, _, _ = select.select(watch, [], [])
            if sock in ready:
                conn, addr = sock.accept()
                if self.allow and not any(ipaddress.ip_address(addr[0]) in n for n in self.allow):
                    log(f"refused {addr[0]}: not in allow")
                    conn.close()
                    continue
                if self.client:
                    # Newest wins, so a LightBurn that comes back after sleep is not locked out.
                    log(f"{addr[0]} replaces the current connection")
                    self.drop_client()
                self.client, buf = conn, b""
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                log(f"LightBurn connected from {addr[0]}")
                self.send(BANNER)
                continue
            if self.client and self.client in ready:
                try:
                    data = self.client.recv(4096)
                except OSError:
                    data = b""
                if not data:
                    log("LightBurn disconnected")
                    self.drop_client()
                    continue
                buf = self.receive(buf + data)

    def drop_client(self):
        if self.job.has_cuts() and not self.job.ended:
            log("dropped a job that was still arriving: nothing was cut")
        self.job = Job(self.cfg, (self.job.x, self.job.y))
        with self.send_lock:
            try:
                self.client.close()
            except OSError:
                pass
            self.client = None

    def send(self, data):
        with self.send_lock:
            if self.client:
                try:
                    self.client.sendall(data)
                except OSError:
                    pass

    def reply(self, lines):
        self.send("".join(l + "\r\n" for l in lines).encode())

    def receive(self, buf):
        """Handle realtime bytes at once and complete lines in order; return what is left."""
        rest = b""
        for b in buf:
            c = bytes([b])
            if c == b"?":
                self.reply([self.status()])
            elif b == 0x18:  # Ctrl-X: soft reset
                self.reset()
                rest = b""
            elif c in (b"!", b"~") or b >= 0x80:
                pass  # pause/resume and overrides: not supported
            elif c in (b"\n", b"\r"):
                if rest.strip():
                    self.reply(self.line(rest.decode("ascii", "replace").strip()))
                rest = b""
            else:
                rest += c
        return rest

    def reset(self):
        while True:  # drop jobs not started yet
            try:
                self.jobs.get_nowait()
            except queue.Empty:
                break
            self.add_busy(-1)
        if self.busy:
            self.cancel.set()
            log("stop: cancelling the cut")
        self.job = Job(self.cfg, (self.job.x, self.job.y))
        self.send(BANNER)

    def status(self):
        if self.alarm:
            state = "Alarm"
        elif self.busy or self.job.has_cuts():
            state = "Run"
        else:
            state = "Idle"
        return f"<{state}|MPos:{self.job.x:.3f},{self.job.y:.3f},0.000|FS:0,0>"

    # -- lines --

    def line(self, text):
        if text.startswith("$"):
            return self.dollar(text.upper())
        if self.alarm:
            return ["error:9"]
        try:
            self.job.line(text)
        except GcodeError as e:
            log(f"error:{e.code} {e}")
            return [f"[MSG:{e}]", f"error:{e.code}"]
        out = []
        if self.job.ended:
            out = self.finish_job()
        return out + ["ok"]

    def finish_job(self):
        job, self.job = self.job, Job(self.cfg, (self.job.x, self.job.y))
        if not job.has_cuts():
            return ["[MSG:No cutting moves in this job: is the layer power above 2%?]"]
        bad = job.out_of_bounds()
        if bad:
            self.alarm = bad
            log(f"not cut: {bad}")
            return [f"[MSG:Not cut: {bad}]"]
        self.add_busy(1)
        self.jobs.put(job.passes)
        n = sum(len(p.paths) for p in job.passes)
        log(f"job received: {len(job.passes)} pass(es), {n} path(s)")
        return []

    def dollar(self, cmd):
        cfg = self.cfg
        if cmd == "$I":
            out = [f"[VER:1.1h.20190825:cutbridge {VERSION}]", "[OPT:V,15,128]"]
        elif cmd == "$$":
            rate = cfg["max_speed"] * cfg["mm_per_min_per_speed"]
            settings = {0: 10, 1: 25, 2: 0, 3: 0, 4: 0, 5: 0, 6: 0, 10: 1, 11: "0.010",
                        12: "0.002", 13: 0, 20: 0, 21: 0, 22: 0, 23: 0, 24: "25.000",
                        25: "500.000", 26: 250, 27: "1.000", 30: cfg["s_max"], 31: 0, 32: 1,
                        100: "20.000", 101: "20.000", 102: "20.000", 110: f"{rate:.3f}",
                        111: f"{rate:.3f}", 112: "500.000", 120: "1000.000", 121: "1000.000",
                        122: "1000.000", 130: f"{cfg['width_mm']:.3f}",
                        131: f"{cfg['height_mm']:.3f}", 132: "0.000"}
            out = [f"${k}={v}" for k, v in settings.items()]
        elif cmd == "$G":
            j = self.job
            out = [f"[GC:G{j.motion} G54 G17 {'G20' if j.scale != 1 else 'G21'} "
                   f"{'G90' if j.absolute else 'G91'} G94 {'M3' if j.laser else 'M5'} M9 T0 "
                   f"F{j.f:g} S{j.s:g}]"]
        elif cmd == "$#":
            out = [f"[{g}:0.000,0.000,0.000]" for g in
                   ("G54", "G55", "G56", "G57", "G58", "G59", "G28", "G30")]
            out += [f"[G92:{self.job.ox:.3f},{self.job.oy:.3f},0.000]", "[TLO:0.000]",
                    "[PRB:0.000,0.000,0.000:0]"]
        elif cmd in ("$X", "$H"):
            out = ["[MSG:Caution: Unlocked]"] if self.alarm else []
            self.alarm = None
        elif cmd == "$N":
            out = ["$N0=", "$N1="]
        elif cmd == "$":
            out = ["[HLP:$$ $# $G $I $N $x=val $Nx=line $J=line $SLP $C $X $H ~ ! ? ctrl-x]"]
        elif cmd.startswith("$J=") or re.fullmatch(r"\$(N?\d+|RST)=.*|\$SLP|\$C", cmd):
            out = []  # jogging and setting writes are accepted and ignored
        else:
            return ["error:3"]
        return out + ["ok"]

    # -- cutting --

    def cutter_loop(self):
        while True:
            passes = self.jobs.get()
            self.cancel.clear()
            try:
                started = time.monotonic()
                run_job(passes, self.cfg, self.cancel)
                log(f"job cut in {time.monotonic() - started:.0f} s")
            except Stopped:
                log("job stopped")
                self.reply(["[MSG:Stopped. The cutter may finish the moves it already has.]"])
            except NotCut as e:
                self.alarm = str(e)
                log(f"not cut: {e}")
                self.reply([f"[MSG:Not cut: {e}]"])
            except OSError as e:
                self.alarm = f"cannot use the cutter at {self.cfg['device']}: {e.strerror or e}"
                log(self.alarm)
                self.reply([f"[MSG:{self.alarm}]"])
            finally:
                self.add_busy(-1)

    def add_busy(self, n):
        with self.busy_lock:
            self.busy += n


def listen(address):
    host, _, port = address.rpartition(":")
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host or "0.0.0.0", int(port)))
    sock.listen(2)
    return sock


def main(argv=None):
    ap = argparse.ArgumentParser(description="LightBurn (GRBL over TCP) to a vinyl cutter.")
    ap.add_argument("--config", help="settings file (default: none, built-in defaults)")
    ap.add_argument("--listen", help="address:port to listen on, overrides the config")
    ap.add_argument("--device", help="cutter device file, overrides the config; "
                                     "a plain file path makes a dry run")
    ap.add_argument("--version", action="version", version=VERSION)
    args = ap.parse_args(argv)
    cfg = load_config(args.config)
    if args.listen:
        cfg["listen"] = args.listen
    if args.device:
        cfg["device"] = args.device
    sock = listen(cfg["listen"])
    log(f"cutbridge {VERSION}: {cfg['cutter']} at {cfg['device']}, "
        f"LightBurn on {cfg['listen']}")
    try:
        Bridge(cfg).serve(sock)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

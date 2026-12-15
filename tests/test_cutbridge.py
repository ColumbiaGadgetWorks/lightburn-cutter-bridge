# SPDX-License-Identifier: GPL-3.0-or-later
import os
import socket
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import cutbridge  # noqa: E402

HERE = os.path.dirname(__file__)
SAMPLE = open(os.path.join(HERE, "lightburn-sample.gc"), encoding="utf-8").read()


def cfg(**over):
    c = dict(cutbridge.DEFAULTS)
    c.update(over)
    return c


def job_from(text, **over):
    job = cutbridge.Job(cfg(**over))
    for line in text.splitlines():
        job.line(line)
    return job


class GcodeTests(unittest.TestCase):
    def test_lightburn_layers_become_passes(self):
        job = job_from(SAMPLE)
        self.assertTrue(job.ended)
        self.assertEqual([(p.force, p.speed) for p in job.passes], [(10, 3), (17, 5)])
        square = job.passes[0].paths
        self.assertEqual(square, [[(10, 10), (30, 10), (30, 30), (10, 30), (10, 10)]])
        self.assertEqual(len(job.passes[1].paths), 1)

    def test_travel_and_low_power_never_cut(self):
        job = job_from("M4\nG0 X10 Y10 S500\nG1 X20 S10\nM5\nG1 X30 S500\nM3\nG1 X40 S0\nM2")
        self.assertFalse(job.has_cuts())

    def test_relative_inches_and_g92(self):
        job = job_from("G20 G91\nM3 S1000\nG1 X1 F100\nG90 G21\nG92 X0 Y0\nG1 X5")
        path = job.passes[0].paths[0]
        self.assertEqual(path[0], (0, 0))
        self.assertAlmostEqual(path[1][0], 25.4)
        self.assertAlmostEqual(path[2][0], 30.4)

    def test_arc_reaches_its_end_on_the_circle(self):
        job = job_from("M3 S500\nG0 X20 Y10\nG2 X10 Y20 I-10 J0 F600")
        path = job.passes[0].paths[0]
        self.assertEqual(path[-1], (10, 20))
        for x, y in path:
            self.assertAlmostEqual(((x - 10) ** 2 + (y - 10) ** 2) ** 0.5, 10, places=6)
        self.assertGreater(len(path), 20)
        # G2 is clockwise in G-code axes: from (20,10) round through y < 10.
        self.assertTrue(any(y < 9 for _, y in path))

    def test_unsupported_codes_are_errors(self):
        with self.assertRaises(cutbridge.GcodeError):
            job_from("G38.2 X1")
        with self.assertRaises(cutbridge.GcodeError):
            job_from("G1 X1 Q")

    def test_out_of_bounds_is_reported(self):
        self.assertIsNone(job_from(SAMPLE).out_of_bounds())
        self.assertIn("outside", job_from("M3 S500\nG1 X300 F600").out_of_bounds())


class EncodeTests(unittest.TestCase):
    def test_silhouette_square(self):
        job = job_from("M3 S300\nG0 X10 Y10\nG1 X30 F1800\nG1 Y30\nM2")
        data = b"".join(cutbridge.encode_silhouette(job.passes, cfg()))
        expected = [b"\x1b\x04FY1", b"FN0", b"TB50,0", b"FE0,0", b"\\0,0", b"Z60000,6080",
                    b"L0", b"FE0,0", b"FF0,0,0", b"!3", b"FX10", b"FC18",
                    b"M220,380", b"D220,780", b"D620,780", b"M620,0", b"SO0", b""]
        self.assertEqual(data.split(b"\x03"), expected)

    def test_pen_has_no_blade_offset(self):
        job = job_from("M3 S300\nG1 X10 F600")
        data = b"".join(cutbridge.encode_silhouette(job.passes, cfg(tool="pen")))
        self.assertIn(b"FC0\x03", data)

    def test_hpgl_swaps_axes_and_mirrors(self):
        job = job_from("M3 S300\nG0 X10 Y20\nG1 X30\nM2")
        c = cfg(cutter="hpgl", width_mm=100.0)
        self.assertEqual(b"".join(cutbridge.encode_hpgl(job.passes, c)),
                         b"IN;PA;SP1;PU800,400;PD800,1200;PU0,0;SP0;")
        c["mirror"] = True
        self.assertIn(b"PU800,3600;PD800,2800;", b"".join(cutbridge.encode_hpgl(job.passes, c)))


class ConfigTests(unittest.TestCase):
    def write(self, text):
        f = tempfile.NamedTemporaryFile("w", suffix=".conf", delete=False)
        f.write(text)
        f.close()
        self.addCleanup(os.unlink, f.name)
        return f.name

    def test_values_and_hpgl_defaults(self):
        c = cutbridge.load_config(self.write(
            'cutter = "hpgl"  # a comment\ndevice = "/dev/ttyUSB0"\nbaud = 9600\nmirror = true\n'))
        self.assertEqual((c["cutter"], c["baud"], c["mirror"]), ("hpgl", 9600, True))
        self.assertEqual(c["offset_x_mm"], 0.0)

    def test_unknown_key_is_refused(self):
        with self.assertRaises(SystemExit):
            cutbridge.load_config(self.write("colour = 3\n"))

    def test_example_config_loads(self):
        c = cutbridge.load_config(os.path.join(HERE, "..", "cutbridge.conf"))
        self.assertEqual(c, cutbridge.DEFAULTS)


class Conn:
    def __init__(self, sock):
        self.sock, self.buf = sock, b""
        self.recv, self.sendall, self.close = sock.recv, sock.sendall, sock.close


class LightBurnSession(unittest.TestCase):
    """Talk to a running bridge the way LightBurn does, with a plain file as the cutter."""

    def setUp(self):
        fd, self.out = tempfile.mkstemp(suffix=".bin")
        os.close(fd)
        self.addCleanup(os.unlink, self.out)
        self.cfg = cfg(device=self.out)
        sock = cutbridge.listen("127.0.0.1:0")
        self.port = sock.getsockname()[1]
        self.bridge = cutbridge.Bridge(self.cfg)
        threading.Thread(target=self.bridge.serve, args=(sock,), daemon=True).start()
        self.conn = self.connect()

    def connect(self):
        conn = Conn(socket.create_connection(("127.0.0.1", self.port), timeout=5))
        self.addCleanup(conn.close)
        self.assertIn(b"Grbl 1.1h", self.read_until(conn, b"for help]\r\n"))
        return conn

    def read_until(self, conn, marker):
        while marker not in conn.buf:
            data = conn.recv(4096)
            if not data:
                self.fail("connection closed")
            conn.buf += data
        head, _, conn.buf = conn.buf.partition(marker)
        return head + marker

    def send(self, line, conn=None):
        conn = conn or self.conn
        conn.sendall(line.encode() + b"\n")
        return self.read_until(conn, b"ok\r\n").decode() if not line.startswith("\x18") else None

    def status(self):
        self.conn.sendall(b"?")
        return self.read_until(self.conn, b">\r\n").decode()

    def wait_idle(self):
        for _ in range(100):
            if "<Idle" in self.status():
                return
            time.sleep(0.05)
        self.fail("never went Idle")

    def test_handshake(self):
        self.assertIn("[VER:1.1h", self.send("$I"))
        settings = self.send("$$")
        for s in ("$30=1000", "$32=1", "$130=295.000", "$131=2999.000"):
            self.assertIn(s + "\r\n", settings)
        self.assertIn("[GC:G0 G54", self.send("$G"))
        self.assertEqual(self.send("$J=G91 X10 F1000"), "ok\r\n")
        self.assertEqual(self.send_raw("$BOGUS"), "error:3\r\n")

    def send_raw(self, line):
        self.conn.sendall(line.encode() + b"\n")
        return self.read_until(self.conn, b"\r\n").decode()

    def test_job_is_cut_once_it_ends(self):
        lines = [l for l in SAMPLE.splitlines()]
        for line in lines[:-1]:
            self.send(line)
        self.assertIn("<Run", self.status(), "a job still arriving reads as running")
        self.assertEqual(os.path.getsize(self.out), 0, "nothing is cut before M2")
        self.send(lines[-1])
        self.wait_idle()
        expected = b"".join(cutbridge.encode_silhouette(job_from(SAMPLE).passes, self.cfg))
        with open(self.out, "rb") as f:
            self.assertEqual(f.read(), expected)

    def test_a_dropped_connection_cuts_nothing(self):
        for line in SAMPLE.splitlines()[:-1]:
            self.send(line)
        self.conn.close()
        self.conn = self.connect()
        self.send("M2")
        self.wait_idle()
        self.assertEqual(os.path.getsize(self.out), 0)

    def test_stop_drops_the_job(self):
        for line in SAMPLE.splitlines()[:-1]:
            self.send(line)
        self.conn.sendall(b"\x18")
        self.read_until(self.conn, b"for help]\r\n")
        self.send("M2")
        self.wait_idle()
        self.assertEqual(os.path.getsize(self.out), 0)

    def test_out_of_bounds_alarms_until_unlocked(self):
        self.send("M3 S500")
        self.send("G1 X400 F600")
        self.assertIn("Not cut", self.send("M2"))
        self.assertIn("<Alarm", self.status())
        self.assertEqual(self.send_raw("G1 X1"), "error:9\r\n")
        self.assertIn("Unlocked", self.send("$X"))
        self.wait_idle()
        self.assertEqual(os.path.getsize(self.out), 0)

    def test_new_connection_replaces_old(self):
        other = self.connect()
        self.assertIn("[VER:", self.send("$I", other))


if __name__ == "__main__":
    unittest.main()

"""Tests that need no hardware:  python -m unittest discover tests"""
import os
import random
import struct
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import energytrace as et

Q = 126e-9  # coulombs per pulse used by the simulated probe


def simulate(current_at, seconds, tick_hz=et.TICK_HZ):
    """Byte stream a probe would send for a target drawing current_at(t) amps."""
    out = bytearray(b"\x34" + struct.pack("<H", tick_hz & 0xFFFF))
    acc = 0.0
    for tick in range(1, int(seconds * tick_hz) + 1):
        if tick % 256 == 0:
            out.append(0x40)
        acc += current_at(tick / float(tick_hz)) / tick_hz / Q
        n = int(acc)
        if n:
            acc -= n
            out += bytes((0x74, tick % 256, n)) if n < 256 else b"\x70" + struct.pack("<BH", tick % 256, n)
    return bytes(out)


def decode(stream, rate, seconds):
    dec, res, bins = et.StreamDecoder(), et.Resampler(et.TICK_HZ, rate), []
    for i in range(0, len(stream), 1000):       # arbitrary chunking, as USB would deliver it
        res.feed(dec.feed(stream[i:i + 1000]), bins)
    cap = et.Capture(rate, 3.3)
    cap.cal = et.Calibration(0.0, 1.5e-3 / Q, 1.5e-3)
    cap.current = [cap.cal.current(b * rate) for b in bins][:int(seconds * rate)]
    cap.events = [e for e in res.events if e[0] <= cap.duration]
    return cap, dec


class Offline(unittest.TestCase):
    def test_steady_current(self):
        cap, dec = decode(simulate(lambda t: 3e-3, 2.2), 1000, 2.0)
        self.assertEqual(dec.bad_bytes, 0)
        self.assertAlmostEqual(cap.stats()["mean"], 3e-3, delta=3e-5)
        self.assertAlmostEqual(cap.duration, 2.0)

    def test_low_current_is_smooth(self):
        cap, _ = decode(simulate(lambda t: 9e-6, 4.5), 100, 4.0)
        self.assertAlmostEqual(cap.stats()["mean"], 9e-6, delta=3e-7)
        self.assertLess(cap.stats()["max"], 12e-6)   # one pulse in one 10 ms bin would read 12.6 uA

    def test_window(self):
        cap, _ = decode(simulate(lambda t: 1e-3 if t < 1.05 else 5e-3, 2.2), 1000, 2.0)
        self.assertAlmostEqual(cap.window(0.1, 0.9).stats()["mean"], 1e-3, delta=3e-5)
        w = cap.window(1.2, 1.8)
        self.assertAlmostEqual(w.stats()["mean"], 5e-3, delta=5e-5)
        self.assertTrue(all(0 < t <= 0.6 + 1e-9 for t, _ in w.events))

    def test_fold_finds_period_and_shape(self):
        true_period = 0.05 * 1.013                   # the target's clock is 1.3% slow
        cap, _ = decode(simulate(lambda t: 3e-3 if (t % true_period) < 1e-3 else 5e-6, 10.3), 1000, 10.0)
        f = cap.fold(0.05, bins=100)
        self.assertAlmostEqual(f.period, true_period, delta=true_period * 2e-5)
        expected = 3e-3 * 1e-3 + 5e-6 * (true_period - 1e-3)
        self.assertAlmostEqual(f.charge, expected, delta=expected * 0.02)
        peak = max(f.current)
        self.assertGreater(peak, 2.5e-3)             # the 1 ms burst is resolved, not smeared
        self.assertLessEqual(sum(1 for c in f.current if c > peak / 2), 3)
        self.assertIn("<svg", f._repr_svg_())

    def test_files(self):
        import tempfile
        cap, _ = decode(simulate(lambda t: 2e-3, 1.2), 1000, 1.0)
        d = tempfile.mkdtemp()
        cap.save_csv(os.path.join(d, "a.csv"))
        cap.save_raw(os.path.join(d, "raw.csv"))
        back = et.load_csv(os.path.join(d, "a.csv"))
        self.assertAlmostEqual(back.stats()["mean"], cap.stats()["mean"], delta=1e-8)
        with open(os.path.join(d, "raw.csv")) as f:
            self.assertEqual(len(f.read().splitlines()), len(cap.events) + 2)
        self.assertIn("Mean current", cap.summary())
        self.assertIn("<svg", cap._repr_svg_())


if __name__ == "__main__":
    unittest.main()

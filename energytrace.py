#!/usr/bin/env python3
"""energytrace.py - EnergyTrace power measurements from a TI LaunchPad, no CCS required.

Talks directly to the XDS110-ET debug probe that is built into LaunchPads such
as the LP-MSPM0G3507, over USB.

Requirements: Python 3.8+ and the libusb-1.0 shared library. Nothing else.
    macOS:    brew install libusb          (or: pip install libusb-package)
    Linux:    apt install libusb-1.0-0     (or: pip install libusb-package)
    Windows:  pip install libusb-package

Command line:   python energytrace.py --help
From Python:    import energytrace
                cap = energytrace.capture(5)     # measure for 5 seconds
                print(cap.summary())             # cap.time, cap.current, cap.events
In a notebook a capture displays itself as a plot. See README.md.
"""

import argparse
import ctypes
import ctypes.util
import io
import os
import struct
import sys
import threading
import time
import warnings

__version__ = "0.2.0"

XDS110_VID = 0x0451
XDS110_PIDS = (0xBEF3, 0xBEF4)

# ----------------------------------------------------------------------------
# Minimal libusb-1.0 binding (ctypes, synchronous API only)
# ----------------------------------------------------------------------------


class UsbError(Exception):
    pass


LIBUSB_ERROR_TIMEOUT = -7
_LIBUSB_ERRORS = {
    -1: "I/O error",
    -2: "invalid parameter",
    -3: "access denied (insufficient permissions)",
    -4: "no such device (it may have been disconnected)",
    -5: "entity not found",
    -6: "resource busy (is CCS, UniFlash, or another debugger using the probe?)",
    -7: "timeout",
    -8: "overflow",
    -9: "pipe error",
    -10: "interrupted",
    -11: "out of memory",
    -12: "operation not supported on this platform (missing WinUSB driver?)",
    -99: "other error",
}


def _ti_libusb():
    """Copies of libusb that TI's VS Code extensions install alongside their OpenOCD."""
    import glob
    home = os.path.expanduser("~")
    if sys.platform == "darwin":
        roots = [os.path.join(home, "Library", "Application Support")]
    elif sys.platform == "win32":
        roots = [os.environ.get("APPDATA"), os.environ.get("LOCALAPPDATA")]
    else:
        roots = [os.environ.get("XDG_DATA_HOME") or os.path.join(home, ".local", "share"),
                 os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")]
    patterns = [os.path.join(r, "Texas Instruments", "CCSVSC", "resources", "debug_*", "openocd", "bin", "libusb-1.0*")
                for r in roots if r]
    patterns.append(os.path.join(home, ".vscode", "extensions", "ti-development-tools.energy-trace-tool-*",
                                 "resources", "openocd", "*", "openocd", "bin", "libusb-1.0*"))
    found = []
    for pat in patterns:
        found += sorted((f for f in glob.glob(pat) if f.endswith((".dylib", ".dll")) or ".so" in f), reverse=True)
    return found


def _find_libusb():
    """Locate the libusb-1.0 shared library without requiring any Python packages."""
    candidates = []
    if os.environ.get("LIBUSB_PATH"):
        candidates.append(os.environ["LIBUSB_PATH"])
    try:  # optional: `pip install libusb-package` bundles libusb for every OS
        import libusb_package  # type: ignore

        p = libusb_package.get_library_path()
        if p:
            candidates.append(str(p))
    except Exception:
        pass
    for name in ("usb-1.0", "libusb-1.0", "libusb-1.0.0"):
        p = ctypes.util.find_library(name)
        if p:
            candidates.append(p)
    if sys.platform == "darwin":
        candidates += [
            "/opt/homebrew/lib/libusb-1.0.dylib",
            "/usr/local/lib/libusb-1.0.dylib",
            "/opt/local/lib/libusb-1.0.dylib",
        ]
    elif sys.platform.startswith("linux"):
        candidates += ["libusb-1.0.so.0", "libusb-1.0.so"]
    elif sys.platform == "win32":
        candidates += ["libusb-1.0.dll"]
    candidates += _ti_libusb()
    errors = []
    for c in candidates:
        try:
            if sys.platform == "win32" and ctypes.sizeof(ctypes.c_void_p) == 4:
                return ctypes.WinDLL(c)  # 32-bit Windows builds of libusb use stdcall
            return ctypes.CDLL(c)
        except OSError as e:
            errors.append("%s: %s" % (c, e))
    raise UsbError(
        "Could not find the libusb-1.0 library.\n"
        "  It comes with TI's CCStudio extension for VS Code (once that has finished\n"
        "  installing its tools). Otherwise, on any OS:  pip install libusb-package\n"
        "  (or macOS: brew install libusb;  Linux: apt install libusb-1.0-0)\n"
        "  You can also set LIBUSB_PATH to the full path of the library."
    )


class _DeviceDescriptor(ctypes.Structure):
    _fields_ = [
        ("bLength", ctypes.c_uint8),
        ("bDescriptorType", ctypes.c_uint8),
        ("bcdUSB", ctypes.c_uint16),
        ("bDeviceClass", ctypes.c_uint8),
        ("bDeviceSubClass", ctypes.c_uint8),
        ("bDeviceProtocol", ctypes.c_uint8),
        ("bMaxPacketSize0", ctypes.c_uint8),
        ("idVendor", ctypes.c_uint16),
        ("idProduct", ctypes.c_uint16),
        ("bcdDevice", ctypes.c_uint16),
        ("iManufacturer", ctypes.c_uint8),
        ("iProduct", ctypes.c_uint8),
        ("iSerialNumber", ctypes.c_uint8),
        ("bNumConfigurations", ctypes.c_uint8),
    ]


class Usb:
    """Thin wrapper around the handful of libusb calls we need."""

    def __init__(self):
        self.lib = lib = _find_libusb()
        vp = ctypes.c_void_p
        lib.libusb_init.argtypes = [ctypes.POINTER(vp)]
        lib.libusb_exit.argtypes = [vp]
        lib.libusb_get_device_list.argtypes = [vp, ctypes.POINTER(ctypes.POINTER(vp))]
        lib.libusb_get_device_list.restype = ctypes.c_ssize_t
        lib.libusb_free_device_list.argtypes = [ctypes.POINTER(vp), ctypes.c_int]
        lib.libusb_get_device_descriptor.argtypes = [vp, ctypes.POINTER(_DeviceDescriptor)]
        lib.libusb_open.argtypes = [vp, ctypes.POINTER(vp)]
        lib.libusb_close.argtypes = [vp]
        lib.libusb_close.restype = None
        lib.libusb_claim_interface.argtypes = [vp, ctypes.c_int]
        lib.libusb_release_interface.argtypes = [vp, ctypes.c_int]
        lib.libusb_get_string_descriptor_ascii.argtypes = [vp, ctypes.c_uint8, ctypes.c_char_p, ctypes.c_int]
        lib.libusb_control_transfer.argtypes = [
            vp, ctypes.c_uint8, ctypes.c_uint8, ctypes.c_uint16, ctypes.c_uint16,
            ctypes.c_char_p, ctypes.c_uint16, ctypes.c_uint,
        ]
        lib.libusb_bulk_transfer.argtypes = [
            vp, ctypes.c_ubyte, ctypes.c_char_p, ctypes.c_int,
            ctypes.POINTER(ctypes.c_int), ctypes.c_uint,
        ]
        lib.libusb_clear_halt.argtypes = [vp, ctypes.c_ubyte]
        self.ctx = vp()
        self.check(lib.libusb_init(ctypes.byref(self.ctx)), "libusb_init")

    @staticmethod
    def check(rc, what):
        if rc < 0:
            raise UsbError("%s failed: %s (libusb error %d)" % (what, _LIBUSB_ERRORS.get(rc, "unknown"), rc))
        return rc

    def find_probes(self):
        """Return [(device_pointer, serial_or_None, product_string_or_None)] for attached XDS110s.

        The caller must keep using this Usb object; device pointers stay valid
        until close().
        """
        lst = ctypes.POINTER(ctypes.c_void_p)()
        n = self.check(self.lib.libusb_get_device_list(self.ctx, ctypes.byref(lst)), "device enumeration")
        self._devlist = lst
        found = []
        for i in range(n):
            dev = ctypes.c_void_p(lst[i])
            desc = _DeviceDescriptor()
            if self.lib.libusb_get_device_descriptor(dev, ctypes.byref(desc)) != 0:
                continue
            if desc.idVendor == XDS110_VID and desc.idProduct in XDS110_PIDS:
                found.append((dev, desc))
        return found

    def open(self, dev):
        h = ctypes.c_void_p()
        self.check(self.lib.libusb_open(dev, ctypes.byref(h)), "opening the XDS110")
        return h

    def string(self, h, index):
        if not index:
            return None
        buf = ctypes.create_string_buffer(256)
        n = self.lib.libusb_get_string_descriptor_ascii(h, index, buf, 256)
        return buf.raw[:n].decode("ascii", "replace") if n > 0 else None

    def config_descriptor(self, h):
        buf = ctypes.create_string_buffer(1024)
        n = self.check(
            self.lib.libusb_control_transfer(h, 0x80, 6, 0x0200, 0, buf, 1024, 1000),
            "reading the USB configuration descriptor",
        )
        return buf.raw[:n]

    def bulk_write(self, h, ep, data, timeout_ms=1000):
        done = ctypes.c_int()
        self.check(self.lib.libusb_bulk_transfer(h, ep, bytes(data), len(data), ctypes.byref(done), timeout_ms),
                   "USB write")
        if done.value != len(data):
            raise UsbError("short USB write (%d of %d bytes)" % (done.value, len(data)))

    def bulk_read(self, h, ep, size, timeout_ms=1000):
        """Read up to `size` bytes. Returns b'' on timeout."""
        buf = ctypes.create_string_buffer(size)
        done = ctypes.c_int()
        rc = self.lib.libusb_bulk_transfer(h, ep, buf, size, ctypes.byref(done), timeout_ms)
        if rc == LIBUSB_ERROR_TIMEOUT:
            return buf.raw[:done.value]
        self.check(rc, "USB read")
        return buf.raw[:done.value]


def parse_interfaces(cfg):
    """Parse a raw configuration descriptor into
    [{'num', 'class', 'subclass', 'protocol', 'istr', 'eps': [(addr, attrs, maxpkt)]}]."""
    out = []
    i = 0
    cur = None
    while i + 2 <= len(cfg):
        ln, typ = cfg[i], cfg[i + 1]
        if ln < 2:
            break
        if typ == 4 and ln >= 9:  # interface
            cur = {"num": cfg[i + 2], "alt": cfg[i + 3], "class": cfg[i + 5], "subclass": cfg[i + 6],
                   "protocol": cfg[i + 7], "istr": cfg[i + 8], "eps": []}
            out.append(cur)
        elif typ == 5 and ln >= 7 and cur is not None:  # endpoint
            cur["eps"].append((cfg[i + 2], cfg[i + 3], cfg[i + 4] | (cfg[i + 5] << 8)))
        i += ln
    return out


# ----------------------------------------------------------------------------
# XDS110 command protocol
# ----------------------------------------------------------------------------

CMD_DISCONNECT = 0x02
CMD_VERSION = 0x03
CMD_ET_SETUP = 0x1D
CMD_ET_CALIBRATE = 0x1E
CMD_ET_START = 0x1F
CMD_ET_STOP = 0x20
CMD_ET_CLEANUP = 0x21
CMD_CONNECT_ET = 0x28
CMD_ET_SETUP_RANGE = 0x30
CMD_ET_SETUP_DIG = 0x31
CMD_ET_HARDWARE_INFO = 0x46


class XdsError(Exception):
    def __init__(self, cmd, code):
        self.cmd, self.code = cmd, code
        Exception.__init__(self, "XDS110 command 0x%02x failed with error %d" % (cmd, code))


class XDS110:
    """An open XDS110 probe: the debug-command interface plus the EnergyTrace data port."""

    def __init__(self, serial=None):
        self.usb = usb = Usb()
        probes = usb.find_probes()
        if not probes:
            raise UsbError("No XDS110 debug probe found. Is the LaunchPad plugged in?")
        chosen = None
        seen = []
        last_err = None
        for dev, desc in probes:
            try:
                h = usb.open(dev)
            except UsbError as e:
                last_err = e
                continue
            sn = usb.string(h, desc.iSerialNumber)
            seen.append(sn)
            if chosen is None and (serial is None or sn == serial):
                chosen = (h, desc, sn)
            else:
                usb.lib.libusb_close(h)
        if chosen is None:
            if last_err and not seen:
                raise last_err
            raise UsbError("No XDS110 with serial %r (found: %s)" % (serial, ", ".join(map(str, seen)) or "none"))
        if serial is None and len(seen) > 1:
            sys.stderr.write("Note: several XDS110 probes found (%s); using %s. Use --serial to choose.\n"
                             % (", ".join(map(str, seen)), chosen[2]))
        self.h, desc, self.serial = chosen
        self.product = usb.string(self.h, desc.iProduct)
        self.interfaces = parse_interfaces(usb.config_descriptor(self.h))
        # The debug-command interface and the EnergyTrace data port are the two
        # vendor-specific (class 0xFF) interfaces, in that order.
        self.cmd_if = self.data_if = None
        for itf in self.interfaces:
            if itf["class"] != 0xFF:
                continue
            ins = [e[0] for e in itf["eps"] if e[0] & 0x80 and (e[1] & 3) == 2]
            outs = [e[0] for e in itf["eps"] if not e[0] & 0x80 and (e[1] & 3) == 2]
            if ins and outs and self.cmd_if is None:
                self.cmd_if, self.ep_out, self.ep_in = itf["num"], outs[0], ins[0]
            elif ins and self.data_if is None:
                self.data_if, self.ep_data = itf["num"], ins[0]
        if self.cmd_if is None:
            raise UsbError("This XDS110 does not expose a debug command interface (unexpected USB layout).")
        self._claimed = []
        self._claim(self.cmd_if)

    def _claim(self, num):
        if num in self._claimed:
            return
        self.usb.check(self.usb.lib.libusb_claim_interface(self.h, num), "claiming USB interface %d" % num)
        self._claimed.append(num)

    def claim_data_port(self):
        if self.data_if is None:
            raise UsbError("This XDS110 has no EnergyTrace data port. Its USB configuration may have "
                           "EnergyTrace disabled, or it is not an XDS110-ET.")
        self._claim(self.data_if)

    def close(self):
        if getattr(self, "h", None):
            for num in self._claimed:
                self.usb.lib.libusb_release_interface(self.h, num)
            self.usb.lib.libusb_close(self.h)
            self.h = None

    # -- command transport: '*' | u16le len | cmd | args  ->  '*' | u16le len | i32le err | data
    def command(self, cmd, args=b"", timeout_ms=4000, check=True):
        pkt = b"*" + struct.pack("<HB", 1 + len(args), cmd) + bytes(args)
        self.usb.bulk_write(self.h, self.ep_out, pkt)
        buf = b""
        deadline = time.time() + timeout_ms / 1000.0
        need = 7
        while len(buf) < need:
            chunk = self.usb.bulk_read(self.h, self.ep_in, 4096, 250)
            buf += chunk
            if len(buf) >= 3:
                if buf[0:1] != b"*":
                    raise UsbError("unexpected reply from XDS110: %s" % buf[:16].hex())
                need = 3 + struct.unpack_from("<H", buf, 1)[0]
            if not chunk and time.time() > deadline:
                raise UsbError("XDS110 did not answer command 0x%02x" % cmd)
        err = struct.unpack_from("<i", buf, 3)[0]
        if err and check:
            raise XdsError(cmd, err)
        return err, buf[7:need]

    def version(self):
        _, d = self.command(CMD_VERSION)
        fw, hw = struct.unpack_from("<IH", d)
        return fw, hw

    def read_data(self, size=16384, timeout_ms=200):
        return self.usb.bulk_read(self.h, self.ep_data, size, timeout_ms)


def fw_string(fw):
    # 0x03000041 -> "3.0.0.41" (BCD-ish: each byte printed in hex)
    return "%x.%x.%x.%x" % ((fw >> 24) & 0xFF, (fw >> 16) & 0xFF, (fw >> 8) & 0xFF, fw & 0xFF)


# ----------------------------------------------------------------------------
# EnergyTrace (DC-DC pulse counting mode, as built into LaunchPads)
# ----------------------------------------------------------------------------
#
# How the measurement works: the probe powers the target through a small
# switching (DC-DC) converter. Every switching pulse delivers the same fixed
# packet of charge, so the probe only has to COUNT pulses: the pulse rate is
# proportional to the current the target draws. The probe has a built-in
# calibration resistor, so we can measure what pulse rate a known current
# produces and scale everything else from that.
#
# Data stream (bulk IN endpoint of the data port), after ET_START:
#   0x34 lo hi          config: tick rate in Hz (u16 little-endian)
#   0x40..0x5f          heartbeat: the 8-bit tick counter wrapped (add 256 ticks)
#   0x70 tt p_lo p_hi   `p` pulses were counted, at tick (base + tt)
#   0x74 tt pp          same, with a 1-byte pulse count
#   0x80..0x9f          over-current: the probe has shut the measurement down
# A pulse packet is only sent for ticks in which at least one pulse occurred.

TICK_HZ = 48000           # time base we ask the probe for
CAL_RESISTOR_OHMS = 2200.0  # on-board calibration load (calibration index 1)
CAL_WINDOW_TICKS = 50785    # how long the probe counts pulses for one calibration point
PULSE_MODE_HW = (0x28, 0x2D)  # XDS110-ET hardware IDs that use this scheme
SKIP_EVENTS = 10          # the first few pulse packets after start are stale


class StreamDecoder:
    """Turns the raw data-port byte stream into (tick, pulses) events."""

    def __init__(self):
        self.buf = b""
        self.base = 0
        self.tick_hz = None
        self.bad_bytes = 0
        self.overcurrent = False

    def feed(self, data):
        buf = self.buf + data
        n = len(buf)
        i = 0
        base = self.base
        events = []
        while i < n:
            h = buf[i]
            if h == 0x70:
                if i + 4 > n:
                    break
                events.append((base + buf[i + 1], buf[i + 2] | (buf[i + 3] << 8)))
                i += 4
            elif h == 0x74:
                if i + 3 > n:
                    break
                events.append((base + buf[i + 1], buf[i + 2]))
                i += 3
            elif h & 0xE0 == 0x40:
                base += 256
                i += 1
            elif h == 0x34:
                if i + 3 > n:
                    break
                self.tick_hz = buf[i + 1] | (buf[i + 2] << 8)
                i += 3
            elif h & 0xE0 == 0x80:
                self.overcurrent = True
                i += 1
            else:
                self.bad_bytes += 1
                i += 1
        self.buf = buf[i:]
        self.base = base
        return events


class Resampler:
    """Converts pulse events into evenly spaced current samples.

    An event (tick, pulses) means "`pulses` packets of charge were delivered
    since the previous event". We spread that charge evenly over the time since
    the previous event and add it up in fixed-width time bins. This gives the
    right answer both at high currents (many pulses per bin) and at very low
    currents (many bins per pulse).
    """

    def __init__(self, tick_hz, rate_hz):
        self.tick_hz = float(tick_hz)
        self.events = []                    # raw data: (seconds, pulses)
        self.w = float(tick_hz) / rate_hz   # bin width in ticks
        self.prev = None                    # tick of the previous event
        self.t0 = None
        self.bin = 0                        # index of the bin being filled
        self.acc = 0.0                      # pulses accumulated in that bin
        self.skip = SKIP_EVENTS

    def feed(self, events, out):
        """Append completed bins (pulses per bin, as floats) to `out`."""
        w = self.w
        for tick, pulses in events:
            if self.skip:
                self.skip -= 1
                self.prev = self.t0 = tick
                continue
            a = self.prev - self.t0          # interval (a, b] in ticks since t0
            b = tick - self.t0
            if b <= a:
                continue
            self.events.append((b / self.tick_hz, pulses))
            density = pulses / float(b - a)
            last = int(b / w)
            while self.bin < last:           # this event completes one or more bins
                edge = (self.bin + 1) * w
                out.append(self.acc + density * (edge - a))
                a = edge
                self.acc = 0.0
                self.bin += 1
            self.acc += density * (b - a)
            self.prev = tick


class Calibration:
    def __init__(self, zero_rate, load_rate, load_current_a):
        self.zero_rate = zero_rate            # pulses/s with no load
        self.load_rate = load_rate            # pulses/s with the calibration resistor
        self.load_current = load_current_a    # A through the calibration resistor
        self.amps_per_pps = load_current_a / (load_rate - zero_rate)

    def current(self, pulses_per_s):
        return (pulses_per_s - self.zero_rate) * self.amps_per_pps

    @property
    def charge_per_pulse(self):               # coulombs
        return self.amps_per_pps


class EnergyTrace:
    """One measurement session on an open XDS110."""

    def __init__(self, xds, voltage=3.3):
        self.x = xds
        self.voltage = voltage
        self.started = False
        self.reset_held = False
        fw, hw = xds.version()
        self.hw = hw
        if hw not in PULSE_MODE_HW:
            raise UsbError(
                "This probe (hardware ID 0x%02x) is not a LaunchPad-style XDS110-ET. Only the "
                "pulse-counting EnergyTrace built into LaunchPads (hardware IDs %s) is supported."
                % (hw, ", ".join("0x%02x" % h for h in PULSE_MODE_HW)))
        err, _ = xds.command(CMD_ET_HARDWARE_INFO, check=False)
        if err:
            raise UsbError("The probe reports that EnergyTrace is not available (error %d)." % err)
        xds.claim_data_port()

    def setup(self):
        x = self.x
        x.command(CMD_CONNECT_ET, check=False)
        # Make sure no earlier session is still running, then throw away stale data.
        x.command(CMD_ET_STOP, check=False)
        x.command(CMD_ET_CLEANUP, check=False)
        while x.read_data(timeout_ms=50):
            pass
        x.command(CMD_ET_SETUP_RANGE, b"\x00")
        x.command(CMD_ET_SETUP_DIG, b"\x00")
        # mode 0 = pulse counting, no digital trace, tick rate, no trigger
        x.command(CMD_ET_SETUP, struct.pack("<BBIB", 0, 0, TICK_HZ, 0))

    def calibrate(self):
        """Measure the pulse rate with no load and with the on-board calibration resistor."""
        rates = []
        suspect = False
        for idx in (0, 1):
            _, d = self.x.command(CMD_ET_CALIBRATE, struct.pack("<H", idx), timeout_ms=15000)
            pulses, ticks = struct.unpack("<II", d[:8])
            if not ticks:
                raise UsbError("EnergyTrace calibration returned no data.")
            # The probe counts pulses for about 1.058 s (50785 ticks). It has
            # been seen to report a far smaller tick count (2022) alongside
            # pulse counts that match the full window, and then to repeat that
            # answer until it is power cycled. Taking that tick count at face
            # value makes every current about 25 times too small.
            if ticks < CAL_WINDOW_TICKS // 2:
                suspect = True
                ticks = CAL_WINDOW_TICKS
            rates.append(pulses * float(TICK_HZ) / ticks)
        if rates[1] <= rates[0] * 1.5 + 1:
            raise UsbError("EnergyTrace calibration failed (pulse rates %.1f/s and %.1f/s)." % tuple(rates))
        self.cal = Calibration(rates[0], rates[1], self.voltage / CAL_RESISTOR_OHMS)
        self.cal.suspect = suspect
        return self.cal

    def hold_reset(self, hold):
        self.x.command(0x0E, b"\x00" if hold else b"\x01", check=False)
        self.reset_held = hold

    def start(self):
        self.x.command(CMD_ET_START)
        self.started = True

    def stop(self):
        x = self.x
        try:
            if self.started:
                x.command(CMD_ET_STOP, check=False)
                self.started = False
            x.command(CMD_ET_CLEANUP, check=False)
            if self.reset_held:
                self.hold_reset(False)
            x.command(CMD_DISCONNECT, check=False)
        except UsbError:
            pass


class Capture:
    """Result of a measurement.

    current   amps, one sample every 1/rate seconds
    time      seconds, same length as current
    events    raw data: (seconds, pulses) for each probe tick (1/48000 s) in
              which the converter delivered charge pulses
    cal       calibration; cal.charge_per_pulse is in coulombs
    In a Jupyter notebook a Capture displays itself as a plot.
    """

    def __init__(self, rate_hz, voltage):
        self.rate = rate_hz
        self.voltage = voltage
        self.current = []
        self.events = []
        self.cal = None
        self.lost = 0
        self.overcurrent = False

    @property
    def time(self):
        return [i / float(self.rate) for i in range(len(self.current))]

    @property
    def duration(self):
        return len(self.current) / float(self.rate)

    def stats(self):
        c = self.current
        n = len(c)
        if not n:
            return None
        mean = sum(c) / n
        charge = sum(c) / self.rate
        return {"duration": n / float(self.rate), "samples": n, "mean": mean, "min": min(c), "max": max(c),
                "charge": charge, "power": mean * self.voltage, "energy": charge * self.voltage}

    def summary(self):
        """Duration, mean/min/max current, power and energy as text."""
        st = self.stats()
        if not st:
            return "No samples."
        out = io.StringIO()
        print_summary(st, self.voltage, out)
        return out.getvalue()

    def window(self, start=0.0, end=None):
        """The part of the capture between `start` and `end` seconds, as a new Capture."""
        end = self.duration if end is None else min(end, self.duration)
        a, b = int(round(start * self.rate)), int(round(end * self.rate))
        w = Capture(self.rate, self.voltage)
        w.cal, w.lost, w.overcurrent = self.cal, self.lost, self.overcurrent
        w.current = self.current[a:b]
        t0, t1 = a / float(self.rate), b / float(self.rate)
        w.events = [(t - t0, p) for t, p in self.events if t0 < t <= t1]
        return w

    def fold(self, period, bins=200, tune=0.03):
        """Average current across one cycle of a signal that repeats every `period` seconds.

        Every pulse is placed by its arrival time within the cycle, so many
        cycles add up to a profile with far finer time detail than one cycle
        gives. The target's clock rarely matches the probe's exactly, so the
        period is adjusted by up to +/- `tune` (0.03 = 3%) to give the sharpest
        profile; the value found is in the result's `period`. tune=0 disables it.
        """
        if not self.events or self.cal is None:
            raise ValueError("fold() needs the raw pulse data of a live capture.")
        if not 0 < period <= self.duration / 2.0:
            raise ValueError("The period must be positive and at most half the capture length.")
        if tune:
            period = tune_period(self.events, period, self.duration, bins, tune)
        cycles = int(self.duration / period)
        hist = fold_events([e for e in self.events if e[0] <= cycles * period], period, bins)
        per_s = bins / (period * cycles)      # pulses in a bin -> pulses per second
        f = Folded(period, cycles, [self.cal.current(h * per_s) for h in hist], self.voltage)
        return f

    def svg(self, title=None):
        st = self.stats()
        if not st:
            return make_svg([0.0], 1.0, "No samples")
        return make_svg(self.current, st["duration"],
                        title or "Mean %s over %.3g s" % (eng(st["mean"], "A"), st["duration"]))

    def _repr_svg_(self):
        return self.svg()

    def save_csv(self, path):
        """Write time_s, current_mA, power_mW, energy_mJ."""
        write_csv(path, self)

    def save_raw(self, path):
        """Write the raw pulse data: time_s, pulses."""
        write_raw(path, self)


class Folded:
    """Average current across one cycle (see Capture.fold).

    time, current   bin centres in seconds and amps
    period          the period used, after tuning
    cycles          how many cycles were averaged
    charge          coulombs per cycle
    """

    def __init__(self, period, cycles, current, voltage):
        self.period, self.cycles, self.current, self.voltage = period, cycles, current, voltage

    @property
    def time(self):
        n = len(self.current)
        return [(i + 0.5) * self.period / n for i in range(n)]

    @property
    def charge(self):
        return sum(self.current) / len(self.current) * self.period

    def summary(self):
        return ("Period:           %.4f ms (%d cycles averaged)\n"
                "Charge per cycle: %s\nEnergy per cycle: %s\n"
                % (self.period * 1e3, self.cycles, eng(self.charge, "C"), eng(self.charge * self.voltage, "J")))

    def svg(self, title=None):
        return make_svg(self.current, self.period * 1e3,
                        title or "One cycle of %.4g ms: %s per cycle, %d cycles averaged"
                        % (self.period * 1e3, eng(self.charge, "C"), self.cycles),
                        "time within one cycle (ms)")

    def _repr_svg_(self):
        return self.svg()


def fold_events(events, period, bins):
    """Histogram of pulses by arrival time within `period`: pulses per bin."""
    hist = [0.0] * bins
    k = bins / float(period)
    for t, p in events:
        hist[int((t % period) * k) % bins] += p
    return hist


def tune_period(events, period, duration, bins=200, tune=0.03):
    """Find the period within +/- `tune` of `period` that gives the sharpest folded profile."""
    if len(events) > 20000:                  # plenty for finding the period, and keeps this quick
        events = events[::len(events) // 20000 + 1]

    def sharpness(p, nb):
        h = fold_events(events, p, nb)
        m = sum(h) / nb
        return sum((v - m) ** 2 for v in h)

    best, span = period, period * tune
    # Coarse to fine. A step must not shift the last cycle by more than about
    # half a bin, or the search could step over the peak.
    for nb in (8, 32, bins):
        nb = min(nb, bins)
        step = best * best / (2.0 * nb * duration)
        n = min(int(span / step) + 1, 2000)
        cands = [best + k * span / n for k in range(-n, n + 1)]
        best = max(cands, key=lambda p: sharpness(p, nb))
        span = 2.0 * step
    return best


def run_capture(xds, duration, rate_hz=1000, voltage=3.3, hold_reset=False, progress=None, announce=None):
    """Run one EnergyTrace measurement. `duration` in seconds (None = until Ctrl-C)."""
    et = EnergyTrace(xds, voltage)
    cap = Capture(rate_hz, voltage)
    dec = StreamDecoder()
    res = Resampler(TICK_HZ, rate_hz)
    chunks = []
    stop_reading = threading.Event()
    reader_error = []

    def reader():
        # Reading happens in its own thread so that the probe's buffer never
        # overflows while the main thread is busy decoding or printing.
        try:
            while not stop_reading.is_set():
                d = xds.read_data(16384, 100)
                if d:
                    chunks.append(d)
        except UsbError as e:
            reader_error.append(e)

    th = threading.Thread(target=reader)
    th.daemon = True
    bins = []
    try:
        et.setup()
        if hold_reset:
            et.hold_reset(True)
        cap.cal = et.calibrate()
        if announce:
            announce(cap)
        et.start()
        th.start()
        n_wanted = None if duration is None else int(round(duration * rate_hz))
        last_progress = time.time()
        reported = 0
        try:
            while n_wanted is None or len(cap.current) < n_wanted:
                if reader_error:
                    raise reader_error[0]
                if not chunks:
                    time.sleep(0.01)
                    continue
                data = chunks.pop(0)
                del bins[:]
                res.feed(dec.feed(data), bins)
                scale = float(rate_hz)
                for b in bins:
                    cap.current.append(cap.cal.current(b * scale))
                if dec.overcurrent:
                    cap.overcurrent = True
                    break
                if progress and time.time() - last_progress >= 0.5 and len(cap.current) > reported:
                    progress(cap, reported)
                    reported = len(cap.current)
                    last_progress = time.time()
        except KeyboardInterrupt:
            if duration is not None and not cap.current:
                raise
        if n_wanted is not None:
            del cap.current[n_wanted:]
    finally:
        stop_reading.set()
        if th.is_alive():
            th.join(1.0)
        et.stop()
    cap.lost = dec.bad_bytes
    cap.events = [e for e in res.events if e[0] <= cap.duration]
    return cap


def capture(duration=5.0, rate=1000, voltage=3.3, hold_reset=False, serial=None):
    """Measure the current drawn by the target and return a Capture.

    duration    seconds (None = until interrupted)
    rate        samples per second in the result, 1 to 48000
    voltage     supply voltage assumed when computing power and energy
    hold_reset  hold the microcontroller in reset, to see what the rest of the board draws
    serial      probe serial number, if several LaunchPads are attached
    The target keeps running; it is not reset or halted.
    """
    if not 1 <= rate <= TICK_HZ:
        raise ValueError("rate must be between 1 and %d" % TICK_HZ)
    x = XDS110(serial)
    try:
        cap = run_capture(x, duration, rate, voltage, hold_reset)
    finally:
        x.close()
    if getattr(cap.cal, "suspect", False):
        warnings.warn("The probe reported an implausible calibration time. Treat currents as "
                      "approximate (about 15%). Replugging the LaunchPad may clear this.")
    if cap.overcurrent:
        warnings.warn("The probe stopped the measurement because the target drew too much current.")
    if cap.lost:
        warnings.warn("%d unexpected bytes in the data stream were skipped." % cap.lost)
    return cap


def load_csv(path, voltage=3.3):
    """Read a file saved by save_csv() or `capture -o` back into a Capture (without raw pulse data)."""
    t, c = read_csv(path)
    if len(t) < 2:
        raise UsbError("%s contains no data." % path)
    cap = Capture((len(t) - 1) / (t[-1] - t[0]), voltage)
    cap.current = c
    return cap


# ----------------------------------------------------------------------------
# Output helpers
# ----------------------------------------------------------------------------


def eng(value, unit):
    """Format with an engineering prefix: 0.00787 A -> '7.870 mA'."""
    a = abs(value)
    for scale, prefix in ((1.0, ""), (1e-3, "m"), (1e-6, "u"), (1e-9, "n")):
        if a >= scale or prefix == "n":
            return "%.3f %s%s" % (value / scale, prefix, unit)


def write_csv(path, cap):
    dt = 1.0 / cap.rate
    v = cap.voltage
    e = 0.0
    f = sys.stdout if path == "-" else open(path, "w")
    try:
        f.write("time_s,current_mA,power_mW,energy_mJ\n")
        for i, c in enumerate(cap.current):
            e += c * v * dt
            f.write("%.6f,%.6f,%.6f,%.6f\n" % (i * dt, c * 1e3, c * v * 1e3, e * 1e3))
    finally:
        if f is not sys.stdout:
            f.close()


def write_raw(path, cap):
    with open(path, "w") as f:
        if cap.cal is not None:
            f.write("# charge per pulse %.4f nC; %.2f pulses/s at no load\n"
                    % (cap.cal.charge_per_pulse * 1e9, cap.cal.zero_rate))
        f.write("time_s,pulses\n")
        for t, p in cap.events:
            f.write("%.7f,%d\n" % (t, p))


def read_csv(path):
    t, c = [], []
    with open(path) as f:
        header = f.readline().strip().split(",")
        if header[:2] != ["time_s", "current_mA"]:
            raise UsbError("%s does not look like a file written by this tool." % path)
        for line in f:
            p = line.split(",")
            if len(p) >= 2:
                t.append(float(p[0]))
                c.append(float(p[1]) * 1e-3)
    return t, c


def _columns(values, ncols):
    """Reduce `values` to `ncols` (min, mean, max) triples."""
    n = len(values)
    cols = []
    for k in range(ncols):
        lo, hi = k * n // ncols, max((k + 1) * n // ncols, k * n // ncols + 1)
        seg = values[lo:hi]
        cols.append((min(seg), sum(seg) / len(seg), max(seg)))
    return cols


def ascii_plot(current, rate, width=None, height=12, out=sys.stdout):
    """Plot current vs time with plain characters. Each column shows the range
    (':') and the mean ('#') of the samples that fall into it."""
    if not current:
        return
    if width is None:
        try:
            import shutil
            width = shutil.get_terminal_size((80, 24)).columns
        except Exception:
            width = 80
    ncols = max(10, min(width - 12, len(current)))
    cols = _columns(current, ncols)
    lo = min(c[0] for c in cols)
    hi = max(c[2] for c in cols)
    if hi - lo < 1e-9:
        hi = lo + 1e-9
    pad = (hi - lo) * 0.05
    lo, hi = min(lo, max(lo - pad, 0.0)) if lo >= 0 else lo - pad, hi + pad
    scale = 1e-3 if max(abs(lo), abs(hi)) >= 1e-3 else 1e-6
    unit = "mA" if scale == 1e-3 else "uA"

    def row(v):
        return min(height - 1, max(0, int((v - lo) / (hi - lo) * height)))

    grid = [[" "] * ncols for _ in range(height)]
    for x, (mn, mean, mx) in enumerate(cols):
        for r in range(row(mn), row(mx) + 1):
            grid[r][x] = ":"
        grid[row(mean)][x] = "#"
    for r in range(height - 1, -1, -1):
        label = "%8.3f |" % ((lo + (hi - lo) * (r + 0.5) / height) / scale) if r in (0, height // 2, height - 1) else "         |"
        out.write(label + "".join(grid[r]).rstrip() + "\n")
    total = len(current) / float(rate)
    out.write("    (%s) +" % unit + "-" * ncols + "\n")
    left, right = "0 s", "%.3g s" % total
    out.write(" " * 10 + left + " " * max(1, ncols - len(left) - len(right)) + right + "\n")


def write_svg(path, current, rate, title="EnergyTrace"):
    """Write a simple, dependency-free SVG line plot (open it in any web browser)."""
    with open(path, "w", encoding="utf-8") as f:
        f.write(make_svg(current, len(current) / float(rate), title))


def make_svg(current, total, title="EnergyTrace", xlabel="time (s)"):
    """SVG line plot of `current` (amps) as text. `total` is the value at the right end of the x axis."""
    W, H, L, R, T, B = 960, 420, 70, 20, 40, 50
    pw, ph = W - L - R, H - T - B
    cols = _columns(current, min(len(current), pw * 2))
    hi = max(c[2] for c in cols)
    lo = min(0.0, min(c[0] for c in cols))
    scale, unit = (1e-3, "mA") if max(abs(hi), abs(lo)) >= 1e-3 else (1e-6, "µA")
    span = (hi - lo) * 1.08 or 1e-9

    def X(i):
        return L + pw * (i + 0.5) / len(cols)

    def Y(v):
        return T + ph - ph * (v - lo) / span

    s = ['<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 %d %d" font-family="sans-serif" font-size="13">' % (W, H),
         '<rect width="%d" height="%d" fill="white"/>' % (W, H),
         '<text x="%d" y="24" font-size="16" font-weight="bold">%s</text>' % (L, title)]
    # y grid: 5 nice-ish lines
    for k in range(6):
        v = lo + span * k / 5.0
        y = Y(v)
        s.append('<line x1="%d" y1="%.1f" x2="%d" y2="%.1f" stroke="#ddd"/>' % (L, y, W - R, y))
        s.append('<text x="%d" y="%.1f" text-anchor="end">%.3g</text>' % (L - 8, y + 4, v / scale))
    for k in range(11):
        x = L + pw * k / 10.0
        s.append('<line x1="%.1f" y1="%d" x2="%.1f" y2="%d" stroke="#eee"/>' % (x, T, x, T + ph))
        s.append('<text x="%.1f" y="%d" text-anchor="middle">%.4g</text>' % (x, T + ph + 18, total * k / 10.0))
    s.append('<rect x="%d" y="%d" width="%d" height="%d" fill="none" stroke="#888"/>' % (L, T, pw, ph))
    band = " ".join("%.1f,%.1f" % (X(i), Y(c[2])) for i, c in enumerate(cols))
    band += " " + " ".join("%.1f,%.1f" % (X(i), Y(c[0])) for i, c in reversed(list(enumerate(cols))))
    s.append('<polygon points="%s" fill="#c9d8f0" stroke="none"/>' % band)
    line = " ".join("%.1f,%.1f" % (X(i), Y(c[1])) for i, c in enumerate(cols))
    s.append('<polyline points="%s" fill="none" stroke="#1f5fbf" stroke-width="1.5"/>' % line)
    s.append('<text x="%d" y="%d" text-anchor="middle">%s</text>' % (L + pw // 2, H - 10, xlabel))
    s.append('<text transform="translate(18,%d) rotate(-90)" text-anchor="middle">current (%s)</text>' % (T + ph // 2, unit))
    s.append("</svg>")
    return "\n".join(s)


def print_summary(st, voltage, out=sys.stdout):
    out.write("Duration:        %.3f s (%d samples)\n" % (st["duration"], st["samples"]))
    out.write("Mean current:    %s\n" % eng(st["mean"], "A"))
    out.write("Min / max:       %s / %s\n" % (eng(st["min"], "A"), eng(st["max"], "A")))
    out.write("Mean power:      %s  (assuming a %.2f V supply)\n" % (eng(st["power"], "W"), voltage))
    out.write("Energy:          %s\n" % eng(st["energy"], "J"))


# ----------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------


def cmd_info(args):
    x = XDS110(args.serial)
    try:
        print("Probe:        %s" % x.product)
        print("Serial:       %s" % x.serial)
        fw, hw = x.version()
        print("Firmware:     %s" % fw_string(fw))
        print("Hardware ID:  0x%02x" % hw)
        err, d = x.command(CMD_ET_HARDWARE_INFO, check=False)
        if err:
            print("EnergyTrace:  not available (probe error %d)" % err)
        elif x.data_if is None:
            print("EnergyTrace:  not available (no data port in the probe's USB configuration)")
        elif hw not in PULSE_MODE_HW:
            print("EnergyTrace:  present, but this probe type is not supported by this tool")
        else:
            print("EnergyTrace:  available")
        if args.verbose:
            for itf in x.interfaces:
                name = x.usb.string(x.h, itf["istr"]) or ""
                eps = " ".join("0x%02x" % e[0] for e in itf["eps"])
                tag = " <- commands" if itf["num"] == x.cmd_if else " <- EnergyTrace data" if itf["num"] == x.data_if else ""
                print("  USB interface %d: class 0x%02x  endpoints [%s]  %s%s" % (itf["num"], itf["class"], eps, name, tag))
    finally:
        x.close()
    return 0


def cmd_capture(args):
    if not 1 <= args.rate <= TICK_HZ:
        raise UsbError("--rate must be between 1 and %d Hz" % TICK_HZ)
    duration = None if args.duration <= 0 else args.duration
    err = sys.stderr
    live = err.isatty() and not args.quiet

    def announce(cap):
        if not args.quiet:
            c = cap.cal
            err.write("Calibrated: %.0f pulses/s at %s (%.1f nC per pulse), %.1f pulses/s at no load\n"
                      % (c.load_rate, eng(c.load_current, "A"), c.charge_per_pulse * 1e9, c.zero_rate))
            if getattr(c, "suspect", False):
                err.write("WARNING: the probe reported an implausible calibration time, so the usual\n"
                          "         1.058 s was assumed. Treat currents as approximate (about 15%).\n"
                          "         Unplugging and replugging the LaunchPad may clear this.\n")
            err.write("Measuring%s...\n" % (" for %g s" % duration if duration else " until Ctrl-C"))

    def progress(cap, since):
        seg = cap.current[since:]
        err.write("\r  t = %7.1f s   I = %12s   " % (len(cap.current) / float(cap.rate), eng(sum(seg) / len(seg), "A")))
        err.flush()

    x = XDS110(args.serial)
    try:
        cap = run_capture(x, duration, args.rate, args.voltage, args.hold_reset,
                          progress if live else None, announce)
    finally:
        x.close()
    if live:
        err.write("\r" + " " * 60 + "\r")
    st = cap.stats()
    if not st:
        raise UsbError("No samples were captured.")
    if args.output:
        write_csv(args.output, cap)
    out = err if args.output == "-" else sys.stdout
    folded = cap.fold(args.fold) if args.fold else None
    if args.plot:
        if folded:
            ascii_plot(folded.current, len(folded.current) / folded.period, out=out)
        else:
            ascii_plot(cap.current, cap.rate, out=out)
        out.write("\n")
    print_summary(st, cap.voltage, out)
    if folded:
        out.write(folded.summary())
    if args.svg:
        with open(args.svg, "w", encoding="utf-8") as f:
            f.write((folded or cap).svg())
        out.write("Plot written to: %s\n" % args.svg)
    if args.raw:
        write_raw(args.raw, cap)
        out.write("Raw pulses written to: %s\n" % args.raw)
    if args.output and args.output != "-":
        out.write("Data written to: %s\n" % args.output)
    if cap.lost:
        err.write("warning: %d unexpected bytes in the data stream were skipped\n" % cap.lost)
    if cap.overcurrent:
        err.write("warning: the probe stopped the measurement because the target drew too much current\n")
        return 1
    return 0


def cmd_plot(args):
    t, c = read_csv(args.file)
    if len(t) < 2:
        raise UsbError("%s contains no data." % args.file)
    rate = (len(t) - 1) / (t[-1] - t[0])
    if args.start or args.end:
        a = int(round(args.start * rate))
        b = len(c) if args.end is None else int(round(args.end * rate))
        c = c[a:b]
        if not c:
            raise UsbError("The selected time range is empty.")
    ascii_plot(c, rate)
    mean = sum(c) / len(c)
    print("\nMean %s, min %s, max %s over %.3f s" % (eng(mean, "A"), eng(min(c), "A"), eng(max(c), "A"), len(c) / rate))
    if args.svg:
        write_svg(args.svg, c, rate, "EnergyTrace: mean %s over %.3g s" % (eng(mean, "A"), len(c) / rate))
        print("Plot written to: %s" % args.svg)
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(
        description="EnergyTrace power measurements from a TI LaunchPad (XDS110-ET debug probe), without CCS.",
        epilog="Example:  python energytrace.py capture -d 10 -o blink.csv --plot")
    p.add_argument("--version", action="version", version="%(prog)s " + __version__)
    p.add_argument("--serial", help="serial number of the XDS110 to use (only needed if several are attached)")
    sub = p.add_subparsers(dest="command", metavar="command")

    i = sub.add_parser("info", help="show the probe and check that EnergyTrace is available")
    i.add_argument("-v", "--verbose", action="store_true", help="also list the probe's USB interfaces")

    c = sub.add_parser("capture", help="measure current for a while; print a summary, save CSV, plot",
                       description="Measure the current drawn by the target. The target keeps running "
                                   "undisturbed; it is not reset or halted.")
    c.add_argument("-d", "--duration", type=float, default=10.0,
                   help="seconds to measure (default 10; 0 = until Ctrl-C)")
    c.add_argument("-o", "--output", metavar="FILE.csv", help="write samples to a CSV file ('-' for standard output)")
    c.add_argument("-r", "--rate", type=int, default=1000, help="output samples per second (default 1000, max 48000)")
    c.add_argument("-p", "--plot", action="store_true", help="draw the current trace in the terminal")
    c.add_argument("--svg", metavar="FILE.svg", help="also save a plot as an SVG image (view it in a web browser)")
    c.add_argument("--voltage", type=float, default=3.3,
                   help="target supply voltage, used to compute power and energy (default 3.3)")
    c.add_argument("--hold-reset", action="store_true",
                   help="hold the microcontroller in reset while measuring (shows what the rest of the board draws)")
    c.add_argument("--raw", metavar="FILE.csv",
                   help="also save the raw pulse data (time of each probe tick with pulses, and the pulse count)")
    c.add_argument("--fold", type=float, metavar="SECONDS",
                   help="the target repeats with this period: plot the average current across one cycle")
    c.add_argument("-q", "--quiet", action="store_true", help="no progress output")

    g = sub.add_parser("plot", help="plot a CSV file saved earlier by 'capture'")
    g.add_argument("file")
    g.add_argument("--start", type=float, default=0.0, help="start time in seconds")
    g.add_argument("--end", type=float, default=None, help="end time in seconds")
    g.add_argument("--svg", metavar="FILE.svg", help="also save the plot as an SVG image")

    args = p.parse_args(argv)
    try:  # treat a polite kill like Ctrl-C so the probe is always shut down cleanly
        import signal
        signal.signal(signal.SIGTERM, signal.default_int_handler)
    except Exception:
        pass
    if not args.command:
        p.print_help()
        return 2
    try:
        return {"info": cmd_info, "capture": cmd_capture, "plot": cmd_plot}[args.command](args)
    except (UsbError, XdsError) as e:
        sys.stderr.write("error: %s\n" % e)
        return 1
    except KeyboardInterrupt:
        sys.stderr.write("\ninterrupted\n")
        return 130


if __name__ == "__main__":
    sys.exit(main())

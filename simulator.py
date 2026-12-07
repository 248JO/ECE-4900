"""Offline HP 4145A simulator.

It plugs into the real driver through ``HP4145A(socket_factory=...)`` and speaks
the same Prologix ``++`` commands and 4145A HP-IB commands, so the full GUI path
(configure -> serial poll -> trigger -> DO read) can be exercised without hardware.

Device model: a resistor (default 100 Ω) in parallel with a small, slowly drifting
photocurrent source (like a lit solar cell), so linear, log and time plots all show
something meaningful. Compliance is enforced and flagged with 'C'/'T' status codes,
exactly like the analyzer reports it.
"""
from __future__ import annotations

import math
import random
import socket
import threading
import time

LOG_PPD = {2: 10, 3: 25, 4: 50}


class SimulatedAnalyzer:
    def __init__(self, time_scale: float = 0.25, resistance: float = 100.0,
                 photocurrent: float = 2e-3, seed: int | None = None,
                 max_points_per_read: int | None = None, unreadable: tuple[str, ...] = ()):
        self.time_scale = time_scale
        # Test hooks: deliver long traces in pieces / refuse to return some names.
        self.max_points_per_read = max_points_per_read
        self.unreadable = {n.upper() for n in unreadable}
        self.resistance = resistance
        self.photocurrent = photocurrent
        self.rng = random.Random(seed)
        self.lock = threading.Lock()
        self.received: list[str] = []       # every GPIB (non-++) line, for tests
        self.channels: dict[tuple[str, int], dict | None] = {}
        self.var1: dict | None = None
        self.var2: dict | None = None
        self.consts: dict[int, dict] = {}
        self.sampling = {"wait": 0.0, "interval": 1.0, "readings": 10}
        self.errors = 0
        self.data_ready = False
        self.ready_at: float | None = None
        self.pending: dict[str, list[tuple[str, float]]] = {}
        self.data: dict[str, list[tuple[str, float]]] = {}
        self.gpib_out: list[bytes] = []
        self.t0 = time.monotonic()

    # ------------------------------------------------------------ transport
    def socket_factory(self, *_args, **_kwargs) -> "_SimSocket":
        return _SimSocket(self)

    def handle(self, line: str) -> bytes:
        with self.lock:
            line = line.strip()
            if line.startswith("++"):
                if line.startswith("++spoll"):
                    return f"{self._status_byte(clear=True)}\n".encode()
                if line.startswith("++read"):
                    return self.gpib_out.pop(0) if self.gpib_out else b""
                return b""
            self.received.append(line)
            self._gpib(line)
            return b""

    def _status_byte(self, clear: bool = False) -> int:
        measuring = self.ready_at is not None
        if measuring and time.monotonic() >= self.ready_at:
            self.data, self.pending = self.pending, {}
            self.ready_at = None
            self.data_ready = True
            measuring = False
        byte = self.errors | (0x01 if self.data_ready else 0) | (0x10 if measuring else 0)
        if clear:
            self.errors = 0
        return byte

    # ------------------------------------------------------------ parser
    def _gpib(self, line: str) -> None:
        for seg in line.split(";"):
            seg = seg.strip()
            if not seg:
                continue
            head = seg[:2].upper()
            if head in ("DE", "SS", "SM", "MD") and (len(seg) == 2 or seg[2] == " "):
                seg = seg[2:].strip()
                if not seg:
                    continue
                head = seg[:2].upper()
            args_text = seg[2:].strip()
            args = [a.strip().strip("'") for a in args_text.split(",")] if args_text else []
            handler = getattr(self, f"_c_{head}", None)
            if handler is None:
                self.errors |= 0x02
                continue
            try:
                handler(args)
            except (ValueError, IndexError, KeyError):
                self.errors |= 0x02

    def _c_CH(self, a):
        n = int(a[0])
        self.channels[("CH", n)] = None if len(a) == 1 else {
            "v": a[1].upper(), "i": a[2].upper(), "mode": int(a[3]), "func": int(a[4])}

    def _c_VS(self, a):
        n = int(a[0])
        self.channels[("VS", n)] = None if len(a) == 1 else {"v": a[1].upper(), "func": int(a[2])}

    def _c_VM(self, a):
        n = int(a[0])
        self.channels[("VM", n)] = None if len(a) == 1 else {"v": a[1].upper()}

    def _sweep(self, a, current):
        mode = int(a[0])
        start, stop = float(a[1]), float(a[2])
        if mode == 1:
            step = float(a[3])
            comp = float(a[4]) if len(a) > 4 else None
        else:
            step, comp = None, (float(a[3]) if len(a) > 3 else None)
        self.var1 = {"mode": mode, "start": start, "stop": stop, "step": step,
                     "comp": comp, "current": current}

    def _c_VR(self, a): self._sweep(a, False)
    def _c_IR(self, a): self._sweep(a, True)

    def _c_VP(self, a):
        self.var2 = {"start": float(a[0]), "step": float(a[1]), "n": int(a[2])}

    _c_IP = _c_VP

    def _c_VC(self, a):
        self.consts[int(a[0])] = {"value": float(a[1]), "comp": float(a[2]) if len(a) > 2 else None}

    _c_IC = _c_VC

    def _c_WT(self, a): self.sampling["wait"] = float(a[0])
    def _c_IN(self, a): self.sampling["interval"] = float(a[0])
    def _c_NR(self, a): self.sampling["readings"] = int(a[0])

    def _accept(self, a):  # display / timing commands with no simulated effect
        return None

    _c_HT = _c_DT = _c_DM = _c_LI = _c_XN = _c_XT = _c_YA = _c_YB = _c_IT = _accept

    def _c_BC(self, a):
        self.data_ready = False
        self.gpib_out = []

    def _c_ME(self, a):
        code = int(a[0])
        if code == 4:                    # STOP
            self.ready_at, self.pending = None, {}
        elif code in (1, 2, 3):
            self._start_measurement()
        else:
            raise ValueError

    def _c_DO(self, a):
        name = a[0].upper()
        values = self.data.get(name)
        if name in self.unreadable:
            self.gpib_out = []
            return
        if not values:
            self.gpib_out = [b"\r\n"]
            return
        size = self.max_points_per_read or len(values)
        self.gpib_out = [(",".join(f"{s}{v:+.5E}" for s, v in values[k:k + size]) + "\r\n").encode()
                         for k in range(0, len(values), size)]

    # ------------------------------------------------------------ physics
    def _iph(self, t: float) -> float:
        return self.photocurrent * (1 + 0.15 * math.sin(2 * math.pi * t / 40.0))

    def _noise(self, x: float) -> float:
        return x * (1 + self.rng.gauss(0, 0.003)) + self.rng.gauss(0, 2e-9)

    def _start_measurement(self) -> None:
        smus = {n: c for (kind, n), c in self.channels.items() if kind == "CH" and c}
        sources = {n: c for n, c in smus.items() if c["mode"] in (1, 2)}
        if not smus:
            self.errors |= 0x08
            return
        var1_ch = next((n for n, c in sources.items() if c["func"] == 1), None)
        var2_ch = next((n for n, c in sources.items() if c["func"] == 2), None)
        driver = var1_ch or (min(sources) if sources else None)
        out: dict[str, list[tuple[str, float]]] = {}

        def point(drive_value: float, t: float, k2: int) -> None:
            status = "N"
            if driver is None:
                v = i = 0.0
            else:
                c = smus[driver]
                comp = (self.var1 or {}).get("comp") if driver == var1_ch else \
                    (self.consts.get(driver) or {}).get("comp")
                gain = 1 + 0.5 * k2 if var2_ch and var2_ch != driver else 1
                if c["mode"] == 1:          # voltage source
                    v = drive_value
                    i = self._noise((v / self.resistance - self._iph(t)) * gain)
                    if comp and abs(i) > comp:
                        i, status = math.copysign(comp, i), "C"
                else:                       # current source
                    i = drive_value
                    v = self._noise((i + self._iph(t)) * self.resistance / gain)
                    if comp and abs(v) > comp:
                        v, status = math.copysign(comp, v), "C"
            other = "T" if status == "C" else "N"
            for n, c in smus.items():
                if n == driver:
                    out.setdefault(c["v"], []).append((status, v))
                    out.setdefault(c["i"], []).append((status, i))
                elif c["mode"] == 3:        # COM returns the device current
                    out.setdefault(c["v"], []).append((other, 0.0))
                    out.setdefault(c["i"], []).append((other, -i))
                else:
                    value = (self.consts.get(n) or {}).get("value", 0.0)
                    out.setdefault(c["v"], []).append((other, value))
                    out.setdefault(c["i"], []).append((other, self.rng.gauss(0, 1e-12)))
            for (kind, n), c in self.channels.items():
                if c and kind == "VS":
                    value = (self.consts.get(n + 4) or {}).get("value", 0.0)
                    out.setdefault(c["v"], []).append(("N", value))
                elif c and kind == "VM":
                    out.setdefault(c["v"], []).append(("N", self._noise(v * 0.5)))

        now = time.monotonic() - self.t0
        if var1_ch and self.var1:
            v1 = self.var1
            if v1["mode"] == 1:
                n = round((v1["stop"] - v1["start"]) / v1["step"]) + 1
                values = [v1["start"] + k * v1["step"] for k in range(n)]
            else:
                ppd = LOG_PPD[v1["mode"]]
                n = round(abs(math.log10(v1["stop"] / v1["start"])) * ppd) + 1
                sign = -1 if abs(v1["stop"]) < abs(v1["start"]) else 1
                values = [v1["start"] * 10 ** (sign * k / ppd) for k in range(n)]
            steps = self.var2["n"] if (var2_ch and self.var2) else 1
            for k2 in range(steps):
                for value in values:
                    point(value, now, k2)
            duration = 0.3 + 0.004 * n * steps
        else:
            s = self.sampling
            drive = (self.consts.get(driver) or {}).get("value", 0.0) if driver else 0.0
            for k in range(s["readings"]):
                point(drive, now + s["wait"] + k * s["interval"], 0)
            duration = s["wait"] + s["readings"] * s["interval"]
        self.pending = out
        self.data_ready = False
        self.ready_at = time.monotonic() + duration * self.time_scale


class _SimSocket:
    """Minimal socket stand-in used by the HP4145A driver."""

    def __init__(self, sim: SimulatedAnalyzer):
        self.sim = sim
        self.buffer = bytearray()
        self.timeout = None

    def settimeout(self, t):
        self.timeout = t

    def sendall(self, data: bytes) -> None:
        for line in data.decode("ascii").splitlines():
            self.buffer.extend(self.sim.handle(line))

    def recv(self, n: int) -> bytes:
        if not self.buffer:
            raise socket.timeout("simulator: no data pending")
        chunk = bytes(self.buffer[:n])
        del self.buffer[:n]
        return chunk

    def close(self) -> None:
        pass

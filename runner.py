"""Background measurement execution.

The GUI never touches the GPIB socket directly. It starts a MeasurementRunner
thread, which reports back through ``emit(kind, payload)`` events:

    ('log', str)              message for the log pane
    ('analyzer_status', int)  latest serial-poll status byte
    ('progress', str)         short status-bar text
    ('result', RunResult)     one completed measurement (sent after *every* run,
                              so repeats update the graphs as they finish)
    ('error', str)            failure (analyzer error, timeout, comms)
    ('stopped', None)         user pressed Stop (MD ME4 was sent)
    ('finished', None)        always last
"""
from __future__ import annotations

import copy
import socket
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

try:
    from hp4145a import HP4145A, HP4145AError, Reading, parse_data
except ImportError:  # allow running from another working directory
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from hp4145a import HP4145A, HP4145AError, Reading, parse_data

from .commands import EMERGENCY_MASK, ERROR_MASK, Plan, decode_status
from .config import TIME_NAME

Emit = Callable[[str, object], None]


class Stopped(Exception):
    """User requested stop."""


@dataclass
class Connection:
    host: str = "127.0.0.1"
    port: int = 1234
    address: int = 16
    simulate: bool = False

    def describe(self) -> str:
        if self.simulate:
            return f"SIMULATOR (GPIB {self.address})"
        return f"{self.host}:{self.port} → GPIB {self.address}"


@dataclass
class RunResult:
    index: int
    mode: str
    kind: str
    started: datetime
    finished: datetime
    names: list[str]
    data: dict[str, list[Reading]]
    time: list[float] | None
    var1_points: int
    var2_steps: int
    var2_values: list[float]
    config: dict
    commands: list[str]
    units: dict[str, str]
    setpoint_names: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    status_byte: int = 0
    expected_points: int = 0
    raw: dict[str, str] = field(default_factory=dict)   # exact analyzer replies, for diagnosis

    @property
    def incomplete(self) -> bool:
        measured = [n for n in self.data if n not in self.setpoint_names]
        return bool(self.expected_points) and any(
            len(self.data[n]) != self.expected_points for n in measured)

    def has(self, name: str) -> bool:
        return name == TIME_NAME and self.time is not None or name in self.data

    def values(self, name: str) -> list[float]:
        if name == TIME_NAME:
            return list(self.time or [])
        return [r.value for r in self.data.get(name, [])]

    def statuses(self, name: str) -> list[str]:
        if name == TIME_NAME:
            return ["N"] * len(self.time or [])
        return [r.status for r in self.data.get(name, [])]

    def flag_counts(self) -> dict[str, dict[str, int]]:
        out: dict[str, dict[str, int]] = {}

        for name, readings in self.data.items():
            for r in readings:
                if name in self.setpoint_names and r.status == "SETPOINT":
                    continue

                if r.status != "N":
                    out.setdefault(name, {}).setdefault(r.status, 0)
                    out[name][r.status] += 1

        return out

    @property
    def compliance_hit(self) -> bool:
        return any(code in ("C", "T") for counts in self.flag_counts().values() for code in counts)

    @property
    def n_points(self) -> int:
        return max((len(v) for v in self.data.values()), default=0)


class AnalyzerSession(HP4145A):
    CONTINUATION_TIMEOUT_S = 4.0

    def write(self, command: str) -> None:
        self._send(command)

    def _read_response(self, timeout: float) -> bytes:
        """Read one Prologix reply (up to the LF terminator)."""
        if self._sock is None:
            raise HP4145AError("Not connected")
        self._sock.settimeout(timeout)
        received = bytearray()
        try:
            while True:
                try:
                    chunk = self._sock.recv(8192)
                except socket.timeout as exc:
                    raise HP4145AError(f"timed out after {len(received)} byte(s)") from exc
                if not chunk:
                    raise HP4145AError("Prologix connection closed")
                received.extend(chunk)
                if b"\n" in chunk:
                    return bytes(received)
                if len(received) > 1_000_000:
                    raise HP4145AError("Reply exceeded 1 MB")
        finally:
            self._sock.settimeout(self.timeout)

    def read_trace(self, name: str, expected: int) -> tuple[list[Reading], str]:
        """DO one variable. If fewer than `expected` values arrive, keep reading
        (++read eoi) — a long trace can arrive in several pieces."""
        self._send(f"DO '{name}'")
        self._send("++read eoi")
        raw = self._read_response(self.timeout)
        if not raw.strip():
            raise HP4145AError(f"analyzer returned no {name} data (only a terminator)")
        readings = parse_data(raw)
        pieces = [raw]
        while len(readings) < expected and len(pieces) < 20:
            self._send("++read eoi")
            try:
                more = self._read_response(self.CONTINUATION_TIMEOUT_S)
            except HP4145AError:
                break
            if not more.strip():
                break
            readings += parse_data(more)
            pieces.append(more)
        return readings, b"".join(pieces).decode("ascii", "replace")


def open_session(conn: Connection, simulator=None) -> AnalyzerSession:
    if conn.simulate:
        if simulator is None:
            raise HP4145AError("Simulator mode selected but no simulator is available")
        return AnalyzerSession(address=conn.address, allow_configuration=True,
                               command_delay=0.0, socket_factory=simulator.socket_factory)
    return AnalyzerSession(host=conn.host, port=conn.port, address=conn.address,
                           allow_configuration=True)


def _check(byte: int, context: str) -> None:
    if byte & EMERGENCY_MASK:
        raise HP4145AError(
            f"Analyzer EMERGENCY status during {context} (0x{byte:02X}). Check the analyzer "
            "screen (e.g. oscillation, fixture/interlock, SMU fault) before continuing.")
    if byte & ERROR_MASK:
        raise HP4145AError(
            f"Analyzer reported {', '.join(decode_status(byte & ERROR_MASK))} "
            f"during {context} (0x{byte:02X}).")


class MeasurementRunner(threading.Thread):
    POLL_S = 0.3

    def __init__(self, cfg: dict, plan: Plan, conn: Connection, mode: str, emit: Emit,
                 stop_event: threading.Event, simulator=None, first_index: int = 1):
        super().__init__(daemon=True)
        self.cfg = copy.deepcopy(cfg)
        self.plan = plan
        self.conn = conn
        self.mode = mode                      # 'single' | 'append' | 'repeat'
        self.emit = emit
        self.stop_event = stop_event
        self.simulator = simulator
        self.first_index = first_index

    # ------------------------------------------------------------------
    def run(self) -> None:
        try:
            self._run()
        except Stopped:
            self.emit("stopped", None)
        except Exception as exc:  # noqa: BLE001 - every failure must reach the GUI
            self.emit("error", str(exc))
        finally:
            self.emit("finished", None)

    def _sleep(self, seconds: float, label: str) -> None:
        end = time.monotonic() + max(0.0, seconds)
        while True:
            left = end - time.monotonic()
            if self.stop_event.is_set():
                raise Stopped
            if left <= 0:
                return
            self.emit("progress", f"{label}: {left:.1f} s")
            self.stop_event.wait(min(0.25, left))

    def _poll(self, dev: AnalyzerSession) -> int:
        byte = dev.serial_poll()
        self.emit("analyzer_status", byte)
        return byte

    def _run(self) -> None:
        run_cfg = self.cfg["run"]
        count = 1 if self.mode in ("single", "append") else int(run_cfg["repeat_count"])
        self.emit("progress", "Connecting…")
        with open_session(self.conn, self.simulator) as dev:
            pre = self._poll(dev)
            self.emit("log", f"Connected to {self.conn.describe()}; status before setup 0x{pre:02X}"
                             + (f" ({', '.join(decode_status(pre))})" if pre else ""))
            if pre & EMERGENCY_MASK:
                _check(pre, "connection")
            self.emit("progress", "Configuring analyzer…")
            for command in self.plan.commands:
                if self.stop_event.is_set():
                    raise Stopped
                dev.write(command)
                byte = self._poll(dev)
                try:
                    _check(byte, "setup")
                except HP4145AError as exc:
                    raise HP4145AError(f"Analyzer rejected command {command!r}: {exc}") from None
            self.emit("log", f"Sent {len(self.plan.commands)} setup commands.")
            if run_cfg["start_delay"] > 0:
                self._sleep(run_cfg["start_delay"], "Delay before first measurement")
            k = 0
            while count == 0 or k < count:
                k += 1
                label = f"{k}/{count if count else '∞'}" if self.mode == "repeat" else "1/1"
                result = self._measure_once(dev, self.first_index + k - 1, label)
                self.emit("result", result)
                more = count == 0 or k < count
                if more and run_cfg["repeat_delay"] > 0:
                    self._sleep(run_cfg["repeat_delay"], f"Delay before measurement {k + 1}")
            self.emit("progress", "Done")

    def _measure_once(self, dev: AnalyzerSession, index: int, label: str) -> RunResult:
        plan = self.plan
        dev.write("BC")
        byte = self._poll(dev)
        _check(byte, "buffer clear")
        if byte & 0x01:
            raise HP4145AError("BC did not clear the previous data-ready flag; refusing to "
                               f"treat old data as a new measurement (0x{byte:02X}).")
        started = datetime.now()
        dev.write("MD ME1")
        self.emit("log", f"Measurement {label} started (#{index}).")
        t0 = time.monotonic()
        timeout = max(60.0, plan.est_duration_s * 1.5 + 30.0)
        while True:
            if self.stop_event.is_set():
                dev.write("MD ME4")
                self.emit("log", "STOP sent to analyzer (MD ME4).")
                raise Stopped
            byte = self._poll(dev)
            _check(byte, "measurement")
            if byte & 0x01:
                break
            elapsed = time.monotonic() - t0
            if elapsed > timeout:
                dev.write("MD ME4")
                raise HP4145AError(f"Measurement did not finish within {timeout:.0f} s; stop sent.")
            est = f" / ~{plan.est_duration_s:.0f} s" if plan.est_duration_s >= 1 else ""
            self.emit("progress", f"Measuring {label}: {elapsed:.1f} s{est}")
            self.stop_event.wait(self.POLL_S)
        finished = datetime.now()

        warnings: list[str] = []
        data: dict[str, list[Reading]] = {}
        raw: dict[str, str] = {}
        setpoint_names: list[str] = []
        # Retrieve monitored variables first; a missing sourced variable must
        # never contaminate subsequent requests or conceal incomplete data.
        names = sorted(plan.read_names, key=lambda name: name in plan.sourced_names)
        for name in names:
            self.emit("progress", f"Reading {name}…")
            try:
                data[name], raw[name] = self._retrieve(dev, name)
            except HP4145AError as exc:
                empty = (f"Stored {name} read failed after 0/{plan.expected_points} samples "
                         "(1 blocks, 1 bytes): Empty data block.")
                if (name == plan.var1_name and plan.var1_setpoints
                        and empty in str(exc) and name == names[-1]
                        and any(n not in plan.sourced_names for n in data)
                        and all(len(v) == plan.expected_points for v in data.values())):
                    sp = plan.var1_setpoints * max(1, plan.var2_steps)
                    if len(sp) != plan.expected_points:
                        raise HP4145AError("Programmed setpoint count mismatch") from exc
                    setpoint_names.append(name)
                    data[name] = [Reading("SETPOINT", v) for v in sp]
                    warnings.append(f"{name}: programmed setpoints, NOT measured voltage; alignment provisional.")
                else:
                    raise
        if not data:
            raise HP4145AError("No measurement variables could be read back from the analyzer.")
        n = max(len(v) for v in data.values())
        time_axis = None
        if plan.kind == "SAMPLING":
            interval = self.cfg["sampling"]["interval"]
            time_axis = [k * interval for k in range(n)]
        result = RunResult(
            index=index, mode=self.mode, kind=plan.kind, started=started, finished=finished,
            names=list(data), data=data, time=time_axis, var1_points=plan.var1_points,
            var2_steps=plan.var2_steps, var2_values=list(plan.var2_values),
            config=copy.deepcopy(self.cfg), commands=list(plan.commands), units=dict(plan.units),
            setpoint_names=setpoint_names, warnings=warnings, status_byte=byte,
            expected_points=plan.expected_points, raw=raw)
        return result

    def _retrieve(self, dev: AnalyzerSession, name: str) -> tuple[list[Reading], str]:
        """Use the shared strict stored-data reader; never retry a failed stream."""
        if self.conn.simulate:
            readings, raw = dev.read_trace(name, self.plan.expected_points)
        else:
            readings = dev.get_data(name, expected_points=self.plan.expected_points)
            # The shared driver does not expose exact raw reply bytes.
            raw = ""
        if len(readings) != self.plan.expected_points:
            dev.close()
            raise HP4145AError(f"Incomplete {name}: {len(readings)}/{self.plan.expected_points} readings")
        return readings, raw


def run_display_commands(conn: Connection, commands: list[str], emit: Emit, simulator=None) -> None:
    """Send display-only commands (e.g. fit axes). Never touches sources."""
    try:
        with open_session(conn, simulator) as dev:
            dev.serial_poll()
            for command in commands:
                dev.write(command)
                byte = dev.serial_poll()
                emit("analyzer_status", byte)
                _check(byte, f"display command {command!r}")
        emit("log", "Analyzer display updated: " + "; ".join(commands))
    except Exception as exc:  # noqa: BLE001
        emit("error", str(exc))
    finally:
        emit("finished", None)


def return_to_local(conn: Connection, emit: Emit, simulator=None,
                    socket_factory=socket.create_connection) -> None:
    """Hand the analyzer back to its front panel: '++mode 1' then '++loc <address>'."""
    try:
        if conn.simulate:
            emit("log", f"Simulator: return to local (++loc {conn.address}) — nothing sent.")
        else:
            sock = socket_factory((conn.host, conn.port), timeout=3)
            try:
                sock.sendall(f"++mode 1\n++loc {conn.address}\n".encode("ascii"))
            finally:
                sock.close()
            emit("log", f"Analyzer returned to LOCAL front-panel control (++loc {conn.address}).")
        emit("progress", "Local control")
    except OSError as exc:
        emit("error", f"Could not return the analyzer to local: {exc}. Is ugpibd running on "
                      f"{conn.host}:{conn.port}?")
    finally:
        emit("finished", None)


def check_status(conn: Connection, emit: Emit, simulator=None) -> None:
    try:
        with open_session(conn, simulator) as dev:
            byte = dev.serial_poll()
            emit("analyzer_status", byte)
            emit("log", f"Analyzer status 0x{byte:02X}: " + (", ".join(decode_status(byte)) or "no flags set"))
    except Exception as exc:  # noqa: BLE001
        emit("error", str(exc))
    finally:
        emit("finished", None)

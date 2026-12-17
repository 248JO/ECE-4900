"""HP 4145A remote controller over native VISA/GPIB or Prologix TCP.

The source-configuration interface intentionally enforces conservative
resistor-test limits and is disabled unless allow_configuration=True.
Measurement triggering additionally requires confirmation and a configuration
applied during this program session. This is a safety guard, not a substitute
for checking the fixture/interlocks/wiring with a qualified supervisor.
"""

from __future__ import annotations

import csv
from contextlib import suppress
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
import re
import socket
import sys
import time
from typing import Callable, Iterable

MAX_TRACE_POINTS = 575  # Upper bound for a multiple-sweep result.


class HP4145AError(RuntimeError):
    """Communication, instrument data, or safety error."""


class EmptyTraceError(HP4145AError):
    """The instrument returned only the trace terminator."""


class TraceTimeoutError(HP4145AError):
    """VISA timed out before returning any trace data to the application."""


def default_backend() -> str:
    return "visa" if sys.platform == "win32" else "prologix"


def gpib_resource(board: int, address: int) -> str:
    return f"GPIB{board}::{address}::INSTR"


class _VisaConnection:
    """Native GPIB messages, serial polls and remote/local control."""

    _TRACE_CHUNK_BYTES = 256
    _TRACE_START_TIMEOUT_MS = 30_000

    def __init__(self, resource: str, timeout: float):
        try:
            import pyvisa
            from pyvisa.constants import RENLineOperation, StatusCode
        except ImportError as exc:
            raise HP4145AError(
                "PyVISA is missing. Install the Python packages with "
                "'python -m pip install -r requirements.txt'."
            ) from exc

        self._io_error = pyvisa.errors.VisaIOError
        self._ren = RENLineOperation
        self._more = StatusCode.success_max_count_read
        self._not_present = StatusCode.success_device_not_present
        self._timeout = StatusCode.error_timeout
        self._manager = self._device = None
        self._remote = False
        self._io_timeout_ms = max(1, round(1000 * timeout))
        try:
            self._manager = pyvisa.ResourceManager("@ivi")
            self._device = self._manager.open_resource(resource, open_timeout=self._io_timeout_ms)
            self._device.timeout = self._io_timeout_ms
            self._device.send_end = True
            # Read through EOI, including all CR/LF-delimited samples if used.
            self._device.read_termination = None
        except (self._io_error, OSError, ValueError, RuntimeError) as exc:
            self.close()
            raise HP4145AError(
                f"Could not open {resource} via native VISA: {exc}. "
                "Check the adapter's VISA/GPIB drivers and the board and address."
            ) from exc

    def close(self) -> None:
        if self._device is not None:
            with suppress(self._io_error, OSError):
                self._device.close()
            self._device = None
        if self._manager is not None:
            with suppress(self._io_error, OSError):
                self._manager.close()
            self._manager = None

    def write(self, message: bytes) -> None:
        try:
            if not self._remote:
                self._device.control_ren(self._ren.asrt_address)
                self._remote = True
            if self._device.write_raw(message) != len(message):
                raise HP4145AError(f"Incomplete GPIB write for {message.strip()!r}")
        except self._io_error as exc:
            raise HP4145AError(f"GPIB write failed for {message.strip()!r}: {exc}") from exc

    def serial_poll(self) -> int:
        try:
            return self._device.read_stb()
        except self._io_error as exc:
            raise HP4145AError(f"GPIB serial poll failed: {exc}") from exc

    def read_block(self, max_bytes: int, *, first_block: bool) -> bytes:
        data = bytearray()
        extend_first_read = first_block and self._io_timeout_ms < self._TRACE_START_TIMEOUT_MS
        try:
            # Give the 4145A time to prepare its DO reply. Each small read then
            # has its own VISA timeout, including when a sample spans two reads.
            if extend_first_read:
                self._device.timeout = self._TRACE_START_TIMEOUT_MS
            with self._device.ignore_warning(self._not_present, self._more):
                while len(data) < max_bytes:
                    count = min(self._TRACE_CHUNK_BYTES, max_bytes - len(data))
                    chunk, status = self._device.visalib.read(self._device.session, count)
                    if not chunk:
                        raise HP4145AError("VISA returned no bytes before the trace ended")
                    data.extend(chunk)
                    if status != self._more:
                        return bytes(data)
                    if extend_first_read:
                        self._device.timeout = self._io_timeout_ms
                        extend_first_read = False
        except self._io_error as exc:
            if exc.error_code == self._timeout:
                message = f"GPIB trace read timed out: {exc}"
                if data:
                    raise HP4145AError(f"{message}. VISA returned {len(data)} bytes of this block") from exc
                raise TraceTimeoutError(f"{message}. Check the trace name and EOI setting") from exc
            raise HP4145AError(f"GPIB trace read failed: {exc}") from exc
        finally:
            if extend_first_read:
                with suppress(self._io_error):
                    self._device.timeout = self._io_timeout_ms
        raise HP4145AError("Data response exceeded maximum permitted size")

    def go_local(self) -> None:
        try:
            self._device.control_ren(self._ren.address_gtl)
            self._remote = False
        except self._io_error as exc:
            raise HP4145AError(f"GPIB Go To Local failed: {exc}") from exc


@dataclass(frozen=True)
class Reading:
    status: str
    value: float

    @property
    def valid(self) -> bool:
        return self.status == "N" and isfinite(self.value)


_STATUS = {
    "N": "Normal",
    "L": "Interval too short",
    "V": "A/D converter saturation",
    "X": "Oscillation",
    "C": "This channel reached compliance",
    "T": "Another channel reached compliance",
}
_READING = re.compile(
    r"^\s*([NLVXCT])\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][+-]?\d+)?)\s*$"
)
_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,5}$")


def parse_data(raw: bytes | str) -> list[Reading]:
    """Parse 4145A System Mode output, e.g. 'C 995.93E-06,N+1E-03,'."""
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("ascii")
        except UnicodeDecodeError as exc:
            raise HP4145AError("Instrument returned non-ASCII data") from exc
    # The 4145A can separate samples with a comma or CR/LF.
    tokens = [part.strip() for part in raw.replace("\r", "").replace("\n", ",").split(",")]
    tokens = [part for part in tokens if part]
    if not tokens:
        raise HP4145AError("Empty trace; check measurement availability and instrument name")
    results: list[Reading] = []
    for index, token in enumerate(tokens):
        match = _READING.fullmatch(token)
        if not match:
            raise HP4145AError(f"Unrecognized sample #{index + 1}: {token!r}")
        status, number = match.groups()
        value = float(number)
        if not isfinite(value):
            raise HP4145AError(f"Non-finite sample #{index + 1}")
        results.append(Reading(status, value))
    return results


class HP4145A:
    """One connection to a 4145A, using the OS default unless specified."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 1234,
        address: int = 16,
        timeout: float = 6.0,
        command_delay: float = 0.10,
        allow_configuration: bool = False,
        socket_factory: Callable[..., socket.socket] | None = None,
        *,
        backend: str | None = None,
        board: int = 0,
    ) -> None:
        if not 0 <= address <= 30:
            raise ValueError("Primary GPIB address must be from 0 to 30")
        if not 0 <= command_delay <= 1.0:
            raise ValueError("command_delay must be between 0 and 1 second")
        if backend is None:
            explicit_tcp = socket_factory is not None or (host, port) != ("127.0.0.1", 1234)
            backend = "prologix" if explicit_tcp else default_backend()
        if backend not in ("visa", "prologix"):
            raise ValueError("Unknown connection backend")
        if board < 0:
            raise ValueError("GPIB board number must be non-negative")
        self.backend, self.board = backend, board
        self.host, self.port, self.address = host, port, address
        self.timeout = timeout
        self.command_delay = command_delay
        self.allow_configuration = allow_configuration
        self._socket_factory = socket_factory or socket.create_connection
        self._sock: socket.socket | None = None
        self._visa: _VisaConnection | None = None
        self._channels_applied = False
        self._sweep_applied = False
        self._last_sweep_points = None
        self._time_applied = False

    def __enter__(self) -> "HP4145A":
        self._channels_applied = self._sweep_applied = self._time_applied = False
        self._profile_armed = False
        if self.backend == "visa":
            self._visa = _VisaConnection(gpib_resource(self.board, self.address), self.timeout)
            return self
        try:
            self._sock = self._socket_factory((self.host, self.port), timeout=self.timeout)
            self._sock.settimeout(self.timeout)
            for command in (
                "++mode 1", f"++addr {self.address}", "++auto 0",
                "++eoi 1", "++eos 2", "++eot_enable 1",
                "++eot_char 10", "++read_tmo_ms 3000",
            ):
                self._send(command)
        except (OSError, HP4145AError) as exc:
            self.close()
            raise HP4145AError(
                f"Could not initialize Prologix at {self.host}:{self.port}: {exc}. "
                "Check that the Prologix controller or compatible bridge is listening."
            ) from exc
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        if self._visa is not None:
            self._visa.close()
            self._visa = None
        if self._sock is not None:
            self._sock.close()
            self._sock = None

    def _send(self, command: str) -> None:
        if "\r" in command or "\n" in command or not command.isascii():
            raise ValueError("GPIB command must be one ASCII line")
        if self._sock is None and self._visa is None:
            raise HP4145AError("Not connected: use 'with HP4145A() as analyzer:'")
        message = (command + "\n").encode("ascii")
        try:
            if self._visa is not None:
                self._visa.write(message)
            else:
                self._sock.sendall(message)
            # Give the legacy instrument time to process each command.
            if self.command_delay:
                time.sleep(self.command_delay)
        except OSError as exc:
            raise HP4145AError(f"Failed to send {command!r}: {exc}") from exc

    def _recv_line(self, max_bytes: int = 64) -> bytes:
        data = bytearray()
        while len(data) < max_bytes:
            try:
                b = self._sock.recv(1)  # type: ignore[union-attr]
            except socket.timeout as exc:
                raise HP4145AError("Timed out waiting for Prologix status response") from exc
            if not b:
                raise HP4145AError("Prologix connection closed")
            data.extend(b)
            if b == b"\n":
                return bytes(data)
        raise HP4145AError("Unexpectedly long Prologix status response")

    def go_local(self) -> None:
        if self._visa is not None:
            self._visa.go_local()
        else:
            self._send(f"++loc {self.address}")

    def serial_poll(self) -> int:
        """Poll instrument status; 4145A's bit 0 (mask 0x01) = data ready."""
        if self._visa is not None:
            return self._visa.serial_poll()
        self._send(f"++spoll {self.address}")
        line = self._recv_line().strip()
        try:
            status = int(line)
        except ValueError as exc:
            raise HP4145AError(f"Invalid serial-poll response: {line!r}") from exc
        if not 0 <= status <= 255:
            raise HP4145AError(f"Status byte out of range: {status}")
        return status

    def wait_data_ready(self, timeout: float = 60.0, interval: float = 0.5) -> int:
        """Wait for 4145A Data Ready (status mask 0x01), or fail on error bits."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            code = self.serial_poll()
            if code & 0x80:
                raise HP4145AError(f"Analyzer emergency status: 0x{code:02X}")
            if code & 0x0A:  # syntax error (0x02) / illegal program (0x08)
                raise HP4145AError(f"Analyzer rejected a remote command: 0x{code:02X}")
            if code & 0x01:
                return code
            time.sleep(interval)
        raise HP4145AError("Measurement data was not ready before timeout")

    def _start_single(self, timeout: float) -> int:
        for command in ("DR1", "BC"):
            self._send(command)
            status = self.serial_poll()
            if status & 0x8A:
                raise HP4145AError(f"{command} failed: analyzer status 0x{status:02X}")
        if status & 0x01:
            raise HP4145AError("The previous data-ready flag remained set after BC")
        self._send("MD ME1")
        return self.wait_data_ready(timeout=timeout)

    def get_data(self, variable: str = "I1", max_bytes: int = 1_000_000, *,
                 expected_points: int | None = None) -> list[Reading]:
        """Read a stored variable and preserve each sample's status."""
        return self.read_trace(variable, expected_points, max_bytes=max_bytes)[0]

    def read_trace(self, variable: str, expected_points: int | None, *,
                   max_bytes: int = 1_000_000) -> tuple[list[Reading], str]:
        """Read one stored variable, retaining the instrument's raw text."""
        if expected_points is not None and not 1 <= expected_points <= MAX_TRACE_POINTS:
            raise ValueError(f"expected_points must be between 1 and {MAX_TRACE_POINTS}")
        if max_bytes < 1:
            raise ValueError("max_bytes must be positive")
        variable = variable.upper()
        if not _NAME.fullmatch(variable):
            raise ValueError("Variable name must be 1-6 ASCII letters/digits/underscore")
        readings = []
        raw = bytearray()
        blocks = 0
        try:
            self._send(f"DO '{variable}'")
            while True:
                frame = self._read_data_block(max_bytes - len(raw), first_block=blocks == 0)
                raw.extend(frame)
                blocks += 1
                if frame in (b"\n", b"\r\n") and blocks == 1:
                    raise EmptyTraceError("The analyzer returned only the data terminator")
                # Do not repair missing status characters: they may indicate
                # residual or misaligned data from an earlier request.
                readings.extend(parse_data(frame))
                if expected_points is None or len(readings) == expected_points:
                    return readings, raw.decode("ascii")
                if len(readings) > expected_points:
                    raise HP4145AError("Received more samples than expected; trace alignment uncertain")
                if blocks >= expected_points:
                    raise HP4145AError("Too many data blocks")
        except (OSError, HP4145AError) as exc:
            self.close()
            error_type = HP4145AError
            if isinstance(exc, EmptyTraceError) or (isinstance(exc, TraceTimeoutError) and not raw):
                error_type = type(exc)
            raise error_type(
                f"Stored {variable} read failed after {len(readings)}/"
                f"{expected_points if expected_points is not None else '?'} samples "
                f"({blocks} complete blocks, {len(raw)} bytes in those blocks): {exc}. "
                "Connection closed to preserve trace alignment."
            ) from exc

    def _read_data_block(self, max_bytes: int, *, first_block: bool) -> bytes:
        if max_bytes <= 0:
            raise HP4145AError("Data response exceeded maximum permitted size")
        if self._visa is not None:
            frame = self._visa.read_block(max_bytes, first_block=first_block)
            if not frame.endswith(b"\n"):
                raise HP4145AError("VISA reply is missing the HP 4145A data terminator")
            return frame
        self._send("++read eoi")
        frame = bytearray()
        while len(frame) < max_bytes:
            chunk = self._sock.recv(min(8192, max_bytes - len(frame)))
            if not chunk:
                raise HP4145AError("Connection closed during measurement read")
            frame.extend(chunk)
            if b"\n" in chunk:
                end = frame.index(b"\n") + 1
                if frame[end:].strip():
                    raise HP4145AError("Unexpected bytes after response boundary")
                return bytes(frame[:end])
        raise HP4145AError("Data response exceeded maximum permitted size")

    def read_iv(self, voltage_name: str = "V1", current_name: str = "I1", *,
                expected_points: int | None = None) -> tuple[list[Reading], list[Reading]]:
        """Fetch both traces, with strict point-count agreement."""
        i = self.get_data(current_name, expected_points=expected_points)
        v = self.get_data(voltage_name, expected_points=expected_points)
        if len(v) != len(i):
            raise HP4145AError(
                f"Voltage/current length mismatch: {len(v)} voltage points, "
                f"{len(i)} current points. Do not pair these traces."
            )
        return v, i

    def _configuration_write(self, command: str) -> str:
        """When not explicitly armed, only return the command as a preview."""
        if self.allow_configuration:
            self._send(command)
        return command

    def configure_channels(self, source_smu: int = 1, common_smu: int = 3) -> str:
        """SMU source = V/VAR1; COM return = COM/CONST; all other channels OFF."""
        if source_smu not in (1, 2, 3, 4) or common_smu not in (1, 2, 3, 4):
            raise ValueError("Source and common SMU must be from 1 to 4")
        if source_smu == common_smu:
            raise ValueError("Source and common SMU must be different")
        parts = []
        for n in range(1, 5):
            if n == source_smu:
                parts.append(f"CH{n},'V{n}','I{n}',1,1")
            elif n == common_smu:
                parts.append(f"CH{n},'V{n}','I{n}',3,3")
            else:
                parts.append(f"CH{n}")
        parts += ["VS1", "VS2", "VM1", "VM2"]
        cmd = "DE " + ";".join(parts)
        self._channels_applied = False
        if self.allow_configuration:
            self.serial_poll()
            for command in ["DE " + parts[0], *parts[1:]]:
                self._send(command)
                status = self.serial_poll()
                if status & 0x8A:
                    raise HP4145AError(f"Analyzer rejected {command!r}: status 0x{status:02X}")
            self._channels_applied = True
        return cmd

    def configure_sweep(
        self, start: float = 0.0, stop: float = 1.0,
        step: float = 0.01, current_limit_a: float = 0.001,
    ) -> str:
        """Conservative low-voltage VAR1 sweep for initial resistor validation."""
        values = (start, stop, step, current_limit_a)
        if not all(isfinite(x) for x in values):
            raise ValueError("Sweep parameters must be finite")
        if not (0.0 <= start < stop <= 1.0):
            raise ValueError("Initial test supports only 0 to +1 V")
        if not (0 < step <= 0.1):
            raise ValueError("Initial test requires a 0 < step <= 0.1 V")
        if not (0 < current_limit_a <= 0.001):
            raise ValueError("Initial test compliance cannot exceed 1 mA")
        point_count = round((stop - start) / step) + 1
        if point_count > 201 or abs(start + (point_count - 1) * step - stop) > 1e-8:
            raise ValueError("Sweep must have <=201 points and a step that evenly reaches stop")
        cmd = f"SS VR1,{start:.9g},{stop:.9g},{step:.9g},{current_limit_a:.9g}"
        self._sweep_applied = self.allow_configuration
        self._last_sweep_points = point_count
        return self._configuration_write(cmd)

    def configure_current_time(
        self,
        *,
        current_limit_a: float,
        interval: float = 2.0,
        readings: int = 15,
        wait: float = 1.0,
        fixture_verified: bool = False,
        smu1_voltage_name: str = "V1",
        smu1_current_name: str = "I1",
        smu3_voltage_name: str = "V3",
        smu3_current_name: str = "I3",
    ) -> list[str]:
        """Configure current-versus-time measurement at 0 V.

        Preview by default. Sending requires explicit authorization
        and verification of the physical measurement setup.
        """
        names = [
            smu1_voltage_name, smu1_current_name,
            smu3_voltage_name, smu3_current_name,
        ]
        if any(not _NAME.fullmatch(name) for name in names):
            raise ValueError("Channel names must be 1-6 ASCII letters/digits/underscore")
        if len({name.upper() for name in names}) != len(names):
            raise ValueError("Channel names must be unique")
        if not 0 < current_limit_a <= 0.1:
            raise ValueError("Current limit must be within 0 to 0.1 A")
        if not 0.01 <= interval <= 10:
            raise ValueError("Interval must be 0.01 to 10 seconds")
        if not 1 <= readings <= 512:
            raise ValueError("Readings must be between 1 and 512")
        if not 0 <= wait <= 100:
            raise ValueError("Wait time must be 0 to 100 seconds")

        commands = [
            f"DE CH1,'{smu1_voltage_name}','{smu1_current_name}',1,3;"
            f"CH2;CH3,'{smu3_voltage_name}','{smu3_current_name}',3,3;"
            "CH4;VS1;VS2;VM1;VM2",
            f"SS VC1,0,{current_limit_a:.6g}",
            f"SM WT{wait:.2f};IN{interval:.2f};NR{readings};DM1",
        ]

        # Reset the ready flag before any new configuration attempt.
        self._time_applied = False
        if self.allow_configuration:
            if not fixture_verified:
                raise HP4145AError(
                    "Configuration not sent: fixture verification required"
                )
            for command in commands:
                self._send(command)
            self._time_applied = True

        return commands

    def measure_current_time(
        self,
        *,
        fixture_verified: bool = False,
        timeout: float = 60.0,
    ) -> int:
        """Start one previously configured time-domain acquisition."""
        if not self.allow_configuration:
            raise HP4145AError("Remote measurement not enabled")
        if not self._time_applied:
            raise HP4145AError(
                "Apply the time-domain configuration in this session before measuring"
            )
        if not fixture_verified:
            raise HP4145AError("Fixture verification required")

        return self._start_single(timeout)

    def set_integration_time(self, mode: str = "MEDIUM") -> str:
        codes = {"SHORT": "IT1", "MEDIUM": "IT2", "LONG": "IT3"}
        try:
            command = codes[mode.upper()]
        except KeyError as exc:
            raise ValueError("mode must be SHORT, MEDIUM, or LONG") from exc
        return self._configuration_write(command)

    def configure_list_display(self, variables: Iterable[str] = ("V1", "I1")) -> str:
        names = [name.upper() for name in variables]
        if not names or len(names) > 6 or any(not _NAME.fullmatch(n) for n in names):
            raise ValueError("Provide 1-6 valid monitor names")
        command = "SM DM2;LI " + ",".join(f"'{n}'" for n in names)
        return self._configuration_write(command)

    def measure(self, *, fixture_verified: bool = False, timeout: float = 60.0) -> int:
        """Trigger SINGLE; explicit opt-in AND new validated setup required."""
        if not (self.allow_configuration and self._channels_applied and self._sweep_applied):
            raise HP4145AError("Apply channel and sweep configurations first, in this session")
        if not fixture_verified:
            raise HP4145AError("Measurement not triggered: fixture verification required")
        return self._start_single(timeout)

    @staticmethod
    def save_trace_csv(path: str | Path, variable: str, readings: list[Reading]) -> Path:
        """Export one 4145A monitor variable, preserving status flags."""
        if not _NAME.fullmatch(variable.upper()):
            raise ValueError("Invalid variable name")
        dest = Path(path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(["index", f"{variable.upper()}_value_SI", "status", "valid"])
            for idx, reading in enumerate(readings):
                writer.writerow([idx, reading.value, reading.status, reading.valid])
        return dest

    @staticmethod
    def save_csv(
        path: str | Path,
        voltage: list[Reading],
        current: list[Reading],
        expected_points: int | None = None,
    ) -> Path:
        if len(voltage) != len(current):
            raise HP4145AError("V1/I1 point counts differ; no CSV written")
        if expected_points is not None and len(voltage) != expected_points:
            raise HP4145AError(
                f"Expected {expected_points} points but got {len(voltage)}; no CSV written"
            )
        dest = Path(path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(["index", "V1_V", "V1_status", "I1_A", "I1_status", "valid"])
            for idx, (v, i) in enumerate(zip(voltage, current)):
                writer.writerow([idx, v.value, v.status, i.value, i.status, v.valid and i.valid])
        return dest

    @staticmethod
    def plot_iv(path: str | Path, voltage: list[Reading], current: list[Reading]) -> Path:
        """Plot points; mark compliance/error points separately from normal data."""
        if len(voltage) != len(current):
            raise HP4145AError("V1/I1 point counts differ; no plot written")
        try:
            import matplotlib.pyplot as plt
        except ImportError as exc:
            raise HP4145AError("Install matplotlib for plotting: pip install matplotlib") from exc
        valid = [(v.value, i.value * 1e6) for v, i in zip(voltage, current) if v.valid and i.valid]
        invalid = [(v.value, i.value * 1e6) for v, i in zip(voltage, current) if not (v.valid and i.valid)]
        fig, ax = plt.subplots(figsize=(7, 4.4))
        if valid:
            ax.plot([x for x, _ in valid], [y for _, y in valid], "o-", label="Normal")
        if invalid:
            ax.plot([x for x, _ in invalid], [y for _, y in invalid], "x", label="Flagged (unreliable)")
        ax.set(xlabel="V1 (V)", ylabel="I1 (µA)", title="HP 4145A I–V measurement")
        ax.grid(True, alpha=0.25)
        ax.legend()
        fig.tight_layout()
        dest = Path(path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(dest, dpi=180)
        plt.close(fig)
        return dest

    @staticmethod
    def status_summary(readings: list[Reading]) -> dict[str, int]:
        return {name: sum(r.status == code for r in readings) for code, name in _STATUS.items() if any(r.status == code for r in readings)}

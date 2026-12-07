"""Validate a configuration and turn it into HP 4145A HP-IB commands.

Pure functions: nothing here talks to hardware, so the GUI can preview
everything before it is sent.

Command provenance
------------------
Already accepted by this lab's 4145A (earlier gui.py / scripts):
    DE CH.. (sent one item per line), SS VR1 (linear V sweep), SS VC / IC,
    SM WT;IN;NR;DM1, XN / XT / YA / YB, IT1-3, BC, MD ME1, DO.
Other commands (IR, log sweeps, VP/IP, VS/VM channels, HT/DT, LI) follow the
HP 4145A manual. The runner serial-polls after every command and stops
immediately, naming the command, if the analyzer flags a syntax error or
illegal program. Only the analyzer's own hardware ranges are checked here.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from .config import (
    AXIS_SCALES, NAME_RE, SMUS, TIME_NAME, VMS, VSS, active_channels,
    channel_compliance, channel_kind, channel_with_function, compliance_unit, is_source,
    measurement_kind, normalize, source_unit, variable_units,
)
from .units import format_eng

# --- Instrument limits (HP 4145A specifications) ---------------------------
SMU_MAX_V = 100.0
SMU_MAX_I = 0.1
VS_MAX_V = 20.0
MAX_VAR1_POINTS = 1001
MAX_VAR2_STEPS = 32
MAX_READINGS = 512          # matches the limit used by the existing driver
WAIT_RANGE = (0.0, 100.0)
INTERVAL_RANGE = (0.01, 10.0)
HOLD_RANGE = (0.0, 650.0)
DELAY_RANGE = (0.0, 6.5)
LOG_POINTS_PER_DECADE = {"LOG10": 10, "LOG25": 25, "LOG50": 50}
SWEEP_MODE_CODE = {"LINEAR": 1, "LOG10": 2, "LOG25": 3, "LOG50": 4}

# --- Serial-poll status byte (HP 4145A manual) ------------------------------
STATUS_BITS = {
    0x01: "Data ready",
    0x02: "Syntax error",
    0x04: "End status",
    0x08: "Illegal program",
    0x10: "Busy",
    0x20: "Self-test fail",
    0x40: "Requesting service",
    0x80: "EMERGENCY",
}
ERROR_MASK = 0x02 | 0x08
EMERGENCY_MASK = 0x80

READING_STATUS = {
    "N": "Normal",
    "L": "Interval too short",
    "V": "A/D converter saturated",
    "X": "Oscillation",
    "C": "This channel reached compliance",
    "T": "Another channel reached compliance",
}


def decode_status(byte: int) -> list[str]:
    return [text for bit, text in STATUS_BITS.items() if byte & bit]


class ConfigError(ValueError):
    """One or more problems with a configuration (all listed, not just the first)."""

    def __init__(self, problems: list[str]):
        self.problems = list(problems)
        super().__init__("\n".join(f"• {p}" for p in self.problems))


@dataclass
class Plan:
    kind: str                         # "SWEEP" or "SAMPLING"
    commands: list[str]
    read_names: list[str]             # variables fetched with DO after each run (in order)
    units: dict[str, str]
    expected_points: int
    var1_points: int = 0
    var2_steps: int = 1
    var1_name: str | None = None      # sourced VAR1 variable name
    var1_setpoints: list[float] = field(default_factory=list)
    var2_values: list[float] = field(default_factory=list)
    sourced_names: list[str] = field(default_factory=list)  # forced values; may not be returned
    est_duration_s: float = 0.0

    def summary(self) -> str:
        lines = [f"Measurement type: {self.kind}"]
        if self.kind == "SWEEP":
            lines.append(f"VAR1 points: {self.var1_points}" +
                         (f" × VAR2 steps: {self.var2_steps}" if self.var2_steps > 1 else ""))
        lines.append(f"Expected samples per variable: {self.expected_points}")
        lines.append("Variables read: " + ", ".join(self.read_names))
        return "\n".join(lines)


def _g(x: float) -> str:
    return f"{x:.6g}"


def _check_range(problems, label, value, lo, hi):
    if not (lo <= value <= hi):
        problems.append(f"{label} must be between {format_eng(lo)} and {format_eng(hi)} (got {format_eng(value)})")


def var1_points(var1: dict) -> int:
    start, stop = var1["start"], var1["stop"]
    if var1["sweep"] == "LINEAR":
        step = var1["step"]
        if step == 0:
            raise ValueError("VAR1 step cannot be zero")
        if start == stop:
            raise ValueError("VAR1 start and stop must differ")
        if (stop - start) / step < 0:
            raise ValueError("VAR1 step sign must point from start toward stop")
        n = round((stop - start) / step) + 1
        if abs(start + (n - 1) * step - stop) > 1e-9 * max(1.0, abs(stop)):
            raise ValueError("VAR1 step must divide (stop − start) evenly")
        return n
    if start == 0 or stop == 0 or (start > 0) != (stop > 0):
        raise ValueError("Log sweeps need non-zero start/stop of the same sign")
    decades = abs(math.log10(stop / start))
    return round(decades * LOG_POINTS_PER_DECADE[var1["sweep"]]) + 1


def var1_values(var1: dict, n: int) -> list[float]:
    if var1["sweep"] == "LINEAR":
        return [var1["start"] + k * var1["step"] for k in range(n)]
    ppd = LOG_POINTS_PER_DECADE[var1["sweep"]]
    sign = -1 if var1["stop"] < var1["start"] else 1
    return [var1["start"] * 10 ** (sign * k / ppd) for k in range(n)]


def build_plan(cfg: dict) -> Plan:
    """Validate everything, collect *all* problems, and return the command plan."""
    cfg = normalize(cfg)
    problems: list[str] = []

    # ---------------- Channel definition ----------------
    active = list(active_channels(cfg))
    if not active:
        problems.append("No channels are enabled")
    names: list[str] = []
    for ch, c in active:
        kind = channel_kind(ch)
        chan_names = [c["v_name"]] + ([c["i_name"]] if kind == "SMU" else [])
        for n in chan_names:
            if not NAME_RE.fullmatch(n):
                problems.append(f"{ch}: name '{n}' must be 1–6 characters, start with a letter "
                                "(letters, digits, _ only)")
            if n == TIME_NAME:
                problems.append(f"{ch}: '{TIME_NAME}' is reserved")
        names.extend(chan_names)
    dupes = sorted({n for n in names if names.count(n) > 1})
    if dupes:
        problems.append("Channel names must be unique: " + ", ".join(dupes))

    for function in ("VAR1", "VAR2"):
        users = [ch for ch, c in active if is_source(ch, c) and c.get("function") == function]
        if len(users) > 1:
            problems.append(f"Only one channel can be {function} (now: {', '.join(users)})")
    var1 = channel_with_function(cfg, "VAR1")
    var2 = channel_with_function(cfg, "VAR2")
    if var2 and not var1:
        problems.append("VAR2 needs a VAR1 channel (VAR2 steps the outer loop of a VAR1 sweep)")
    kind = measurement_kind(cfg)

    de_items: list[str] = []
    for i, ch in enumerate(SMUS, start=1):
        c = cfg["channels"][ch]
        if c["mode"] == "OFF":
            de_items.append(f"CH{i}")
        else:
            mode_code = {"V": 1, "I": 2, "COM": 3}[c["mode"]]
            func_code = 3 if c["mode"] == "COM" else {"VAR1": 1, "VAR2": 2, "CONST": 3}[c["function"]]
            de_items.append(f"CH{i},'{c['v_name']}','{c['i_name']}',{mode_code},{func_code}")
    for i, ch in enumerate(VSS, start=1):
        c = cfg["channels"][ch]
        if c["mode"] == "OFF":
            de_items.append(f"VS{i}")
        else:
            func_code = {"VAR1": 1, "VAR2": 2, "CONST": 3}[c["function"]]
            de_items.append(f"VS{i},'{c['v_name']}',{func_code}")
    for i, ch in enumerate(VMS, start=1):
        c = cfg["channels"][ch]
        if c["mode"] == "OFF":
            de_items.append(f"VM{i}")
        else:
            de_items.append(f"VM{i},'{c['v_name']}'")
    # The analyzer rejected one combined DE line (status 0x4B) but accepted the
    # identical items sent one per line, so always send them individually.
    commands = ["DE " + de_items[0]] + de_items[1:]

    # ---------------- Source setup ----------------
    ss_items: list[str] = []
    n1, setpoints, var2_values, var2_steps = 0, [], [], 1

    def limit_source(label, ch, c, value):
        unit = source_unit(ch, c)
        hw = SMU_MAX_I if unit == "A" else (VS_MAX_V if channel_kind(ch) == "VS" else SMU_MAX_V)
        if abs(value) > hw:
            problems.append(f"{label} {format_eng(value)}{unit} is outside the 4145A range ±{format_eng(hw)}{unit}")

    def limit_compliance(label, ch, c):
        value = channel_compliance(ch, c)
        unit = compliance_unit(ch, c)
        hw = SMU_MAX_I if unit == "A" else SMU_MAX_V
        if not value > 0:
            problems.append(f"{label} {'current' if unit == 'A' else 'voltage'} compliance must be > 0")
        elif value > hw:
            problems.append(f"{label} compliance {format_eng(value)}{unit} is outside the 4145A range {format_eng(hw)}{unit}")
        return value

    if var1:
        ch, c = var1
        v = cfg["var1"]
        is_vs = channel_kind(ch) == "VS"
        code = "IR" if source_unit(ch, c) == "A" else "VR"
        try:
            n1 = var1_points(v)
            if n1 > MAX_VAR1_POINTS:
                problems.append(f"VAR1 has {n1} points; the 4145A allows {MAX_VAR1_POINTS}")
            setpoints = var1_values(v, n1)
        except ValueError as exc:
            problems.append(str(exc))
        limit_source(f"VAR1 ({ch}) start", ch, c, v["start"])
        limit_source(f"VAR1 ({ch}) stop", ch, c, v["stop"])
        mode = SWEEP_MODE_CODE[v["sweep"]]
        parts = [_g(v["start"]), _g(v["stop"])]
        if v["sweep"] == "LINEAR":
            parts.append(_g(v["step"]))
        if not is_vs:
            parts.append(_g(limit_compliance(ch, ch, c)))
        ss_items.append(f"{code}{mode}," + ",".join(parts))

    if var2 and var1:
        ch, c = var2
        v = cfg["var2"]
        var2_steps = int(v["steps"])
        if not 1 <= var2_steps <= MAX_VAR2_STEPS:
            problems.append(f"VAR2 steps must be 1–{MAX_VAR2_STEPS}")
        var2_values = [v["start"] + k * v["step"] for k in range(max(var2_steps, 1))]
        limit_source(f"VAR2 ({ch}) start", ch, c, v["start"])
        limit_source(f"VAR2 ({ch}) last step", ch, c, var2_values[-1])
        code = "IP" if source_unit(ch, c) == "A" else "VP"
        parts = [_g(v["start"]), _g(v["step"]), str(var2_steps)]
        if channel_kind(ch) != "VS":
            parts.append(_g(limit_compliance(ch, ch, c)))
        ss_items.append(f"{code} " + ",".join(parts))

    for ch, c in active:
        if not is_source(ch, c) or c.get("function") != "CONST":
            continue
        limit_source(f"{ch} constant", ch, c, c["value"])
        if channel_kind(ch) == "SMU":
            n = SMUS.index(ch) + 1
            comp = limit_compliance(ch, ch, c)
            code = "IC" if c["mode"] == "I" else "VC"
            ss_items.append(f"{code}{n},{_g(c['value'])},{_g(comp)}")
        else:  # VS constants use channel numbers 5/6 per the manual
            n = VSS.index(ch) + 5
            ss_items.append(f"VC{n},{_g(c['value'])}")

    timing = cfg["timing"]
    for key, code, rng, label in (("hold_time", "HT", HOLD_RANGE, "Hold time"),
                                  ("delay_time", "DT", DELAY_RANGE, "Delay time")):
        value = timing.get(key)
        if value is None:
            continue
        _check_range(problems, label + " (s)", value, *rng)
        ss_items.append(f"{code} {_g(value)}")

    if ss_items:
        commands.append("SS " + ss_items[0])
        commands.extend(ss_items[1:])

    # ---------------- Measure & display ----------------
    disp = cfg["display"]
    dm = 1 if disp["mode"] == "GRAPHICS" else 2
    units = variable_units(cfg)
    if kind == "SAMPLING":
        s = cfg["sampling"]
        _check_range(problems, "Wait time (s)", s["wait"], *WAIT_RANGE)
        _check_range(problems, "Interval (s)", s["interval"], *INTERVAL_RANGE)
        readings = int(s["readings"])
        if not 1 <= readings <= MAX_READINGS:
            problems.append(f"Readings must be 1–{MAX_READINGS}")
        commands.append(f"SM WT{s['wait']:.2f};IN{s['interval']:.2f};NR{readings};DM{dm}")
        expected = readings
        est = s["wait"] + readings * s["interval"]
    else:
        commands.append(f"SM DM{dm}")
        expected = n1 * var2_steps
        est = (timing.get("hold_time") or 0) + expected * (0.05 + (timing.get("delay_time") or 0))
    if dm == 2:
        list_names = disp["list"]
        bad = [n for n in list_names if n not in units or n == TIME_NAME]
        if not list_names or len(list_names) > 6:
            problems.append("LIST display needs 1–6 variable names")
        elif bad:
            problems.append("LIST variables not defined: " + ", ".join(bad))
        commands.append("LI " + ",".join(f"'{n}'" for n in list_names))
    elif disp["send_axes"]:
        commands.extend(_axis_commands(disp, kind, units, problems))

    if cfg["integration"] != "UNCHANGED":
        commands.append({"SHORT": "IT1", "MEDIUM": "IT2", "LONG": "IT3"}[cfg["integration"]])

    # ---------------- What to read back ----------------
    # Order matters on this analyzer: the earlier gui.py read the *measured* trace
    # (I1 for a V source) first and the forced/sourced trace (V1) last, because the
    # sourced trace is not always returned. COM channels are only read when the
    # user plots or lists them.
    plot = cfg["plot"]
    read_names: list[str] = []

    def add(name):
        if name and name != TIME_NAME and name in units and name not in read_names:
            read_names.append(name)

    sources = [(ch, c) for ch, c in active if is_source(ch, c) and channel_kind(ch) == "SMU"]
    if var1:
        sources.sort(key=lambda item: item[0] != var1[0])
    for ch, c in sources:
        add(c["v_name"] if c["mode"] == "I" else c["i_name"])
    for ch, c in active:
        if channel_kind(ch) == "VM":
            add(c["v_name"])
    add(plot["x"])
    add(plot["y"])
    if dm == 2:
        for n in disp["list"]:
            add(n)
    sourced: list[str] = []
    for ch, c in active:
        if is_source(ch, c):
            name = c["i_name"] if source_unit(ch, c) == "A" else c["v_name"]
            sourced.append(name)
            add(name)
    var1_name = None
    if var1:
        ch, c = var1
        var1_name = c["i_name"] if source_unit(ch, c) == "A" else c["v_name"]

    for key in ("x", "y"):
        if plot[key] not in units:
            problems.append(f"PC plot {key.upper()} variable '{plot[key]}' is not defined in this setup")

    if problems:
        raise ConfigError(problems)

    return Plan(
        kind=kind, commands=commands, read_names=read_names,
        units=units, expected_points=expected, var1_points=n1, var2_steps=var2_steps,
        var1_name=var1_name, var1_setpoints=setpoints,
        var2_values=var2_values if var2 and var1 else [], sourced_names=sourced,
        est_duration_s=est,
    )


def _axis_commands(disp: dict, kind: str, units: dict, problems: list[str]) -> list[str]:
    cmds = []

    def bounds(label, axis):
        lo, hi = axis["min"], axis["max"]
        if not lo < hi:
            problems.append(f"Analyzer {label} axis: min must be below max")
        if axis["scale"] == "LOG" and lo <= 0:
            problems.append(f"Analyzer {label} axis: log scale needs min > 0")
        return f"{lo:.8g},{hi:.8g}"

    def scale(axis):
        return AXIS_SCALES.index(axis["scale"]) + 1

    x = disp["x"]
    if kind == "SAMPLING":
        cmds.append(f"XT {bounds('X (time)', x)}")
    else:
        if x["name"] not in units or x["name"] == TIME_NAME:
            problems.append(f"Analyzer X axis variable '{x['name']}' is not defined")
        cmds.append(f"XN '{x['name']}',{scale(x)},{bounds('X', x)}")
    for key, code, label in (("y1", "YA", "Y1"), ("y2", "YB", "Y2")):
        axis = disp[key]
        if key == "y2" and not axis.get("enabled"):
            continue
        if axis["name"] not in units or axis["name"] == TIME_NAME:
            problems.append(f"Analyzer {label} axis variable '{axis['name']}' is not defined")
        cmds.append(f"{code} '{axis['name']}',{scale(axis)},{bounds(label, axis)}")
    return cmds


def fit_axis_commands(cfg: dict, x_name: str, x_vals: list[float],
                      y_name: str, y_vals: list[float]) -> list[str]:
    """Display-only commands that fit the analyzer screen to measured data."""
    def padded(values):
        good = [v for v in values if math.isfinite(v)]
        if not good:
            raise ValueError("No finite measured values to scale")
        lo, hi = min(good), max(good)
        pad = max((hi - lo) * 0.06, abs(lo) * 0.002, abs(hi) * 0.002, 1e-9)
        return lo - pad, hi + pad

    xlo, xhi = padded(x_vals)
    ylo, yhi = padded(y_vals)
    if x_name == TIME_NAME:
        first = f"XT {max(0.0, xlo):.8g},{xhi:.8g}"
    else:
        first = f"XN '{x_name}',1,{xlo:.8g},{xhi:.8g}"
    return [first, f"YA '{y_name}',1,{ylo:.8g},{yhi:.8g}"]

"""Measurement configuration model.

The configuration is a plain nested dict (easy to save as JSON presets) that
mirrors the HP 4145A front-panel pages:

* ``channels``   – CHANNEL DEFINITION page (SMU1-4, VS1-2, VM1-2)
* ``var1``/``var2``/``timing`` and per-channel ``value``/``compliance``
                 – SOURCE SETUP page
* ``sampling``/``integration``/``display`` – MEASURE & DISPLAY pages
* ``plot``       – how the PC draws the data (independent of the analyzer screen)
* ``run``        – repeats and delays, controlled by the PC

Every SMU keeps its own output value and BOTH compliances: a voltage source
uses ``i_compliance`` (A), a current source uses ``v_compliance`` (V). The
VAR1/VAR2 sweep uses the compliance of the channel that is sweeping.

All electrical values are SI (V, A, s).
"""
from __future__ import annotations

import copy
import re
from typing import Any, Iterator

SMUS = ("SMU1", "SMU2", "SMU3", "SMU4")
VSS = ("VS1", "VS2")
VMS = ("VM1", "VM2")
CHANNELS = SMUS + VSS + VMS

SMU_MODES = ("V", "I", "COM", "OFF")
VS_MODES = ("V", "OFF")
VM_MODES = ("MON", "OFF")
FUNCTIONS = ("VAR1", "VAR2", "CONST")
SWEEP_TYPES = ("LINEAR", "LOG10", "LOG25", "LOG50")
INTEGRATION = ("UNCHANGED", "SHORT", "MEDIUM", "LONG")
DISPLAY_MODES = ("GRAPHICS", "LIST")
AXIS_SCALES = ("LINEAR", "LOG")
TRANSFORMS = ("NONE", "NEGATE", "ABS")

TIME_NAME = "TIME"
NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,5}$")


def _smu(n: int, mode: str, function: str = "CONST", value: float = 0.0,
         i_compliance: float = 0.01, v_compliance: float = 1.0) -> dict:
    return {"mode": mode, "v_name": f"V{n}", "i_name": f"I{n}", "function": function,
            "value": value, "i_compliance": i_compliance, "v_compliance": v_compliance}


DEFAULT_CONFIG: dict[str, Any] = {
    "name": "Untitled",
    "description": "",
    "channels": {
        "SMU1": _smu(1, "V", "VAR1"),
        "SMU2": _smu(2, "OFF"),
        "SMU3": _smu(3, "COM"),
        "SMU4": _smu(4, "OFF"),
        "VS1": {"mode": "OFF", "v_name": "VS1", "function": "CONST", "value": 0.0},
        "VS2": {"mode": "OFF", "v_name": "VS2", "function": "CONST", "value": 0.0},
        "VM1": {"mode": "OFF", "v_name": "VM1"},
        "VM2": {"mode": "OFF", "v_name": "VM2"},
    },
    "var1": {"sweep": "LINEAR", "start": 0.0, "stop": 0.5, "step": 0.01},
    "var2": {"start": 0.0, "step": 0.1, "steps": 1},
    # None = leave whatever is currently set on the analyzer.
    "timing": {"hold_time": None, "delay_time": None},
    "sampling": {"wait": 1.0, "interval": 1.0, "readings": 20},
    "integration": "SHORT",
    "display": {
        "mode": "GRAPHICS",
        "send_axes": False,
        "x": {"name": "V1", "scale": "LINEAR", "min": 0.0, "max": 0.5},
        "y1": {"name": "I1", "scale": "LINEAR", "min": -0.01, "max": 0.01},
        "y2": {"enabled": False, "name": "V1", "scale": "LINEAR", "min": 0.0, "max": 1.0},
        "list": ["V1", "I1"],
    },
    "plot": {"x": "V1", "y": "I1", "transform": "NONE", "x_log": False},
    "run": {"repeat_count": 1, "repeat_delay": 0.0, "start_delay": 0.0},
}


def default_config() -> dict:
    return copy.deepcopy(DEFAULT_CONFIG)


def _merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def _migrate(cfg: dict) -> dict:
    """Convert v2.0.0 settings (single 'compliance' per channel / per VAR) to the current form."""
    cfg = copy.deepcopy(cfg or {})
    cfg.pop("safety", None)
    channels = cfg.get("channels", {})
    for function in ("VAR1", "VAR2"):
        old = cfg.get(function.lower(), {}).pop("compliance", None)
        if old is None:
            continue
        for ch in SMUS:
            c = channels.get(ch, {})
            if c.get("function") == function and c.get("mode") in ("V", "I"):
                c.setdefault("i_compliance" if c["mode"] == "V" else "v_compliance", old)
    for ch in SMUS:
        c = channels.get(ch, {})
        old = c.pop("compliance", None)
        if old is not None:
            c.setdefault("v_compliance" if c.get("mode") == "I" else "i_compliance", old)
    return cfg


def normalize(cfg: dict | None) -> dict:
    """Fill any missing keys from defaults (old presets keep loading) and upper-case names."""
    out = _merge(DEFAULT_CONFIG, _migrate(cfg))
    for ch in CHANNELS:
        c = out["channels"][ch]
        c["mode"] = str(c["mode"]).upper()
        for key in ("v_name", "i_name"):
            if key in c:
                c[key] = str(c[key]).strip().upper()
        if "function" in c:
            c["function"] = str(c["function"]).upper()
    out["display"]["list"] = [str(n).strip().upper() for n in out["display"]["list"] if str(n).strip()]
    for key in ("x", "y"):
        out["plot"][key] = str(out["plot"][key]).strip().upper()
    for axis in ("x", "y1", "y2"):
        out["display"][axis]["name"] = str(out["display"][axis]["name"]).strip().upper()
    return out


def channel_kind(ch: str) -> str:
    return "SMU" if ch in SMUS else ("VS" if ch in VSS else "VM")


def active_channels(cfg: dict) -> Iterator[tuple[str, dict]]:
    for ch in CHANNELS:
        c = cfg["channels"][ch]
        if c["mode"] != "OFF":
            yield ch, c


def is_source(ch: str, c: dict) -> bool:
    """True if the channel forces a value (V/I SMU or an enabled VS)."""
    kind = channel_kind(ch)
    return (kind == "SMU" and c["mode"] in ("V", "I")) or (kind == "VS" and c["mode"] == "V")


def channel_with_function(cfg: dict, function: str) -> tuple[str, dict] | None:
    for ch, c in active_channels(cfg):
        if is_source(ch, c) and c.get("function") == function:
            return ch, c
    return None


def measurement_kind(cfg: dict) -> str:
    """The 4145A runs a SWEEP when a VAR1 channel exists, otherwise SAMPLING (time domain)."""
    return "SWEEP" if channel_with_function(cfg, "VAR1") else "SAMPLING"


def source_unit(ch: str, c: dict) -> str:
    """Unit of the forced value (V or A)."""
    return "A" if channel_kind(ch) == "SMU" and c["mode"] == "I" else "V"


def compliance_unit(ch: str, c: dict) -> str:
    """V-source compliance is a current limit; I-source compliance is a voltage limit."""
    return "V" if source_unit(ch, c) == "A" else "A"


def channel_compliance(ch: str, c: dict) -> float:
    """The compliance the analyzer uses for this channel's current mode."""
    return c["v_compliance"] if compliance_unit(ch, c) == "V" else c["i_compliance"]


def variable_units(cfg: dict) -> dict[str, str]:
    """Every measurable/plot-able name for the current setup -> its unit."""
    units: dict[str, str] = {}
    for ch, c in active_channels(cfg):
        kind = channel_kind(ch)
        if kind == "SMU":
            if c["mode"] != "COM":
                units[c["v_name"]] = "V"
            units[c["i_name"]] = "A"
        else:
            units[c["v_name"]] = "V"
    if measurement_kind(cfg) == "SAMPLING":
        units[TIME_NAME] = "s"
    return units

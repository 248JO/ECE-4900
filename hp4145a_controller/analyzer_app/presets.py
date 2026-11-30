"""Built-in (read-only) and user (JSON file) measurement presets."""
from __future__ import annotations

import json
import re
from pathlib import Path

from .config import default_config, normalize

USER_PRESET_DIR = Path(__file__).resolve().parent.parent / "presets"
SETTINGS_FILE = "_app_settings.json"


def _preset(name: str, description: str, **changes) -> dict:
    cfg = default_config()
    cfg["name"] = name
    cfg["description"] = description

    def apply(target, updates):
        for key, value in updates.items():
            if isinstance(value, dict) and isinstance(target.get(key), dict):
                apply(target[key], value)
            else:
                target[key] = value
    apply(cfg, changes)
    return normalize(cfg)


_TWO_TERMINAL = {
    "SMU1": {"mode": "V", "function": "VAR1", "v_name": "V1", "i_name": "I1"},
    "SMU2": {"mode": "OFF"}, "SMU3": {"mode": "COM", "v_name": "V3", "i_name": "I3"},
    "SMU4": {"mode": "OFF"}, "VS1": {"mode": "OFF"}, "VS2": {"mode": "OFF"},
    "VM1": {"mode": "OFF"}, "VM2": {"mode": "OFF"},
}

BUILTIN_PRESETS: dict[str, dict] = {p["name"]: p for p in (
    _preset(
        "Resistor I-V (2-terminal)",
        "SMU1 sweeps voltage −0.5 → +0.5 V in 10 mV steps; SMU3 is the common return. "
        "Linear and log |I| plots.",
        channels={**_TWO_TERMINAL, "SMU1": {**_TWO_TERMINAL["SMU1"], "i_compliance": 0.01}},
        var1={"sweep": "LINEAR", "start": -0.5, "stop": 0.5, "step": 0.01},
        integration="SHORT",
        display={"mode": "GRAPHICS", "send_axes": True,
                 "x": {"name": "V1", "scale": "LINEAR", "min": -0.5, "max": 0.5},
                 "y1": {"name": "I1", "scale": "LINEAR", "min": -0.01, "max": 0.01},
                 "y2": {"enabled": False}, "list": ["V1", "I1"]},
        plot={"x": "V1", "y": "I1", "transform": "NONE", "x_log": False},
    ),
    _preset(
        "Solar cell I-V",
        "Matches the earlier gui.py profile: SMU1 sweeps 0 → 0.5 V in 5 mV steps, 100 mA "
        "compliance, SMU3 common. Plot shows raw signed current (I1).",
        channels={**_TWO_TERMINAL, "SMU1": {**_TWO_TERMINAL["SMU1"], "i_compliance": 0.1}},
        var1={"sweep": "LINEAR", "start": 0.0, "stop": 0.5, "step": 0.005},
        integration="UNCHANGED",
        display={"mode": "GRAPHICS", "send_axes": True,
                 "x": {"name": "V1", "scale": "LINEAR", "min": 0.0, "max": 0.5},
                 "y1": {"name": "I1", "scale": "LINEAR", "min": -0.1, "max": 0.1},
                 "y2": {"enabled": False}, "list": ["V1", "I1"]},
        plot={"x": "V1", "y": "I1", "transform": "NONE", "x_log": False},
    ),
    _preset(
        "Current vs Time (0 V bias)",
        "Time-domain sampling: SMU1 holds 0 V (50 mA compliance), SMU3 common; 1 s wait, "
        "15 readings every 2 s. Same settings as run_current_time_auto.py.",
        channels={**_TWO_TERMINAL,
                  "SMU1": {"mode": "V", "function": "CONST", "value": 0.0, "i_compliance": 0.05,
                           "v_name": "V1", "i_name": "I1"}},
        sampling={"wait": 1.0, "interval": 2.0, "readings": 15},
        integration="UNCHANGED",
        display={"mode": "GRAPHICS", "send_axes": False,
                 "x": {"name": "TIME", "scale": "LINEAR", "min": 0.0, "max": 30.0},
                 "y1": {"name": "I1", "scale": "LINEAR", "min": -0.05, "max": 0.0},
                 "y2": {"enabled": False}, "list": ["I1"]},
        plot={"x": "TIME", "y": "I1", "transform": "NONE", "x_log": False},
    ),
    _preset(
        "Voltage vs Time (0 A bias)",
        "Time-domain sampling: SMU1 forces 0 A with a 1 V compliance, SMU3 common; 1 s wait, "
        "15 readings every 2 s.",
        channels={**_TWO_TERMINAL,
                  "SMU1": {"mode": "I", "function": "CONST", "value": 0.0, "v_compliance": 1.0,
                           "v_name": "V1", "i_name": "I1"}},
        sampling={"wait": 1.0, "interval": 2.0, "readings": 15},
        integration="UNCHANGED",
        display={"mode": "GRAPHICS", "send_axes": True,
                 "x": {"name": "TIME", "scale": "LINEAR", "min": 0.0, "max": 30.0},
                 "y1": {"name": "V1", "scale": "LINEAR", "min": 0.0, "max": 0.5},
                 "y2": {"enabled": False}, "list": ["V1"]},
        plot={"x": "TIME", "y": "V1", "transform": "NONE", "x_log": False},
    ),
)}
DEFAULT_PRESET = "Resistor I-V (2-terminal)"


def _slug(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", name.strip()).strip("_")[:60] or "preset"


class PresetStore:
    def __init__(self, folder: str | Path = USER_PRESET_DIR):
        self.folder = Path(folder)

    def is_builtin(self, name: str) -> bool:
        return name in BUILTIN_PRESETS

    def _user_files(self) -> dict[str, Path]:
        out = {}
        if self.folder.is_dir():
            for path in sorted(self.folder.glob("*.json")):
                if path.name == SETTINGS_FILE:
                    continue
                try:
                    name = json.loads(path.read_text(encoding="utf-8")).get("name") or path.stem
                except (OSError, ValueError):
                    continue
                out[name] = path
        return out

    def names(self) -> list[tuple[str, bool]]:
        return [(n, True) for n in BUILTIN_PRESETS] + \
               [(n, False) for n in self._user_files() if n not in BUILTIN_PRESETS]

    def get(self, name: str) -> dict:
        if name in BUILTIN_PRESETS:
            return normalize(BUILTIN_PRESETS[name])
        path = self._user_files().get(name)
        if path is None:
            raise KeyError(f"Preset '{name}' not found")
        return normalize(json.loads(path.read_text(encoding="utf-8")))

    def save(self, name: str, cfg: dict) -> Path:
        name = name.strip()
        if not name:
            raise ValueError("Preset name cannot be empty")
        if name in BUILTIN_PRESETS:
            raise ValueError(f"'{name}' is a built-in preset; choose a different name")
        self.folder.mkdir(parents=True, exist_ok=True)
        cfg = normalize({**cfg, "name": name})
        path = self._user_files().get(name) or self.folder / f"{_slug(name)}.json"
        path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        return path

    def delete(self, name: str) -> None:
        if name in BUILTIN_PRESETS:
            raise ValueError("Built-in presets cannot be deleted")
        path = self._user_files().get(name)
        if path:
            path.unlink()

    # --- small app-level settings (last folder, connection) ---
    def load_settings(self) -> dict:
        try:
            return json.loads((self.folder / SETTINGS_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def save_settings(self, settings: dict) -> None:
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            (self.folder / SETTINGS_FILE).write_text(json.dumps(settings, indent=2), encoding="utf-8")
        except OSError:
            pass

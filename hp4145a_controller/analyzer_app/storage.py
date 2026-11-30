"""Save measurement data with its full context.

For each save, three files share one base name:

    <prefix>_<YYYYmmdd_HHMMSS>.csv   data; '#' header lines summarise the setup
                                     (pandas: read_csv(path, comment='#'))
    <prefix>_<YYYYmmdd_HHMMSS>.json  complete settings, channel definitions,
                                     commands sent, timestamps, warnings, flags
    <prefix>_<YYYYmmdd_HHMMSS>.png   linear + log graphs
"""
from __future__ import annotations

import csv
import json
import re
from datetime import datetime
from pathlib import Path

from . import APP_NAME, VERSION
from .config import CHANNELS, TIME_NAME
from .plotting import render_png


def _safe(text: str) -> str:
    text = re.sub(r"[^A-Za-z0-9_.-]+", "_", text.strip()) or "measurement"
    return text[:60]


def unique_base(folder: Path, prefix: str) -> Path:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    base = folder / f"{_safe(prefix)}_{stamp}"
    k = 2
    while any(base.with_suffix(s).exists() for s in (".csv", ".json", ".png")):
        base = folder / f"{_safe(prefix)}_{stamp}_{k}"
        k += 1
    return base


def _channel_summary(cfg: dict) -> list[str]:
    lines = []
    for ch in CHANNELS:
        c = cfg["channels"][ch]
        if c["mode"] == "OFF":
            continue
        parts = [f"{ch}: mode={c['mode']}", f"V={c['v_name']}"]
        if "i_name" in c:
            parts.append(f"I={c['i_name']}")
        if c["mode"] not in ("COM", "MON") and "function" in c:
            parts.append(f"function={c['function']}")
            if c["function"] == "CONST":
                parts.append(f"value={c['value']:g}")
            if "i_compliance" in c and c["mode"] in ("V", "I"):
                parts.append(f"compliance={c['v_compliance']:g}V" if c["mode"] == "I"
                             else f"compliance={c['i_compliance']:g}A")
        lines.append(", ".join(parts))
    return lines


def save_runs(folder: str | Path, prefix: str, runs: list, plot_cfg: dict,
              metadata: dict | None = None, save_png: bool = True) -> list[Path]:
    """Save one or more runs (e.g. an append/repeat series) into one CSV/JSON/PNG set."""
    if not runs:
        raise ValueError("Nothing to save")
    folder = Path(folder).expanduser()
    folder.mkdir(parents=True, exist_ok=True)
    base = unique_base(folder, prefix)
    cfg = runs[-1].config
    metadata = metadata or {}
    names: list[str] = []
    for r in runs:
        for n in r.names:
            if n not in names:
                names.append(n)
    sampling = any(r.time is not None for r in runs)
    var2 = any(r.var2_steps > 1 for r in runs)

    csv_path = base.with_suffix(".csv")
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        header = [
            f"{APP_NAME} v{VERSION}",
            f"saved: {datetime.now().isoformat(timespec='seconds')}",
            f"preset: {cfg.get('name', '')}",
            f"measurement: {runs[-1].kind}",
            *(f"{k}: {v}" for k, v in metadata.items() if v),
            *(f"channel {line}" for line in _channel_summary(cfg)),
        ]
        if runs[-1].kind == "SWEEP":
            v1 = cfg["var1"]
            header.append(f"VAR1: {v1['sweep']} start={v1['start']:g} stop={v1['stop']:g} "
                          f"step={v1['step']:g}")
            if var2:
                v2 = cfg["var2"]
                header.append(f"VAR2: start={v2['start']:g} step={v2['step']:g} steps={v2['steps']}")
        else:
            s = cfg["sampling"]
            header.append(f"SAMPLING: wait={s['wait']:g}s interval={s['interval']:g}s readings={s['readings']}")
        header.append(f"integration: {cfg['integration']}")
        for r in runs:
            header.append(f"run {r.index}: started {r.started.isoformat(timespec='milliseconds')} "
                          f"finished {r.finished.isoformat(timespec='milliseconds')}")
            for w in r.warnings:
                header.append(f"run {r.index} WARNING: {w}")
        header.append("status codes: N normal, C compliance, T other channel in compliance, "
                      "V A/D saturated, X oscillation, L interval too short")
        for line in header:
            f.write(f"# {line}\n")
        w = csv.writer(f)
        cols = ["run", "run_started"]
        if var2:
            cols += ["var2_index", "var2_value"]
        cols.append("point")
        if sampling:
            cols.append("time_s")
        for n in names:
            label = n + ("_setpoint" if any(n in r.setpoint_names for r in runs) else "")
            cols += [label, f"{n}_status"]
        cols.append("all_valid")
        w.writerow(cols)
        for r in runs:
            n_rows = r.n_points
            m = r.var1_points if (r.var2_steps > 1 and r.var1_points) else n_rows
            for k in range(n_rows):
                row: list = [r.index, r.started.isoformat(timespec="seconds")]
                if var2:
                    j = k // m if m else 0
                    row += [j, r.var2_values[j] if j < len(r.var2_values) else ""]
                row.append(k % m if var2 and m else k)
                if sampling:
                    row.append(r.time[k] if r.time and k < len(r.time) else "")
                valid = True
                for n in names:
                    readings = r.data.get(n, [])
                    if k < len(readings):
                        row += [readings[k].value, readings[k].status]
                        valid &= readings[k].status == "N"
                    else:
                        row += ["", ""]
                        valid = False
                row.append(valid)
                w.writerow(row)

    files = [csv_path]
    png_path = base.with_suffix(".png")
    if save_png:
        render_png(png_path, runs, plot_cfg, title=cfg.get("name", ""))
        files.append(png_path)

    json_path = base.with_suffix(".json")
    meta = {
        "app": APP_NAME, "version": VERSION,
        "saved_at": datetime.now().isoformat(timespec="seconds"),
        "metadata": metadata,
        "files": {"csv": csv_path.name, "png": png_path.name if save_png else None},
        "measurement_kind": runs[-1].kind,
        "time_axis_note": (f"{TIME_NAME}: t = 0 at the first sample (after the wait time)"
                           if sampling else None),
        "configuration": cfg,
        "commands_sent": runs[-1].commands,
        "plot": plot_cfg,
        "runs": [{
            "index": r.index, "mode": r.mode,
            "started": r.started.isoformat(timespec="milliseconds"),
            "finished": r.finished.isoformat(timespec="milliseconds"),
            "duration_s": round((r.finished - r.started).total_seconds(), 3),
            "points": {n: len(v) for n, v in r.data.items()},
            "flag_counts": r.flag_counts(),
            "compliance_reached": r.compliance_hit,
            "setpoint_substituted": r.setpoint_names,
            "warnings": r.warnings,
            "final_status_byte": f"0x{r.status_byte:02X}",
            "expected_points": r.expected_points,
            "raw_analyzer_replies": r.raw,
        } for r in runs],
    }
    json_path.write_text(json.dumps(meta, indent=2, default=str), encoding="utf-8")
    files.append(json_path)
    return files

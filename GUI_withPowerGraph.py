"""Tkinter user interface for the HP 4145A.

Left: setup notebook that mirrors the analyzer pages
      (Channel Definition → Source Setup → Measure & Display), plus Run & Save and Safety.
Right: linear + log graphs, a PPV–V1 graph, a data list, the command list,
       live status lights and a log. Solar functions are calculated on the PC.
"""
from __future__ import annotations

import json
import math
import re
import sys
import queue
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk

# Support direct execution when this file lives inside its original package.
# Keep the package imports, rather than accidentally importing unrelated modules.
if __name__ == "__main__" and not __package__:
    package_dir = Path(__file__).resolve().parent
    if not (package_dir / "__init__.py").is_file():
        raise SystemExit("Place guihi.py in its original package (alongside commands.py, "
                         "config.py, runner.py and __init__.py), then run it again.")
    sys.path.insert(0, str(package_dir.parent))
    __package__ = package_dir.name

from . import APP_NAME, VERSION
from .commands import (
    ConfigError, Plan, READING_STATUS, build_plan, decode_status, fit_axis_commands, var1_points,
)
from .config import (
    AXIS_SCALES, DISPLAY_MODES, FUNCTIONS, INTEGRATION, SMU_MODES, SMUS, SWEEP_TYPES, TIME_NAME,
    TRANSFORMS, VM_MODES, VMS, VS_MODES, VSS, channel_with_function, compliance_unit,
    default_config, is_source, measurement_kind, normalize, source_unit, variable_units,
)
from .plotting import draw, new_figure
from .presets import DEFAULT_PRESET, PresetStore
from .runner import (
    Connection, MeasurementRunner, check_status, return_to_local, run_display_commands,
)
from .simulator import SimulatedAnalyzer
from .storage import save_runs
from .units import format_eng, parse_eng

IND_OFF = ("#e4e4e4", "#6b6b6b")
IND_GREEN = ("#2e7d32", "white")
IND_AMBER = ("#f9a825", "black")
IND_RED = ("#c62828", "white")
IND_BLUE = ("#1565c0", "white")


def ISOLAR(i1: float) -> float:
    """Generated solar current in A, from the raw signed I1 value in A."""
    return -i1


def PPV(v1: float, i1: float) -> float:
    """Solar power in W, from raw V1 in V and raw signed I1 in A."""
    return v1 * ISOLAR(i1)


def _solar_voltage(run):
    """Return only an explicit V1 trace or explicitly named V1 setpoints."""
    for name in ("V1", "V1_setpoint"):
        if name in run.data:
            programmed = name == "V1_setpoint" or name in run.setpoint_names
            return run.data[name], programmed
    return [], False


def _new_solar_figure():
    """Keep the original two axes and add power directly below them."""
    fig, ax_lin, ax_log = new_figure()
    grid = fig.add_gridspec(3, 1)
    ax_lin.set_subplotspec(grid[0])
    ax_log.set_subplotspec(grid[1])
    ax_power = fig.add_subplot(grid[2])
    fig.set_size_inches(fig.get_figwidth(), max(8.1, fig.get_figheight()))
    return fig, ax_lin, ax_log, ax_power


def _draw_power(ax, series, *, programmed=False, message=""):
    """Draw (label, rows) series; each row is (V, I, V status, I status).

    Arithmetic always uses raw SI values, independently of the I–V graph's
    display transform. Flagged samples remain visible with red crosses.
    """
    ax.clear()
    plotted = False
    for label, rows in series:
        x = [row[0] for row in rows]
        power = [PPV(row[0], row[1]) for row in rows]
        finite = [math.isfinite(v) and math.isfinite(i) and math.isfinite(p)
                  for (v, i, _, _), p in zip(rows, power)]
        normal = [ok and vs in ("N", "SETPOINT") and cs == "N"
                  for (_, _, vs, cs), ok in zip(rows, finite)]
        # NaNs break the line at flagged/nonfinite points instead of joining
        # across an unreliable reading. Signed and zero power are retained.
        ax.plot([v if ok else math.nan for v, ok in zip(x, finite)],
                [p if ok else math.nan for p, ok in zip(power, normal)],
                "o-", markersize=3, linewidth=1.2, label=label)
        flagged = [(v, p) for v, p, ok, good in zip(x, power, finite, normal)
                   if ok and not good]
        if flagged:
            ax.scatter(*zip(*flagged), marker="x", color="red", zorder=3,
                       label=f"{label} (flagged/unknown status)")
        plotted = plotted or any(finite)
    xlabel = "V1 (V; programmed, not measured)" if programmed else "V1 (V)"
    ax.set(title="Power vs Voltage — PPV = V1 × (−I1)",
           xlabel=xlabel, ylabel="PPV (W)", xscale="linear", yscale="linear")
    ax.grid(True, alpha=.3)
    if plotted:
        ax.legend(loc="best", fontsize=8)
    elif not message:
        message = "PPV requires paired V1 and I1 data."
    if message:
        ax.text(.02, .05 if plotted else .5, message, transform=ax.transAxes,
                fontsize=8, color="#666", va="bottom" if plotted else "center",
                wrap=True)


def _draw_solar_figure(fig, ax_lin, ax_log, ax_power, runs, plot_cfg, title):
    # The existing plotting module still owns the original two graphs.
    draw(fig, ax_lin, ax_log, runs, plot_cfg, title)
    if plot_cfg.get("y") == "I1":
        ax_lin.set_title("Linear I–V — ISOLAR = −I1")
    series, notes = [], []
    programmed = False
    for run in runs:
        voltage, provisional = _solar_voltage(run)
        current = run.data.get("I1", [])
        if not voltage or not current:
            notes.append(f"Run {run.index}: V1 and I1 are both required.")
            continue
        if len(voltage) != len(current):
            notes.append(f"Run {run.index}: V1/I1 lengths differ; power not paired.")
            continue
        rows = [(v.value, i.value, v.status, i.status)
                for v, i in zip(voltage, current)]
        series.append((f"Run {run.index}", rows))
        programmed = programmed or provisional
    _draw_power(ax_power, series, programmed=programmed, message="\n".join(notes))
    fig.tight_layout(rect=(0, 0, 1, .97))


def get_path(d: dict, path: tuple):
    for key in path:
        d = d[key]
    return d


def set_path(d: dict, path: tuple, value) -> None:
    for key in path[:-1]:
        d = d[key]
    d[path[-1]] = value


class AnalyzerApp(tk.Tk):
    def __init__(self, simulate: bool = False):
        super().__init__()
        self.title(f"{APP_NAME} v{VERSION}")
        self.geometry("1460x920")
        self.minsize(1150, 720)

        self.store = PresetStore()
        self.app_settings = self.store.load_settings()
        self.events: queue.Queue = queue.Queue()
        self.busy = False
        self.stop_event: threading.Event | None = None
        self.runs: list = []
        self.simulator = SimulatedAnalyzer()
        self.fields: dict[tuple, tuple[str, str]] = {}   # path -> (kind, label)
        self.vars: dict[tuple, tk.Variable] = {}
        self.widgets: dict[tuple, tk.Widget] = {}
        self.unit_labels: dict[tuple, ttk.Label] = {}
        self.name_combos: list[tuple[ttk.Combobox, bool]] = []
        self._refresh_pending = False
        self._loading = False
        self.latched = {"syntax": False, "illegal": False, "emerg": False}

        s = self.app_settings
        # Never remembered between sessions, so hardware runs can't silently use the simulator.
        self.simulate = tk.BooleanVar(value=simulate)
        self.host = tk.StringVar(value=s.get("host", "127.0.0.1"))
        self.port = tk.StringVar(value=str(s.get("port", 1234)))
        self.address = tk.StringVar(value=str(s.get("address", 16)))
        self.folder = tk.StringVar(value=s.get("folder", str(Path.cwd() / "outputs")))
        self.prefix = tk.StringVar(value=s.get("prefix", "hp4145a"))
        self.autosave = tk.BooleanVar(value=s.get("autosave", True))
        self.save_png = tk.BooleanVar(value=s.get("save_png", True))
        self.sample_id = tk.StringVar(value="")
        self.operator = tk.StringVar(value=s.get("operator", ""))
        self.preset_name = tk.StringVar(value="")
        self.status_text = tk.StringVar(value="Idle")
        self.status_hex = tk.StringVar(value="Status: —")
        self.kind_text = tk.StringVar(value="")
        self.points_text = tk.StringVar(value="")
        self.var2_text = tk.StringVar(value="")

        self._build()
        start = s.get("last_preset", DEFAULT_PRESET)
        try:
            self._apply_config(self.store.get(start))
        except (KeyError, ValueError, OSError):
            self._apply_config(self.store.get(DEFAULT_PRESET))
        self.simulate.trace_add("write", lambda *_: self._update_conn_indicator())
        self._update_conn_indicator()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(100, self._process_events)

    # ================================================================ widgets
    def _var(self, path: tuple, kind: str, label: str) -> tk.Variable:
        if path not in self.vars:
            var = tk.BooleanVar() if kind == "bool" else tk.StringVar()
            var.trace_add("write", lambda *_: self._schedule_refresh())
            self.vars[path] = var
            self.fields[path] = (kind, label)
        return self.vars[path]

    def _entry(self, parent, row, col, path, kind, label, width=10):
        w = ttk.Entry(parent, textvariable=self._var(path, kind, label), width=width)
        w.grid(row=row, column=col, sticky="w", padx=3, pady=2)
        self.widgets[path] = w
        return w

    def _combo(self, parent, row, col, path, values, label, width=9, editable=False):
        w = ttk.Combobox(parent, textvariable=self._var(path, "choice" if not editable else "name", label),
                         values=values, width=width, state="normal" if editable else "readonly")
        w.grid(row=row, column=col, sticky="w", padx=3, pady=2)
        self.widgets[path] = w
        return w

    def _check(self, parent, row, col, path, text, label=None, colspan=1):
        w = ttk.Checkbutton(parent, text=text, variable=self._var(path, "bool", label or text))
        w.grid(row=row, column=col, columnspan=colspan, sticky="w", padx=3, pady=2)
        self.widgets[path] = w
        return w

    def _unit(self, parent, row, col, key, text=""):
        w = ttk.Label(parent, text=text, width=3)
        w.grid(row=row, column=col, sticky="w")
        self.unit_labels[key] = w
        return w

    @staticmethod
    def _enable(widget, on: bool) -> None:
        try:
            widget.state(["!disabled"] if on else ["disabled"])
        except (AttributeError, tk.TclError):
            widget.configure(state="normal" if on else "disabled")

    def _scrollable(self, parent):
        outer = ttk.Frame(parent)
        bg = ttk.Style().lookup("TFrame", "background") or None
        canvas = tk.Canvas(outer, highlightthickness=0, borderwidth=0, background=bg)
        sb = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        inner = ttk.Frame(canvas, padding=8)
        win = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(win, width=e.width))
        canvas.configure(yscrollcommand=sb.set)
        canvas.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        def wheel(event):
            delta = event.delta if abs(event.delta) < 10 else event.delta / 120
            canvas.yview_scroll(int(-delta), "units")
        inner.bind("<Enter>", lambda e: canvas.bind_all("<MouseWheel>", wheel))
        inner.bind("<Leave>", lambda e: canvas.unbind_all("<MouseWheel>"))
        return outer, inner

    # ================================================================ layout
    def _build(self):
        top = ttk.Frame(self, padding=(10, 8, 10, 2))
        top.pack(fill="x")
        ttk.Label(top, text="HP 4145A", font=("Helvetica", 17, "bold")).pack(side="left")
        ttk.Label(top, text="  Semiconductor Parameter Analyzer").pack(side="left")

        pf = ttk.LabelFrame(top, text="Preset", padding=(6, 3))
        pf.pack(side="left", padx=(18, 6))
        self.preset_combo = ttk.Combobox(pf, textvariable=self.preset_name, width=30, state="readonly")
        self.preset_combo.pack(side="left", padx=2)
        self.preset_combo.bind("<<ComboboxSelected>>", lambda e: self.load_preset(self.preset_name.get()))
        ttk.Button(pf, text="Save", width=5, command=self.save_preset).pack(side="left", padx=2)
        ttk.Button(pf, text="Save As…", width=8, command=self.save_preset_as).pack(side="left", padx=2)
        ttk.Button(pf, text="Delete", width=6, command=self.delete_preset).pack(side="left", padx=2)
        ttk.Button(pf, text="Import…", width=7, command=self.import_preset).pack(side="left", padx=2)

        cf = ttk.LabelFrame(top, text="Connection", padding=(6, 3))
        cf.pack(side="left", padx=6)
        ttk.Checkbutton(cf, text="Simulator", variable=self.simulate).pack(side="left", padx=2)
        ttk.Label(cf, text="Host").pack(side="left")
        ttk.Entry(cf, textvariable=self.host, width=10).pack(side="left", padx=2)
        ttk.Label(cf, text="Port").pack(side="left")
        ttk.Entry(cf, textvariable=self.port, width=5).pack(side="left", padx=2)
        ttk.Label(cf, text="GPIB").pack(side="left")
        ttk.Entry(cf, textvariable=self.address, width=3).pack(side="left", padx=2)
        self.status_btn = ttk.Button(cf, text="Check status", command=self.check_status)
        self.status_btn.pack(side="left", padx=4)
        self.local_btn = ttk.Button(cf, text="Return to Local", command=self.go_local)
        self.local_btn.pack(side="left", padx=2)

        runbar = ttk.Frame(self, padding=(10, 4))
        runbar.pack(fill="x")
        self.btn_single = ttk.Button(runbar, text="▶ Single", width=10, command=lambda: self.start("single"))
        self.btn_append = ttk.Button(runbar, text="⊕ Append", width=10, command=lambda: self.start("append"))
        self.btn_stop = ttk.Button(runbar, text="■ Stop", width=9, command=self.stop)
        self.btn_preview = ttk.Button(runbar, text="Preview commands", command=self.preview)
        self.btn_clear = ttk.Button(runbar, text="Clear graphs", command=self.clear_graphs)
        self.btn_save = ttk.Button(runbar, text="Save displayed data", command=self.save_displayed)
        self.btn_read = ttk.Button(runbar, text="Read stored trace…", command=self.read_stored_trace)
        self.btn_import_iv = ttk.Button(runbar, text="Open I–V CSV…", command=self.open_iv_csv)
        for b in (self.btn_single, self.btn_append, self.btn_stop):
            b.pack(side="left", padx=(0, 5))
        ttk.Separator(runbar, orient="vertical").pack(side="left", fill="y", padx=6)
        for b in (self.btn_preview, self.btn_clear, self.btn_save, self.btn_read, self.btn_import_iv):
            b.pack(side="left", padx=(0, 5))
        self._enable(self.btn_stop, False)
        ttk.Label(runbar, textvariable=self.status_text, font=("Helvetica", 12, "bold")).pack(side="left", padx=12)

        main = ttk.PanedWindow(self, orient="horizontal")
        main.pack(fill="both", expand=True, padx=10, pady=(2, 10))
        left = ttk.Notebook(main, width=500)
        right = ttk.Frame(main)
        main.add(left, weight=0)
        main.add(right, weight=1)

        for title, builder in (("1 Channels", self._tab_channels), ("2 Source", self._tab_source),
                               ("3 Measure/Display", self._tab_measure), ("Save", self._tab_run)):
            outer, inner = self._scrollable(left)
            left.add(outer, text=title)
            builder(inner)

        self._build_right(right)

    # ---------------------------------------------------------- tab 1
    def _tab_channels(self, f):
        ttk.Label(f, text="CHANNEL DEFINITION", font=("Helvetica", 13, "bold")).grid(row=0, column=0, columnspan=5, sticky="w")
        ttk.Label(f, text="Pick a VAR1 function to make a SWEEP. With no VAR1 channel the 4145A "
                          "runs a time-domain (SAMPLING) measurement.", wraplength=450,
                  foreground="#555").grid(row=1, column=0, columnspan=5, sticky="w", pady=(0, 8))
        for c, h in enumerate(("Unit", "Mode", "V name", "I name", "Function")):
            ttk.Label(f, text=h, font=("Helvetica", 11, "bold")).grid(row=2, column=c, sticky="w", padx=3)
        row = 3
        for ch in SMUS + VSS + VMS:
            ttk.Label(f, text=ch, width=6).grid(row=row, column=0, sticky="w", padx=3)
            modes = SMU_MODES if ch in SMUS else (VS_MODES if ch in VSS else VM_MODES)
            self._combo(f, row, 1, ("channels", ch, "mode"), modes, f"{ch} mode", width=6)
            self._entry(f, row, 2, ("channels", ch, "v_name"), "name", f"{ch} V name", width=8)
            if ch in SMUS:
                self._entry(f, row, 3, ("channels", ch, "i_name"), "name", f"{ch} I name", width=8)
            else:
                ttk.Label(f, text="—").grid(row=row, column=3, sticky="w", padx=8)
            if ch not in VMS:
                self._combo(f, row, 4, ("channels", ch, "function"), FUNCTIONS, f"{ch} function", width=7)
            else:
                ttk.Label(f, text="monitor").grid(row=row, column=4, sticky="w", padx=3)
            row += 1
        ttk.Separator(f).grid(row=row, column=0, columnspan=5, sticky="ew", pady=8)
        ttk.Label(f, textvariable=self.kind_text, font=("Helvetica", 12, "bold"),
                  wraplength=450).grid(row=row + 1, column=0, columnspan=5, sticky="w")
        ttk.Label(f, text="Modes: V = voltage source, I = current source, COM = common/return, "
                          "OFF = disabled. VS = voltage-source only; VM = voltmeter.",
                  wraplength=450, foreground="#555").grid(row=row + 2, column=0, columnspan=5, sticky="w", pady=4)

    # ---------------------------------------------------------- tab 2
    def _tab_source(self, f):
        ttk.Label(f, text="SOURCE SETUP", font=("Helvetica", 13, "bold")).grid(row=0, column=0, sticky="w")
        ttk.Label(f, text="Current compliance is entered in mA (50 = 50 mA); voltage compliance in V. Other numeric fields accept engineering suffixes.",
                  foreground="#555", wraplength=460).grid(row=1, column=0, sticky="w", pady=(0, 6))

        cf = ttk.LabelFrame(f, text="SMU output and compliance", padding=6)
        cf.grid(row=2, column=0, sticky="ew", pady=4)
        for c, h in enumerate(("Unit", "Mode", "Output", "", "I compliance", "", "V compliance", "")):
            ttk.Label(cf, text=h, font=("Helvetica", 11, "bold")).grid(row=0, column=c, sticky="w", padx=2)
        self.mode_labels = {}
        for r, ch in enumerate(SMUS, start=1):
            ttk.Label(cf, text=ch, width=5).grid(row=r, column=0, sticky="w", padx=2)
            self.mode_labels[ch] = ttk.Label(cf, text="", width=9)
            self.mode_labels[ch].grid(row=r, column=1, sticky="w")
            self._entry(cf, r, 2, ("channels", ch, "value"), "num", f"{ch} output", width=8)
            self._unit(cf, r, 3, ("out", ch))
            self._entry(cf, r, 4, ("channels", ch, "i_compliance"), "ma", f"{ch} current compliance (mA)", width=8)
            self._unit(cf, r, 5, ("ci", ch), "mA")
            self._entry(cf, r, 6, ("channels", ch, "v_compliance"), "num", f"{ch} voltage compliance", width=8)
            self._unit(cf, r, 7, ("cv", ch), "V")
        for r, ch in enumerate(VSS, start=len(SMUS) + 1):
            ttk.Label(cf, text=ch, width=5).grid(row=r, column=0, sticky="w", padx=2)
            self.mode_labels[ch] = ttk.Label(cf, text="", width=9)
            self.mode_labels[ch].grid(row=r, column=1, sticky="w")
            self._entry(cf, r, 2, ("channels", ch, "value"), "num", f"{ch} output", width=8)
            self._unit(cf, r, 3, ("out", ch), "V")
        ttk.Label(cf, text="A V source uses its I compliance; an I source uses its V compliance "
                           "(marked ◀). Output is the constant value for CONST channels; a VAR1/VAR2 "
                           "channel takes its output from the sweep below and its compliance from "
                           "this table. A COM channel is the 0 V return and the 4145A takes no output "
                           "or compliance for it — set its mode to V or I to source from it.",
                  wraplength=460, foreground="#555").grid(row=len(SMUS) + len(VSS) + 1, column=0,
                                                         columnspan=8, sticky="w", pady=(4, 0))

        v1 = ttk.LabelFrame(f, text="VAR1 (primary sweep)", padding=6)
        v1.grid(row=3, column=0, sticky="ew", pady=4)
        self.var1_title = ttk.Label(v1, text="", foreground="#1f4e79")
        self.var1_title.grid(row=0, column=0, columnspan=3, sticky="w")
        ttk.Label(v1, text="Sweep").grid(row=1, column=0, sticky="w")
        self._combo(v1, 1, 1, ("var1", "sweep"), SWEEP_TYPES, "VAR1 sweep type")
        for r, (key, label) in enumerate((("start", "Start"), ("stop", "Stop"), ("step", "Step")), start=2):
            ttk.Label(v1, text=label).grid(row=r, column=0, sticky="w")
            self._entry(v1, r, 1, ("var1", key), "num", f"VAR1 {label.lower()}")
            self._unit(v1, r, 2, ("var1", key))
        ttk.Label(v1, textvariable=self.points_text, foreground="#555").grid(row=5, column=0, columnspan=3, sticky="w")

        v2 = ttk.LabelFrame(f, text="VAR2 (stepped secondary source — curve families)", padding=6)
        v2.grid(row=4, column=0, sticky="ew", pady=4)
        self.var2_title = ttk.Label(v2, text="", foreground="#1f4e79")
        self.var2_title.grid(row=0, column=0, columnspan=3, sticky="w")
        for r, (key, label, kind) in enumerate((("start", "Start", "num"), ("step", "Step", "num"),
                                                ("steps", "No. of steps", "int")), start=1):
            ttk.Label(v2, text=label).grid(row=r, column=0, sticky="w")
            self._entry(v2, r, 1, ("var2", key), kind, f"VAR2 {label.lower()}")
            self._unit(v2, r, 2, ("var2", key))
        ttk.Label(v2, textvariable=self.var2_text, foreground="#555").grid(row=4, column=0, columnspan=3, sticky="w")

        tf = ttk.LabelFrame(f, text="Timing (blank = leave analyzer setting unchanged)", padding=6)
        tf.grid(row=5, column=0, sticky="ew", pady=4)
        ttk.Label(tf, text="Hold time").grid(row=0, column=0, sticky="w")
        self._entry(tf, 0, 1, ("timing", "hold_time"), "opt", "Hold time")
        ttk.Label(tf, text="s  (before the sweep starts, 0–650 s)").grid(row=0, column=2, sticky="w")
        ttk.Label(tf, text="Delay time").grid(row=1, column=0, sticky="w")
        self._entry(tf, 1, 1, ("timing", "delay_time"), "opt", "Delay time")
        ttk.Label(tf, text="s  (per sweep step, 0–6.5 s)").grid(row=1, column=2, sticky="w")
        f.columnconfigure(0, weight=1)

    # ---------------------------------------------------------- tab 3
    def _tab_measure(self, f):
        ttk.Label(f, text="MEASURE & DISPLAY", font=("Helvetica", 13, "bold")).grid(row=0, column=0, sticky="w")
        sf = ttk.LabelFrame(f, text="Time-domain SAMPLING (used when no VAR1 channel)", padding=6)
        sf.grid(row=1, column=0, sticky="ew", pady=4)
        self.sampling_frame = sf
        for r, (key, label, kind, unit) in enumerate((("wait", "Wait time", "num", "s  (0–100)"),
                                                      ("interval", "Interval", "num", "s  (0.01–10)"),
                                                      ("readings", "Readings", "int", "(1–512)"))):
            ttk.Label(sf, text=label).grid(row=r, column=0, sticky="w")
            self._entry(sf, r, 1, ("sampling", key), kind, f"Sampling {label.lower()}")
            ttk.Label(sf, text=unit).grid(row=r, column=2, sticky="w")

        mf = ttk.LabelFrame(f, text="Measurement", padding=6)
        mf.grid(row=2, column=0, sticky="ew", pady=4)
        ttk.Label(mf, text="Integration time").grid(row=0, column=0, sticky="w")
        self._combo(mf, 0, 1, ("integration",), INTEGRATION, "Integration time", width=11)

        df = ttk.LabelFrame(f, text="Analyzer screen (sent to the 4145A)", padding=6)
        df.grid(row=3, column=0, sticky="ew", pady=4)
        ttk.Label(df, text="Display mode").grid(row=0, column=0, sticky="w")
        self._combo(df, 0, 1, ("display", "mode"), DISPLAY_MODES, "Display mode", width=10)
        self._check(df, 1, 0, ("display", "send_axes"), "Send GRAPHICS axis scales", colspan=4)
        for c, h in enumerate(("Axis", "Variable", "Scale", "Min", "Max")):
            ttk.Label(df, text=h, font=("Helvetica", 11, "bold")).grid(row=2, column=c, sticky="w", padx=3)
        for r, (axis, label) in enumerate((("x", "X"), ("y1", "Y1"), ("y2", "Y2")), start=3):
            if axis == "y2":
                self._check(df, r, 0, ("display", "y2", "enabled"), "Y2", "Y2 enabled")
            else:
                ttk.Label(df, text=label).grid(row=r, column=0, sticky="w", padx=3)
            cb = self._combo(df, r, 1, ("display", axis, "name"), [], f"Analyzer {label} variable",
                             width=7, editable=True)
            self.name_combos.append((cb, axis == "x"))
            self._combo(df, r, 2, ("display", axis, "scale"), AXIS_SCALES, f"Analyzer {label} scale", width=7)
            self._entry(df, r, 3, ("display", axis, "min"), "num", f"Analyzer {label} min", width=8)
            self._entry(df, r, 4, ("display", axis, "max"), "num", f"Analyzer {label} max", width=8)
        ttk.Label(df, text="LIST variables").grid(row=6, column=0, sticky="w", pady=(6, 0))
        self._entry(df, 6, 1, ("display", "list"), "list", "LIST variables", width=24).grid(columnspan=4)
        ttk.Label(df, text="Comma-separated, up to 6 (used when Display mode = LIST). "
                           "In SAMPLING the X axis is TIME.", foreground="#555",
                  wraplength=440).grid(row=7, column=0, columnspan=5, sticky="w")
        self.fit_btn = ttk.Button(df, text="Fit analyzer screen to last data", command=self.fit_analyzer)
        self.fit_btn.grid(row=8, column=0, columnspan=5, sticky="w", pady=(6, 0))

        pf = ttk.LabelFrame(f, text="PC graphs (this window and saved PNGs)", padding=6)
        pf.grid(row=4, column=0, sticky="ew", pady=4)
        ttk.Label(pf, text="X variable").grid(row=0, column=0, sticky="w")
        cb = self._combo(pf, 0, 1, ("plot", "x"), [], "Plot X variable", width=8)
        self.name_combos.append((cb, True))
        ttk.Label(pf, text="Y variable").grid(row=1, column=0, sticky="w")
        cb = self._combo(pf, 1, 1, ("plot", "y"), [], "Plot Y variable", width=8)
        self.name_combos.append((cb, False))
        ttk.Label(pf, text="Y transform").grid(row=2, column=0, sticky="w")
        self._combo(pf, 2, 1, ("plot", "transform"), TRANSFORMS, "Plot Y transform", width=8)
        ttk.Label(pf, text="I1 uses NEGATE to display ISOLAR = −I1", foreground="#555").grid(row=2, column=2, sticky="w")
        self._check(pf, 3, 0, ("plot", "x_log"), "Log X axis", colspan=2)
        ttk.Label(pf, text="The middle graph always shows |Y| on a log scale.", foreground="#555").grid(row=4, column=0, columnspan=3, sticky="w")
        ttk.Label(pf, text="Fixed PC functions (raw data, no analyzer commands):",
                  font=("Helvetica", 11, "bold")).grid(row=5, column=0, columnspan=3, sticky="w", pady=(8, 2))
        ttk.Label(pf, text="Function 1: ISOLAR (A) = −I1\n"
                           "Function 2: PPV (W) = V1 × (−I1)\n"
                           "The bottom graph shows PPV vs V1. These calculations use raw\n"
                           "I1 in A and V1 in V, independently of the Y transform.",
                  foreground="#555").grid(row=6, column=0, columnspan=3, sticky="w")
        f.columnconfigure(0, weight=1)

    # ---------------------------------------------------------- run tab
    def _tab_run(self, f):
        ttk.Label(f, text="SAVE", font=("Helvetica", 13, "bold")).grid(row=0, column=0, sticky="w")
        ttk.Label(f, text="▶ Single clears the graphs and measures once. ⊕ Append measures once and "
                          "overlays the new trace on the previous ones. ■ Stop aborts (MD ME4).",
                  wraplength=440, foreground="#555").grid(row=1, column=0, sticky="w", pady=(0, 4))
        sf = ttk.LabelFrame(f, text="Saving", padding=6)
        sf.grid(row=2, column=0, sticky="ew", pady=4)
        ttk.Label(sf, text="Folder").grid(row=0, column=0, sticky="w")
        ttk.Entry(sf, textvariable=self.folder, width=34).grid(row=0, column=1, sticky="ew", padx=3)
        ttk.Button(sf, text="Browse…", command=self.choose_folder).grid(row=0, column=2, padx=3)
        ttk.Label(sf, text="File prefix").grid(row=1, column=0, sticky="w")
        ttk.Entry(sf, textvariable=self.prefix, width=20).grid(row=1, column=1, sticky="w", padx=3)
        ttk.Checkbutton(sf, text="Auto-save every measurement (CSV + JSON settings)",
                        variable=self.autosave).grid(row=2, column=0, columnspan=3, sticky="w")
        ttk.Checkbutton(sf, text="Also save graph PNG", variable=self.save_png).grid(row=3, column=0, columnspan=3, sticky="w")
        ttk.Button(sf, text="Open folder", command=self.open_folder).grid(row=4, column=0, sticky="w", pady=4)
        sf.columnconfigure(1, weight=1)

        mf = ttk.LabelFrame(f, text="Information saved with the data", padding=6)
        mf.grid(row=3, column=0, sticky="ew", pady=4)
        ttk.Label(mf, text="Sample / device").grid(row=0, column=0, sticky="w")
        ttk.Entry(mf, textvariable=self.sample_id, width=30).grid(row=0, column=1, sticky="ew", padx=3)
        ttk.Label(mf, text="Operator").grid(row=1, column=0, sticky="w")
        ttk.Entry(mf, textvariable=self.operator, width=30).grid(row=1, column=1, sticky="ew", padx=3)
        ttk.Label(mf, text="Notes").grid(row=2, column=0, sticky="nw")
        self.notes = tk.Text(mf, width=36, height=4, wrap="word")
        self.notes.grid(row=2, column=1, sticky="ew", padx=3, pady=2)
        mf.columnconfigure(1, weight=1)

        pf = ttk.LabelFrame(f, text="Preset description", padding=6)
        pf.grid(row=4, column=0, sticky="ew", pady=4)
        self._entry(pf, 0, 0, ("description",), "str", "Description", width=52)
        f.columnconfigure(0, weight=1)

    # ---------------------------------------------------------- right side
    def _build_right(self, right):
        nb = ttk.Notebook(right)
        nb.pack(fill="both", expand=True)
        self.right_nb = nb

        gf = ttk.Frame(nb)
        nb.add(gf, text="Graphs")
        self.fig, self.ax_lin, self.ax_log, self.ax_power = _new_solar_figure()
        self.canvas = FigureCanvasTkAgg(self.fig, master=gf)
        toolbar = NavigationToolbar2Tk(self.canvas, gf, pack_toolbar=False)
        toolbar.update()
        toolbar.pack(side="bottom", fill="x")
        self.canvas.get_tk_widget().pack(fill="both", expand=True)

        lf = ttk.Frame(nb)
        nb.add(lf, text="Data list")
        self.tree = ttk.Treeview(lf, show="headings")
        ys = ttk.Scrollbar(lf, orient="vertical", command=self.tree.yview)
        xs = ttk.Scrollbar(lf, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
        self.tree.tag_configure("flag", foreground="#c62828")
        ys.pack(side="right", fill="y")
        xs.pack(side="bottom", fill="x")
        self.tree.pack(fill="both", expand=True)

        cmf = ttk.Frame(nb)
        nb.add(cmf, text="Commands")
        self.cmd_text = tk.Text(cmf, wrap="none", font=("Menlo", 11), state="disabled")
        self.cmd_text.tag_configure("unverified", foreground="#b26a00")
        self.cmd_text.tag_configure("head", font=("Menlo", 11, "bold"))
        self.cmd_text.pack(fill="both", expand=True)

        ind = ttk.Frame(right, padding=(0, 6, 0, 2))
        ind.pack(fill="x")
        self.ind = {}
        for key, text in (("conn", "HARDWARE"), ("busy", "BUSY"), ("ready", "DATA READY"),
                          ("syntax", "SYNTAX ERROR"), ("illegal", "ILLEGAL PROGRAM"),
                          ("emerg", "EMERGENCY"), ("comp", "COMPLIANCE")):
            lbl = tk.Label(ind, text=text, padx=7, pady=2, relief="groove", font=("Helvetica", 10, "bold"))
            lbl.pack(side="left", padx=2)
            self.ind[key] = lbl
            self._set_ind(key, IND_OFF)
        ttk.Label(ind, textvariable=self.status_hex, foreground="#444").pack(side="left", padx=8)

        self.log = tk.Text(right, height=9, wrap="word", state="disabled", font=("Menlo", 11))
        self.log.tag_configure("err", foreground="#c62828")
        self.log.tag_configure("warn", foreground="#b26a00")
        self.log.pack(fill="x")
        self._log(f"{APP_NAME} v{VERSION} ready. Start 'ugpibd --enable-prologix' for hardware, "
                  "or tick Simulator to try the interface offline.")

    # ================================================================ config <-> widgets
    def _format(self, kind, value):
        if kind == "bool":
            return bool(value)
        if kind == "ma":
            return format(float(value) * 1000, ".12g") if value is not None else ""
        if kind in ("num", "opt"):
            return format_eng(value) if value is not None else ""
        if kind == "list":
            return ", ".join(value)
        return "" if value is None else str(value)

    def _apply_config(self, cfg: dict) -> None:
        cfg = normalize(cfg)
        self._loading = True
        try:
            for path, var in self.vars.items():
                kind, _ = self.fields[path]
                try:
                    value = get_path(cfg, path)
                except (KeyError, TypeError):
                    continue
                var.set(self._format(kind, value))
        finally:
            self._loading = False
        self.preset_name.set(cfg["name"])
        self._refresh_preset_list()
        self._refresh_dynamic()

    def _read_config(self, strict: bool = True) -> dict:
        cfg = default_config()
        cfg["name"] = self.preset_name.get() or "Untitled"
        problems = []
        for path, var in self.vars.items():
            kind, label = self.fields[path]
            raw = var.get()
            try:
                if kind == "bool":
                    value = bool(raw)
                elif kind == "ma":
                    value = float(raw) / 1000
                elif kind == "num":
                    value = parse_eng(raw)
                elif kind == "opt":
                    value = parse_eng(raw) if str(raw).strip() else None
                elif kind == "int":
                    number = float(parse_eng(raw))
                    if not math.isfinite(number) or not number.is_integer():
                        raise ValueError("Enter a whole number")
                    value = int(number)
                elif kind == "list":
                    value = [p.strip().upper() for p in str(raw).split(",") if p.strip()]
                elif kind == "name":
                    value = str(raw).strip().upper()
                else:
                    value = str(raw)
                if kind in ("ma", "num", "opt", "int") and value is not None and not math.isfinite(value):
                    raise ValueError("Enter a finite number")
            except (ValueError, OverflowError) as exc:
                problems.append(f"{label}: {exc}")
                continue
            set_path(cfg, path, value)
        if strict and problems:
            raise ConfigError(problems)
        return normalize(cfg)

    def _schedule_refresh(self):
        if self._loading or self._refresh_pending:
            return
        self._refresh_pending = True
        self.after(60, self._refresh_dynamic)

    def _refresh_dynamic(self):
        """Enable/disable fields, update units and choices to match the channel setup."""
        self._refresh_pending = False
        cfg = self._read_config(strict=False)
        kind = measurement_kind(cfg)
        var1 = channel_with_function(cfg, "VAR1")
        var2 = channel_with_function(cfg, "VAR2")

        for ch in SMUS + VSS + VMS:
            c = cfg["channels"][ch]
            on = c["mode"] != "OFF"
            self._enable(self.widgets[("channels", ch, "v_name")], on)
            if ch in SMUS:
                self._enable(self.widgets[("channels", ch, "i_name")], on)
            if ch not in VMS:
                self._enable(self.widgets[("channels", ch, "function")], is_source(ch, c))
            if ch in VMS:
                continue
            src = is_source(ch, c)
            self._enable(self.widgets[("channels", ch, "value")], src and c.get("function") == "CONST")
            role = c["mode"] if not src else f"{c['mode']} {c['function']}"
            self.mode_labels[ch].configure(text=role)
            self.unit_labels[("out", ch)].configure(text=source_unit(ch, c) if ch in SMUS else "V")
            if ch in SMUS:
                used = compliance_unit(ch, c) if src else None
                self.unit_labels[("ci", ch)].configure(text="mA ◀" if used == "A" else "mA")
                self._enable(self.widgets[("channels", ch, "i_compliance")], src and used == "A")
                self._enable(self.widgets[("channels", ch, "v_compliance")], src and used == "V")
                self.unit_labels[("cv", ch)].configure(text="V ◀" if used == "V" else "V")

        if var1:
            ch, c = var1
            u = source_unit(ch, c)
            self.var1_title.configure(text=f"VAR1 → {ch} ({'current' if u == 'A' else 'voltage'} sweep)")
            for key in ("start", "stop", "step"):
                self.unit_labels[("var1", key)].configure(text=u)
            try:
                n = var1_points(cfg["var1"])
                self.points_text.set(f"{n} points" + (f" × {int(cfg['var2']['steps'])} VAR2 steps" if var2 else ""))
            except ValueError as exc:
                self.points_text.set(f"⚠ {exc}")
        else:
            self.var1_title.configure(text="No channel uses VAR1 — time-domain SAMPLING measurement.")
            self.points_text.set("")
        for key in ("start", "stop", "step"):
            self._enable(self.widgets[("var1", key)], bool(var1))
        self._enable(self.widgets[("var1", "sweep")], bool(var1))
        self._enable(self.widgets[("var1", "step")], bool(var1) and cfg["var1"]["sweep"] == "LINEAR")

        if var2:
            ch, c = var2
            u = source_unit(ch, c)
            self.var2_title.configure(text=f"VAR2 → {ch} ({'current' if u == 'A' else 'voltage'} steps)")
            for key in ("start", "step"):
                self.unit_labels[("var2", key)].configure(text=u)
            v2 = cfg["var2"]
            count = max(1, int(v2["steps"]))
            vals = [v2["start"] + k * v2["step"] for k in range(min(8, count))]
            self.var2_text.set("Values: " + ", ".join(format_eng(v) for v in vals[:8]) + (" …" if count > 8 else ""))
        else:
            self.var2_title.configure(text="No channel uses VAR2.")
            self.var2_text.set("")
        for key in ("start", "step", "steps"):
            self._enable(self.widgets[("var2", key)], bool(var2))

        sampling = kind == "SAMPLING"
        for key in ("wait", "interval", "readings"):
            self._enable(self.widgets[("sampling", key)], sampling)
        self.kind_text.set(
            f"Measurement type: SWEEP (VAR1 on {var1[0]})" if var1 else
            "Measurement type: SAMPLING / time domain (no VAR1 channel)")
        graphics = cfg["display"]["mode"] == "GRAPHICS"
        send = graphics and cfg["display"]["send_axes"]
        self._enable(self.widgets[("display", "send_axes")], graphics)
        for axis in ("x", "y1", "y2"):
            on = send and (axis != "y2" or cfg["display"]["y2"]["enabled"])
            for key in ("name", "scale", "min", "max"):
                self._enable(self.widgets[("display", axis, key)], on)
        self._enable(self.widgets[("display", "y2", "enabled")], send)
        if sampling:
            self._enable(self.widgets[("display", "x", "name")], False)
            self._enable(self.widgets[("display", "x", "scale")], False)
        self._enable(self.widgets[("display", "list")], not graphics)

        names = list(variable_units(cfg))
        for combo, allow_time in self.name_combos:
            combo.configure(values=[n for n in names if allow_time or n != TIME_NAME])
        if sampling and self.vars[("display", "x", "name")].get() != TIME_NAME:
            self.vars[("display", "x", "name")].set(TIME_NAME)
        solar_current = cfg["plot"].get("y") == "I1"
        if solar_current and self.vars[("plot", "transform")].get() != "NEGATE":
            self.vars[("plot", "transform")].set("NEGATE")
        self._enable(self.widgets[("plot", "transform")], not solar_current)
        self._redraw()

    def _plot_cfg(self) -> dict:
        plot = dict(self._read_config(strict=False)["plot"])
        if plot.get("y") == "I1":
            # Set NEGATE once; never negate already-transformed plot values.
            # The log graph still shows |I1|, and raw readings are untouched.
            plot["transform"] = "NEGATE"
        return plot

    # ================================================================ presets
    def _refresh_preset_list(self):
        self.preset_combo.configure(values=[n for n, _ in self.store.names()])

    def load_preset(self, name: str):
        try:
            cfg = self.store.get(name)
        except (KeyError, OSError, ValueError) as exc:
            messagebox.showerror("Preset", str(exc))
            return
        self._apply_config(cfg)
        kind = "built-in" if self.store.is_builtin(name) else "user"
        self._log(f"Loaded {kind} preset '{name}'. {cfg.get('description', '')}")

    def save_preset(self):
        name = self.preset_name.get()
        if not name or self.store.is_builtin(name):
            self.save_preset_as()
            return
        self._save_preset_named(name)

    def save_preset_as(self):
        suggestion = self.preset_name.get()
        if self.store.is_builtin(suggestion):
            suggestion += " (custom)"
        name = simpledialog.askstring("Save preset as", "Preset name:", initialvalue=suggestion, parent=self)
        if name:
            if any(n == name for n, b in self.store.names() if not b) and not messagebox.askyesno(
                    "Overwrite preset", f"Replace the existing preset '{name}'?"):
                return
            self._save_preset_named(name.strip())

    def _save_preset_named(self, name: str):
        try:
            cfg = self._read_config(strict=True)
            cfg["name"] = name
            path = self.store.save(name, cfg)
        except (ConfigError, ValueError, OSError) as exc:
            messagebox.showerror("Could not save preset", str(exc))
            return
        self.preset_name.set(name)
        self._refresh_preset_list()
        self._log(f"Preset '{name}' saved to {path}")

    def delete_preset(self):
        name = self.preset_name.get()
        if self.store.is_builtin(name):
            messagebox.showinfo("Preset", "Built-in presets cannot be deleted.")
            return
        if messagebox.askyesno("Delete preset", f"Delete the preset '{name}'?"):
            self.store.delete(name)
            self._refresh_preset_list()
            self._log(f"Deleted preset '{name}'.")

    def import_preset(self):
        path = filedialog.askopenfilename(
            title="Import settings", filetypes=[("Preset or saved-measurement JSON", "*.json")])
        if not path:
            return
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            cfg = data.get("configuration", data)  # a saved measurement's JSON also works
            self._apply_config(cfg)
            self._log(f"Imported settings from {path}. Use Save As to keep them as a preset.")
        except (OSError, ValueError, AttributeError) as exc:
            messagebox.showerror("Import failed", str(exc))

    # ================================================================ running
    def connection(self) -> Connection:
        return Connection(host=self.host.get().strip(), port=int(self.port.get()),
                          address=int(self.address.get()), simulate=self.simulate.get())

    def _prepare(self) -> tuple[dict, Plan] | None:
        try:
            cfg = self._read_config(strict=True)
            plan = build_plan(cfg)
            conn = self.connection()
            if not 0 <= conn.address <= 30:
                raise ValueError("GPIB address must be 0–30")
        except ConfigError as exc:
            messagebox.showerror("Please fix the setup", str(exc))
            return None
        except ValueError as exc:
            messagebox.showerror("Please fix the setup", str(exc))
            return None
        return cfg, plan

    def _show_commands(self, cfg: dict, plan: Plan, heading: str):
        t = self.cmd_text
        t.configure(state="normal")
        t.delete("1.0", "end")
        t.insert("end", f"{heading} — {cfg['name']}\n", "head")
        t.insert("end", plan.summary() + "\n\n")
        t.insert("end", "\n".join(plan.commands) + "\n")
        t.configure(state="disabled")

    def preview(self):
        prepared = self._prepare()
        if prepared:
            cfg, plan = prepared
            self._show_commands(cfg, plan, "PREVIEW (nothing sent)")
            self.right_nb.select(2)
            self._log(f"Preview: {len(plan.commands)} commands, {plan.expected_points} points expected.")

    def start(self, mode: str):
        if self.busy:
            return
        prepared = self._prepare()
        if not prepared:
            return
        cfg, plan = prepared
        if mode == "single":
            self.runs = []
            self._redraw()
            self._update_list()
        for key in self.latched:
            self.latched[key] = False
        for key in ("ready", "syntax", "illegal", "emerg", "comp"):
            self._set_ind(key, IND_OFF)
        self._show_commands(cfg, plan, "PLANNED COMMANDS")
        self._metadata_snapshot = self._metadata()
        self.stop_event = threading.Event()
        self._set_busy(True)
        self._log(f"Starting {mode} — {cfg['name']} on {self.connection().describe()}")
        MeasurementRunner(cfg, plan, self.connection(), mode, self._emit, self.stop_event,
                          self.simulator, first_index=len(self.runs) + 1).start()

    @staticmethod
    def load_iv_csv(path):
        """Import the working GUI's CSV without contacting the instrument."""
        import csv
        with open(path, newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            columns = set(reader.fieldnames or [])
            candidates = [("V1_value_SI", "I1_value_SI", False),
                          ("V1_setpoint_value_SI", "I1_value_SI", True),
                          ("V1_V", "I1_A", False)]
            match = next((c for c in candidates if set(c[:2]) <= columns), None)
            if match is None:
                raise ValueError("Expected an I–V CSV exported by gui.py")
            vx, iy, provisional = match
            vs = "V1_setpoint_status" if provisional else "V1_status"
            rows = []
            for row in reader:
                x, y = float(row[vx]), float(row[iy])
                if not (math.isfinite(x) and math.isfinite(y)):
                    raise ValueError("Nonfinite measurement")
                rows.append((x, y, row.get(vs, ""), row.get("I1_status", "")))
        if not rows:
            raise ValueError("CSV has no data")
        return rows, provisional

    def open_iv_csv(self):
        if self.busy:
            return
        path = filedialog.askopenfilename(parent=self, initialdir=self.folder.get(),
                                           filetypes=[("CSV", "*.csv")])
        if not path:
            return
        try:
            rows, provisional = self.load_iv_csv(path)
        except (OSError, ValueError, TypeError) as exc:
            messagebox.showerror("I–V import", str(exc), parent=self)
            return
        from matplotlib.figure import Figure
        window = tk.Toplevel(self)
        window.title("Imported I–V — " + Path(path).name)
        window.geometry("900x920")
        fig = Figure(figsize=(8, 8.1), dpi=100)
        ax, log, power = fig.subplots(3, 1)
        x = [r[0] for r in rows]
        y = [ISOLAR(r[1]) * 1000 for r in rows]
        xlabel = "Programmed voltage (V; not measured)" if provisional else "Voltage (V; analyzer trace)"
        ax.plot(x, y, "o-")
        ax.set(title="Linear I–V — ISOLAR = −I1", xlabel=xlabel, ylabel="ISOLAR = −I1 (mA)")
        log.plot(x, [abs(v) if v else math.nan for v in y], "o-")
        log.set_yscale("log")
        log.set(xlabel=xlabel, ylabel="|Current| (mA)")
        flagged = [(a, ISOLAR(b)*1000) for a,b,vs,cs in rows if cs != "N" or vs not in ("N", "SETPOINT")]
        if flagged:
            ax.scatter(*zip(*flagged), marker="x", color="red", label="Flagged or unknown status")
            ax.legend()
        for a in (ax, log):
            a.grid(True, alpha=.3)
        _draw_power(power, [("Imported trace", rows)], programmed=provisional)
        fig.tight_layout()
        canvas = FigureCanvasTkAgg(fig, master=window)
        toolbar = NavigationToolbar2Tk(canvas, window, pack_toolbar=False)
        toolbar.update()
        toolbar.pack(side="bottom", fill="x")
        canvas.get_tk_widget().pack(fill="both", expand=True)
        canvas.draw()
        cols = ("V1 (V)", "I1 (A)", "V status", "I status", "ISOLAR (A)", "PPV (W)")
        tree = ttk.Treeview(window, columns=cols, show="headings", height=7)
        for col in cols:
            tree.heading(col, text=col)
            tree.column(col, width=130, anchor="e")
        tree.tag_configure("flag", foreground="#c62828")
        for v, i, vs, cs in rows:
            flagged = cs != "N" or vs not in ("N", "SETPOINT")
            tree.insert("", "end", values=(v, i, vs, cs, ISOLAR(i), PPV(v, i)),
                        tags=("flag",) if flagged else ())
        tree.pack(fill="x")
        ttk.Label(window, text="Fixed functions: ISOLAR (A) = −I1; PPV (W) = V1 × (−I1). Raw I1 is preserved.").pack()
        ttk.Label(window, text=f"{len(rows)} imported rows; completeness not independently verified. No hardware commands sent.").pack()
        self._log(f"Imported {len(rows)} I–V rows from {path} (offline).")

    def read_stored_trace(self):
        """Retrieve an existing trace without configuration or acquisition."""
        if self.busy:
            return
        try:
            conn = self.connection()
            if self.simulate.get():
                raise ValueError("Stored hardware trace reading requires hardware mode.")
            if self.host.get().strip() != "127.0.0.1" or int(self.port.get()) != 1234:
                raise ValueError("The verified read-only backend uses 127.0.0.1:1234.")
            if not 0 <= conn.address <= 30:
                raise ValueError("GPIB address must be 0–30")
        except ValueError as exc:
            messagebox.showerror("Connection", str(exc))
            return
        name = simpledialog.askstring("Read stored trace", "Analyzer variable name (e.g. I3):",
                                     initialvalue="I3", parent=self)
        if name is None:
            return
        name = name.strip().upper()
        if not re.fullmatch(r"[A-Z0-9_]{1,6}", name):
            messagebox.showerror("Variable", "Enter a valid 1–6 character variable name.")
            return
        expected = simpledialog.askinteger("Stored trace length", "Expected number of stored samples:",
                                           minvalue=1, maxvalue=512, parent=self)
        if expected is None:
            return
        self.stop_event = None
        self._set_busy(True)
        self.status_text.set(f"Reading stored {name}…")
        threading.Thread(target=self._read_stored_worker, args=(conn.address, name, expected), daemon=True).start()

    def _read_stored_worker(self, address, name, expected):
        try:
            from hp4145a import HP4145A
            with HP4145A(address=address) as analyzer:
                readings = analyzer.get_data(name, expected_points=expected)
            if not readings:
                raise ValueError(f"No stored {name} data returned")
            self._emit("stored_trace", (name, readings))
        except Exception as exc:
            self._emit("error", str(exc))
        finally:
            self._emit("finished", None)

    def _show_stored_trace(self, name, readings):
        # No assumed timing or voltage setpoints: the analyzer returned one trace only.
        from matplotlib.figure import Figure
        import csv
        window = tk.Toplevel(self)
        window.title(f"Stored {name} — {len(readings)} samples")
        window.geometry("850x700")
        fig = Figure(figsize=(7, 5), dpi=100)
        ax, log = fig.subplots(2, 1)
        x = list(range(len(readings)))
        y = [r.value for r in readings]
        linear_y = [ISOLAR(v) for v in y] if name == "I1" else y
        linear_name = "ISOLAR = −I1 (A)" if name == "I1" else name
        ax.plot(x, linear_y, "o-")
        ax.set(title=f"Stored {linear_name}", xlabel="Sample index", ylabel=linear_name)
        log.plot(x, [abs(v) if v != 0 else math.nan for v in y], "o-")
        log.set_yscale("log")
        log.set(xlabel="Sample index", ylabel=f"|{name}|", title="Magnitude — log scale")
        for a in (ax, log):
            a.grid(True, alpha=.3)
        fig.tight_layout()
        canvas = FigureCanvasTkAgg(fig, master=window)
        canvas.get_tk_widget().pack(fill="both", expand=True)
        canvas.draw()
        tree = ttk.Treeview(window, columns=("index", "value", "status"), show="headings", height=6)
        for col in ("index", "value", "status"):
            tree.heading(col, text=col)
        for i, r in enumerate(readings):
            tree.insert("", "end", values=(i, r.value, r.status))
        tree.pack(fill="x")

        setpoints = None

        def show_setpoints():
            nonlocal setpoints
            start = simpledialog.askfloat("Recorded sweep", "Recorded starting voltage (V):", parent=window)
            if start is None:
                return
            step = simpledialog.askfloat("Recorded sweep", "Recorded voltage increment (V):", parent=window)
            if step is None:
                return
            stop = simpledialog.askfloat("Recorded sweep", "Recorded final voltage (V):", parent=window)
            if stop is None:
                return
            if not all(math.isfinite(v) for v in (start, step, stop)) or step == 0 or not math.isclose(start+(len(readings)-1)*step, stop, rel_tol=1e-8, abs_tol=1e-9):
                messagebox.showerror("Recorded sweep", "Recorded settings do not match the full trace length.", parent=window)
                return
            if not messagebox.askyesno("Provisional plot", "Confirm these settings belong to the completed stored trace. Voltage is programmed, not measured; alignment is not independently verified.", parent=window):
                return
            setpoints = [start+i*step for i in range(len(readings))]
            for a in (ax, log):
                a.lines[0].set_xdata(setpoints)
                a.set_xlabel("Programmed voltage (V; not measured)")
                a.relim(); a.autoscale_view()
            ax.set_title(f"Stored {linear_name} — provisional setpoint plot")
            fig.tight_layout(); canvas.draw_idle()

        def save():
            path = filedialog.asksaveasfilename(parent=window, initialdir=self.folder.get(),
                                                initialfile=f"{name}_stored.csv", defaultextension=".csv",
                                                filetypes=[("CSV", "*.csv")])
            if path:
                try:
                    with open(path, "w", newline="") as f:
                        writer = csv.writer(f)
                        if setpoints is None:
                            writer.writerow(["index", f"{name}_value_SI", f"{name}_status"])
                            writer.writerows((i, r.value, r.status) for i, r in enumerate(readings))
                        else:
                            writer.writerow(["index", "programmed_voltage_V_not_measured", f"{name}_value_SI", f"{name}_status"])
                            writer.writerows((i, setpoints[i], r.value, r.status) for i, r in enumerate(readings))
                    self._log(f"Saved stored trace: {path}")
                except OSError as exc:
                    messagebox.showerror("Save failed", str(exc), parent=window)

        if name.startswith("I"):
            ttk.Button(window, text="Plot against recorded voltage setpoints…", command=show_setpoints).pack(pady=3)
        ttk.Button(window, text="Save stored trace CSV…", command=save).pack(pady=6)
        self._log(f"Read {len(readings)} stored {name} samples; no new measurement initiated.")

    def stop(self):
        if self.stop_event and self.busy:
            self.stop_event.set()
            self.status_text.set("Stopping…")

    def _emit(self, kind, payload):
        self.events.put((kind, payload))

    def _set_busy(self, busy: bool):
        self.busy = busy
        for b in (self.btn_single, self.btn_append, self.btn_preview,
                  self.status_btn, self.local_btn, self.fit_btn, self.btn_clear, self.btn_read, self.btn_import_iv):
            self._enable(b, not busy)
        self._enable(self.btn_stop, busy and self.stop_event is not None)
        self._set_ind("busy", IND_AMBER if busy else IND_OFF)

    def check_status(self):
        if self.busy:
            return
        try:
            conn = self.connection()
        except ValueError as exc:
            messagebox.showerror("Connection", str(exc))
            return
        self.stop_event = None
        self._set_busy(True)
        threading.Thread(target=check_status, args=(conn, self._emit, self.simulator), daemon=True).start()

    def go_local(self):
        """Give the analyzer back to its front panel (++mode 1, ++loc <GPIB address>)."""
        if self.busy:
            return
        try:
            conn = self.connection()
        except ValueError as exc:
            messagebox.showerror("Connection", str(exc))
            return
        self.stop_event = None
        self._set_busy(True)
        threading.Thread(target=return_to_local, args=(conn, self._emit, self.simulator), daemon=True).start()

    def fit_analyzer(self):
        if self.busy:
            return
        if not self.runs:
            messagebox.showinfo("Fit analyzer screen", "Run a measurement first.")
            return
        plot = self._plot_cfg()
        run = self.runs[-1]
        if plot["y"] == TIME_NAME or not (run.has(plot["x"]) and run.has(plot["y"])):
            messagebox.showinfo("Fit analyzer screen", "Choose PC graph X/Y variables present in the last data.")
            return
        try:
            cmds = fit_axis_commands(run.config, plot["x"], run.values(plot["x"]), plot["y"], run.values(plot["y"]))
            conn = self.connection()
        except ValueError as exc:
            messagebox.showerror("Fit analyzer screen", str(exc))
            return
        if not messagebox.askyesno("Fit analyzer screen", "Send display-only commands?\n\n" + "\n".join(cmds)):
            return
        self.stop_event = None
        self._set_busy(True)
        threading.Thread(target=run_display_commands, args=(conn, cmds, self._emit, self.simulator),
                         daemon=True).start()

    # ================================================================ events
    def _process_events(self):
        try:
            while True:
                kind, data = self.events.get_nowait()
                if kind == "log":
                    self._log(data)
                elif kind == "progress":
                    self.status_text.set(data)
                elif kind == "analyzer_status":
                    self._show_status_byte(data)
                elif kind == "result":
                    self._on_result(data)
                elif kind == "stored_trace":
                    self._show_stored_trace(*data)
                elif kind == "error":
                    self.status_text.set("Error")
                    self._log("ERROR: " + data, "err")
                    messagebox.showerror("Analyzer / measurement error", data)
                elif kind == "stopped":
                    self.status_text.set("Stopped")
                    self._log("Measurement stopped by user.", "warn")
                elif kind == "finished":
                    self._set_busy(False)
                    self.stop_event = None
                    note = getattr(self, "_incomplete_note", None)
                    self._incomplete_note = None
                    if note:
                        self.status_text.set("⚠ " + note)
                    elif self.status_text.get() not in ("Error", "Stopped", "Local control"):
                        self.status_text.set("Idle" if not self.runs else f"Done — {len(self.runs)} trace(s) shown")
        except queue.Empty:
            pass
        except Exception as exc:
            self._log(f"GUI event error: {exc}", "err")
        finally:
            self.after(100, self._process_events)

    def _show_status_byte(self, byte: int):
        flags = decode_status(byte)
        self.status_hex.set(f"Status 0x{byte:02X}: {', '.join(flags) if flags else 'no flags'}")
        self._set_ind("ready", IND_GREEN if byte & 0x01 else IND_OFF)
        if byte & 0x02:
            self.latched["syntax"] = True
        if byte & 0x08:
            self.latched["illegal"] = True
        if byte & 0x80:
            self.latched["emerg"] = True
        for key in ("syntax", "illegal", "emerg"):
            self._set_ind(key, IND_RED if self.latched[key] else IND_OFF)

    def _on_result(self, run):
        self.runs.append(run)
        self._redraw()
        self._update_list()
        n = run.n_points
        self._log(f"Measurement #{run.index} complete: {n} points "
                  f"({(run.finished - run.started).total_seconds():.1f} s).")
        for w in run.warnings:
            self._log("WARNING: " + w, "warn")
        flags = run.flag_counts()
        if flags:
            text = "; ".join(f"{name}: " + ", ".join(f"{cnt}× {READING_STATUS.get(code, code)}"
                                                    for code, cnt in counts.items())
                             for name, counts in flags.items())
            self._log(f"FLAGGED READINGS in #{run.index}: {text}", "warn")
        self._set_ind("comp", IND_RED if run.compliance_hit else IND_GREEN)
        if run.incomplete:
            got = ", ".join(f"{n} {len(v)}/{run.expected_points}" for n, v in run.data.items()
                            if n not in run.setpoint_names)
            self._log(f"INCOMPLETE DATA in #{run.index}: received {got} points. The raw analyzer "
                      "replies are saved in the .json file.", "err")
            self._incomplete_note = f"Incomplete data — {got} points"
        if self.autosave.get():
            self._save([run], self.prefix.get(), quiet=True)

    def _metadata(self) -> dict:
        return {"sample": self.sample_id.get().strip(), "operator": self.operator.get().strip(),
                "notes": self.notes.get("1.0", "end").strip(),
                "connection": self.connection().describe() if self.port.get().isdigit() and self.address.get().isdigit() else ""}

    def _save(self, runs, prefix, quiet=False):
        try:
            meta = getattr(self, "_metadata_snapshot", None) or self._metadata()
            files = save_runs(self.folder.get(), prefix, runs, self._plot_cfg(), meta, self.save_png.get())
            # save_runs uses the package's original two-graph plotting helper.
            # Re-render its PNG with the same three graphs as this window.
            pngs = [Path(p) for p in files if Path(p).suffix.lower() == ".png"]
            if self.save_png.get() and pngs:
                fig, ax_lin, ax_log, ax_power = _new_solar_figure()
                try:
                    title = runs[-1].config.get("name", "") if runs else ""
                    _draw_solar_figure(fig, ax_lin, ax_log, ax_power,
                                       runs, self._plot_cfg(), title)
                    for path in pngs:
                        fig.savefig(path, dpi=180)
                finally:
                    fig.clear()
        except Exception as exc:  # noqa: BLE001
            self._log(f"ERROR saving data: {exc}", "err")
            if not quiet:
                messagebox.showerror("Save failed", str(exc))
            return
        self._log("Saved: " + ", ".join(p.name for p in files) + f"  →  {files[0].parent}")
        if not quiet:
            messagebox.showinfo("Saved", "\n".join(str(p) for p in files))

    def save_displayed(self):
        if not self.runs:
            messagebox.showinfo("Save", "No data to save yet.")
            return
        self._metadata_snapshot = self._metadata()
        prefix = self.prefix.get() + ("_series" if len(self.runs) > 1 else "")
        self._save(self.runs, prefix)

    def clear_graphs(self):
        self.runs = []
        self._redraw()
        self._update_list()
        self._set_ind("comp", IND_OFF)

    def choose_folder(self):
        path = filedialog.askdirectory(initialdir=self.folder.get() or str(Path.cwd()), mustexist=False)
        if path:
            self.folder.set(path)

    def open_folder(self):
        import subprocess
        import sys
        folder = Path(self.folder.get()).expanduser()
        folder.mkdir(parents=True, exist_ok=True)
        opener = "open" if sys.platform == "darwin" else ("explorer" if sys.platform.startswith("win") else "xdg-open")
        subprocess.Popen([opener, str(folder)])

    # ================================================================ display helpers
    def _redraw(self):
        title = self.runs[-1].config.get("name", "") if self.runs else self.preset_name.get()
        _draw_solar_figure(self.fig, self.ax_lin, self.ax_log, self.ax_power,
                           self.runs, self._plot_cfg(), title)
        self.canvas.draw_idle()

    def _update_list(self):
        tree = self.tree
        tree.delete(*tree.get_children())
        if not self.runs:
            tree.configure(columns=())
            return
        names = []
        for r in self.runs:
            for n in r.names:
                if n not in names:
                    names.append(n)
        sampling = any(r.time is not None for r in self.runs)
        solar = any("I1" in r.data for r in self.runs)
        calculated = ["ISOLAR (A)", "PPV (W)"] if solar else []
        cols = ["Run", "Point"] + (["TIME (s)"] if sampling else []) + names + calculated + ["Flags"]
        tree.configure(columns=cols)
        for c in cols:
            tree.heading(c, text=c)
            tree.column(c, width=90 if c not in ("Run", "Point") else 50, anchor="e", stretch=False)
        rows = 0
        for r in self.runs:
            voltage, _ = _solar_voltage(r)
            current = r.data.get("I1", [])
            paired = bool(voltage) and len(voltage) == len(current)
            for k in range(r.n_points):
                vals = [r.index, k]
                if sampling:
                    vals.append(f"{r.time[k]:.4g}" if r.time and k < len(r.time) else "")
                flags = []
                for n in names:
                    rd = r.data.get(n, [])
                    if k < len(rd):
                        vals.append(f"{rd[k].value:.6g}")
                        if rd[k].status != "N":
                            flags.append(f"{n}:{rd[k].status}")
                    else:
                        vals.append("")
                if solar:
                    i = current[k].value if k < len(current) else math.nan
                    v = voltage[k].value if paired and k < len(voltage) else math.nan
                    solar_i, solar_p = ISOLAR(i), PPV(v, i)
                    vals.extend((f"{solar_i:.6g}" if math.isfinite(solar_i) else "",
                                 f"{solar_p:.6g}" if math.isfinite(solar_p) else ""))
                vals.append(" ".join(flags))
                tree.insert("", "end", values=vals, tags=("flag",) if flags else ())
                rows += 1
                if rows >= 20000:
                    return

    def _set_ind(self, key, colors):
        bg, fg = colors
        self.ind[key].configure(bg=bg, fg=fg)

    def _update_conn_indicator(self):
        if self.simulate.get():
            self.ind["conn"].configure(text="SIMULATOR")
            self._set_ind("conn", IND_BLUE)
        else:
            self.ind["conn"].configure(text="HARDWARE")
            self._set_ind("conn", IND_GREEN)

    def _log(self, msg: str, tag: str | None = None):
        from datetime import datetime
        self.log.configure(state="normal")
        self.log.insert("end", f"[{datetime.now():%H:%M:%S}] {msg}\n", tag or ())
        self.log.see("end")
        self.log.configure(state="disabled")

    def _on_close(self):
        if self.busy:
            messagebox.showinfo("Operation in progress", "Wait for the operation to finish before closing. Use Stop if available.")
            return
        self._finish_close()

    def _finish_close(self):
        settings = {
            "host": self.host.get(), "port": self.port.get(),
            "address": self.address.get(), "folder": self.folder.get(), "prefix": self.prefix.get(),
            "autosave": self.autosave.get(), "save_png": self.save_png.get(),
            "operator": self.operator.get(),
            "last_preset": self.preset_name.get(),
        }
        self.store.save_settings(settings)
        self.destroy()


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description=f"{APP_NAME} v{VERSION}")
    parser.add_argument("--simulate", action="store_true", help="start in offline simulator mode")
    args = parser.parse_args(argv)
    AnalyzerApp(simulate=args.simulate).mainloop()


if __name__ == "__main__":
    main()

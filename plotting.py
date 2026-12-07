"""Linear + log graph rendering.

Style: white background, light-gray grid, newest trace in solid black, older
traces (append / repeat) in grays, compliance/flagged samples as red ×.
Uses matplotlib.figure.Figure directly (no pyplot), so it is safe to render
in the GUI and to render off-screen figures for saved PNGs.
"""
from __future__ import annotations

import math

from matplotlib.figure import Figure
from matplotlib.ticker import EngFormatter, LogFormatterSciNotation

from .config import TIME_NAME

GRID_MAJOR = "#b8b8b8"
GRID_MINOR = "#e4e4e4"
LATEST = "#000000"
OLDER = ("#7a7a7a", "#9a9a9a", "#b4b4b4", "#cacaca")
FLAG = "#d62728"
MARKERS = ("o", "s", "^", "v", "D", "<", ">", "p", "h", "*")


class _EngLogFormatter(LogFormatterSciNotation):
    """Matplotlib's log-tick labelling choices, but written as 10 mA / 200 µA."""

    def __init__(self, unit: str = ""):
        super().__init__(labelOnlyBase=False)
        self._eng = EngFormatter(unit=unit)

    def __call__(self, x, pos=None):
        return self._eng(x) if super().__call__(x, pos) else ""


def new_figure(figsize=(7.2, 7.0), dpi=100):
    fig = Figure(figsize=figsize, dpi=dpi, facecolor="white")
    ax_lin, ax_log = fig.subplots(2, 1)
    for ax in (ax_lin, ax_log):
        style_axes(ax)
    return fig, ax_lin, ax_log


def style_axes(ax) -> None:
    ax.set_facecolor("white")
    ax.grid(True, which="major", color=GRID_MAJOR, linewidth=0.8)
    ax.grid(True, which="minor", color=GRID_MINOR, linewidth=0.5)
    ax.minorticks_on()
    ax.set_axisbelow(True)
    for spine in ax.spines.values():
        spine.set_color("#333333")
    ax.tick_params(colors="#222222", which="both")


def _transform(values: list[float], how: str) -> list[float]:
    if how == "NEGATE":
        return [-v for v in values]
    if how == "ABS":
        return [abs(v) for v in values]
    return list(values)


def axis_label(name: str, transform: str = "NONE") -> str:
    if name == TIME_NAME:
        return "Time"
    return {"NEGATE": f"−{name}", "ABS": f"|{name}|"}.get(transform, name)


def run_series(run, plot_cfg: dict):
    """Yield (label, x, y, flagged_mask) for one run, split into VAR2 curves when present."""
    x_name, y_name = plot_cfg["x"], plot_cfg["y"]

    if not (run.has(x_name) and run.has(y_name)):
        return []

    xs, ys = run.values(x_name), _transform(
        run.values(y_name),
        plot_cfg.get("transform", "NONE")
    )

    sx, sy = run.statuses(x_name), run.statuses(y_name)
    n = min(len(xs), len(ys))

    # Programmed setpoints are not instrument errors.
    def flagged_status(name, status):
        if name in run.setpoint_names and status == "SETPOINT":
            return False
        return status != "N"

    flagged = [
        flagged_status(x_name, sx[k])
        or flagged_status(y_name, sy[k])
        for k in range(n)
    ]

    xs, ys = xs[:n], ys[:n]

    if run.kind == "SWEEP" and run.var2_steps > 1 and run.var1_points:
        out = []
        m = run.var1_points

        for k in range(run.var2_steps):
            sl = slice(k * m, (k + 1) * m)

            if not xs[sl]:
                break

            v2 = run.var2_values[k] if k < len(run.var2_values) else k
            out.append((f"VAR2 = {v2:.4g}", xs[sl], ys[sl], flagged[sl]))

        return out

    return [(None, xs, ys, flagged)]


def draw(fig, ax_lin, ax_log, runs: list, plot_cfg: dict, title: str = "") -> None:
    for ax in (ax_lin, ax_log):
        ax.clear()
        style_axes(ax)
    units = runs[-1].units if runs else {}
    x_name, y_name = plot_cfg["x"], plot_cfg["y"]
    transform = plot_cfg.get("transform", "NONE")
    x_unit, y_unit = units.get(x_name, ""), units.get(y_name, "")

    flag_labelled = False
    plotted = 0
    log_values: list[float] = []
    for r_idx, run in enumerate(runs):
        latest = r_idx == len(runs) - 1
        older_rank = len(runs) - 1 - r_idx
        color = LATEST if latest else OLDER[min(older_rank - 1, len(OLDER) - 1)]
        for s_idx, (label, xs, ys, flagged) in enumerate(run_series(run, plot_cfg)):
            if not xs:
                continue
            marker = MARKERS[s_idx % len(MARKERS)]
            ms = 3.5 if len(xs) <= 250 else 0
            if label is None and len(runs) > 1:
                label = f"Run #{run.index}"
            elif label is not None and len(runs) > 1:
                label = f"#{run.index} {label}"
            if not latest and len(runs) > 6 and r_idx < len(runs) - 6:
                label = None  # keep legend readable for long repeat series
            kw = dict(color=color, linewidth=1.5 if latest else 1.0, marker=marker,
                      markersize=ms, markerfacecolor=color, markeredgecolor=color,
                      zorder=3 if latest else 2)
            ax_lin.plot(xs, ys, label=label, **kw)
            pos = [(x, abs(y)) for x, y in zip(xs, ys) if math.isfinite(y) and abs(y) > 0]
            if pos:
                ax_log.plot([p[0] for p in pos], [p[1] for p in pos], label=label, **kw)
                log_values.extend(p[1] for p in pos)
            bad = [(x, y) for x, y, f in zip(xs, ys, flagged) if f]
            if bad:
                flag_label = None if flag_labelled else "Compliance / flagged"
                flag_labelled = True
                fk = dict(linestyle="none", marker="x", color=FLAG, markersize=6, zorder=4)
                ax_lin.plot([b[0] for b in bad], [b[1] for b in bad], label=flag_label, **fk)
                badpos = [(x, abs(y)) for x, y in bad if abs(y) > 0]
                if badpos:
                    ax_log.plot([b[0] for b in badpos], [b[1] for b in badpos], label=flag_label, **fk)
            plotted += 1

    xl = axis_label(x_name)
    if runs and x_name in runs[-1].setpoint_names:
        xl = f"{x_name} programmed setpoint (not measured)"
    yl = axis_label(y_name, transform)
    ax_lin.set_title(f"{title} — linear" if title else "Linear output", fontsize=10)
    ax_log.set_title(f"{title} — log |{yl}|" if title else f"Log output |{yl}|", fontsize=10)
    for ax in (ax_lin, ax_log):
        ax.set_xlabel(f"{xl} ({x_unit})" if x_unit else xl)
        if x_unit:
            ax.xaxis.set_major_formatter(EngFormatter(unit=x_unit))
    ax_lin.set_ylabel(f"{yl} ({y_unit})" if y_unit else yl)
    ax_log.set_ylabel(f"|{yl}| ({y_unit})" if y_unit else f"|{yl}|")
    if y_unit:
        ax_lin.yaxis.set_major_formatter(EngFormatter(unit=y_unit))
    if plot_cfg.get("x_log"):
        for ax in (ax_lin, ax_log):
            ax.set_xscale("log")
    if plotted:
        ax_log.set_yscale("log")
        if log_values:
            # Always show at least three decades (like the LabVIEW log plot), otherwise
            # data within one decade looks identical to the linear graph.
            hi, lo = max(log_values), min(log_values)
            ax_log.set_ylim(min(lo / 2, hi / 1e3), hi * 2)
        ax_log.yaxis.set_major_formatter(_EngLogFormatter(y_unit))
        ax_log.yaxis.set_minor_formatter(_EngLogFormatter(y_unit))
        handles, labels = ax_lin.get_legend_handles_labels()
        if handles:
            order = sorted(range(len(labels)), key=lambda k: labels[k] == "Compliance / flagged")
            ax_lin.legend([handles[k] for k in order], [labels[k] for k in order],
                          fontsize=8, loc="best", framealpha=0.9)
    else:
        for ax in (ax_lin, ax_log):
            ax.text(0.5, 0.5, "No data yet", transform=ax.transAxes, ha="center",
                    va="center", color="#888888", fontsize=11)
    fig.tight_layout()


def render_png(path, runs: list, plot_cfg: dict, title: str = "", dpi: int = 200):
    fig, ax_lin, ax_log = new_figure()
    draw(fig, ax_lin, ax_log, runs, plot_cfg, title)
    fig.savefig(path, dpi=dpi, facecolor="white")
    return path

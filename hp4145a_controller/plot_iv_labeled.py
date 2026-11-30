#!/usr/bin/env python3
"""Plot labeled HP 4145A current traces using programmed sweep voltages.

Examples:
  python plot_iv_labeled.py --start 0 --stop 1
  python plot_iv_labeled.py --csv results/I1_20261119_145052.csv --start 0 --stop 1
  python plot_iv_labeled.py --csv results/I1_solar.csv --start 0 --stop 0.6 --invert-current

The X coordinates are the programmed linear sweep voltages, NOT measured V1 data.
"""
import argparse
import csv
from pathlib import Path

import matplotlib.pyplot as plt


def main():
    parser = argparse.ArgumentParser(description="Plot an annotated I-V sweep from a measured-current CSV.")
    parser.add_argument("--csv", type=Path, help="Current CSV; by default use the latest I*_*.csv in results/")
    parser.add_argument("--start", type=float, default=0.0, help="Programmed starting voltage (V)")
    parser.add_argument("--stop", type=float, default=1.0, help="Programmed ending voltage (V)")
    parser.add_argument("--invert-current", action="store_true", help="Show -I instead of I, if that is the PV output-current convention")
    parser.add_argument("--title", default="HP 4145A I-V Sweep")
    args = parser.parse_args()

    if args.csv is None:
        files = list(Path("results").glob("I*_*.csv"))
        if not files:
            parser.error("No I*_*.csv file in results/. Use --csv PATH.")
        source = max(files, key=lambda p: p.stat().st_mtime)
    else:
        source = args.csv

    with source.open(newline="") as handle:
        reader = csv.DictReader(handle)
        names = reader.fieldnames or []
        value_col = next((name for name in names if "value" in name.lower() or "current" in name.lower() or name.lower().strip() in {"i1", "i3"}), None)
        if value_col is None:
            raise ValueError(f"Couldn't identify current values in CSV headers: {names}")
        currents = [float(row[value_col]) for row in reader if row.get(value_col, "").strip()]

    if len(currents) < 2:
        raise ValueError(f"Need at least two current samples, got {len(currents)}")
    if args.invert_current:
        currents = [-i for i in currents]

    voltages = [args.start + (args.stop - args.start) * i / (len(currents) - 1) for i in range(len(currents))]
    scale, unit = (1e3, "mA") if max(abs(i) for i in currents) >= 1e-3 else (1e6, "µA")
    displayed = [i * scale for i in currents]

    fig, ax = plt.subplots(figsize=(12, 7))
    ax.plot(voltages, displayed, "o-", linewidth=1.6, markersize=5)
    for idx, (v, i) in enumerate(zip(voltages, displayed)):
        above = idx % 2 == 0
        ax.annotate(
            f"{v:.3f} V\n{i:.2f} {unit}",
            (v, i), xytext=(0, 14 if above else -15),
            textcoords="offset points", ha="center", va="bottom" if above else "top",
            fontsize=8,
            bbox={"boxstyle": "round,pad=0.2", "facecolor": "white", "alpha": 0.83, "edgecolor": "none"},
        )
    ax.set_xlabel("Voltage (V)")
    ax.set_ylabel(f"{'Output current' if args.invert_current else 'Measured current'} ({unit})")
    ax.set_title(args.title)
    ax.grid(True, alpha=0.35)
    ax.margins(x=0.12, y=0.32)
    fig.tight_layout()
    output = source.with_name(source.stem + "_labeled.png")
    fig.savefig(output, dpi=180)
    print(f"Read {len(currents)} points from {source}")
    print(f"Saved labeled graph: {output}")
    print("Reminder: Voltage values were reconstructed from your programmed linear sweep.")
    plt.close(fig)


if __name__ == "__main__":
    main()

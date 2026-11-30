"""HP 4145A Analyzer Control — modular GUI application (v2).

Launch with ``python gui_v2.py`` (add ``--simulate`` to run without hardware).

Modules
-------
units      engineering-notation parsing/formatting ("10m" -> 0.01)
config     measurement configuration model (mirrors the analyzer's pages)
commands   validation + HP-IB command generation (no I/O)
simulator  offline fake analyzer that speaks the same Prologix/GPIB protocol
runner     background measurement thread (configure, trigger, stop, read)
storage    CSV + JSON metadata + PNG saving
plotting   linear / log graph rendering (white grid, black trace)
presets    built-in and user presets
gui        Tkinter user interface
"""

APP_NAME = "HP 4145A Analyzer Control"
VERSION = "2.0.0"

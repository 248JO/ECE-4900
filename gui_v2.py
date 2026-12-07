"""Launch the HP 4145A Analyzer Control GUI (v2).

    python gui_v2.py              # real analyzer via ugpibd --enable-prologix
    python gui_v2.py --simulate   # offline simulator, no hardware needed

The original gui.py (v1.5.2) is unchanged and still available.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from analyzer_app.gui import main  # noqa: E402

if __name__ == "__main__":
    main()

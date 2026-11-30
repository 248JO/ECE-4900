"""Engineering-notation helpers so users can type ``10m`` for 0.01 or ``5u`` for 5e-6."""
from __future__ import annotations

import math

_PREFIXES = {
    "p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "m": 1e-3, "k": 1e3,
}
_UNIT_LETTERS = ("V", "A", "s")


def parse_eng(text: str | float | int) -> float:
    """Parse '0.5', '-10m', '100uA', '2.5 V', '1e-3' into a finite float (SI)."""
    if isinstance(text, (int, float)):
        value = float(text)
    else:
        s = str(text).strip().replace(" ", "")
        if not s:
            raise ValueError("value is empty")
        if len(s) > 1 and s[-1] in _UNIT_LETTERS:
            s = s[:-1]
        multiplier = 1.0
        if s and s[-1] in _PREFIXES:
            multiplier = _PREFIXES[s[-1]]
            s = s[:-1]
        try:
            value = float(s) * multiplier
        except ValueError:
            raise ValueError(f"'{text}' is not a number (examples: 0.5, 10m, 100u, 1e-3)") from None
    if not math.isfinite(value):
        raise ValueError(f"'{text}' is not a finite number")
    return value


def format_eng(value: float | None, digits: int = 6) -> str:
    """Format for entry fields: 0.5 -> '0.5', 0.01 -> '10m', 2e-6 -> '2u'."""
    if value is None:
        return ""
    value = float(value)
    if value == 0:
        return "0"
    mag = abs(value)
    if 0.1 <= mag < 1000:
        return f"{value:.{digits}g}"
    exp3 = int(math.floor(math.log10(mag) / 3) * 3)
    exp3 = max(-12, min(3, exp3))
    prefix = {-12: "p", -9: "n", -6: "u", -3: "m", 0: "", 3: "k"}[exp3]
    mantissa = value / 10 ** exp3
    return f"{float(f'{mantissa:.{digits}g}'):g}{prefix}"

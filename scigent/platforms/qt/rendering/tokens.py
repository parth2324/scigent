"""The ONE compact token-count formatter of the Qt UI (context ring, rail header meter, session cards).

``format_tokens``: ``834``, ``1.5k``, ``12k``, ``1.2M``, ``3.4B`` — one decimal below 10 of a unit
(dropped when it is ``.0``), none from 10 up. A value that would round to ``1000`` of a unit is promoted
to the next one (``999_950`` -> ``1M``, never ``1000k``). Negative or ``None`` counts read ``0``.
"""

from __future__ import annotations

_UNITS: tuple[tuple[int, str], ...] = ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "k"))


def _scaled(n: int, div: int) -> str:
    v = n / div
    text = f"{v:.1f}" if v < 10 else f"{v:.0f}"
    return text.removesuffix(".0")


def format_tokens(n: int | float | None) -> str:
    """A compact token figure: ``834``, ``1.5k``, ``12k``, ``1.2M``, ``3.4B``."""
    n = max(0, int(n or 0))
    for i, (div, suffix) in enumerate(_UNITS):
        if n < div:
            continue
        text = _scaled(n, div)
        if i > 0 and float(text) >= 1000:  # 999_950 rounds to "1000k": promote to the next unit
            bigger, bigger_suffix = _UNITS[i - 1]
            return _scaled(n, bigger) + bigger_suffix
        return text + suffix
    return str(n)

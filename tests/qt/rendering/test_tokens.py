"""The one compact token formatter (``rendering/tokens.py``)."""

from __future__ import annotations

import pytest

from scigent.platforms.qt.chat import context_ring
from scigent.platforms.qt.rendering.tokens import format_tokens


@pytest.mark.parametrize(
    ("n", "text"),
    [
        (None, "0"),
        (-5, "0"),
        (0, "0"),
        (834, "834"),
        (999, "999"),
        (1_000, "1k"),
        (1_500, "1.5k"),
        (9_960, "10k"),
        (12_400, "12k"),
        (41_000, "41k"),
        (200_000, "200k"),
        (999_499, "999k"),
        (999_500, "1M"),  # never "1000k"
        (999_999, "1M"),
        (1_000_000, "1M"),
        (1_240_000, "1.2M"),
        (2_000_000, "2M"),
        (999_600_000, "1B"),
        (3_400_000_000, "3.4B"),
    ],
)
def test_format_tokens(n, text: str) -> None:
    assert format_tokens(n) == text


def test_context_ring_uses_the_shared_formatter() -> None:
    assert context_ring.format_tokens is format_tokens
    assert not hasattr(context_ring, "_k")  # no private copy

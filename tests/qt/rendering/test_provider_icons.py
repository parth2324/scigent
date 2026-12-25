"""Provider marks (rendering/provider_icons.py): one home, monochrome vector glyphs, a lettered fallback."""

from __future__ import annotations

import pytest
from PySide6.QtGui import QColor, QImage

from scigent.platforms.qt.rendering import provider_icons as pi


@pytest.mark.parametrize(
    ("key", "icon"),
    [
        ("claude", "claude"),
        ("anthropic", "claude"),
        ("claude_code", "claude"),
        ("OpenAI", "openai"),
        ("gemini", "gemini"),
        ("google", "gemini"),
        ("deepseek", "deepseek"),
        ("grok", "grok"),
        ("xai", "grok"),
        ("mistral", "mistral"),
        ("ollama", "ollama"),
        ("local", "ollama"),
        ("perplexity", pi.FALLBACK_ID),
        ("", pi.FALLBACK_ID),
    ],
)
def test_provider_keys_map_to_marks(key: str, icon: str) -> None:
    assert pi.provider_icon_id(key) == icon


def _ink(img) -> set[tuple[int, int, int]]:
    """The colours of the solid (not anti-aliased edge) pixels."""
    img = img.convertToFormat(QImage.Format.Format_ARGB32)
    out = set()
    for x in range(img.width()):
        for y in range(img.height()):
            c = img.pixelColor(x, y)
            if c.alpha() == 255:
                out.add((c.red(), c.green(), c.blue()))
    return out


@pytest.mark.parametrize("key", [*pi.ICON_IDS, "perplexity"])
def test_every_mark_is_one_tinted_colour_and_fits_its_box(qapp, key: str) -> None:
    path = pi.provider_icon_path(key, 12, name=key.title())
    box = path.boundingRect()
    assert not path.isEmpty()
    assert box.left() >= -0.01 and box.top() >= -0.01 and box.right() <= 12.01 and box.bottom() <= 12.01
    assert box.width() >= 6 and box.height() >= 4  # a visible mark, not a speck
    img = pi.render_provider_icon(key, 12, QColor("#336699"), dpr=2.0, name=key.title())
    assert img.width() == 24 and img.devicePixelRatio() == 2.0
    colours = _ink(img)
    assert colours and all(abs(r - 0x33) <= 1 and abs(g - 0x66) <= 1 and abs(b - 0x99) <= 1 for r, g, b in colours)


def test_marks_are_distinct(qapp) -> None:
    shapes = {}
    for icon in pi.ICON_IDS:
        img = pi.render_provider_icon(icon, 24, QColor("black"))
        shapes[icon] = bytes(img.constBits())
    assert len(set(shapes.values())) == len(pi.ICON_IDS)

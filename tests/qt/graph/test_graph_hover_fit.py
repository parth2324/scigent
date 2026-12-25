"""Hover cards size to their content and never scroll (``graph.hover``: ``wrap_to_height`` /
``GraphHoverCard.fit_width``), checked on the shared card and on the Subagents ``ChildHoverCard``."""

from __future__ import annotations

from PySide6.QtCore import QPoint
from PySide6.QtGui import QFont, QFontMetricsF
from PySide6.QtWidgets import QAbstractScrollArea, QLabel, QScrollBar, QVBoxLayout

from scigent.platforms.qt.contracts import ChildSummary
from scigent.platforms.qt.delegation.graph import ChildHoverCard
from scigent.platforms.qt.graph.hover import ELLIPSIS, GraphHoverCard, wrap_to_height


def _no_scroll_bars(card: GraphHoverCard) -> bool:
    return not card.findChildren(QAbstractScrollArea) and not any(
        sb.isVisible() for sb in card.findChildren(QScrollBar)
    )


def test_wrap_to_height_keeps_short_text_whole() -> None:
    font = QFont()
    text, cut = wrap_to_height("short note\n\nsecond paragraph", font, 300, 200)
    assert not cut and text == "short note\n\nsecond paragraph"


def test_wrap_to_height_cuts_with_an_ellipsis_and_fits_the_width() -> None:
    font = QFont()
    fm = QFontMetricsF(font)
    long_text = "word " * 500 + "\n" + "z" * 400  # prose plus one unbreakable token
    text, cut = wrap_to_height(long_text, font, 240, 5 * fm.lineSpacing())
    lines = text.split("\n")
    assert cut and text.endswith(ELLIPSIS) and len(lines) == 5
    assert all(fm.horizontalAdvance(line) <= 240 for line in lines)
    _, cut_token = wrap_to_height("z" * 400, font, 240, 50 * fm.lineSpacing())
    assert not cut_token  # an unbreakable token is wrapped anywhere, not overflowed


def test_fit_width_follows_content_within_limits(qtbot) -> None:
    card = GraphHoverCard()
    qtbot.addWidget(card)
    lay = QVBoxLayout(card)
    label = QLabel("hi", card)
    lay.addWidget(label)
    card.fit_width(label)
    assert card.width() == card.MIN_W
    label.setText("a fairly long single line that wants more room than the minimum width allows")
    card.fit_width(label)
    assert card.MIN_W < card.width() <= card.MAX_W
    label.setText("x" * 2000)
    inner = card.fit_width(label)
    assert card.width() == card.MAX_W and inner < card.MAX_W


def _child(**kw: object) -> ChildSummary:
    base: dict[str, object] = {"id": "c1", "parent_id": "h", "root_id": "h", "title": "Fit growth curves"}
    base.update(kw)
    return ChildSummary(**base)  # type: ignore[arg-type]


def test_child_hover_card_long_fields_are_trimmed_not_scrolled(qtbot) -> None:
    card = ChildHoverCard()
    qtbot.addWidget(card)
    card.set_child(
        _child(
            title="Investigate " * 40,
            last_message_preview="the model reports " * 200,
            error="Traceback " * 200,
            status="failed",
        )
    )
    card.show_at(QPoint(40, 40))
    assert _no_scroll_bars(card)
    assert card.width() <= card.MAX_W and card.height() <= card.MAX_H
    assert card.body.text().count(ELLIPSIS) == 3  # title, preview and error each cut
    assert card.body.height() >= card.body.heightForWidth(card.body.width()) - 1  # nothing clipped
    card.hide()


def test_child_hover_card_short_content_shrinks(qtbot) -> None:
    card = ChildHoverCard()
    qtbot.addWidget(card)
    card.set_child(_child(last_message_preview="the model reports " * 200))
    big_w, big_h = card.width(), card.sizeHint().height()
    card.set_child(_child())
    card.show_at(QPoint(40, 40))
    assert ELLIPSIS not in card.body.text()
    assert card.MIN_W <= card.width() <= big_w and card.height() < big_h
    card.hide()

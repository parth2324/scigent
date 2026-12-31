"""BUF4: anchors and edit logs (plan 02 section 3.5).

Acceptance: rebase before/after/over; ring overflow -> expect -> STALE; file-line anchors through
other regions' growth.
"""

from __future__ import annotations

import random

import pytest

from scigent.workspace.buffer import anchors as an
from scigent.workspace.buffer.segment_py import segment
from scigent.workspace.buffer.types import (
    REQUIRED_DETAIL,
    BufferErrorCode,
    FileLineAnchor,
    LineAnchor,
    RegionId,
    RegionView,
    TextAnchor,
    WriteResult,
    region_id,
)

P = "/repo/pkg/mod.py"


def _lines(n: int, tag: str = "L") -> list[str]:
    return [f"{tag}{i}" for i in range(1, n + 1)]


def _apply(lines: list[str], log: an.EditLog, start: int, end: int, new: list[str]) -> list[str]:
    out = lines[:start] + new + lines[end:]
    log.record(start, end, len(new))
    return out


def _err(exc: pytest.ExceptionInfo[an.AnchorError]) -> an.AnchorError:
    e = exc.value
    assert REQUIRED_DETAIL[e.code] <= e.detail.keys()
    # The store turns anchor errors into failed write results; that must always validate.
    WriteResult.fail(e.code, **e.detail)
    return e


# --------------------------------------------------------------------------------------------
# Digests and helpers
# --------------------------------------------------------------------------------------------


def test_text_lines_never_splits_on_unicode_separators() -> None:
    assert an.text_lines("") == []
    assert an.text_lines("a\nb\n") == ["a", "b"]
    assert an.text_lines("a\r\nb\rc") == ["a", "b", "c"]
    assert an.text_lines("x\x0cy\u2028z") == ["x\x0cy\u2028z"]


def test_expect_roundtrip_and_validation() -> None:
    lines = _lines(5)
    e = an.expect_of(lines, 2, 3)
    assert len(e) == an.EXPECT_LEN
    assert an.matches_expect(lines[1:3], e)
    assert an.matches_expect(lines[1:3], e.upper())
    assert not an.matches_expect(lines[2:4], e)
    assert an.line_digest(lines[1:3]).startswith(e)
    for bad in ("abc", "zzzzzzzz", "a" * 41, ""):
        with pytest.raises(ValueError):
            an.normalize_expect(bad)
    with pytest.raises(ValueError):
        an.expect_of(lines, 4, 6)
    with pytest.raises(ValueError):
        an.expect_of(lines, 0, 1)


def test_search_expect_finds_every_window() -> None:
    lines = ["a", "b", "x", "a", "b"]
    e = an.expect_of(lines, 1, 2)
    assert an.search_expect(lines, 2, e) == [0, 3]
    assert an.search_expect(lines, 6, e) == []
    assert an.search_expect(lines, 0, e) == []


@pytest.mark.parametrize(
    ("old", "new", "want"),
    [
        (["a", "b", "c"], ["a", "b", "c"], None),
        (["a", "b", "c"], ["a", "X", "c"], (1, 2, 1)),
        (["a", "b", "c"], ["a", "c"], (1, 2, 0)),
        (["a", "c"], ["a", "b", "c"], (1, 1, 1)),
        (["a", "b"], ["a", "b", "c"], (2, 2, 1)),
        ([], ["a"], (0, 0, 1)),
        (["a"], [], (0, 1, 0)),
        (["a", "a"], ["a", "a", "a"], (2, 2, 1)),
        (["x", "a", "y"], ["p", "a", "q"], (0, 3, 3)),
    ],
)
def test_diff_splice_minimal(old: list[str], new: list[str], want: tuple[int, int, int] | None) -> None:
    got = an.diff_splice(old, new)
    assert got == want
    if got is not None:
        s, e, n = got
        assert old[:s] + new[s : s + n] + old[e:] == new


# --------------------------------------------------------------------------------------------
# EditLog
# --------------------------------------------------------------------------------------------


def test_edit_log_versions() -> None:
    log = an.EditLog(version=7, capacity=4)
    assert (log.version, log.floor, len(log)) == (7, 7, 0)
    s = log.record(0, 1, 2)
    assert s == an.Splice(8, 0, 1, 2) and s.delta == 1
    assert log.record(3, 3, 0) is None  # no-op still advances
    assert log.version == 9 and len(log) == 1
    log.advance()
    assert log.version == 10
    with pytest.raises(ValueError):
        log.advance(10)
    with pytest.raises(ValueError):
        log.record(0, 0, 1, version=9)
    with pytest.raises(ValueError):
        log.record(0, 0, 1, version=10)  # closed: version 10 had no splice
    log.record(0, 0, 1, version=12)
    log.record(5, 5, 1, version=12)  # a second part of the latest version is allowed
    assert [x.version for x in log.splices()] == [8, 12, 12]
    assert log.since(7) == log.splices()
    assert log.since(8) == log.splices()[1:]
    assert log.since(12) == ()
    assert log.since(6) is None and log.since(13) is None
    with pytest.raises(ValueError):
        an.Splice(1, 3, 2, 0)
    with pytest.raises(ValueError):
        an.EditLog(capacity=0)


def test_edit_log_default_capacity_is_256() -> None:
    assert an.EditLog().capacity == 256


def test_ring_overflow_raises_floor() -> None:
    log = an.EditLog(capacity=3)
    for _ in range(5):
        log.record(0, 0, 1)
    assert len(log) == 3
    assert log.floor == 2  # versions 1 and 2 evicted; rebasing from 2 still has all later splices
    assert log.since(1) is None
    assert len(log.since(2) or ()) == 3


def test_reset_forgets_history() -> None:
    log = an.EditLog()
    log.record(0, 0, 1)
    log.reset(5)
    assert (log.version, log.floor, len(log)) == (5, 5, 0)
    assert log.since(1) is None
    with pytest.raises(ValueError):
        log.reset(4)


def test_record_diff() -> None:
    log = an.EditLog()
    assert log.record_diff(["a", "b"], ["a", "B"]) == an.Splice(1, 1, 2, 1)
    assert log.record_diff(["a"], ["a"]) is None
    assert log.version == 2


# --------------------------------------------------------------------------------------------
# Rebase: before / after / over
# --------------------------------------------------------------------------------------------

RANGE = (4, 7)  # 0-based [4, 7): 1-based lines 5..7


@pytest.mark.parametrize(
    ("splice", "want"),
    [
        ((0, 0, 2), (6, 9)),  # insert two lines at the top: shift down
        ((1, 3, 0), (2, 5)),  # delete two lines before: shift up
        ((2, 4, 5), (7, 10)),  # replace lines ending right at the range: shift
        ((4, 4, 1), (5, 8)),  # insert exactly at the range start: shift
        ((7, 7, 3), (4, 7)),  # insert right after the range: unchanged
        ((8, 12, 0), (4, 7)),  # delete after: unchanged
        ((7, 9, 1), (4, 7)),  # replace starting at the range end: unchanged
    ],
)
def test_rebase_before_and_after(splice: tuple[int, int, int], want: tuple[int, int]) -> None:
    assert an.rebase_range(RANGE, [an.Splice(2, *splice)]) == want


@pytest.mark.parametrize(
    "splice",
    [
        (5, 6, 1),  # rewrite a middle line
        (3, 5, 2),  # overlap the start
        (6, 9, 0),  # overlap the end
        (0, 20, 1),  # swallow the whole range
        (5, 5, 1),  # insert strictly inside
        (4, 7, 3),  # same-size rewrite of the exact range
    ],
)
def test_rebase_over_conflicts(splice: tuple[int, int, int]) -> None:
    with pytest.raises(an.AnchorError) as exc:
        an.rebase_range(RANGE, [an.Splice(9, *splice)])
    e = _err(exc)
    assert e.code is BufferErrorCode.ANCHOR_CONFLICT
    assert e.detail["splice"]["version"] == 9


def test_rebase_sequence_tracks_coordinates() -> None:
    lines = _lines(10)
    log = an.EditLog()
    lines = _apply(lines, log, 0, 0, ["new0", "new1"])  # +2 before
    lines = _apply(lines, log, 9, 10, ["x", "y", "z"])  # after the range (now at [6, 9))
    lines = _apply(lines, log, 2, 4, [])  # -2 before
    a, b = an.rebase_range((4, 7), log.since(0) or ())
    assert lines[a:b] == ["L5", "L6", "L7"]


# --------------------------------------------------------------------------------------------
# Line anchors (form 2)
# --------------------------------------------------------------------------------------------


def test_line_anchor_direct() -> None:
    lines = _lines(10)
    log = an.EditLog(version=3)
    r = an.resolve_lines(lines, LineAnchor((2, 4), 3, an.expect_of(lines, 2, 4)), log)
    assert (r.start, r.end, r.lines, r.version, r.via) == (1, 4, (2, 4), 3, "direct")


def test_line_anchor_rebased_by_other_writers() -> None:
    lines = _lines(10)
    log = an.EditLog()
    e = an.expect_of(lines, 6, 7)
    lines = _apply(lines, log, 0, 1, ["a", "b", "c"])  # before: +2
    lines = _apply(lines, log, 10, 11, [])  # after
    r = an.resolve_lines(lines, LineAnchor((6, 7), 0, e), log)
    assert r.via == "rebased" and lines[r.start : r.end] == ["L6", "L7"] and r.version == 2


def test_line_anchor_over_is_conflict_even_with_expect() -> None:
    lines = _lines(10)
    log = an.EditLog()
    e = an.expect_of(lines, 3, 5)
    lines = _apply(lines, log, 3, 4, ["L4"])  # same text, but a writer rewrote line 4
    with pytest.raises(an.AnchorError) as exc:
        an.resolve_lines(lines, LineAnchor((3, 5), 0, e), log)
    assert _err(exc).code is BufferErrorCode.ANCHOR_CONFLICT


def test_ring_overflow_then_expect_resolves() -> None:
    lines = _lines(20)
    log = an.EditLog(capacity=4)
    e = an.expect_of(lines, 10, 11)
    for i in range(6):  # 6 inserts at the top overflow a ring of 4
        lines = _apply(lines, log, 0, 0, [f"top{i}"])
    assert log.since(0) is None
    r = an.resolve_lines(lines, LineAnchor((10, 11), 0, e), log)
    assert r.via == "expect" and lines[r.start : r.end] == ["L10", "L11"]


def test_ring_overflow_then_expect_fails_is_stale() -> None:
    lines = _lines(20)
    log = an.EditLog(capacity=4)
    e = an.expect_of(lines, 10, 11)
    for i in range(5):
        lines = _apply(lines, log, 0, 0, [f"top{i}"])
    lines = _apply(lines, log, 14, 15, ["L10 changed"])  # the anchored content is gone
    with pytest.raises(an.AnchorError) as exc:
        an.resolve_lines(lines, LineAnchor((10, 11), 0, e), log)
    err = _err(exc)
    assert err.code is BufferErrorCode.STALE
    assert err.detail["current_text"] == "\n".join(lines)
    assert err.detail["reason"] == "version_too_old" and err.detail["candidates"] == 0


def test_ring_overflow_without_expect_is_stale() -> None:
    lines = _lines(5)
    log = an.EditLog(capacity=1)
    lines = _apply(lines, log, 0, 0, ["a"])
    lines = _apply(lines, log, 0, 0, ["b"])
    with pytest.raises(an.AnchorError) as exc:
        an.resolve_lines(lines, LineAnchor((1, 1), 0), log)
    assert _err(exc).code is BufferErrorCode.STALE


def test_expect_mismatch_falls_back_to_search() -> None:
    lines = _lines(10)
    log = an.EditLog(version=4)
    e = an.expect_of(lines, 7, 8)
    # Caller quotes the right content but the wrong lines (for example a stale read).
    r = an.resolve_lines(lines, LineAnchor((2, 3), 4, e), log)
    assert r.via == "expect" and (r.start, r.end) == (6, 8)


def test_ambiguous_expect_is_stale() -> None:
    lines = ["a", "b", "x", "a", "b"]
    log = an.EditLog(capacity=1)
    e = an.expect_of(lines, 1, 2)
    lines = _apply(lines, log, 2, 3, ["y"])
    lines = _apply(lines, log, 2, 3, ["z"])
    with pytest.raises(an.AnchorError) as exc:
        an.resolve_lines(lines, LineAnchor((1, 2), 0, e), log)
    err = _err(exc)
    assert err.code is BufferErrorCode.STALE and err.detail["candidates"] == 2


def test_external_reload_makes_line_anchors_stale() -> None:
    lines = _lines(5)
    log = an.EditLog(version=2)
    log.reset(3)
    with pytest.raises(an.AnchorError) as exc:
        an.resolve_lines(lines, LineAnchor((1, 2), 2), log)
    assert _err(exc).detail["reason"] == "version_too_old"


def test_future_version_is_stale() -> None:
    log = an.EditLog(version=2)
    with pytest.raises(an.AnchorError) as exc:
        an.resolve_lines(_lines(5), LineAnchor((1, 2), 9), log)
    assert _err(exc).detail["reason"] == "future_version"


def test_out_of_range_at_current_version_is_not_found() -> None:
    log = an.EditLog(version=1)
    with pytest.raises(an.AnchorError) as exc:
        an.resolve_lines(_lines(3), LineAnchor((3, 4), 1), log)
    assert _err(exc).code is BufferErrorCode.NOT_FOUND


def test_bad_expect_raises_value_error() -> None:
    with pytest.raises(ValueError):
        an.resolve_lines(_lines(3), LineAnchor((1, 1), 0, "xyz"), an.EditLog())


def test_rebase_fuzz_preserves_content_or_conflicts() -> None:
    """Property: with unique line tokens, a rebased anchor points at the original content, and
    ANCHOR_CONFLICT happens exactly when that content no longer exists contiguously."""
    rng = random.Random(4242)
    fresh = iter(range(10**9))
    for _ in range(300):
        lines = [f"t{next(fresh)}" for _ in range(rng.randint(1, 30))]
        log = an.EditLog(version=rng.randint(0, 5))
        v0 = log.version
        a = rng.randrange(len(lines))
        b = rng.randint(a + 1, min(len(lines), a + 5))
        original = lines[a:b]
        for _ in range(rng.randint(0, 8)):
            s = rng.randint(0, len(lines))
            e = rng.randint(s, min(len(lines), s + 4))
            new = [f"t{next(fresh)}" for _ in range(rng.randint(0, 4))]
            lines = _apply(lines, log, s, e, new)
        intact = any(lines[i : i + len(original)] == original for i in range(len(lines)))
        try:
            r = an.resolve_lines(lines, LineAnchor((a + 1, b), v0), log)
        except an.AnchorError as err:
            assert err.code is BufferErrorCode.ANCHOR_CONFLICT
            assert not intact
        else:
            assert lines[r.start : r.end] == original


# --------------------------------------------------------------------------------------------
# Text anchors (form 1)
# --------------------------------------------------------------------------------------------

BODY = ["def f(x):", "    y = x + 1", "    return y", "", "    # y again"]


def test_text_anchor_unique() -> None:
    r = an.resolve_text(BODY, TextAnchor("return y"))
    text = "\n".join(BODY)
    assert text[r.start : r.end] == "return y"
    assert (r.line_start, r.line_end) == (2, 3)


def test_text_anchor_multiline_and_crlf() -> None:
    r = an.resolve_text(BODY, TextAnchor("x + 1\r\n    return"))
    assert (r.line_start, r.line_end) == (1, 3)
    assert "\n".join(BODY)[r.start : r.end] == "x + 1\n    return"


def test_text_anchor_ambiguous_and_occurrence() -> None:
    with pytest.raises(an.AnchorError) as exc:
        an.resolve_text(BODY, TextAnchor("y"))
    err = _err(exc)
    assert err.code is BufferErrorCode.AMBIGUOUS and err.detail["count"] == 3
    assert err.detail["lines"] == [2, 3, 5]
    r = an.resolve_text(BODY, TextAnchor("y", occurrence=3))
    assert r.line_start == 4
    with pytest.raises(an.AnchorError) as exc:
        an.resolve_text(BODY, TextAnchor("y", occurrence=4))
    assert _err(exc).code is BufferErrorCode.NOT_FOUND


def test_text_anchor_overlapping_hits_are_ambiguous() -> None:
    with pytest.raises(an.AnchorError) as exc:
        an.resolve_text(["aaa"], TextAnchor("aa"))
    assert _err(exc).detail["count"] == 2


def test_text_anchor_not_found() -> None:
    with pytest.raises(an.AnchorError) as exc:
        an.resolve_text(BODY, TextAnchor("nope"))
    assert _err(exc).code is BufferErrorCode.NOT_FOUND


# --------------------------------------------------------------------------------------------
# File line anchors (form 3)
# --------------------------------------------------------------------------------------------

G = RegionId(region_id(P, "@global"))
F = RegionId(region_id(P, "f"))
H = RegionId(region_id(P, "h"))


def _owners() -> dict[RegionId, tuple[an.Span, ...]]:
    # 0..2 global, 3..5 f, 6 global, 7..9 h, 10..11 global
    return {G: ((0, 3), (6, 7), (10, 12)), F: ((3, 6),), H: ((7, 10),)}


def test_file_anchor_maps_to_region_relative_lines() -> None:
    lines = _lines(12)
    log = an.EditLog()
    r = an.resolve_file_lines(lines, FileLineAnchor(P, (8, 9), 0), log, _owners())
    assert (r.region, r.start, r.end, r.lines) == (H, 0, 2, (1, 2))
    r = an.resolve_file_lines(lines, FileLineAnchor(P, (11, 12), 0), log, _owners())
    assert (r.region, r.start, r.end) == (G, 4, 6)  # chunked: after 3 + 1 owned global lines


def test_file_anchor_through_other_regions_growth() -> None:
    lines = _lines(12)
    log = an.EditLog()
    e = an.expect_of(lines, 8, 10)
    lines = _apply(lines, log, 4, 5, ["f-a", "f-b", "f-c"])  # f grows by two
    owners = {G: ((0, 3), (8, 9), (12, 14)), F: ((3, 8),), H: ((9, 12),)}
    r = an.resolve_file_lines(lines, FileLineAnchor(P, (8, 10), 0, e), log, owners)
    assert (r.region, r.start, r.end, r.via) == (H, 0, 3, "rebased")
    assert (r.file_start, r.file_end, r.file_version) == (9, 12, 1)
    assert lines[r.file_start : r.file_end] == ["L8", "L9", "L10"]


def test_file_anchor_over_other_writer_conflicts() -> None:
    lines = _lines(12)
    log = an.EditLog()
    lines = _apply(lines, log, 8, 9, ["h changed"])
    with pytest.raises(an.AnchorError) as exc:
        an.resolve_file_lines(lines, FileLineAnchor(P, (8, 10), 0), log, _owners())
    assert _err(exc).code is BufferErrorCode.ANCHOR_CONFLICT


def test_file_anchor_spanning_regions_is_not_found() -> None:
    with pytest.raises(an.AnchorError) as exc:
        an.resolve_file_lines(_lines(12), FileLineAnchor(P, (5, 8), 0), an.EditLog(), _owners())
    err = _err(exc)
    assert err.code is BufferErrorCode.NOT_FOUND and err.detail["reason"] == "spans_regions"
    assert err.detail["regions"] == sorted([F, G, H])


def test_file_anchor_ring_overflow_expect_then_stale() -> None:
    lines = _lines(12)
    log = an.EditLog(capacity=1)
    e = an.expect_of(lines, 4, 5)
    lines = _apply(lines, log, 0, 0, ["n0"])
    lines = _apply(lines, log, 0, 0, ["n1"])
    owners = {G: ((0, 5), (8, 9), (12, 14)), F: ((5, 8),), H: ((9, 12),)}
    r = an.resolve_file_lines(lines, FileLineAnchor(P, (4, 5), 0, e), log, owners)
    assert (r.region, r.start, r.end, r.via) == (F, 0, 2, "expect")
    lines = _apply(lines, log, 5, 6, ["gone"])
    with pytest.raises(an.AnchorError) as exc:
        an.resolve_file_lines(lines, FileLineAnchor(P, (4, 5), 0, e), log, owners)
    assert _err(exc).code is BufferErrorCode.STALE


def test_owned_spans_from_views_innermost() -> None:
    c = RegionId(region_id(P, "C"))
    shell = RegionId(region_id(P, "C", "@shell"))
    m = RegionId(region_id(P, "C", "m"))
    views = [
        RegionView(G, 1, "global", None, 1, 1, 12, ""),
        RegionView(F, 2, "function", G, 1, 3, 4, ""),
        RegionView(c, 3, "class", G, 1, 6, 11, ""),
        RegionView(shell, 4, "shell", c, 1, 6, 11, ""),
        RegionView(m, 5, "function", c, 1, 8, 9, ""),
    ]
    assert an.owned_spans_from_views(views) == {
        G: ((0, 2), (4, 5), (11, 12)),
        F: ((2, 4),),
        shell: ((5, 7), (9, 11)),
        m: ((7, 9),),
    }
    assert an.owned_spans_from_views([]) == {}


SRC = '''"""Module doc."""
import os


def f(x):
    return x


class C:
    """Doc."""

    def m(self):
        return 1

    def n(self):
        return 2


X = 1
'''


def test_file_anchor_with_python_segmenter_spans() -> None:
    tree = segment(SRC)
    owners = {rid: r.spans for rid, r in tree.region_ids(P).items() if r.spans}
    lines = list(tree.lines)
    log = an.EditLog()
    n_line = lines.index("    def n(self):") + 1
    r = an.resolve_file_lines(lines, FileLineAnchor(P, (n_line, n_line + 1), 0), log, owners)
    assert r.region == region_id(P, "C", "n")
    n_spans = owners[r.region]
    assert lines[n_spans[0][0] + r.start] == "    def n(self):"
    x_line = lines.index("X = 1") + 1
    r = an.resolve_file_lines(lines, FileLineAnchor(P, (x_line, x_line), 0), log, owners)
    assert r.region == region_id(P, "@global")
    g_owned = [i for a, b in owners[r.region] for i in range(a, b)]
    assert lines[g_owned[r.start]] == "X = 1"

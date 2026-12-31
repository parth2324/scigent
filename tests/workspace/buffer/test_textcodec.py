"""BUF1: text codec units (plan 02 section 3.2): encoding, BOM, EOL map, line split, trimming,
string-interior detection, view <-> stored lines."""

from __future__ import annotations

import codecs

import pytest

from scigent.workspace.buffer import textcodec as tc
from scigent.workspace.buffer.types import BufferLimits

# --------------------------------------------------------------------------------------------
# Line split
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, expected",
    [
        ("", []),
        ("a", [("a", "")]),
        ("a\n", [("a", "\n")]),
        ("a\n\n", [("a", "\n"), ("", "\n")]),
        ("a\r\nb\rc\n\rd", [("a", "\r\n"), ("b", "\r"), ("c", "\n"), ("", "\r"), ("d", "")]),
        ("\r\r\n", [("", "\r"), ("", "\r\n")]),
        ("\n\r", [("", "\n"), ("", "\r")]),
        # Only CR, LF, CRLF end lines; these are content (str.splitlines would split on them).
        ("a\x0bb\x0cc\x1cd\x85e\u2028f\u2029g", [("a\x0bb\x0cc\x1cd\x85e\u2028f\u2029g", "")]),
    ],
)
def test_split_lines(text, expected):
    assert tc.split_lines(text) == expected
    if expected:
        contents, eols = zip(*expected)
        assert tc.assemble(contents, eols) == text


def test_assemble_length_mismatch():
    with pytest.raises(ValueError):
        tc.assemble(["a"], [])


# --------------------------------------------------------------------------------------------
# EOL profile
# --------------------------------------------------------------------------------------------


def test_eol_profile_dominant_and_exceptions():
    eols = ["\r\n", "\n", "\r\n", "\r", "\r\n", ""]
    p = tc.eol_profile(eols)
    assert p.dominant == "\r\n"
    assert p.exceptions == {1: "\n", 3: "\r"}
    assert p.final_eol is False
    assert p.eols(len(eols)) == eols


def test_eol_profile_tie_goes_to_first_seen():
    assert tc.eol_profile(["\r", "\n", "\n", "\r"]).dominant == "\r"


def test_eol_profile_edge_cases():
    empty = tc.eol_profile([])
    assert (empty.dominant, empty.final_eol, empty.eols(0)) == ("\n", False, [])
    one = tc.eol_profile([""])
    assert (one.dominant, one.final_eol, one.eols(1)) == ("\n", False, [""])
    cr = tc.eol_profile(["\r"])
    assert (cr.dominant, cr.final_eol, cr.exceptions) == ("\r", True, {})
    # A grown file keeps the dominant ending on new lines and drops the final eol only at the end.
    assert tc.eol_profile(["\r\n", ""]).eols(4) == ["\r\n", "\r\n", "\r\n", ""]


def test_eol_profile_rejects_bad_input():
    with pytest.raises(ValueError):
        tc.eol_profile(["\n", "", "\n"])
    with pytest.raises(ValueError):
        tc.EolProfile("\t")
    with pytest.raises(ValueError):
        tc.EolProfile("\n", {0: "\n"})


# --------------------------------------------------------------------------------------------
# Decode / encode
# --------------------------------------------------------------------------------------------


def test_decode_utf8_python_and_text():
    for python in (True, False):
        d = tc.decode_bytes(b"x = 1\r\ny = 2\r\n", python=python)
        assert (d.encoding, d.bom, d.lines) == ("utf-8", b"", ("x = 1", "y = 2"))
        assert d.eol.dominant == "\r\n" and d.eol.final_eol
        assert d.encode() == b"x = 1\r\ny = 2\r\n"
        assert d.text == "x = 1\r\ny = 2\r\n"


def test_decode_utf8_bom():
    data = codecs.BOM_UTF8 + "s = 'é'\n".encode()
    for python in (True, False):
        d = tc.decode_bytes(data, python=python)
        assert (d.encoding, d.bom) == ("utf-8", codecs.BOM_UTF8)
        assert d.lines == ("s = 'é'",)
        assert d.encode() == data


def test_decode_pep263_cookie():
    data = "# -*- coding: cp1252 -*-\ns = '€ café'\n".encode("cp1252")
    d = tc.decode_bytes(data, python=True)
    assert d.encoding == "cp1252"
    assert d.lines[1] == "s = '€ café'"
    assert d.encode() == data
    # Without Python detection the same bytes are not UTF-8.
    with pytest.raises(tc.UnbufferableText) as ei:
        tc.decode_bytes(data, python=False)
    assert ei.value.reason == "undecodable"


def test_decode_latin1_cookie_is_canonicalised():
    data = "# coding: latin-1\nx = 'ÿ'\n".encode("latin-1")
    d = tc.decode_bytes(data, python=True)
    assert d.encoding == codecs.lookup("latin-1").name
    assert d.encode() == data


@pytest.mark.parametrize(
    "bom, enc",
    [
        (codecs.BOM_UTF16_LE, "utf-16-le"),
        (codecs.BOM_UTF16_BE, "utf-16-be"),
        (codecs.BOM_UTF32_LE, "utf-32-le"),
        (codecs.BOM_UTF32_BE, "utf-32-be"),
    ],
)
def test_decode_wide_bom_text(bom, enc):
    data = bom + "a: 1\r\nb: ü\n".encode(enc)
    d = tc.decode_bytes(data, python=False)
    assert (d.encoding, d.bom, d.lines) == (enc, bom, ("a: 1", "b: ü"))
    assert d.encode() == data


@pytest.mark.parametrize(
    "data, python, reason",
    [
        (b"\x89PNG\r\n\x1a\n\x00\x00", False, "binary"),
        (b"x = 1\x00\n", True, "binary"),
        (b"caf\xe9\n", False, "undecodable"),
        (b"caf\xe9\n", True, "undecodable"),  # no cookie: UTF-8 by default
        (b"# coding: nonsense-codec\n", True, "undecodable"),
        (codecs.BOM_UTF8 + b"# coding: latin-1\n", True, "undecodable"),  # cookie conflicts with BOM
        ("# coding: cp1252\nx = '\x81'\n".encode("latin-1"), True, "undecodable"),  # 0x81 undefined
    ],
)
def test_decode_unbufferable(data, python, reason):
    with pytest.raises(tc.UnbufferableText) as ei:
        tc.decode_bytes(data, python=python)
    assert ei.value.reason == reason


def test_decode_limits():
    small = BufferLimits(max_file_bytes=10, max_file_lines=2)
    with pytest.raises(tc.UnbufferableText) as ei:
        tc.decode_bytes(b"x" * 11, python=False, limits=small)
    assert ei.value.reason == "too_large"
    with pytest.raises(tc.UnbufferableText) as ei:
        tc.decode_bytes(b"a\nb\nc\n", python=False, limits=small)
    assert ei.value.reason == "too_large"
    assert tc.decode_bytes(b"a\nb\n", python=False, limits=small).lines == ("a", "b")


def test_decode_non_bijective_codec_refused():
    # ISO-2022-JP has several byte spellings for one text; a non-canonical one must be refused.
    canonical = "x = 'テスト'\n".encode("iso2022_jp")
    noncanonical = canonical.replace(b"\x1b(B", b"\x1b(J")  # JIS-Roman instead of ASCII designator
    data = b"# coding: iso2022_jp\n" + noncanonical
    try:
        text = noncanonical.decode("iso2022_jp")
    except UnicodeDecodeError:
        pytest.skip("codec rejects the variant spelling")
    if text.encode("iso2022_jp") == noncanonical:
        pytest.skip("codec happens to be bijective here")
    with pytest.raises(tc.UnbufferableText) as ei:
        tc.decode_bytes(data, python=True)
    assert ei.value.reason == "undecodable"


def test_empty_file():
    d = tc.decode_bytes(b"", python=True)
    assert d.lines == () and d.eol.final_eol is False
    assert d.encode() == b""


def test_encode_text_reports_position():
    assert tc.encode_text("abc", "utf-8", codecs.BOM_UTF8) == codecs.BOM_UTF8 + b"abc"
    with pytest.raises(tc.TextEncodeError) as ei:
        tc.encode_text("ok\r\nx = '€'\n", "latin-1")
    err = ei.value
    assert (err.char, err.line, err.column, err.encoding) == ("€", 2, 6, "latin-1")
    with pytest.raises(tc.TextEncodeError) as ei:
        tc.encode_text("€", "ascii")
    assert (ei.value.line, ei.value.column) == (1, 1)


def test_decoded_file_encode_grown_lines():
    d = tc.decode_bytes(b"a\r\nb", python=False)
    assert d.encode(["a", "x", "b"]) == b"a\r\nx\r\nb"


# --------------------------------------------------------------------------------------------
# String interiors
# --------------------------------------------------------------------------------------------


def _interior(src: str) -> list[int]:
    return sorted(tc.string_interior_lines([c for c, _ in tc.split_lines(src)]))


def test_interior_triple_quoted():
    src = 'x = 1\ns = """abc\n  def\nghi"""\ny = 2\n'
    assert _interior(src) == [2, 3]


def test_interior_single_line_strings_are_not_interior():
    assert _interior('a = "x"\nb = """y"""\n') == []


def test_interior_backslash_continued_string():
    assert _interior('s = "ab\\\ncd"\nz = 1\n') == [1]


def test_interior_fstring_spans_replacement_fields():
    src = 'x = f"""a{\n  y\n}b\n"""\nz = 1\n'
    assert _interior(src) == [1, 2, 3]


def test_interior_nested_fstrings():
    src = 'x = f"""{f"""\ninner\n"""}\nouter\n"""\n'
    assert _interior(src) == [1, 2, 3, 4]


def test_interior_mixed_eols_keep_rows_aligned():
    src = 'a = 1\rs = """x\r\ny\n"""\rz = 2'
    assert _interior(src) == [2, 3]


def test_interior_unterminated_string_is_conservative():
    assert _interior('x = 1\ns = """abc\ndef\n') == [2]


def test_interior_syntax_error_does_not_raise():
    # Must not raise; whatever is reported stays within range.
    assert set(_interior("def f(:\n    pass\n")) <= {0, 1}
    assert set(tc.string_interior_lines(["\x00", "x"])) <= {0, 1}
    assert set(_interior("if x:\n  a = 1\n b = 2\n")) <= {1, 2}  # dedent error


def test_interior_formfeed_and_u2028_inside_string():
    src = '\x0cdef f():\n    s = """a\u2028b\n    c"""\n    return s\n'
    assert _interior(src) == [2]


# --------------------------------------------------------------------------------------------
# Trimming / restoration
# --------------------------------------------------------------------------------------------


def test_trim_prefix_raw_and_trail():
    lines = ["    def m(self):  ", "        return 1\t", "", "  # under-indented", "    "]
    got = tc.trim_lines(lines, "    ")
    assert got == (
        tc.TrimmedLine("def m(self):", False, "  "),
        tc.TrimmedLine("    return 1", False, "\t"),
        tc.TrimmedLine("", True, ""),
        tc.TrimmedLine("  # under-indented", True, ""),
        tc.TrimmedLine("", False, ""),
    )
    assert tc.restore_lines(got, "    ") == lines
    assert [tc.restore_line(x, "    ") for x in got] == lines


def test_trim_interior_lines_forced_raw_with_offset():
    lines = ["    s = '''", "    keep me", "    '''"]
    got = tc.trim_lines(lines, "    ", frozenset({11, 12}), start=10)
    assert [x.raw for x in got] == [False, True, True]
    assert got[1].text == "    keep me"
    assert tc.restore_lines(got, "    ") == lines


def test_trim_keeps_non_ascii_whitespace_as_content():
    got = tc.trim_lines(["x = 1\xa0", "y\u2028"], "")
    assert got[0] == tc.TrimmedLine("x = 1\xa0", False, "")
    assert got[1].trail == ""


def test_trim_tab_and_mixed_prefixes():
    lines = ["\t def f():", "\t \treturn 1", "\t\treturn 2"]
    got = tc.trim_lines(lines, "\t ")
    assert [x.raw for x in got] == [False, False, True]
    assert tc.restore_lines(got, "\t ") == lines
    # Re-prefixing (a move) rewrites only the non-raw lines.
    assert tc.restore_lines(got, "") == ["def f():", "\treturn 1", "\t\treturn 2"]


def test_leading_ws_and_split_trail():
    assert tc.leading_ws("\t  \x0cx = 1") == "\t  \x0c"
    assert tc.leading_ws("x") == ""
    assert tc.split_trail("ab \t\x0c\x0b") == ("ab", " \t\x0c\x0b")


def test_view_text():
    got = tc.trim_lines(["    def f():", "        pass  "], "    ")
    assert tc.view_text(got) == "def f():\n    pass"


# --------------------------------------------------------------------------------------------
# New text from the dedented view
# --------------------------------------------------------------------------------------------


def test_lines_from_view_python():
    text = 'def f():\r\n    s = """\n  raw line  \n"""\n\n    return s  \n'
    got = tc.lines_from_view(text, python=True)
    assert got == (
        tc.TrimmedLine("def f():", False, ""),
        tc.TrimmedLine('    s = """', False, ""),
        tc.TrimmedLine("  raw line", True, "  "),
        tc.TrimmedLine('"""', True, ""),
        tc.TrimmedLine("", True, ""),
        tc.TrimmedLine("    return s", False, "  "),
    )
    # Re-prefixed into a class: code lines indent, string interior and blank lines do not.
    assert tc.restore_lines(got, "    ") == [
        "    def f():",
        '        s = """',
        "  raw line  ",
        '"""',
        "",
        "        return s  ",
    ]


def test_lines_from_view_text_files_have_no_interiors():
    got = tc.lines_from_view('a = """\nb\n', python=False)
    assert [x.raw for x in got] == [False, False]


def test_view_round_trip_for_clean_region():
    region = ["    @dec", "    def m(self):", '        """Doc.', "", '        More."""', "        return 1"]
    contents = ["class C:", *region]
    interior = tc.string_interior_lines(contents)
    stored = tc.trim_lines(region, "    ", interior, start=1)
    again = tc.lines_from_view(tc.view_text(stored), python=True)
    assert tc.restore_lines(again, "    ") == region

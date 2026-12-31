"""Typed PaperClip literature tools over the official MCP transport."""

from __future__ import annotations

from scigent.tools.paperclip_transport import execute_paperclip
from scigent.tools.wrap import wrap_tool


@wrap_tool()
def paperclip_search(
    query: str,
    sources: str = "pmc,biorxiv,medrxiv,arxiv",
    limit: int = 20,
    exact: bool = False,
    since: str = "",
    author: str = "",
    journal: str = "",
    year: str = "",
) -> dict:
    """Search PaperClip's literature index."""
    argv = (["-e"] if exact else []) + [query, "-n", str(limit), "-s", sources]
    for flag, value in (
        ("--since", since),
        ("--author", author),
        ("--journal", journal),
        ("--year", year),
    ):
        if value:
            argv.extend((flag, value))
    return execute_paperclip("search", argv)


@wrap_tool()
def paperclip_lookup(
    field: str,
    value: str,
    limit: int = 20,
) -> dict:
    """Look up papers by an indexed metadata field."""
    return execute_paperclip("lookup", [field, value, "-n", str(limit)])


@wrap_tool()
def paperclip_grep(
    pattern: str,
    path: str,
    ignore_case: bool = False,
    extended: bool = True,
) -> dict:
    """Search for a pattern within a canonical PaperClip paper path.

    Patterns are extended regex (ERE) by default — alternation, ``+``, ``?``, ``()`` and ``{}`` work
    as written. Set ``extended=False`` to opt into basic regex (BRE) instead (SOFT-3371)."""
    argv: list[str] = []
    if ignore_case:
        argv.append("-i")
    if extended:
        argv.append("-E")
    argv.extend((pattern, path))
    return execute_paperclip("grep", argv)


@wrap_tool()
def paperclip_scan(path: str, patterns: list[str]) -> dict:
    """Extract contextual matches for narrow patterns from a canonical paper path."""
    return execute_paperclip("scan", [path, *patterns])


@wrap_tool()
def paperclip_ls(path: str) -> dict:
    """List a canonical PaperClip paper directory, including section files."""
    # Names are returned raw. A section title carrying a literal '/' (e.g. "CDK4/6 Inhibition...") is the
    # one that cannot be read as a section file — PaperClip's vsh splits every path on '/' and can't
    # serve it (SOFT-3382). _validate_path detects that over-depth path and refuses it with guidance to
    # read /papers/<id>/content.lines instead, so no '/'-escaping is needed here (SOFT-3370).
    return execute_paperclip("ls", [path])


@wrap_tool()
def paperclip_read(
    path: str,
    lines: int = 0,
) -> dict:
    """Return a preview or an explicitly sized read for a canonical paper path."""
    if isinstance(lines, bool) or not isinstance(lines, int) or not 0 <= lines <= 100000:
        raise ValueError("lines must be an integer between 0 and 100000")
    if lines == 0:
        return execute_paperclip("cat", [path])
    return execute_paperclip("head", ["-n", str(lines), path])


@wrap_tool()
def paperclip_map(
    question: str,
    from_results: str,
) -> dict:
    """Screen every paper in a result set with one per-paper question."""
    return execute_paperclip("map", ["--from", from_results, question])


@wrap_tool()
def paperclip_reduce(
    question: str,
    from_map: str,
    strategy: str = "",
) -> dict:
    """Synthesize the per-paper answers in a PaperClip map result."""
    argv = ["--from", from_map]
    if strategy:
        argv.extend(("--strategy", strategy))
    argv.append(question)
    return execute_paperclip("reduce", argv)


@wrap_tool()
def paperclip_results(
    result_id: str,
) -> dict:
    """Retrieve a saved search result or the complete answers from a map result."""
    return execute_paperclip("results", [result_id])


@wrap_tool()
def paperclip_sql(
    query: str,
    source: str = "",
) -> dict:
    """Run a read-only SELECT/WITH query against PaperClip."""
    normalized_query = query.rstrip()
    if normalized_query.endswith(";"):
        normalized_query = normalized_query[:-1].rstrip()
    argv = [normalized_query]
    if source:
        argv.extend(("--source", source))
    return execute_paperclip("sql", argv)


@wrap_tool()
def paperclip_ask_image(
    path: str,
    question: str = "",
    fn: str = "",
) -> dict:
    """Ask PaperClip to inspect a figure at a canonical paper path."""
    argv = [path]
    if fn:
        argv.extend(("--fn", fn))
    if question:
        argv.append(question)
    return execute_paperclip("ask-image", argv)

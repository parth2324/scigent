"""The non-text reads of ``contract_read``: images and PDF pages through ``view_as_image``, notebooks as cells."""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
from typing import Any, Literal

from scigent.workspace.buffer.segment_text import NOTEBOOK_SUFFIXES

__all__ = ["MediaKind", "kind_of", "notebook_lines", "read_image", "read_notebook", "read_pdf"]

MediaKind = Literal["image", "pdf", "notebook"]

NOTEBOOK_OUTPUT_CHARS = 4000
NOTEBOOK_MAX_IMAGES = 5
_NOTEBOOK_IMAGE_TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp")
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def kind_of(path: str) -> MediaKind | None:
    """Which non-text reader serves ``path`` (by suffix), or ``None`` for the text path."""
    from scigent.tools.documents.view_page import _IMAGE_EXTENSIONS

    suffix = os.path.splitext(path)[1].lower()
    if suffix in _IMAGE_EXTENSIONS:
        return "image"
    if suffix == ".pdf":
        return "pdf"
    if suffix in NOTEBOOK_SUFFIXES:
        return "notebook"
    return None


def _text(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def _rendered(header: str, got: Any) -> dict[str, Any] | str:
    """``view_as_image``'s result with ``header`` in front, or its error text as a string starting ``error:``."""
    if isinstance(got, dict) and got.get("ok") is True and isinstance(got.get("images"), list):
        return {"ok": True, "images": [_text(header), *got["images"]]}
    if isinstance(got, str):
        return f"{header}\n{got}"
    return f"error: {got.get('error') if isinstance(got, dict) else got}"


def read_image(path: str, shown: str) -> dict[str, Any] | str:
    """An image file as an image block (downscaled to the model's ceiling)."""
    from scigent.tools.documents.view_page import view_as_image

    return _rendered(f"# {shown} (image)", view_as_image(path=path))


def read_pdf(path: str, shown: str, pages: str | None) -> dict[str, Any] | str:
    """PDF pages as images: ``pages`` (``"3"``, ``"2-4"``) or the first pages, at most five per call."""
    from scigent.tools.documents.view_page import _MAX_PAGES_PER_CALL, _pdf_page_count, view_as_image

    count = _pdf_page_count(path)
    if isinstance(count, str):
        return f"error: {count}"
    wanted = str(pages).strip() if pages not in (None, "") else f"1-{min(count, _MAX_PAGES_PER_CALL)}"
    if "-" not in wanted:
        wanted = f"{wanted}-{wanted}"
    try:
        last = int(wanted.rsplit("-", 1)[1])
    except ValueError:
        last = 0
    more = (
        f"; more: pages='{last + 1}-{min(count, last + _MAX_PAGES_PER_CALL)}'" if 0 < last < count else ""
    )
    header = f"# {shown} (PDF, pages {wanted} of {count}{more}; for the text use process_document)"
    return _rendered(header, view_as_image(path=path, pages=wanted))


def _source(value: Any) -> str:
    return "".join(value) if isinstance(value, list) else str(value or "")


def _cap(text: str) -> str:
    text = _ANSI.sub("", text).rstrip("\n")
    return text if len(text) <= NOTEBOOK_OUTPUT_CHARS else text[:NOTEBOOK_OUTPUT_CHARS] + " [output truncated]"


def _output_lines(out: dict[str, Any], images: list[tuple[int, str, str]], at: int) -> list[str]:
    """One output's text lines; an image output is a placeholder line and an entry in ``images``."""
    kind = out.get("output_type")
    if kind == "stream":
        return _cap(_source(out.get("text"))).split("\n")
    if kind == "error":
        trace = "\n".join(out.get("traceback") or ()) or f"{out.get('ename')}: {out.get('evalue')}"
        return _cap(trace).split("\n")
    data = out.get("data") or {}
    for mime in _NOTEBOOK_IMAGE_TYPES:
        if isinstance(data.get(mime), str):
            images.append((at, mime, data[mime]))
            return [f"[{mime} output #{len(images)}]"]
    if "text/plain" in data:
        return _cap(_source(data["text/plain"])).split("\n")
    return [f"[{', '.join(sorted(data)) or 'empty'} output]"]


def notebook_lines(raw: str) -> tuple[list[str], list[tuple[int, str, str]]] | None:
    """A notebook rendered as text lines plus its image outputs ``(line, mime, base64)``; ``None`` if not JSON."""
    try:
        nb = json.loads(raw)
    except ValueError:
        return None
    cells = nb.get("cells") if isinstance(nb, dict) else None
    if not isinstance(cells, list):
        return None
    lines: list[str] = []
    images: list[tuple[int, str, str]] = []
    for n, cell in enumerate(cells, 1):
        if not isinstance(cell, dict):
            continue
        kind = cell.get("cell_type", "cell")
        count = cell.get("execution_count")
        lines.append(f"## cell {n} [{kind}]" + (f" (execution {count})" if count is not None else ""))
        lines += _source(cell.get("source")).split("\n")
        for out in cell.get("outputs") or ():
            if isinstance(out, dict):
                lines.append("### output")
                lines += _output_lines(out, images, len(lines) + 1)
    return lines, images


def read_notebook(
    shown: str, first: int, last: int, total: int, rows: list[str], images: list[tuple[int, str, str]]
) -> dict[str, Any] | str:
    """The rendered rows of lines ``first..last``, with the image outputs of those lines as image blocks."""
    from scigent.tools.documents.view_page import _image_block

    blocks: list[dict[str, Any]] = []
    for line, mime, data in images:
        if first <= line <= last and len(blocks) < NOTEBOOK_MAX_IMAGES:
            try:
                blocks.append(_image_block(base64.b64decode(data), mime))
            except (binascii.Error, ValueError):
                continue
    tail = [f"# ... more: continue with offset={last + 1}"] if last < total else []
    text = "\n".join([f"# {shown} (notebook, lines {first}-{last} of {total})", *rows, *tail])
    return {"ok": True, "images": [_text(text), *blocks]} if blocks else text

"""Link safety for agent-authored markdown (the Qt twin of the web's ``lib/safeHref.ts`` policy).

Every href in rendered markdown is untrusted. :func:`resolve_link` is the one place that decides what
a click may do: open an external ``http(s)``/``mailto`` URL, open a workspace file (relative path that
stays inside the workspace), or jump to an in-document anchor. Everything else (``javascript:``,
``data:``, ``file:`` outside the workspace, control characters, UNC/absolute paths) is refused.
"""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass
from typing import Literal

from PySide6.QtCore import QUrl

__all__ = ["LinkTarget", "resolve_link", "is_safe_href", "EXTERNAL_SCHEMES"]

EXTERNAL_SCHEMES = frozenset({"http", "https", "mailto"})
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_SCHEME = re.compile(r"^([A-Za-z][A-Za-z0-9+.\-]*):")


@dataclass(frozen=True)
class LinkTarget:
    kind: Literal["external", "workspace", "anchor"]
    url: QUrl
    #: workspace-relative POSIX path (``kind == "workspace"``), or the fragment (``"anchor"``)
    path: str = ""


def _workspace_relative(path: str) -> str | None:
    path = path.replace("\\", "/")
    if path.startswith("/") or path.startswith("//"):
        return None
    norm = posixpath.normpath(path)
    if norm in (".", "") or norm == ".." or norm.startswith("../"):
        return None
    return norm


def resolve_link(href: str | QUrl | None, base_url: QUrl | None = None) -> LinkTarget | None:
    """Classify a clicked/rendered href; ``None`` means "do not follow"."""
    if href is None:
        return None
    raw = href.toString() if isinstance(href, QUrl) else str(href)
    raw = raw.strip()
    if not raw or _CONTROL.search(raw):
        return None
    if raw.startswith("#"):
        return LinkTarget("anchor", QUrl(raw), raw[1:])
    m = _SCHEME.match(raw)
    if m and len(m.group(1)) > 1:  # one-letter "scheme" = Windows drive path → treated as a path below
        scheme = m.group(1).lower()
        if scheme in EXTERNAL_SCHEMES:
            url = QUrl(raw, QUrl.ParsingMode.StrictMode)
            if not url.isValid() or (scheme != "mailto" and not url.host()):
                return None
            return LinkTarget("external", url)
        if scheme == "file" and base_url is not None and base_url.isLocalFile():
            local = QUrl(raw).toLocalFile().replace("\\", "/")
            root = base_url.toLocalFile().replace("\\", "/").rstrip("/") + "/"
            if local.lower().startswith(root.lower()):
                rel = _workspace_relative(local[len(root) :])
                if rel:
                    return LinkTarget("workspace", QUrl.fromLocalFile(root + rel), rel)
        return None
    if m:  # drive-letter absolute path
        return None
    path, _, fragment = raw.partition("#")
    path = path.partition("?")[0]
    rel = _workspace_relative(QUrl.fromPercentEncoding(path.encode()))
    if rel is None:
        return None
    url = base_url.resolved(QUrl(rel)) if base_url is not None else QUrl(rel)
    if fragment:
        url.setFragment(fragment)
    return LinkTarget("workspace", url, rel)


def is_safe_href(href: str, base_url: QUrl | None = None) -> bool:
    return resolve_link(href, base_url) is not None

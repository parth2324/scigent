"""Per-source manifests — what ``library/`` stores instead of whole-document markdown.

``library/<proj>/<key>/manifest.json`` holds what we KNOW about one source file, not its
contents. A manifest is hundreds of bytes where the markdown it replaces can be megabytes (a
lossless XLSX render measured 3.2x the source file), so durable growth becomes a function of file
COUNT rather than document SIZE — which is what makes a durable store affordable at all, given
``library/`` has no eviction.

Two layers, mirroring the ``renders/`` subtree that already works this way:

* **structure** — written automatically by ``discover_document``. Sections, tokens, needs_vision.
  Mechanical, always consistent with the file, and nothing a model could improve.
* **summary** — written by the ``write_manifest`` tool. What the file IS and why it matters.
  The part ``Glob`` plus structure genuinely cannot supply.

This is the same split as ``view_as_image`` (auto-caches the render) and ``annotate_render``
(the model attaches its reading). A file with structure but no summary is still useful; the
directory view degrades to "discovered, not yet summarized" rather than to nothing.

SECURITY: no caller supplies a write path. Every path is recomputed from the SOURCE path via
``library_key``, exactly as ``annotate_render`` recomputes its render dir. A model-influenced
write target is how the media-overwrite vector got in; it is not repeated here.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from scigent.bio_tools.documents._common import _atomic_write_text, library_dir, library_key

MANIFEST_NAME = "manifest.json"

#: Per-file states the directory view reports.
UNEXPLORED = "unexplored"
STRUCTURE_ONLY = "structure_only"
SUMMARIZED = "summarized"


def manifest_path(path: str, project_id: int, project_name: str) -> Path:
    """Resolve the manifest file for *path*. Content-addressed; never caller-supplied."""
    return library_dir(project_id, project_name) / library_key(path) / MANIFEST_NAME


def read_manifest(path: str, project_id: int, project_name: str) -> dict[str, Any] | None:
    """Return the stored manifest for *path*, or ``None`` when absent/unreadable.

    Never raises: a corrupt or partially-written manifest is a MISS, so the caller re-discovers
    rather than propagating bad state — the same degrade-to-miss rule ``_cache_lookup`` uses for a
    doc dir without its ``.complete`` sentinel.
    """
    try:
        raw = manifest_path(path, project_id, project_name).read_text(encoding="utf-8")
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001 — absent, corrupt, or unreadable all mean "no manifest"
        return None


def write_layer(path: str, project_id: int, project_name: str, **layer: Any) -> bool:
    """Merge *layer* into the manifest for *path* and write it atomically.

    Read-modify-write so the two layers never clobber each other: ``discover_document`` refreshing
    structure must not erase a summary, and a summary must not erase structure. Returns True on a
    successful write. Never raises — persistence is best-effort and must never break a tool call.
    """
    try:
        current = read_manifest(path, project_id, project_name) or {}
        current.update(layer)
        current["path"] = path
        dest = manifest_path(path, project_id, project_name)
        dest.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(dest, json.dumps(current, ensure_ascii=False))
        return True
    except Exception:  # noqa: BLE001 — best-effort
        return False


#: Bound on a whole-project manifest scan. Manifests are hundreds of bytes, so this is generous;
#: it exists so a pathological project cannot make a directory listing unbounded.
MAX_SCAN = 5000


def manifests_by_source(project_id: int, project_name: str) -> dict[str, dict[str, Any]]:
    """Map ``source path -> manifest`` for every manifest stored in this project.

    Inverted on purpose. The obvious way to answer "does this file have a manifest?" is to compute
    ``library_key(path)`` per file — but that hashes the WHOLE file, so asking it of every entry in
    a directory would make listing cost O(files x filesize) and turn one big binary into a slow
    index. Manifests are tiny and already carry their own ``path``, so scanning them costs
    O(manifests) with no source reads at all, and answers for every file at once.

    Keys are RESOLVED absolute paths. Callers reach a file by many spellings (relative, via a
    symlink, with a trailing slash on its parent), and a manifest written through one spelling must
    still be found through another — otherwise the record silently orphans, which is the exact bug
    this function was added to fix.

    Never raises; unreadable or malformed manifests are skipped.
    """
    out: dict[str, dict[str, Any]] = {}
    try:
        root = library_dir(project_id, project_name)
        if not root.is_dir():
            return out
        for i, doc_dir in enumerate(sorted(root.iterdir())):
            if i >= MAX_SCAN:
                break
            try:
                data = json.loads((doc_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001,PERF203 — absent/corrupt manifest is simply not indexed
                continue
            src = data.get("path") if isinstance(data, dict) else None
            if isinstance(src, str) and src:
                try:
                    out[str(Path(src).resolve())] = data
                except OSError:
                    out[src] = data
    except Exception:  # noqa: BLE001
        return out
    return out


def manifest_state(manifest: dict[str, Any] | None) -> str:
    """Classify a manifest into the three states the directory view reports."""
    if not manifest:
        return UNEXPLORED
    if manifest.get("summary"):
        return SUMMARIZED
    return STRUCTURE_ONLY

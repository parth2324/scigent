"""``write_manifest`` — the MEANING layer of a per-source manifest (the model's half).

``_manifest.py`` owns the two-layer store. ``discover_document`` writes the **structure** layer
mechanically; this tool writes the **summary** layer: what the file IS and why it matters, which is
the only part a model can supply and the only part ``Glob`` plus an outline cannot.

Exactly the ``view_as_image`` / ``annotate_render`` split, and deliberately the same SHAPE as
``annotate_render``:

* the write target is **recomputed from the SOURCE path** — there is no LLM-supplied write path, so
  the tool is inherently scoped to ``library/<proj>/<key>/``. ``library_key`` folds the path down to
  ``<stem>-<sha8>``, and ``Path.stem`` never contains a separator while the ``-<sha8>`` suffix makes
  the component unequal to ``.`` or ``..``, so no ``path`` value yields a traversal. The recomputed
  destination is re-verified against ``library_dir`` below anyway — a model-influenced write
  filename is how the media-overwrite vector got in, and one containment assert is cheaper than
  discovering that ``library_key`` changed shape.
* every argument is validated defensively and the tool NEVER raises; it returns the bio_tools
  ``{"ok": True, "message": ...}`` / ``_err(...)`` envelope.
* ``project_id`` / ``project_name`` are kernel-injected (``inject_project_context: true``) and hidden
  from the model by the curated ``input_schema`` override at the bottom of this module.
"""

from __future__ import annotations

import pathlib
from typing import Any

from scigent.bio_tools.documents import _manifest
from scigent.bio_tools.documents._common import library_dir
from scigent.bio_tools.wrap import bio_tool


def _err(msg: str) -> dict[str, Any]:
    """Local ``{ok: false}`` failure envelope (module convention, cf. view_page/memory)."""
    return {"ok": False, "error": msg}


#: Ceiling on a stored summary. ``library/`` has NO eviction, and the whole reason the manifest
#: replaced whole-document markdown is that durable growth becomes a function of file COUNT rather
#: than document SIZE. An unbounded summary field re-opens exactly the growth the manifest closed
#: (and a model that pastes a converted document in here would do it silently), so an oversized
#: summary is refused rather than truncated: refusing costs one round-trip and keeps the model's
#: own words; truncating would durably persist a sentence cut mid-clause.
_MAX_SUMMARY_CHARS = 1200


@bio_tool()
def write_manifest(
    path: str | None = None,
    summary: str | None = None,
    project_id: int | None = None,
    project_name: str | None = None,
) -> dict[str, Any]:
    """Store the summary layer of the manifest for one source file.

    The manifest location is recomputed from (path, project_id, project_name) via
    ``_manifest.write_layer`` — no LLM-supplied write path, inherently scoped to
    ``library/<proj>/<key>/manifest.json``.  ``write_layer`` read-modify-writes, so storing a
    summary MERGES with (never clobbers) the structure layer ``discover_document`` left there.
    Never raises; returns the bio_tools ``{ok}`` envelope.
    """
    if not isinstance(path, str) or not path.strip():
        return _err("'path' is required (absolute path of the source file you summarized).")

    if not isinstance(summary, str) or not summary.strip():
        return _err("'summary' is required (what the file is and why it matters).")

    summary = summary.strip()
    if len(summary) > _MAX_SUMMARY_CHARS:
        return _err(
            f"'summary' is {len(summary)} chars; keep it under {_MAX_SUMMARY_CHARS}. "
            "The manifest is an index entry, not the document — state genre, subject, and "
            "what it can answer, and leave the contents in the source file."
        )

    if not isinstance(project_id, int) or not isinstance(project_name, str) or not project_name:
        return _err("'project_id' (int) and 'project_name' (str) are required.")

    source = pathlib.Path(path).expanduser()
    if not source.is_absolute():
        source = pathlib.Path.cwd() / source
    # A manifest keyed off a path that does not exist is worse than no manifest: library_key falls
    # back to hashing the PATH STRING for a missing file, so a hallucinated or mistyped path would
    # mint a permanent, unreachable index entry claiming to describe a real document.
    if not source.is_file():
        return _err(f"no such file: {source} — pass the same absolute path you discovered/read.")

    source_str = str(source)

    try:
        dest = _manifest.manifest_path(source_str, project_id, project_name)
        root = library_dir(project_id, project_name).resolve()
        if not dest.resolve().parent.is_relative_to(root):
            return _err("refusing to write outside the project library.")
    except Exception as exc:  # noqa: BLE001 — never raise out of a tool
        return _err(f"could not resolve manifest path: {exc}")

    if not _manifest.write_layer(source_str, project_id, project_name, summary=summary):
        return _err(f"failed to persist the manifest for {source.name}.")

    return {"ok": True, "message": f"Manifest summary stored for {source.name} ({len(summary)} chars)."}


# Curated schema override: hides the kernel-injected project_id/project_name from the model and
# gives each model-facing argument a real description (the @bio_tool-derived schema has empty ones).
#
# TWO fields, deliberately — no `kind`/`relevance` tag. The structure layer already carries format,
# size, and section labels mechanically, so a free-text kind would duplicate the summary's first
# clause into a second, independently-wrong place; and relevance to the CURRENT question is not a
# durable property of the file, while everything in this manifest outlives the session that wrote
# it. One prose field is the minimum that makes a directory index useful, and it matches the
# annotate_render precedent (one description, no taxonomy).
_WRITE_MANIFEST_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "path": {
            "type": "string",
            "description": "Absolute path of the source file — the same one you passed to discover_document.",
        },
        "summary": {
            "type": "string",
            "description": (
                "One to three sentences naming the document's genre and provenance, its subject "
                "matter, and the questions it can answer. Concrete nouns over adjectives. "
                f"Hard ceiling {_MAX_SUMMARY_CHARS} characters."
            ),
        },
    },
    # project_id (int) and project_name (str) are kernel-injected (inject_project_context: true).
    "required": ["path", "summary"],
}

write_manifest.input_schema = _WRITE_MANIFEST_SCHEMA  # type: ignore[attr-defined]

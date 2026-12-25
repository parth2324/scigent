"""Docling model-weight priming (D2/SOFT-2131 core; startup hook SOFT-2139).

The born-digital PDF path runs two neural models (layout + TableFormer) whose weights (~385 MB) are
NOT committed. This module owns:

* :func:`prime_models` — download the two PINNED weight repos into a local ``artifacts_path`` so a
  deployment/CI has no first-run network fetch. (``scripts/prime_docling_models.py`` is a thin CLI
  over this.)
* :func:`ensure_docling_weights` — a startup hook: HOT no-op when the weights are already present,
  else a background download so ``scigent`` startup is never blocked.

Layout revision is pinned to a COMMIT here because the vendored heron spec defaults to the moving
``main`` branch; TableFormer's tag is already hard-coded in the vendored ``TableStructureModel``.
"""

from __future__ import annotations

import logging
import os
import threading
from pathlib import Path

LAYOUT_REPO_ID = "docling-project/docling-layout-heron"
LAYOUT_REVISION = "8f39ad3c0b4c58e9c2d2c84a38465abf757272d8"
TABLEFORMER_REPO_ID = "docling-project/docling-models"
TABLEFORMER_REVISION = "v2.3.0"


def _default_output_dir() -> Path:
    # Mirrors scigent.config._default_scigent_home() so a worktree-scoped SCIGENT_HOME (e.g. per
    # SOFT-2139 multi-worktree dev) primes weights under its own home instead of always
    # falling back to the real ~/.scigent_v2 — the bug this function replaces.
    return Path(os.environ.get("SCIGENT_HOME", Path.home() / ".scigent_v2")) / "docling_models"


_log = logging.getLogger("docling_priming")

# One-shot guard so repeated startups (chat then web in one process, tests) prime at most once.
_ensure_started = threading.Event()


def prime_models(output_dir: Path, *, force: bool = False, progress: bool = False) -> Path:
    """Download the pinned layout + TableFormer weights into *output_dir*.

    Uses the vendored model-class downloaders directly so the on-disk layout (the ``--``-named repo
    folders) is byte-identical to what ``scigent.external.docling.utils.model_downloader.download_models``
    produces — but with the layout revision pinned to :data:`LAYOUT_REVISION` (a commit) instead of
    the vendored default's moving ``main``.
    """
    # Imported lazily so importing this module (and ``--help``) works without the [document] extra.
    from scigent.external.docling.datamodel.layout_model_specs import LayoutModelConfig
    from scigent.external.docling.models.stages.layout.layout_model import LayoutModel
    from scigent.external.docling.models.stages.table_structure.table_structure_model import (
        TableStructureModel,
    )

    output_dir.mkdir(parents=True, exist_ok=True)

    layout_spec = LayoutModelConfig(
        name="docling_layout_heron",
        repo_id=LAYOUT_REPO_ID,
        revision=LAYOUT_REVISION,
        model_path="",
    )

    _log.info("Downloading layout model %s@%s …", LAYOUT_REPO_ID, LAYOUT_REVISION)
    LayoutModel.download_models(
        local_dir=output_dir / layout_spec.model_repo_folder,
        force=force,
        progress=progress,
        layout_model_config=layout_spec,
    )

    _log.info("Downloading TableFormer model %s@%s …", TABLEFORMER_REPO_ID, TABLEFORMER_REVISION)
    TableStructureModel.download_models(
        local_dir=output_dir / TableStructureModel._model_repo_folder,  # noqa: SLF001 — vendored layout constant
        force=force,
        progress=progress,
    )

    return output_dir


def _weights_present(output_dir: Path) -> bool:
    """True iff both pinned weight repos are already present + valid under *output_dir*.

    Uses the SAME manifest verifier the converter uses at build time, so a "present" answer here
    means a subsequent offline conversion will not re-fetch. No network. Returns False (→ prime) if
    docling isn't importable is NOT the caller's concern — that is handled in ``ensure_docling_weights``.
    """
    from scigent.external.docling.models.utils import hf_model_download
    from scigent.external.docling.models.utils.hf_model_download import _verify_manifest

    # The verifier logs "Model integrity check FAILED" at ERROR when a repo is absent — expected here
    # (a not-yet-primed dir is normal, not an error), so mute it just for this presence probe.
    _verifier_log = hf_model_download._log  # noqa: SLF001 — vendored module logger
    _prev_level = _verifier_log.level
    _verifier_log.setLevel(logging.CRITICAL)
    try:
        for repo in (LAYOUT_REPO_ID, TABLEFORMER_REPO_ID):
            try:
                _verify_manifest(output_dir / repo.replace("/", "--"), repo)
            except Exception:  # noqa: BLE001 — any verify failure ⇒ not usable ⇒ needs priming
                return False
        return True
    finally:
        _verifier_log.setLevel(_prev_level)


def ensure_docling_weights() -> None:
    """Startup hook: make the PDF path's model weights available offline.

    * **Hot path (weights present):** point ``DOCLING_ARTIFACTS_PATH`` at them and return — a cheap
      manifest check, NO network.
    * **Cold path (absent):** download in a background daemon thread so ``scigent`` startup is never
      blocked; ``DOCLING_ARTIFACTS_PATH`` is set once it completes. A PDF converted before it
      finishes simply falls back to docling's own on-demand fetch (online) or an ``⟨error⟩`` marker
      (offline) — never a crash.

    No-op if the document/docling stack isn't installed, if ``SCIGENT_SKIP_DOCLING_PRIME`` is set, or if
    already invoked in this process. Never raises — priming must never break startup.
    """
    if os.environ.get("SCIGENT_SKIP_DOCLING_PRIME"):
        return
    if _ensure_started.is_set():
        return
    _ensure_started.set()

    output_dir = Path(os.environ.get("DOCLING_ARTIFACTS_PATH") or _default_output_dir()).expanduser()
    try:
        present = _weights_present(output_dir)
    except Exception:  # noqa: BLE001 — docling not installed / import failure ⇒ nothing to prime
        return

    if present:
        # Hot path: use the primed dir offline (setdefault so an explicit env override wins).
        os.environ.setdefault("DOCLING_ARTIFACTS_PATH", str(output_dir))
        return

    def _download() -> None:
        try:
            prime_models(output_dir)
            os.environ["DOCLING_ARTIFACTS_PATH"] = str(output_dir)
            _log.info("docling weights primed at %s", output_dir)
        except Exception:  # noqa: BLE001 — offline / no-deps degrades gracefully
            _log.warning(
                "docling weight prime failed; PDF conversion will fetch on demand or error offline",
                exc_info=True,
            )

    threading.Thread(target=_download, name="docling-prime", daemon=True).start()

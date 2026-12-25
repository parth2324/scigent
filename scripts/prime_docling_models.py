#!/usr/bin/env python3
"""Offline-prime the vendored PDF-only Docling model weights (D2, SOFT-2131).

Downloads the two PINNED model weights the born-digital PDF path needs into a
local ``artifacts_path`` so deployment/CI has NO first-run network fetch:

  * Layout detection — ``docling-project/docling-layout-heron`` (Apache-2.0),
    pinned to commit ``8f39ad3c…`` (the vendored default is the moving ``main``
    branch; we pin a commit here for reproducibility).
  * Table structure (TableFormer) — ``docling-project/docling-models``
    (CDLA-Permissive-2.0 + Apache-2.0), pinned to tag ``v2.3.0`` (the revision
    the vendored ``TableStructureModel.download_models`` already hard-codes).

Weights are ~385 MB and are NOT committed — see ``scigent/external/docling/MODEL_LICENSES.md``.

Layout on disk (the ``--``-named folders Docling resolves from ``artifacts_path``):

    <output-dir>/
      docling-project--docling-layout-heron/
      docling-project--docling-models/

Usage:
    python scripts/prime_docling_models.py [--output-dir DIR] [--force] [--progress]

``--output-dir`` defaults to ``$DOCLING_ARTIFACTS_PATH`` then
``~/.scigent_v2/docling_models``. After priming, export ``DOCLING_ARTIFACTS_PATH``
to the printed path so ``scigent/bio_tools/documents/_pdf.py`` runs fully offline
(it sets ``HF_HUB_OFFLINE=1`` when that env var is present).
"""

from __future__ import annotations

import argparse
import logging
import os
from pathlib import Path

# The priming logic lives in the package (scigent/bio_tools/documents/priming.py) so it is importable
# by the startup hook (ensure_docling_weights); this script is a thin CLI over it.
from scigent.bio_tools.documents.priming import _default_output_dir, prime_models


def main() -> int:
    default_output_dir = _default_output_dir()
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--output-dir",
        default=os.environ.get("DOCLING_ARTIFACTS_PATH") or str(default_output_dir),
        help=f"Where to write the primed weights (default: $DOCLING_ARTIFACTS_PATH or {default_output_dir}).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-download even if the weights are already present.",
    )
    parser.add_argument(
        "--progress",
        action="store_true",
        help="Show HuggingFace download progress bars.",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(message)s")

    output_dir = Path(args.output_dir).expanduser()
    result = prime_models(output_dir, force=args.force, progress=args.progress)

    print(f"[prime_docling_models] weights primed at: {result}")
    print(f"[prime_docling_models] export DOCLING_ARTIFACTS_PATH={result} to run offline.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

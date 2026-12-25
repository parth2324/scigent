# Vendored Docling — code & model-weight licenses

SCIGENT vendors a PDF-only subset of [Docling](https://github.com/docling-project/docling)
(v2.111.0, upstream commit `0c876efc`, `pypdfium2` backend) under
`scigent/external/docling/`. This file records the licenses of the vendored code
**and** of the model weights the born-digital PDF path pulls at runtime.

The weights are **not committed to this repo** — they are fetched on demand by
Docling, or primed offline with
[`scripts/prime_docling_models.py`](../../../scripts/prime_docling_models.py)
into `$DOCLING_ARTIFACTS_PATH`. This file is the third-party manifest for them.

## Vendored code

| Component | License | Reference |
| --- | --- | --- |
| Docling (vendored code under `scigent/external/docling/`) | MIT | [`scigent/external/docling/LICENSE`](./LICENSE) — Copyright (c) 2024 International Business Machines |

## Model weights (fetched at runtime / primed offline)

| Weights | HF repo | Pin | License |
| --- | --- | --- | --- |
| Layout detection (RT-DETR "heron") | `docling-project/docling-layout-heron` | commit `8f39ad3c0b4c58e9c2d2c84a38465abf757272d8` | Apache-2.0 |
| Table structure (TableFormer) | `docling-project/docling-models` | tag `v2.3.0` | CDLA-Permissive-2.0 + Apache-2.0 |

The layout weights are pinned to a commit in `scripts/prime_docling_models.py`
(the vendored heron spec defaults to the moving `main` branch); the TableFormer
tag `v2.3.0` is the revision the vendored `TableStructureModel.download_models`
hard-codes.

## PDF backend

| Component | License | Notes |
| --- | --- | --- |
| `pypdfium2` (Python bindings) | Apache-2.0 / BSD-3-Clause | Dual-licensed; the bundled PDFium binary is BSD-3-Clause / Apache-2.0. |

## Excluded

The OCR/VLM/ASR paths (easyocr, tesseract, pymupdf, `docling-parse`, picture
classifier, code/formula models) are **not** vendored and their weights are
never fetched — only the layout + TableFormer weights above are on the
born-digital PDF path.

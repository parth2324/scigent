# Vendored Docling (PDF-only subset)

- **Upstream:** https://github.com/docling-project/docling
- **Tag:** `v2.111.0`
- **Commit:** `0c876efc2b3bd7c96de7a9324ebdc953f6202bb1`
- **License:** MIT (see `LICENSE` in this directory)
- **Vendored at:** `scigent/external/docling/`

## What this is

A trimmed-down, PDF-only vendoring of Docling that keeps **only the
born-digital-PDF → Markdown** conversion path. All self-imports were rewritten
from `docling.<...>` to `scigent.external.docling.<...>` (964 import statements
across the tree). `docling-core` is **NOT** vendored — it stays a pip
dependency, and `from docling_core...` imports are left untouched.

## Backend

- PDF backend = **`PyPdfiumDocumentBackend`** (pypdfium2). The docling-parse
  backends were removed and PyPdfium is the default backend in
  `PdfFormatOption`.
- **OCR is disabled by design** (the caller sets `do_ocr=False`); all OCR
  engine modules were removed. The pipeline's OCR stage is retained for wiring
  compatibility but is a no-op passthrough.

## Removed (relative to upstream)

- **Top-level:** `cli/`, `service_client/`, `experimental/`, `chunking/`,
  `document_extractor.py`, `datamodel/service/`.
- **Extraction:** `datamodel/extraction*.py`, `models/extraction/`,
  `pipeline/base_extraction_pipeline.py`, `pipeline/extraction_vlm_pipeline.py`.
- **VLM / ASR:** `pipeline/{asr_pipeline,asr_transcriber,vlm_pipeline}.py`,
  `models/vlm_pipeline_models/`, `models/stages/{code_formula,chart_extraction,
  picture_classifier,picture_description,vlm_convert}/`,
  `models/inference_engines/{vlm,image_classification}/`,
  `models/picture_description_base_model.py`, and all VLM/ASR datamodel option
  modules (`vlm_model_specs`, `vlm_engine_options`, `vlm_prompts`,
  `asr_model_specs`, `pipeline_options_vlm_model`, `pipeline_options_asr_model`,
  `picture_classification_options`, `chart_extraction_options`,
  `image_classification_engine_options`). VLM helper utils
  (`hf_stopping_criteria`, `generation_utils`) removed.
- **OCR:** `models/stages/ocr/`, `models/base_ocr_model.py`,
  `models/factories/ocr_factory.py`, `utils/ocr_utils.py`.
- **KServe:** `datamodel/{kserve_transport_utils,kserve_v2_options}.py`,
  `models/inference_engines/common/kserve_v2_*`, and the
  `api_kserve_v2_engine.py` object-detection engine.
- **Other-format backends:** every backend except `abstract_backend`,
  `pdf_backend`, `managed_pdfium_backend`, `pypdfium2_backend`, and
  `backend/utils/` (dropped asciidoc, boxnote, csv, docling_parse*, email,
  epub, html, image, json/, latex*, md, mets_gbs, msexcel, mspowerpoint,
  msword, noop, opendocument, webvtt, xml/, docx/).
- **Other pipelines:** `simple_pipeline.py`, `legacy_standard_pdf_pipeline.py`,
  `threaded_standard_pdf_pipeline.py` (kept `standard_pdf_pipeline.py` +
  `base_pipeline.py`).
- **utils cruft:** `api_image_request`, `chandra_utils`, `code_language`,
  `deepseekocr_utils`, `dots_utils`, `glm_utils`, `video_frame_sampling`,
  `vlm_utils`.
- **Table structure:** kept only `TableStructureModel` (default TableFormer);
  removed `table_structure_model_v2.py` and
  `table_structure_model_granite_vision.py`.

## Kept models

- **Layout:** `LayoutModel` (default) and `LayoutObjectDetectionModel`
  (object-detection engines retained: onnxruntime + transformers).
- **Table structure:** `TableStructureModel` (TableFormer).
- **Reading order:** rule-based (`docling_ibm_models.reading_order`).
- Stages: page preprocessing, page assemble, reading order, heading hierarchy,
  layout, table structure.

## Model weights

Model weights (layout Heron, TableFormer, reading-order) are **fetched
separately** (offline prime via `utils/model_downloader.download_models()` or
by pointing `PdfPipelineOptions.artifacts_path` at a pre-populated dir). They
are NOT committed to the repo.

## Dependencies

- **Module import (light):** `docling-core` (+ its transitive deps),
  `pydantic`, `pydantic-settings`, `pillow`, `numpy`, `pypdfium2`, `rtree`,
  `filetype`, `requests`, `tqdm`, `pluggy`, `packaging`, `typing-extensions`.
  No torch / transformers / docling-ibm-models are needed to import the modules.
- **Convert time (heavy, lazy):** `docling-ibm-models`, `torch`,
  `transformers`, `huggingface_hub`, `onnxruntime` — all imported lazily inside
  methods at conversion time, never at module import.

## Plugin note

Docling resolves layout/table engines via `pluggy` setuptools entry points.
The vendored `models/plugins/defaults.py` must be registered under the
`docling` plugin group in `pyproject.toml` (owned separately) so the factory
finds `LayoutModel` / `TableStructureModel`. The internal plugin-namespace
guard in `models/factories/base_factory.py` was updated from the `docling.`
prefix to `scigent.external.docling.`.

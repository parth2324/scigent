"""Inference engine system for Docling.

This package provides a pluggable inference engine system, decoupling
the inference backend from pipeline stages.

Each model family has its own subfolder with complete implementation.
The PDF-only vendored subset keeps the object-detection engines (used by the
layout model); VLM / image-classification engines were removed.
"""

# No exports at root level - import from specific model families
# Example: from scigent.external.docling.models.inference_engines.object_detection import ObjectDetectionEngineType

__all__ = []

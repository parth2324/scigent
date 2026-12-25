import hashlib
import logging
from pathlib import Path

_log = logging.getLogger(__name__)

# SHA256 manifests for the two model repos used by the born-digital PDF path.
# Covers the weight files and their configs — the files that matter for security.
# Update when pinning to a new revision (run sha256sum on the primed artifacts).
_SHA256_MANIFESTS: dict[str, dict[str, str]] = {
    # docling-project/docling-layout-heron @ 8f39ad3c
    "docling-project/docling-layout-heron": {
        "model.safetensors": "00333a43451945aaf89db8ca9c0a17e75d1537c17db60fdb91aa95f4c7929e0c",
        "config.json": "fdea30805ce2f5666b147fca941dcdd27ad468e27d6ed21902207d3da056a97d",
        "preprocessor_config.json": "cd38cd59999e7a95d68e487fbe5132df3d4e5c32a0836add57e6126ba0c4eaf1",
    },
    # docling-project/docling-models @ fc0f2d45 (tag v2.3.0)
    "docling-project/docling-models": {
        "model_artifacts/tableformer/accurate/tableformer_accurate.safetensors": "2a7d6c924b3cd12fb99a09280ca9c33a89c5d60b93253617d2e088c1a40374d9",
        "model_artifacts/tableformer/accurate/tm_config.json": "984e122ceb8ccf84d84c9d2882f6f2302a44b4f1e577babd6289892c36f3cffd",
        "model_artifacts/tableformer/fast/tableformer_fast.safetensors": "3119563aab5a7c96fda4d621119b63fd8806272b86c30936d15507616422f718",
        "model_artifacts/tableformer/fast/tm_config.json": "dca6762508dddfae6d57d6cb4ef822c6000119dff0f3b6489db7413118c2622a",
    },
}


def _verify_manifest(download_path: Path, repo_id: str) -> None:
    """Verify SHA256 of each file listed in the repo's manifest.

    Raises ``RuntimeError`` on any mismatch — a mismatching hash means the
    downloaded weights differ from the pinned revision's known-good content.
    """
    manifest = _SHA256_MANIFESTS.get(repo_id)
    if not manifest:
        return  # no manifest registered for this repo — skip verification

    for rel_path, expected_hex in manifest.items():
        full_path = download_path / rel_path
        if not full_path.exists():
            _log.warning(
                "Model integrity check FAILED: expected file missing: %s (repo=%s)",
                full_path,
                repo_id,
            )
            raise RuntimeError(f"model integrity check failed for {repo_id} — see logs for details")
        digest = hashlib.sha256(full_path.read_bytes()).hexdigest()
        if digest != expected_hex:
            _log.warning(
                "Model integrity check FAILED for %s (repo=%s): "
                "expected sha256=%s got=%s — possible supply-chain tampering or corrupted download.",
                rel_path,
                repo_id,
                expected_hex,
                digest,
            )
            raise RuntimeError(f"model integrity check failed for {repo_id} — see logs for details")
        _log.debug("integrity OK: %s (%s)", rel_path, digest[:16])


def download_hf_model(
    repo_id: str,
    local_dir: Path | None = None,
    force: bool = False,
    progress: bool = False,
    revision: str | None = None,
) -> Path:
    from huggingface_hub import snapshot_download
    from huggingface_hub.utils import disable_progress_bars

    if not progress:
        disable_progress_bars()
    download_path = Path(
        snapshot_download(
            repo_id=repo_id,
            force_download=force,
            local_dir=local_dir,
            revision=revision,
        )
    )

    _verify_manifest(download_path, repo_id)
    return download_path


class HuggingFaceModelDownloadMixin:
    @staticmethod
    def download_models(
        repo_id: str,
        local_dir: Path | None = None,
        force: bool = False,
        progress: bool = False,
        revision: str | None = None,
    ) -> Path:
        return download_hf_model(
            repo_id=repo_id,
            local_dir=local_dir,
            force=force,
            progress=progress,
            revision=revision,
        )

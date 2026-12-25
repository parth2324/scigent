"""Public authored-script tool: preflight now, supervise asynchronously."""

from __future__ import annotations

from typing import Any

from scigent.artifacts import resolve_artifact_dir
from scigent.bio_tools.code.script_preflight import ScriptPreflightError, inspect_script
from scigent.bio_tools.code.script_supervisor import (
    LocalScriptLaunchError,
    LocalScriptPolicyError,
    get_local_script_supervisor,
    resolve_local_script_limits,
)
from scigent.bio_tools.wrap import bio_tool
from scigent.config import ScigentConfig
from scigent.kernel.session_context import get_active_session_id


def _config() -> ScigentConfig:
    return ScigentConfig.from_env()


@bio_tool()
def run_script(
    python_file: str,
    timeout_seconds: int | None = None,
    max_rss_mb: int | None = None,
) -> dict[str, Any]:
    """Run an authored ``.py`` file as a killable driver-local subprocess."""
    session_id = get_active_session_id()
    if not session_id:
        return {
            "ok": False,
            "error": "active_session_required",
            "detail": "run_script must be invoked from inside a ScigentAgent conversation",
        }
    config = _config()
    try:
        # Reject caller attempts to raise operator-owned ceilings before touching
        # the authoring filesystem. The supervisor repeats this at its admission seam.
        resolve_local_script_limits(
            config=config,
            timeout_seconds=timeout_seconds,
            max_rss_mb=max_rss_mb,
        )
        session_root = resolve_artifact_dir(session_id=session_id)
        source_bytes = inspect_script(session_root, python_file)
        return get_local_script_supervisor(config=config).submit(
            session_id=session_id,
            session_root=session_root,
            python_file=python_file,
            source_bytes=source_bytes,
            timeout_seconds=timeout_seconds,
            max_rss_mb=max_rss_mb,
        )
    except (LocalScriptPolicyError, LocalScriptLaunchError, ScriptPreflightError) as exc:
        return exc.as_result()

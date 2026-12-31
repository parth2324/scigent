"""Tool results past the default cap are saved whole in the session scratchpad and returned as a path."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from scigent.kernel.content_guard import DEFAULT_MAX_RESULT_SIZE_CHARS, cap_tool_output
from scigent.tool_cache import spill

CAP = DEFAULT_MAX_RESULT_SIZE_CHARS


def test_cap_is_64000() -> None:
    assert CAP == 64_000


def test_short_results_pass_through_without_saving() -> None:
    calls: list[str] = []
    assert cap_tool_output("x" * CAP, CAP, spill=calls.append) == ("x" * CAP, False)
    assert calls == []


def test_long_results_become_the_saved_path() -> None:
    text = "y" * (CAP + 10)
    out, truncated = cap_tool_output(text, CAP, spill=lambda full: "/pad/tmp/t.txt" if full == text else None)
    assert truncated and out == f"[SCIGENT result too large to return ({CAP + 10} chars); saved in full at /pad/tmp/t.txt]"


def test_a_failed_save_falls_back_to_the_head() -> None:
    out, truncated = cap_tool_output("z" * (CAP + 5), CAP, spill=lambda _full: None)
    assert truncated and out.startswith("[SCIGENT result truncated") and "z" * CAP in out


def test_a_tool_with_a_smaller_cap_keeps_the_head() -> None:
    calls: list[str] = []
    out, truncated = cap_tool_output("w" * 30_000, 24_000, spill=calls.append)
    assert truncated and calls == [] and "w" * 24_000 in out and "w" * 24_001 not in out


@pytest.fixture
def pad(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import scigent.workspace.access as access

    monkeypatch.setattr(access, "resolver", lambda: SimpleNamespace(scratchpad=lambda _sid: str(tmp_path)))
    return tmp_path


def test_spill_writes_once_into_the_scratchpad_tmp_folder(pad: Path) -> None:
    first = spill.spill_result("s1", "pubmed/search", "plain text")
    assert first is not None and Path(first).parent == pad / spill.TMP_DIR
    assert Path(first).name.startswith("pubmed_search-") and Path(first).read_text(encoding="utf-8") == "plain text"
    assert spill.spill_result("s1", "pubmed/search", "plain text") == first


def test_json_is_saved_one_value_per_line(pad: Path) -> None:
    path = spill.spill_result("s1", "t", json.dumps({"rows": [1, 2, 3]}))
    saved = Path(path).read_text(encoding="utf-8")
    assert json.loads(saved) == {"rows": [1, 2, 3]} and saved.count("\n") > 3


def test_old_copies_are_pruned(pad: Path) -> None:
    old = Path(spill.spill_result("s1", "t", "old"))
    stale = time.time() - 10 * 24 * 3600
    os.utime(old, (stale, stale))
    fresh = spill.spill_result("s1", "t", "new")
    assert Path(fresh).exists() and not old.exists()


def test_no_session_or_scratchpad_saves_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    import scigent.workspace.access as access

    assert spill.spill_result(None, "t", "x") is None
    monkeypatch.setattr(access, "resolver", lambda: SimpleNamespace(scratchpad=lambda _sid: None))
    assert spill.spill_result("s1", "t", "x") is None

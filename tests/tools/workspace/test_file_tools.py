"""RT3: the buffered file tools (contract_read, contract_search, contract_list_dir, contract_write_file, contract_create).

Runs on fakes only: a recording fake registry, and the real in-process ``BufferStore`` as the
registry (no devd, no ledger: the fake backend's flush wait decides the ack). No model calls.
"""

from __future__ import annotations

import asyncio
import importlib
import time
from collections.abc import Hashable
from pathlib import Path
from typing import Any

import pytest
import yaml
from support.workspace_views import fixed_view, stub_authority

from scigent.tools.workspace import file_tools
from scigent.tools.workspace.file_tools import (
    INVALID_PATTERN,
    WORKSPACE_UNAVAILABLE,
    contract_create,
    contract_create_async,
    contract_list_dir_async,
    contract_read,
    contract_read_async,
    contract_search_async,
    contract_write_file_async,
)
from scigent.workspace import step_mode
from scigent.workspace.active_dir import make_active_dir
from scigent.workspace.authority import AccessView
from scigent.workspace.buffer.store import BufferStore
from scigent.workspace.buffer.types import (
    BufferErrorCode,
    EditGlobal,
    FlushOutcome,
    ReplaceRegion,
    TextAnchor,
    Unbufferable,
    WriteResult,
)
from scigent.workspace.context import bind_active_dir
from scigent.workspace.errors import (
    ACCESS_CONTRACT_REQUIRED,
    INVALID_PATH,
    NOT_FOUND,
    OUTSIDE_PARENT_SCOPE,
    STALE,
    STEP_MODE_LIMIT,
    UNBUFFERABLE,
)
from scigent.workspace.interfaces import (
    CONTRACT_CREATE,
    CONTRACT_LIST_DIR,
    CONTRACT_READ,
    CONTRACT_SEARCH,
    CONTRACT_WRITE_FILE,
    BarrierOutcome,
    FlushFailure,
    FlushTicket,
    Owner,
)
from scigent.workspace.step_mode import StepBudget

SID = "sess_code1"
OWNER = Owner(SID, None, 1.0)


class FakeBackend:
    def __init__(self, view: AccessView | None, registry: Any, *, turn: Hashable | None = "t1") -> None:
        self.view = view
        self.registry = registry
        self.turn = turn
        self.flush_outcome = BarrierOutcome(waited_ms=0, flushed=1)
        self.flush_waits: list[FlushTicket | None] = []
        self.through: list[tuple[str, bytes]] = []
        self.owner_obj = OWNER

    def access_view(self, session_id: str) -> AccessView | None:
        return self.view if session_id == SID else None

    def buffer(self) -> Any:
        return self.registry

    def owner(self, session_id: str) -> Owner:
        return self.owner_obj

    def turn_id(self, session_id: str) -> Hashable | None:
        return self.turn

    async def await_flush(self, ticket: FlushTicket | None, *, timeout_s: float) -> BarrierOutcome:
        self.flush_waits.append(ticket)
        return self.flush_outcome

    async def write_through(self, path: str, data: bytes) -> FlushOutcome:
        self.through.append((path, data))
        Path(path).write_bytes(data)
        return FlushOutcome(path, "ok", 0)


class FakeRegistry:
    """Records ops; serves nothing but 'missing' and a fixed ok result."""

    def __init__(self, result: WriteResult | None = None) -> None:
        self.ops: list[Any] = []
        self.result = result or WriteResult(ok=True, code=BufferErrorCode.OK, file_version=1)

    def open(self, path: str) -> Any:
        return Unbufferable(path=path, reason="missing")

    def apply(self, op: Any, owner: Owner) -> WriteResult:
        self.ops.append((op, owner))
        return self.result

    def resident(self) -> list[str]:
        return []


@pytest.fixture(autouse=True)
def _clean_seams(monkeypatch: pytest.MonkeyPatch):
    stub_authority(monkeypatch)
    file_tools.reset()
    yield
    file_tools.reset()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "src" / "pkg").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("needle in git\n", encoding="utf-8")
    (root / "src" / "pkg" / "core.py").write_text(
        "import os\n\n\ndef alpha():\n    return 'needle'\n\n\ndef beta():\n    return 2\n", encoding="utf-8"
    )
    (root / "src" / "notes.md").write_text("# Notes\nneedle here\n", encoding="utf-8")
    (root / "blob.bin").write_bytes(b"\x00\x01\x02needle")
    (root / "long.txt").write_text("".join(f"line {i}\n" for i in range(1, 51)), encoding="utf-8")
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "secret.txt").write_text("outside\n", encoding="utf-8")
    return root


def _L(p: Path) -> str:
    return make_active_dir(str(p)).logical


def _view(root: Path, cur: Path | None = None) -> AccessView:
    return fixed_view(SID, _L(root), cur=_L(cur or root))


def _store_backend(root: Path, cur: Path | None = None, **kw: Any) -> FakeBackend:
    return FakeBackend(_view(root, cur), BufferStore(), **kw)


def run(coro: Any) -> Any:
    return asyncio.run(coro)


# --------------------------------------------------------------------------------------------
# Seams
# --------------------------------------------------------------------------------------------


def test_unwired_tools_refuse() -> None:
    assert file_tools.is_stubbed()
    for coro in (
        contract_read_async("x.py", session_id=SID),
        contract_search_async("x", session_id=SID),
        contract_list_dir_async(session_id=SID),
        contract_write_file_async("x.py", "", session_id=SID),
        contract_create_async("x.py", "", session_id=SID),
    ):
        out = run(coro)
        assert out["ok"] is False and out["error"] == WORKSPACE_UNAVAILABLE


def test_sync_wrappers_use_installed_seams(repo: Path) -> None:
    be = _store_backend(repo)
    file_tools.install(backend=be, session_id=lambda: SID)
    out = contract_read({"path": "long.txt", "limit": 2})
    assert isinstance(out, str) and out.splitlines()[1] == "     1\tline 1"
    made = contract_create({"path": "new/a.txt", "text": "hi\n"})
    assert made["ok"] is True and made["path"] == "new/a.txt"


def test_non_code_session_refused(repo: Path) -> None:
    be = _store_backend(repo)
    out = run(contract_read_async("long.txt", session_id="someone_else", backend=be))
    assert out["error"] == WORKSPACE_UNAVAILABLE


# --------------------------------------------------------------------------------------------
# contract_read
# --------------------------------------------------------------------------------------------


def test_read_relative_to_active_dir_with_line_numbers(repo: Path) -> None:
    be = _store_backend(repo, repo / "src")
    out = run(contract_read_async("pkg/core.py", session_id=SID, backend=be))
    lines = out.splitlines()
    assert lines[0] == "# pkg/core.py (lines 1-9 of 9)"
    assert lines[4] == "     4\tdef alpha():"


def test_read_contextvar_active_dir_wins(repo: Path) -> None:
    be = _store_backend(repo)  # stored dir: repo root
    with bind_active_dir(make_active_dir(str(repo / "src" / "pkg"))):
        out = run(contract_read_async("core.py", session_id=SID, backend=be))
    assert out.startswith("# core.py (lines 1-9 of 9)")


def test_read_offset_limit_and_continuation(repo: Path) -> None:
    be = _store_backend(repo)
    out = run(contract_read_async("long.txt", offset=10, limit=5, session_id=SID, backend=be))
    lines = out.splitlines()
    assert lines[0] == "# long.txt (lines 10-14 of 50)"
    assert lines[1] == "    10\tline 10"
    assert lines[-1] == "# ... more: continue with offset=15"
    beyond = run(contract_read_async("long.txt", offset=99, session_id=SID, backend=be))
    assert "no lines at offset 99" in beyond


def test_read_char_cap_truncates_long_files(repo: Path) -> None:
    big = repo / "wide.txt"
    big.write_text("".join("x" * 1500 + "\n" for _ in range(100)), encoding="utf-8")
    out = run(contract_read_async("wide.txt", session_id=SID, backend=_store_backend(repo)))
    assert len(out) < file_tools.READ_MAX_CHARS + 200
    assert "continue with offset=" in out.splitlines()[-1]


def test_read_refusals(repo: Path) -> None:
    be = _store_backend(repo)
    assert run(contract_read_async("nope.py", session_id=SID, backend=be))["error"] == NOT_FOUND
    d = run(contract_read_async("src", session_id=SID, backend=be))
    assert d["error"] == INVALID_PATH and "contract_list_dir" in d["hint"]
    assert run(contract_read_async("blob.bin", session_id=SID, backend=be))["error"] == UNBUFFERABLE
    assert run(contract_read_async("bad\x00name", session_id=SID, backend=be))["error"] == INVALID_PATH


def test_read_outside_root_needs_contract(repo: Path) -> None:
    be = _store_backend(repo)
    out = run(contract_read_async("../other/secret.txt", session_id=SID, backend=be))
    assert out["ok"] is False and out["error"] == ACCESS_CONTRACT_REQUIRED
    assert out["path"] == "../other/secret.txt"


def test_read_outside_root_allowed_when_broker_grants(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    asks = stub_authority(monkeypatch, allow=True)
    out = run(contract_read_async("../other/secret.txt", session_id=SID, backend=_store_backend(repo)))
    assert isinstance(out, str) and "outside" in out
    assert [(a["tool_name"], a["category"]) for a in asks] == [(CONTRACT_READ, "access_outside")]


def test_child_cannot_read_beyond_its_reach(repo: Path) -> None:
    view = fixed_view(SID, _L(repo / "src"), child=True)
    be = FakeBackend(view, BufferStore())
    out = run(contract_read_async("../long.txt", session_id=SID, backend=be))
    assert out["error"] == OUTSIDE_PARENT_SCOPE
    out = run(contract_read_async("../../other/secret.txt", session_id=SID, backend=be))
    assert out["error"] == OUTSIDE_PARENT_SCOPE


def test_read_shows_buffered_state_before_disk(repo: Path) -> None:
    be = _store_backend(repo)
    be.flush_outcome = BarrierOutcome(waited_ms=30_000, flushed=0, timed_out=True, pending=("x",))
    res = run(contract_write_file_async("long.txt", "fresh\n", session_id=SID, backend=be))
    assert res["ok"] is True and res["flushed"] is False and "pending" in res["notice"]
    assert (repo / "long.txt").read_text(encoding="utf-8").startswith("line 1")  # disk not written
    out = run(contract_read_async("long.txt", session_id=SID, backend=be))
    assert out.splitlines() == ["# long.txt (lines 1-1 of 1, includes edits pending flush)", "     1\tfresh"]


# --------------------------------------------------------------------------------------------
# contract_search
# --------------------------------------------------------------------------------------------


def test_search_skips_vcs_and_binaries(repo: Path) -> None:
    out = run(contract_search_async("needle", session_id=SID, backend=_store_backend(repo)))
    lines = out.splitlines()
    assert lines[0] == "# 2 matches in 2 files under ."
    assert set(lines[1:]) == {"src/notes.md:2: needle here", "src/pkg/core.py:5: return 'needle'"}


def test_search_glob_root_and_case(repo: Path) -> None:
    be = _store_backend(repo)
    out = run(contract_search_async("NEEDLE", root="src", glob="*.py", ignore_case=True, session_id=SID, backend=be))
    assert out.splitlines()[1:] == ["src/pkg/core.py:5: return 'needle'"]
    path_glob = run(contract_search_async("needle", glob="src/*.md", session_id=SID, backend=be))
    assert path_glob.splitlines()[1:] == ["src/notes.md:2: needle here"]
    one_file = run(contract_search_async("def ", root="src/pkg/core.py", session_id=SID, backend=be))
    assert len(one_file.splitlines()) == 3


def test_search_literal_and_invalid_pattern(repo: Path) -> None:
    be = _store_backend(repo)
    bad = run(contract_search_async("alpha(", session_id=SID, backend=be))
    assert bad["error"] == INVALID_PATTERN
    lit = run(contract_search_async("alpha(", literal=True, session_id=SID, backend=be))
    assert "src/pkg/core.py:4: def alpha():" in lit


def test_search_truncates_at_max_results(repo: Path) -> None:
    out = run(contract_search_async("line", root="long.txt", max_results=3, session_id=SID, backend=_store_backend(repo)))
    lines = out.splitlines()
    assert len(lines) == 4 and "more results exist: continue with offset=3" in lines[0]


def test_search_sees_buffered_and_new_files(repo: Path) -> None:
    be = _store_backend(repo)
    be.flush_outcome = BarrierOutcome(waited_ms=1, flushed=0, timed_out=True)
    run(contract_write_file_async("src/notes.md", "# Notes\nchanged\n", session_id=SID, backend=be))
    reg: BufferStore = be.registry
    reg.apply(EditGlobal(str(repo / "src" / "pkg" / "core.py"), TextAnchor("import os"), "import sys"), OWNER)
    run(contract_create_async("src/fresh.py", "needle = 1\n", session_id=SID, backend=be))
    assert not (repo / "src" / "fresh.py").exists()  # exists only in the buffer
    out = run(contract_search_async("needle|import sys", session_id=SID, backend=be))
    found = set(out.splitlines()[1:])
    assert "src/fresh.py:1: needle = 1" in found
    assert "src/pkg/core.py:1: import sys" in found
    assert not any(line.startswith("src/notes.md") for line in found)


def test_search_outside_root_refused(repo: Path) -> None:
    out = run(contract_search_async("x", root="../other", session_id=SID, backend=_store_backend(repo)))
    assert out["error"] == ACCESS_CONTRACT_REQUIRED


# --------------------------------------------------------------------------------------------
# contract_list_dir
# --------------------------------------------------------------------------------------------


def test_list_dir_default_and_depth(repo: Path) -> None:
    be = _store_backend(repo)
    top = run(contract_list_dir_async(session_id=SID, backend=be)).splitlines()
    assert top[0].startswith("# ./ (")
    assert top[1:] == [".git/", "blob.bin", "long.txt", "src/"]
    deep = run(contract_list_dir_async(depth=3, session_id=SID, backend=be)).splitlines()
    assert ".git/ (not expanded)" in deep and "    core.py" in deep and "  pkg/" in deep
    assert "needle" not in "\n".join(deep)


def test_list_dir_marks_pending_and_new(repo: Path) -> None:
    be = _store_backend(repo, repo / "src")
    be.flush_outcome = BarrierOutcome(waited_ms=1, flushed=0, timed_out=True)
    run(contract_write_file_async("notes.md", "# N\n", session_id=SID, backend=be))
    run(contract_create_async("pkg/new.py", "x = 1\n", session_id=SID, backend=be))
    assert not (repo / "src" / "pkg" / "new.py").exists()  # store alone never flushes
    out = run(contract_list_dir_async(depth=2, session_id=SID, backend=be)).splitlines()
    assert "notes.md (pending flush)" in out
    assert "  new.py (new, pending flush)" in out


def test_list_dir_refusals(repo: Path) -> None:
    be = _store_backend(repo)
    assert run(contract_list_dir_async("long.txt", session_id=SID, backend=be))["error"] == INVALID_PATH
    assert run(contract_list_dir_async("nope", session_id=SID, backend=be))["error"] == NOT_FOUND
    assert run(contract_list_dir_async("..", session_id=SID, backend=be))["error"] == ACCESS_CONTRACT_REQUIRED


# --------------------------------------------------------------------------------------------
# Writes
# --------------------------------------------------------------------------------------------


def test_write_file_acks_after_flush_with_region_ids(repo: Path) -> None:
    be = _store_backend(repo, repo / "src")
    new = "import os\n\n\ndef alpha():\n    return 'changed'\n\n\ndef beta():\n    return 2\n"
    out = run(contract_write_file_async("pkg/core.py", new, session_id=SID, backend=be))
    assert out["ok"] is True and out["flushed"] is True and "notice" not in out
    assert out["path"] == "pkg/core.py"
    assert out["changed"] == ["pkg/core.py::alpha"]
    assert len(be.flush_waits) == 1
    again = run(contract_write_file_async("pkg/core.py", new, session_id=SID, backend=be))
    assert again["ok"] is True and again["unchanged"] is True


def test_write_flush_failed_notice(repo: Path) -> None:
    be = _store_backend(repo)
    be.flush_outcome = BarrierOutcome(waited_ms=5, flushed=0, failed=(FlushFailure("p", 1, "FLUSH_FAILED: disk full"),))
    out = run(contract_write_file_async("long.txt", "x\n", session_id=SID, backend=be))
    assert out["ok"] is True and out["flushed"] is False and "disk full" in out["notice"]


def test_write_outside_root_denied_and_nothing_applied(repo: Path) -> None:
    reg = FakeRegistry()
    be = FakeBackend(_view(repo), reg)
    out = run(contract_write_file_async("../other/secret.txt", "pwn\n", session_id=SID, backend=be))
    assert out["error"] == ACCESS_CONTRACT_REQUIRED and reg.ops == []
    child = FakeBackend(fixed_view(SID, _L(repo / "src"), child=True), reg)
    out = run(contract_create_async("../../other/x.txt", "pwn\n", session_id=SID, backend=child))
    assert out["error"] == OUTSIDE_PARENT_SCOPE and reg.ops == []
    assert (repo.parent / "other" / "secret.txt").read_text(encoding="utf-8") == "outside\n"


def test_write_relative_path_reaches_registry_absolute(repo: Path) -> None:
    reg = FakeRegistry()
    be = FakeBackend(_view(repo, repo / "src"), reg)
    out = run(contract_write_file_async("pkg/core.py", "x = 1\n", force=True, session_id=SID, backend=be))
    assert out["ok"] is True
    ((op, owner),) = reg.ops
    assert op.path == _L(repo / "src" / "pkg" / "core.py") and op.force is True and owner == OWNER


def test_create_refuses_existing_and_makes_parents(repo: Path) -> None:
    be = _store_backend(repo)
    dup = run(contract_create_async("long.txt", "x\n", session_id=SID, backend=be))
    assert dup["error"] == STALE and "already exists" in dup["hint"]
    made = run(contract_create_async("a/b/c.py", "def f():\n    return 1\n", session_id=SID, backend=be))
    assert made["ok"] is True and (repo / "a" / "b").is_dir()
    assert "a/b/c.py::f" in made["changed"]


def test_write_syntax_error_refused(repo: Path) -> None:
    be = _store_backend(repo)
    out = run(contract_write_file_async("src/pkg/core.py", "def broken(:\n", session_id=SID, backend=be))
    assert out["ok"] is False and out["error"] == "SYNTAX" and "line" in out


def test_write_stale_after_other_agent_changed_region(repo: Path) -> None:
    be = _store_backend(repo)
    path = "src/pkg/core.py"
    run(contract_read_async(path, session_id=SID, backend=be))  # remembers alpha's version
    other = Owner("sess_other", None, 2.0)
    reg: BufferStore = be.registry
    core = str(repo / "src" / "pkg" / "core.py")
    r = reg.resolve(core + "::alpha")
    assert reg.apply(
        ReplaceRegion(r.id, "def alpha():\n    return 'theirs'\n"),
        other,
    ).ok
    reg.release_owner(other)
    mine = "import os\n\n\ndef alpha():\n    return 'mine'\n\n\ndef beta():\n    return 2\n"
    stale = run(contract_write_file_async(path, mine, session_id=SID, backend=be))
    assert stale["error"] == STALE and stale["region"] == "src/pkg/core.py::alpha" and "force" in stale["hint"]
    forced = run(contract_write_file_async(path, mine, force=True, session_id=SID, backend=be))
    assert forced["ok"] is True
    assert "'mine'" in reg.snapshot(core).content


def test_write_through_for_unbufferable(repo: Path) -> None:
    nb = repo / "n.ipynb"
    nb.write_text("{}", encoding="utf-8")
    be = _store_backend(repo)
    out = run(contract_write_file_async("n.ipynb", '{"cells": []}', session_id=SID, backend=be))
    assert out["ok"] is True and out["write_through"] is True
    assert nb.read_text(encoding="utf-8") == '{"cells": []}'
    binary = run(contract_write_file_async("blob.bin", "x", session_id=SID, backend=be))
    assert binary["error"] == UNBUFFERABLE


def test_mode0_step_caps(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(step_mode, "mode_of", lambda sid: 0)
    reg = FakeRegistry()
    be = FakeBackend(_view(repo), reg)
    file_tools.install(budget=StepBudget())
    for name in ("a.txt", "b.txt", "c.txt"):
        assert run(contract_write_file_async(name, "x\n", session_id=SID, backend=be))["ok"] is True
    out = run(contract_write_file_async("d.txt", "x\n", session_id=SID, backend=be))
    assert out["error"] == STEP_MODE_LIMIT and out["limit"] == "files" and out["max"] == 3
    assert len(reg.ops) == 3  # the refused write reached nothing
    assert run(contract_write_file_async("a.txt", "y\n", session_id=SID, backend=be))["ok"] is True  # same file
    be.turn = "t2"  # a new turn resets the budget
    assert run(contract_write_file_async("d.txt", "x\n", session_id=SID, backend=be))["ok"] is True


def test_failed_write_does_not_consume_budget(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(step_mode, "mode_of", lambda sid: 0)
    budget = StepBudget()
    file_tools.install(budget=budget)
    reg = FakeRegistry(WriteResult.fail(BufferErrorCode.SYNTAX, line=1, msg="bad"))
    be = FakeBackend(_view(repo), reg)
    run(contract_write_file_async("a.txt", "x\n", session_id=SID, backend=be))
    assert budget.usage(SID) is None


def test_busy_rendering(repo: Path) -> None:
    reg = FakeRegistry(WriteResult.fail(BufferErrorCode.BUSY, holders=["h"], held_since=time.time(), idle_for=3.21))
    out = run(contract_write_file_async("a.txt", "x\n", session_id=SID, backend=FakeBackend(_view(repo), reg)))
    assert out == {
        "ok": False,
        "error": "BUSY",
        "hint": file_tools._HINTS["BUSY"],
        "path": "a.txt",
        "holders": 1,
        "idle_for_s": 3.2,
    }


# --------------------------------------------------------------------------------------------
# Manifests
# --------------------------------------------------------------------------------------------

_MANIFESTS = {
    CONTRACT_READ: "contract_read",
    CONTRACT_SEARCH: "contract_search",
    CONTRACT_LIST_DIR: "contract_list_dir",
    CONTRACT_WRITE_FILE: "contract_write_file",
    CONTRACT_CREATE: "contract_create",
}


@pytest.mark.parametrize("name", sorted(_MANIFESTS))
def test_manifest_loads_volatile_capped(name: str) -> None:
    from scigent.tools.format import ToolManifest
    from scigent.tools.inventory import family_for

    path = Path(file_tools.__file__).resolve().parents[1] / "_bundled" / "workspace" / f"{name}.yaml"
    raw = path.read_bytes()
    assert b"\r\n" not in raw
    m = ToolManifest.from_yaml_file(path)
    assert m.name == name
    assert m.impl == f"scigent.tools.workspace.file_tools:{_MANIFESTS[name]}"
    assert m.volatile is True and m.compute_class == "local"
    assert m.max_result_size_chars is not None and m.max_result_size_chars <= 24_000
    assert m.image_result is (name == CONTRACT_READ)  # images and PDF pages reach the model as images
    family_for(m.category)
    module, _, attr = m.impl.partition(":")
    fn = getattr(importlib.import_module(module), attr)
    assert set(fn.input_schema["properties"]) <= {
        "path", "offset", "limit", "pages", "pattern", "root", "glob", "mode", "ignore_case", "literal",
        "context", "multiline", "max_results", "depth", "ignore", "text", "force",
    }  # fmt: skip
    fs_effect = yaml.safe_load(raw)["fs_effect"]
    assert fs_effect == ("buffered" if name in {CONTRACT_WRITE_FILE, CONTRACT_CREATE} else "none")
    assert name in _MANIFESTS


def test_read_cap_below_manifest_cap() -> None:
    assert file_tools.READ_MAX_CHARS < 24_000


# --------------------------------------------------------------------------------------------
# contract_read: images, PDFs, notebooks
# --------------------------------------------------------------------------------------------


def _png(path: Path, size: tuple[int, int] = (8, 6)) -> None:
    from PIL import Image

    Image.new("RGB", size, (200, 10, 10)).save(path, format="PNG")


def _kinds(out: dict[str, Any]) -> list[str]:
    return [b["type"] for b in out["images"]]


def test_read_image_returns_an_image_block(repo: Path) -> None:
    _png(repo / "fig.png")
    out = run(contract_read_async("fig.png", session_id=SID, backend=_store_backend(repo)))
    assert out["ok"] is True and out["images"][0]["text"] == "# fig.png (image)"
    assert "image" in _kinds(out)


def test_read_pdf_pages_with_the_next_range(repo: Path) -> None:
    from PIL import Image

    pages = [Image.new("RGB", (60, 80), (255, 255, 255)) for _ in range(7)]
    pages[0].save(repo / "doc.pdf", save_all=True, append_images=pages[1:])
    be = _store_backend(repo)
    out = run(contract_read_async("doc.pdf", session_id=SID, backend=be))
    assert out["images"][0]["text"].startswith("# doc.pdf (PDF, pages 1-5 of 7; more: pages='6-7'")
    assert _kinds(out).count("image") == 5
    two = run(contract_read_async("doc.pdf", pages="6-7", session_id=SID, backend=be))
    assert _kinds(two).count("image") == 2 and "more:" not in two["images"][0]["text"]
    bad = run(contract_read_async("doc.pdf", pages="9", session_id=SID, backend=be))
    assert bad["ok"] is False and bad["error"] == file_tools.RENDER_FAILED


def test_read_notebook_cells_outputs_and_images(repo: Path) -> None:
    import base64
    import io
    import json

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (4, 4)).save(buf, format="PNG")
    nb = {
        "cells": [
            {"cell_type": "markdown", "source": ["# Title\n", "intro"]},
            {
                "cell_type": "code",
                "execution_count": 1,
                "source": "print(1)\n1 + 1",
                "outputs": [
                    {"output_type": "stream", "text": ["1\n"]},
                    {"output_type": "execute_result", "data": {"text/plain": "2"}},
                    {"output_type": "display_data", "data": {"image/png": base64.b64encode(buf.getvalue()).decode()}},
                    {"output_type": "error", "ename": "E", "evalue": "v", "traceback": ["\x1b[31mTraceback\x1b[0m"]},
                ],
            },
        ]
    }
    (repo / "nb.ipynb").write_text(json.dumps(nb), encoding="utf-8")
    be = _store_backend(repo)
    out = run(contract_read_async("nb.ipynb", session_id=SID, backend=be))
    text = out["images"][0]["text"]
    assert text.splitlines()[0] == "# nb.ipynb (notebook, lines 1-14 of 14)"
    assert "     1\t## cell 1 [markdown]" in text and "     4\t## cell 2 [code] (execution 1)" in text
    assert "\t[image/png output #1]" in text and "\tTraceback" in text and "\x1b" not in text
    assert _kinds(out) == ["text", "image"]
    head = run(contract_read_async("nb.ipynb", limit=3, session_id=SID, backend=be))
    assert isinstance(head, str) and head.endswith("# ... more: continue with offset=4")
    (repo / "broken.ipynb").write_text("not json\n", encoding="utf-8")
    assert "not json" in run(contract_read_async("broken.ipynb", session_id=SID, backend=be))


def test_read_other_binaries_point_at_process_document(repo: Path) -> None:
    (repo / "deck.pptx").write_bytes(b"PK\x03\x04\x00\x00")
    out = run(contract_read_async("deck.pptx", session_id=SID, backend=_store_backend(repo)))
    assert out["error"] == UNBUFFERABLE and "process_document" in out["hint"]


# --------------------------------------------------------------------------------------------
# contract_search: modes, globs, context, paging; contract_list_dir ignore
# --------------------------------------------------------------------------------------------


def test_search_glob_only_lists_files(repo: Path) -> None:
    be = _store_backend(repo)
    out = run(contract_search_async(glob="**/*.{py,md}", session_id=SID, backend=be))
    assert out.splitlines() == ["# 2 files under .", "src/notes.md", "src/pkg/core.py"]
    assert run(contract_search_async(session_id=SID, backend=be))["error"] == INVALID_PATTERN
    assert run(contract_search_async("x", mode="lines", session_id=SID, backend=be))["error"] == INVALID_PATTERN


def test_search_files_and_count_modes(repo: Path) -> None:
    be = _store_backend(repo)
    files = run(contract_search_async("needle|line", mode="files", session_id=SID, backend=be))
    assert files.splitlines() == ["# 3 files under .", "long.txt", "src/notes.md", "src/pkg/core.py"]
    count = run(contract_search_async("line", mode="count", session_id=SID, backend=be))
    assert count.splitlines() == ["# 1 files with matches under .", "long.txt: 50"]


def test_search_context_and_offset(repo: Path) -> None:
    be = _store_backend(repo)
    out = run(contract_search_async("^line (5|7)$", root="long.txt", context=1, session_id=SID, backend=be))
    assert out.splitlines()[1:] == [
        "long.txt-4- line 4", "long.txt:5: line 5", "long.txt-6- line 6", "long.txt:7: line 7", "long.txt-8- line 8",
    ]  # fmt: skip
    page = run(contract_search_async("line", root="long.txt", max_results=2, offset=10, session_id=SID, backend=be))
    assert page.splitlines()[1:] == ["long.txt:11: line 11", "long.txt:12: line 12"]
    assert "offset=12" in page.splitlines()[0]


def test_search_multiline(repo: Path) -> None:
    be = _store_backend(repo)
    out = run(contract_search_async(r"def alpha\(\):\s+return", multiline=True, session_id=SID, backend=be))
    assert out.splitlines()[1:] == ["src/pkg/core.py:4: def alpha(): [+1 lines]"]


def test_list_dir_ignore(repo: Path) -> None:
    out = run(contract_list_dir_async(ignore=["*.txt", "src"], session_id=SID, backend=_store_backend(repo)))
    assert out.splitlines()[1:] == [".git/", "blob.bin"]

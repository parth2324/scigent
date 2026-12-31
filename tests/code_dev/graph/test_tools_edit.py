"""GR8: id-addressed edits (contract_edit / contract_replace / contract_insert / contract_delete) and code_refactor.

Runs on the REAL region buffer (BUF8 ``Registry``: store, leases, flush, ledger) and the REAL graph
service (GR6) over a small TextSource adapter, in a temp directory. No devd, no model calls.

Acceptance (plan section 6, GR8): two writers on two functions of one file both land; a nested
edit locks the parent region; a stale ``expect_gen`` is refused with the current text. Plus the
``code_refactor`` contract from the owner decisions of 2026-12-24.
"""

from __future__ import annotations

import asyncio
import importlib
import os
import threading
from collections.abc import Hashable
from pathlib import Path
from typing import Any

import pytest
import yaml
from support.workspace_views import fixed_view, stub_authority

from scigent.code_dev.graph.service import GraphService
from scigent.code_dev.interfaces import CODE_REFACTOR
from scigent.tools.code_dev import tools_edit
from scigent.tools.code_dev.tools_edit import code_refactor_async
from scigent.tools.workspace import edit_tools
from scigent.tools.workspace.edit_tools import (
    INVALID_ARGUMENT,
    contract_delete_async,
    contract_edit_async,
    contract_insert_async,
    contract_replace_async,
)
from scigent.tools.workspace.file_tools import WORKSPACE_UNAVAILABLE
from scigent.workspace import step_mode
from scigent.workspace.authority import AccessView
from scigent.workspace.buffer.ids import content_gen
from scigent.workspace.buffer.registry import Registry
from scigent.workspace.buffer.types import (
    BufferLimits,
    FileSnapshot,
    ReplaceRegion,
    Unbufferable,
    region_id,
)
from scigent.workspace.errors import ACCESS_CONTRACT_REQUIRED, AMBIGUOUS, BUSY, NOT_FOUND, STALE, STEP_MODE_LIMIT
from scigent.workspace.interfaces import (
    CONTRACT_DELETE,
    CONTRACT_EDIT,
    CONTRACT_INSERT,
    CONTRACT_REPLACE,
    BarrierOutcome,
    FlushTicket,
    Owner,
)
from scigent.workspace.step_mode import StepBudget

SA, SB = "sess_a", "sess_b"

CORE = '''import os


def f():
    return 1


def g():
    return 2


def outer():
    def inner():
        return 1

    return inner()


class C:
    """Doc."""

    def m(self):
        return "m"

    def n(self):
        return "n"
'''


# --------------------------------------------------------------------------------------------
# Harness
# --------------------------------------------------------------------------------------------


class BufferSource:
    """``TextSource`` over the buffer registry (what the runtime will hand the graph)."""

    def __init__(self, reg: Registry) -> None:
        self.reg = reg

    def snapshot(self, path: str) -> FileSnapshot | Unbufferable:
        got = self.reg.open(path)
        if isinstance(got, Unbufferable):
            return got
        return self.reg.snapshot(path)

    def version(self, path: str) -> int | None:
        buf = self.reg.store.get(path)
        return None if buf is None else buf.file_version


class Backend:
    def __init__(self, root: Path, reg: Registry, graph: GraphService | None, *, turn: Hashable | None = "t1") -> None:
        self.root = root
        self.reg = reg
        self._graph = graph
        self.turn = turn
        self.owners = {SA: Owner(SA, None, 1.0), SB: Owner(SB, None, 2.0)}

    def access_view(self, session_id: str) -> AccessView | None:
        if session_id not in self.owners:
            return None
        return fixed_view(session_id, self.root)

    def buffer(self) -> Registry:
        return self.reg

    def owner(self, session_id: str) -> Owner:
        return self.owners[session_id]

    def turn_id(self, session_id: str) -> Hashable | None:
        return self.turn

    async def await_flush(self, ticket: FlushTicket | None, *, timeout_s: float) -> BarrierOutcome:
        if ticket is None:
            return BarrierOutcome(waited_ms=0, flushed=0)
        return await self.reg.ledger.wait_resolved(ticket.seq, timeout_s)

    async def write_through(self, path: str, data: bytes) -> Any:
        raise AssertionError("not used by the edit tools")

    def graph(self, session_id: str) -> GraphService | None:
        return self._graph


@pytest.fixture(autouse=True)
def _clean_seams(monkeypatch: pytest.MonkeyPatch):
    stub_authority(monkeypatch)
    edit_tools.reset()
    yield
    edit_tools.reset()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "core.py").write_text(CORE, encoding="utf-8", newline="\n")
    for name in ("a", "b", "c", "d"):
        (root / "pkg" / f"{name}.py").write_text(
            f"def use_{name}():\n    return old_name() + old_name()\n", encoding="utf-8", newline="\n"
        )
    (root / "notes.md").write_text("# Notes\nold_name here\n", encoding="utf-8", newline="\n")
    (root / "blob.bin").write_bytes(b"\x00\x01old_name\x00")
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "x.py").write_text("def x():\n    return old_name()\n", encoding="utf-8", newline="\n")
    return root


@pytest.fixture
def reg() -> Registry:
    r = Registry(BufferLimits(lock_wait_s=0.2, flush_retry_s=0.05))
    yield r
    r.close(drain_s=2.0)


@pytest.fixture
def graph(repo: Path, reg: Registry) -> GraphService:
    g = GraphService(str(repo), BufferSource(reg))
    unsub = reg.subscribe(g.on_change)
    yield g
    unsub()


@pytest.fixture
def be(repo: Path, reg: Registry, graph: GraphService) -> Backend:
    return Backend(repo, reg, graph)


def run(coro):
    return asyncio.run(coro)


def core_text(repo: Path) -> str:
    return (repo / "pkg" / "core.py").read_text(encoding="utf-8")


def rid(repo: Path, *segs: str) -> str:
    return region_id(str(repo / "pkg" / "core.py"), *segs)


# --------------------------------------------------------------------------------------------
# Acceptance
# --------------------------------------------------------------------------------------------


def test_two_writers_on_two_functions_of_one_file_both_land(repo: Path, be: Backend) -> None:
    # Warm the lazy imports and the graph build first (a no-op edit), so the race is the edits.
    assert run(contract_edit_async("pkg/core.py::C::m", "self", "self", session_id=SA, backend=be))["ok"]
    results: dict[str, dict[str, Any]] = {}
    start = threading.Barrier(2)

    def writer(sid: str, node: str, old: str, new: str) -> None:
        start.wait()
        results[sid] = run(contract_edit_async(node, old, new, session_id=sid, backend=be))

    threads = [
        threading.Thread(target=writer, args=(SA, "pkg/core.py::f", "return 1", "return 10")),
        threading.Thread(target=writer, args=(SB, "pkg/core.py::g", "return 2", "return 20")),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert results[SA]["ok"] is True, results[SA]
    assert results[SB]["ok"] is True, results[SB]
    assert results[SA]["flushed"] is True and results[SB]["flushed"] is True
    text = core_text(be.root)
    assert "return 10" in text and "return 20" in text
    assert text.count("\n") == CORE.count("\n")  # nothing else moved


def test_nested_edit_locks_the_parent_region(repo: Path, be: Backend, reg: Registry) -> None:
    # Someone else holds the parent region: the nested edit cannot take it.
    held = reg.claim([rid(repo, "outer")], be.owners[SB], "X")
    assert held.ok
    out = run(contract_edit_async("pkg/core.py::outer/inner", "return 1", "return 11", session_id=SA, backend=be))
    assert out["ok"] is False and out["error"] == BUSY
    reg.release([rid(repo, "outer")], be.owners[SB])

    out = run(contract_edit_async("pkg/core.py::outer/inner", "return 1", "return 11", session_id=SA, backend=be))
    assert out["ok"] is True, out
    assert out["id"] == "pkg/core.py::outer/inner"
    assert "        return 11\n" in core_text(repo)
    # The writer now holds the parent region (sticky lease): another owner is refused there...
    assert not reg.claim([rid(repo, "outer")], be.owners[SB], "X").ok
    # ...but a sibling function of the same file stays writable.
    assert reg.claim([rid(repo, "g")], be.owners[SB], "X").ok


def test_nested_edit_writes_through_the_parent_region(repo: Path, be: Backend, reg: Registry) -> None:
    seen: list[Any] = []
    real_apply = reg.apply

    def spy(op, owner):
        seen.append(op)
        return real_apply(op, owner)

    reg.apply = spy  # type: ignore[method-assign]
    out = run(contract_edit_async("pkg/core.py::outer/inner", "return 1", "return 3", session_id=SA, backend=be))
    assert out["ok"] is True
    (op,) = seen
    assert isinstance(op, ReplaceRegion)
    assert op.region.endswith("::outer") and op.base_version is not None


def test_stale_expect_gen_is_refused_with_current_text(repo: Path, be: Backend, reg: Registry) -> None:
    first = run(contract_edit_async("pkg/core.py::f", "return 1", "return 5", session_id=SA, backend=be))
    assert first["ok"] is True
    gen_seen = first["gen"]
    # A's lease on f is sticky (Q6) until its turn ends; meanwhile B is refused BUSY.
    assert run(contract_edit_async("pkg/core.py::f", "return 5", "x", session_id=SB, backend=be))["error"] == BUSY
    reg.release_owner(be.owners[SA])  # A's turn ended
    other = run(contract_edit_async("pkg/core.py::f", "return 5", "return 6", session_id=SB, backend=be))
    assert other["ok"] is True
    reg.release_owner(be.owners[SB])
    stale = run(
        contract_edit_async("pkg/core.py::f", "return 6", "return 7", expect_gen=gen_seen, session_id=SA, backend=be)
    )
    assert stale["ok"] is False and stale["error"] == STALE
    assert stale["current_text"] == "def f():\n    return 6"
    assert stale["gen"] == other["gen"] == content_gen("def f():\n    return 6")
    assert "return 6" in core_text(repo)
    ok = run(
        contract_edit_async("pkg/core.py::f", "return 6", "return 7", expect_gen=stale["gen"], session_id=SA, backend=be)
    )
    assert ok["ok"] is True and "return 7" in core_text(repo)


def test_refused_edits_give_back_the_lock_they_took(repo: Path, be: Backend) -> None:
    # Review #8: the lock is taken before the gen / text checks; a refusal must not leave it held.
    stale = run(contract_edit_async("pkg/core.py::f", "return 1", "x", expect_gen="bogus", session_id=SA, backend=be))
    assert stale["ok"] is False and stale["error"] == STALE
    missing = run(contract_edit_async("pkg/core.py::f", "not there", "x", session_id=SA, backend=be))
    assert missing["ok"] is False and missing["error"] == NOT_FOUND
    # SB is younger than SA: a lease SA still held would refuse it at once (wait-die).
    out = run(contract_edit_async("pkg/core.py::f", "return 1", "return 9", session_id=SB, backend=be))
    assert out["ok"] is True, out


def test_a_refusal_keeps_a_lease_the_writer_already_held(repo: Path, be: Backend) -> None:
    assert run(contract_edit_async("pkg/core.py::f", "return 1", "return 5", session_id=SA, backend=be))["ok"]
    stale = run(contract_edit_async("pkg/core.py::f", "return 5", "x", expect_gen="bogus", session_id=SA, backend=be))
    assert stale["error"] == STALE
    assert run(contract_edit_async("pkg/core.py::f", "return 5", "x", session_id=SB, backend=be))["error"] == BUSY


def test_edit_lock_is_the_sticky_idle_lease_not_a_ten_minute_claim(repo: Path, be: Backend, reg: Registry) -> None:
    # Review #8 / Q6: the edit tools' lock lapses after the idle window (20 s), unlike an
    # explicit claim that lasts until the 10-minute hold cap.
    import time

    skew = [0.0]
    reg.store.locks._clock = lambda: time.monotonic() + skew[0]  # noqa: SLF001 - drive lease time
    assert reg.store.locks.limits.idle_release_s < 30 < reg.store.locks.limits.hold_cap_s
    assert run(contract_edit_async("pkg/core.py::f", "return 1", "return 5", session_id=SA, backend=be))["ok"]
    assert run(contract_edit_async("pkg/core.py::f", "return 5", "x", session_id=SB, backend=be))["error"] == BUSY
    skew[0] = 30.0  # A idle past the sticky window, far below the hold cap
    out = run(contract_edit_async("pkg/core.py::f", "return 5", "return 6", session_id=SB, backend=be))
    assert out["ok"] is True, out


def test_gens_match_the_graph(repo: Path, be: Backend, graph: GraphService) -> None:
    for node in ("pkg/core.py::f", "pkg/core.py::outer/inner", "pkg/core.py::C", "pkg/core.py::C::m"):
        gen = graph.snapshot(heal=["pkg/core.py"]).nodes[node].gen
        out = run(contract_edit_async(node, "return", "return", expect_gen=gen, all=True, session_id=SA, backend=be))
        assert out["ok"] is True, (node, out)
        assert out["gen"] == gen and out.get("unchanged") is True


# --------------------------------------------------------------------------------------------
# contract_edit
# --------------------------------------------------------------------------------------------


def test_edit_old_is_scoped_to_the_node(repo: Path, be: Backend) -> None:
    # "return 1" occurs in f and in outer/inner; scoped to f it is unique.
    out = run(contract_edit_async("pkg/core.py::f", "return 1", "return 9", session_id=SA, backend=be))
    assert out["ok"] is True and out["diff"] == "+1 -1"
    assert "def inner():\n        return 1" in core_text(repo)


def test_edit_not_found_and_ambiguous(repo: Path, be: Backend) -> None:
    out = run(contract_edit_async("pkg/core.py::f", "return 42", "x", session_id=SA, backend=be))
    assert out["error"] == NOT_FOUND and out["current_text"] == "def f():\n    return 1" and out["gen"]
    out = run(contract_edit_async("pkg/core.py::C", "return", "yield", session_id=SA, backend=be))
    assert out["error"] == AMBIGUOUS and out["count"] == 2
    out = run(contract_edit_async("pkg/core.py::C", "return", "yield", all=True, session_id=SA, backend=be))
    assert out["ok"] is True and out["replaced"] == 2
    assert core_text(repo).count("yield") == 2
    out = run(contract_edit_async("pkg/core.py::f", "", "x", session_id=SA, backend=be))
    assert out["error"] == INVALID_ARGUMENT


def test_edit_method_and_global(repo: Path, be: Backend) -> None:
    out = run(contract_edit_async("pkg/core.py::C::m", 'return "m"', 'return "M"', session_id=SA, backend=be))
    assert out["ok"] is True
    out = run(contract_edit_async("pkg/core.py::@global", "import os", "import sys", session_id=SA, backend=be))
    assert out["ok"] is True
    text = core_text(repo)
    assert '        return "M"\n' in text and text.startswith("import sys\n")


def test_unknown_and_bad_ids(repo: Path, be: Backend) -> None:
    assert run(contract_edit_async("pkg/core.py::nope", "a", "b", session_id=SA, backend=be))["error"] == NOT_FOUND
    assert run(contract_edit_async("pkg/core.py", "zzz", "b", session_id=SA, backend=be))["error"] == NOT_FOUND
    assert run(contract_edit_async("pkg/", "a", "b", session_id=SA, backend=be))["error"] == "INVALID_PATH"
    assert run(contract_edit_async("", "a", "b", session_id=SA, backend=be))["error"] == NOT_FOUND


def test_edit_by_file_path_replaces_in_the_whole_file(repo: Path, be: Backend) -> None:
    out = run(contract_edit_async("notes.md", "old_name here", "new_name here", session_id=SA, backend=be))
    assert out["ok"] is True and out["id"] == "notes.md" and out["diff"] == "+1 -1", out
    assert (repo / "notes.md").read_text(encoding="utf-8") == "# Notes\nnew_name here\n"
    out = run(contract_edit_async("pkg/core.py", "return", "return  ", session_id=SA, backend=be))
    assert out["error"] == AMBIGUOUS and out["count"] == 6
    out = run(contract_edit_async("pkg/core.py", "return 1\n", "return 10\n", all=True, session_id=SA, backend=be))
    assert out["ok"] is True and out["replaced"] == 2
    assert core_text(repo).count("return 10\n") == 2
    assert run(contract_edit_async("pkg", "x", "y", session_id=SA, backend=be))["error"] == "INVALID_PATH"


def test_edit_by_file_path_keeps_crlf_line_endings(repo: Path, be: Backend) -> None:
    (repo / "win.txt").write_bytes(b"one\r\ntwo\r\nthree\r\n")
    out = run(contract_edit_async("win.txt", "one\ntwo", "one\n2", session_id=SA, backend=be))
    assert out["ok"] is True, out
    assert (repo / "win.txt").read_bytes() == b"one\r\n2\r\nthree\r\n"


def test_unwired_refuses() -> None:
    out = run(contract_edit_async("x.py::f", "a", "b", session_id=SA))
    assert out["ok"] is False and out["error"] == WORKSPACE_UNAVAILABLE


# --------------------------------------------------------------------------------------------
# contract_replace
# --------------------------------------------------------------------------------------------


def test_replace_renames_and_the_old_id_follows_the_alias(repo: Path, be: Backend, graph: GraphService) -> None:
    out = run(contract_replace_async("pkg/core.py::g", "def g2():\n    return 22\n", session_id=SA, backend=be))
    assert out["ok"] is True, out
    assert out["id"] == "pkg/core.py::g2" and out["renamed_from"] == "pkg/core.py::g"
    assert "def g2():\n    return 22\n" in core_text(repo)
    graph.refresh([str(repo / "pkg" / "core.py")])
    again = run(contract_edit_async("pkg/core.py::g", "return 22", "return 23", session_id=SA, backend=be))
    assert again["ok"] is True, again
    assert again["renamed_from"] == "pkg/core.py::g" and again["id"] == "pkg/core.py::g2"
    assert "return 23" in core_text(repo)


def test_replace_method_accepts_indented_text(repo: Path, be: Backend) -> None:
    out = run(
        contract_replace_async("pkg/core.py::C::n", "    def n(self):\n        return 'N'\n", session_id=SA, backend=be)
    )
    assert out["ok"] is True, out
    assert "    def n(self):\n        return 'N'\n" in core_text(repo)


def test_replace_nested_reindents(repo: Path, be: Backend) -> None:
    out = run(
        contract_replace_async("pkg/core.py::outer/inner", "def inner():\n    return 2 + 2\n", session_id=SA, backend=be)
    )
    assert out["ok"] is True, out
    assert "    def inner():\n        return 2 + 2\n\n    return inner()" in core_text(repo)


def test_replace_whole_class(repo: Path, be: Backend) -> None:
    new = 'class C:\n    """New."""\n\n    def only(self):\n        return 0\n'
    out = run(contract_replace_async("pkg/core.py::C", new, session_id=SA, backend=be))
    assert out["ok"] is True, out
    assert core_text(repo).endswith(new)


def test_replace_syntax_error_changes_nothing(repo: Path, be: Backend) -> None:
    out = run(contract_replace_async("pkg/core.py::f", "def f(:\n    return\n", session_id=SA, backend=be))
    assert out["ok"] is False and out["error"] == "SYNTAX"
    assert core_text(repo) == CORE
    assert run(contract_replace_async("pkg/core.py::f", "  ", session_id=SA, backend=be))["error"] == INVALID_ARGUMENT


# --------------------------------------------------------------------------------------------
# contract_insert / contract_delete
# --------------------------------------------------------------------------------------------


def test_insert_after_end_of_class_and_file(repo: Path, be: Backend) -> None:
    out = run(contract_insert_async("pkg/core.py::f", "after", "def h():\n    return 3\n", session_id=SA, backend=be))
    assert out["ok"] is True, out
    assert out["ids"] == ["pkg/core.py::h"]
    assert "def f():\n    return 1\n\n\ndef h():\n    return 3\n\n\ndef g():" in core_text(repo)

    out = run(
        contract_insert_async("pkg/core.py::C", "end_of", "def o(self):\n    return 'o'\n", session_id=SA, backend=be)
    )
    assert out["ok"] is True, out
    assert out["ids"] == ["pkg/core.py::C::o"]
    assert core_text(repo).endswith("    def o(self):\n        return 'o'\n")

    out = run(contract_insert_async("pkg/core.py", "end_of", "def last():\n    pass\n", session_id=SA, backend=be))
    assert out["ok"] is True, out
    assert core_text(repo).endswith("\n\n\ndef last():\n    pass\n")

    out = run(contract_insert_async("pkg/core.py::C::m", "before", "def a0(self):\n    pass\n", session_id=SA, backend=be))
    assert out["ok"] is True and out["ids"] == ["pkg/core.py::C::a0"]


def test_insert_refusals(repo: Path, be: Backend) -> None:
    assert run(contract_insert_async("pkg/core.py::f", "inside", "x = 1", session_id=SA, backend=be))["error"] == (
        INVALID_ARGUMENT
    )
    assert run(contract_insert_async("pkg/core.py::f", "end_of", "x = 1", session_id=SA, backend=be))["error"] == (
        INVALID_ARGUMENT
    )
    assert run(contract_insert_async("pkg/core.py::@global", "after", "x = 1", session_id=SA, backend=be))["error"] == (
        INVALID_ARGUMENT
    )
    assert run(contract_insert_async("pkg/core.py", "after", "x = 1", session_id=SA, backend=be))["error"] == NOT_FOUND
    assert core_text(repo) == CORE


def test_delete_member_nested_and_refusals(repo: Path, be: Backend) -> None:
    out = run(contract_delete_async("pkg/core.py::g", session_id=SA, backend=be))
    assert out["ok"] is True and out["deleted"] is True
    assert "def g" not in core_text(repo)
    out = run(contract_delete_async("pkg/core.py::C::m", session_id=SA, backend=be))
    assert out["ok"] is True
    assert "def m" not in core_text(repo) and "def n" in core_text(repo)
    out = run(contract_delete_async("pkg/core.py::outer/inner", session_id=SA, backend=be))
    assert out["ok"] is True, out
    assert "def outer():\n\n    return inner()" in core_text(repo)
    assert run(contract_delete_async("pkg/core.py::@global", session_id=SA, backend=be))["error"] == INVALID_ARGUMENT
    stale = run(contract_delete_async("pkg/core.py::f", expect_gen="00000000", session_id=SA, backend=be))
    assert stale["error"] == STALE and stale["current_text"].startswith("def f():")
    assert "def f():" in core_text(repo)


# --------------------------------------------------------------------------------------------
# Boundary, mode 0, no graph
# --------------------------------------------------------------------------------------------


def test_edit_outside_the_active_dir_needs_a_contract(repo: Path, be: Backend, tmp_path: Path) -> None:
    target = str(tmp_path / "outside" / "x.py") + "::x"
    out = run(contract_edit_async(target, "old_name", "new_name", session_id=SA, backend=be))
    assert out["ok"] is False and out["error"] == ACCESS_CONTRACT_REQUIRED
    assert "old_name" in (tmp_path / "outside" / "x.py").read_text(encoding="utf-8")


def test_mode0_caps_count_edit_calls(repo: Path, be: Backend, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(step_mode, "mode_of", lambda sid: 0)
    edit_tools.install(budget=StepBudget(config={"step_writes": 2}))
    assert run(contract_edit_async("pkg/core.py::f", "return 1", "return 2", session_id=SA, backend=be))["ok"]
    assert run(contract_edit_async("pkg/core.py::g", "return 2", "return 3", session_id=SA, backend=be))["ok"]
    out = run(contract_edit_async("pkg/core.py::C::m", '"m"', '"x"', session_id=SA, backend=be))
    assert out["ok"] is False and out["error"] == STEP_MODE_LIMIT and out["limit"] == "writes"
    assert '"m"' in core_text(repo)


def test_without_a_graph_region_ids_still_work(repo: Path, reg: Registry) -> None:
    be = Backend(repo, reg, None)
    out = run(contract_edit_async("pkg/core.py::C::m", '"m"', '"mm"', session_id=SA, backend=be))
    assert out["ok"] is True, out
    out = run(contract_edit_async("pkg/core.py::outer/inner", "1", "2", session_id=SA, backend=be))
    assert out["ok"] is False and out["error"] == NOT_FOUND and "graph" in out["hint"]


# --------------------------------------------------------------------------------------------
# code_refactor
# --------------------------------------------------------------------------------------------


def test_refactor_dry_run_then_apply(repo: Path, be: Backend) -> None:
    prev = run(code_refactor_async(r"old_name\(\)", "new_name()", scope="pkg", session_id=SA, backend=be))
    assert prev["ok"] is True and prev["dry_run"] is True
    assert prev["matches"] == 8 and len(prev["files"]) == 4
    first = prev["files"][0]
    assert first["path"] == "pkg/a.py" and first["regions"] == {"pkg/a.py::use_a": 2}
    assert (
        "-    return old_name() + old_name()" in prev["diff"] and "+    return new_name() + new_name()" in prev["diff"]
    )
    assert "old_name" in (repo / "pkg" / "a.py").read_text(encoding="utf-8")  # a dry run writes nothing

    done = run(
        code_refactor_async(
            r"old_name\(\)",
            "new_name()",
            scope="pkg",
            dry_run=False,
            plan_id=prev["plan_id"],
            session_id=SA,
            backend=be,
        )
    )
    assert done["ok"] is True and done["applied"] == 8 and done["flushed"] is True, done
    for name in "abcd":
        assert (repo / "pkg" / f"{name}.py").read_text(encoding="utf-8") == (
            f"def use_{name}():\n    return new_name() + new_name()\n"
        )


def test_refactor_apply_is_refused_when_stale_and_writes_nothing(repo: Path, be: Backend) -> None:
    prev = run(code_refactor_async("old_name", "new_name", scope=["pkg/*.py"], session_id=SA, backend=be))
    assert prev["matches"] == 8
    other = run(contract_edit_async("pkg/c.py::use_c", "+ old_name()", "+ 1", session_id=SB, backend=be))
    assert other["ok"] is True
    out = run(
        code_refactor_async(
            "old_name",
            "new_name",
            scope=["pkg/*.py"],
            dry_run=False,
            plan_id=prev["plan_id"],
            session_id=SA,
            backend=be,
        )
    )
    assert out["ok"] is False and out["error"] == STALE
    assert "old_name" in (repo / "pkg" / "a.py").read_text(encoding="utf-8")
    no_plan = run(code_refactor_async("old_name", "new_name", dry_run=False, session_id=SA, backend=be))
    assert no_plan["error"] == STALE


def test_refactor_batch_is_all_or_nothing(repo: Path, be: Backend, reg: Registry) -> None:
    prev = run(code_refactor_async("old_name", "new_name", scope="pkg", session_id=SA, backend=be))
    # Another owner holds one region the batch needs: nothing is written anywhere.
    assert reg.claim([region_id(str(repo / "pkg" / "d.py"), "use_d")], be.owners[SB], "X").ok
    out = run(
        code_refactor_async(
            "old_name", "new_name", scope="pkg", dry_run=False, plan_id=prev["plan_id"], session_id=SA, backend=be
        )
    )
    assert out["ok"] is False and out["error"] == BUSY
    for name in "abcd":
        assert "old_name" in (repo / "pkg" / f"{name}.py").read_text(encoding="utf-8")


def test_refactor_skips_outside_and_binary(repo: Path, be: Backend, tmp_path: Path) -> None:
    outside = str(tmp_path / "outside" / "x.py")
    prev = run(code_refactor_async("old_name", "new_name", scope=[".", outside], session_id=SA, backend=be))
    reasons = {s["path"]: s["reason"] for s in prev["skipped"]}
    assert reasons["../outside/x.py"] == ACCESS_CONTRACT_REQUIRED
    assert reasons["blob.bin"].startswith("UNBUFFERABLE")
    assert {f["path"] for f in prev["files"]} == {"notes.md", "pkg/a.py", "pkg/b.py", "pkg/c.py", "pkg/d.py"}
    done = run(
        code_refactor_async(
            "old_name",
            "new_name",
            scope=[".", outside],
            dry_run=False,
            plan_id=prev["plan_id"],
            session_id=SA,
            backend=be,
        )
    )
    assert done["ok"] is True
    assert "old_name" in (tmp_path / "outside" / "x.py").read_text(encoding="utf-8")
    assert (repo / "notes.md").read_text(encoding="utf-8") == "# Notes\nnew_name here\n"


def test_refactor_flags_groups_and_region_scope(repo: Path, be: Backend) -> None:
    prev = run(
        code_refactor_async(
            r"(OLD)_(name)", r"\2_\1", scope="pkg/core.py::f", flags=["ignorecase"], session_id=SA, backend=be
        )
    )
    assert prev["matches"] == 0  # f has no such text
    prev = run(
        code_refactor_async("return", "yield", scope="pkg/core.py::C::m", flags="word", session_id=SA, backend=be)
    )
    assert prev["matches"] == 1 and prev["files"][0]["regions"] == {"pkg/core.py::C::m": 1}
    prev = run(code_refactor_async(r"(old)_name", r"\1_x", scope="pkg/a.py", session_id=SA, backend=be))
    assert "+    return old_x() + old_x()" in prev["diff"]


def test_refactor_argument_refusals(repo: Path, be: Backend) -> None:
    assert run(code_refactor_async("(", "x", session_id=SA, backend=be))["error"] == "INVALID_PATTERN"
    assert run(code_refactor_async("a*", "x", session_id=SA, backend=be))["error"] == "INVALID_PATTERN"
    assert run(code_refactor_async("old", r"\1", session_id=SA, backend=be))["error"] == "INVALID_PATTERN"
    assert run(code_refactor_async("old", "x", flags="bogus", session_id=SA, backend=be))["error"] == INVALID_ARGUMENT


def test_refactor_over_limit_has_no_plan(repo: Path, be: Backend) -> None:
    prev = run(code_refactor_async("old_name", "new_name", scope="pkg", max_matches=3, session_id=SA, backend=be))
    assert prev["over_limit"] is True and prev["plan_id"] is None


def test_refactor_in_mode0_above_the_caps_asks_the_user(repo: Path, be: Backend, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(step_mode, "mode_of", lambda sid: 0)  # default caps: 3 files per turn
    prev = run(code_refactor_async("old_name", "new_name", scope="pkg", session_id=SA, backend=be))
    assert prev["needs_approval"] is True
    out = run(
        code_refactor_async(
            "old_name", "new_name", scope="pkg", dry_run=False, plan_id=prev["plan_id"], session_id=SA, backend=be
        )
    )
    assert out["ok"] is False and out["error"] == STEP_MODE_LIMIT and out["files"] and out["diff"]
    assert "old_name" in (repo / "pkg" / "a.py").read_text(encoding="utf-8")

    asked = stub_authority(monkeypatch, mode=0, allow=True)
    out = run(
        code_refactor_async(
            "old_name", "new_name", scope="pkg", dry_run=False, plan_id=prev["plan_id"], session_id=SA, backend=be
        )
    )
    assert out["ok"] is True, out
    assert asked and asked[0]["tool_name"] == CODE_REFACTOR and asked[0]["detail"]["files"] == 4


# --------------------------------------------------------------------------------------------
# Manifests
# --------------------------------------------------------------------------------------------

_MANIFESTS = {
    CONTRACT_EDIT: "workspace/contract_edit.yaml",
    CONTRACT_REPLACE: "workspace/contract_replace.yaml",
    CONTRACT_INSERT: "workspace/contract_insert.yaml",
    CONTRACT_DELETE: "workspace/contract_delete.yaml",
    CODE_REFACTOR: "code_dev/code_refactor.yaml",
}
_IMPLS = {CODE_REFACTOR: "scigent.tools.code_dev.tools_edit"}


@pytest.mark.parametrize("name", sorted(_MANIFESTS))
def test_manifest_loads_volatile_capped(name: str) -> None:
    from scigent.tools.format import ToolManifest
    from scigent.tools.inventory import family_for

    path = Path(tools_edit.__file__).resolve().parents[1] / "_bundled" / _MANIFESTS[name]
    raw = path.read_bytes()
    assert b"\r\n" not in raw
    m = ToolManifest.from_yaml_file(path)
    assert m.name == name
    assert m.impl == f"{_IMPLS.get(name, 'scigent.tools.workspace.edit_tools')}:{name}"
    assert m.volatile is True and m.compute_class == "local"
    assert m.max_result_size_chars is not None and m.max_result_size_chars <= 24_000
    family_for(m.category)
    module, _, attr = m.impl.partition(":")
    fn = getattr(importlib.import_module(module), attr)
    props = set(fn.input_schema["properties"])
    assert props <= {
        "id", "old", "new", "expect_gen", "all", "text", "anchor_id", "where", "pattern", "replacement",
        "scope", "flags", "max_matches", "dry_run", "plan_id",
    }  # fmt: skip
    assert yaml.safe_load(raw)["fs_effect"] == "buffered"
    assert name in _MANIFESTS


def test_pinned_signatures() -> None:
    assert list(edit_tools.contract_edit.input_schema["properties"]) == ["id", "old", "new", "expect_gen", "all"]
    assert list(edit_tools.contract_replace.input_schema["properties"]) == ["id", "text", "expect_gen"]
    assert list(edit_tools.contract_insert.input_schema["properties"]) == ["anchor_id", "where", "text"]
    assert edit_tools.contract_insert.input_schema["properties"]["where"]["enum"] == ["before", "after", "end_of"]
    assert list(edit_tools.contract_delete.input_schema["properties"]) == ["id", "expect_gen"]
    assert list(tools_edit.code_refactor.input_schema["properties"]) == [
        "pattern", "replacement", "scope", "flags", "max_matches", "dry_run", "plan_id",
    ]  # fmt: skip


def test_refactor_matches_region_views_and_prefilters_safely(repo: Path, be: Backend, reg: Registry) -> None:
    # Matching runs on region views: a method's view is dedented by the class indent, so `^def`
    # finds the methods although the file has them at 4 spaces (no disk prefilter for `^`).
    prev = run(code_refactor_async(r"^def (\w)\(self\)", r"def \1_(self)", scope="pkg/core.py", flags="multiline",
                                   session_id=SA, backend=be))  # fmt: skip
    assert prev["files"][0]["regions"] == {"pkg/core.py::C::m": 1, "pkg/core.py::C::n": 1}
    # A plain pattern that misses a file on disk never loads that file into the buffer.
    before = {os.path.normcase(p) for p in reg.resident()}
    out = run(code_refactor_async("zz_not_there", "y", scope="pkg", session_id=SA, backend=be))
    assert out["matches"] == 0 and out["files"] == []
    assert {os.path.normcase(p) for p in reg.resident()} == before

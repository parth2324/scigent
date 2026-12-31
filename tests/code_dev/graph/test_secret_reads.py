"""TL-1 on the graph read doors: ``code_open`` / ``code_rel`` / ``code_find`` (in-scigent tools and
the reader) and the standalone stdio server never serve a protected secret's text (finding #4).

Disk-backed source over a tmp repo; no model calls.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from scigent.code_dev import x4_adapters
from scigent.code_dev.authority import AccessView, Scope
from scigent.tools.code_dev.file_tools import SECRET_DENIED_CODE
from scigent.tools.code_dev import tools_read
from scigent.code_dev.graph.disk_source import DiskTextSource
from scigent.code_dev.graph.mcp_stdio import GraphReadTools
from scigent.code_dev.graph.service import GraphService
from scigent.tools.code_dev.tools_read import GraphReader
from scigent.kernel.secret_paths import SECRET_DENIED

SID = "sess_graph_secret"
SENTINEL = "sk-SENTINEL-graph-leak"


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("SCIGENT_HOME", str(tmp_path / "scigent_home"))
    monkeypatch.setenv("SCIGENT_CLAUDE_CONFIG_DIR", str(tmp_path / "claude_cfg"))
    x4_adapters.reset()
    tools_read.reset()
    yield
    x4_adapters.reset()
    tools_read.reset()


@pytest.fixture
def root(tmp_path: Path) -> str:
    r = tmp_path / "repo"
    r.mkdir()
    (r / ".env").write_text(f"API_KEY={SENTINEL}\n", encoding="utf-8")
    (r / "app.py").write_text("def load():\n    return 1\n", encoding="utf-8")
    return str(r.resolve()).replace("\\", "/")


class _Backend:
    def __init__(self, view: AccessView, graph: GraphService, src: DiskTextSource) -> None:
        self.view, self.g, self.src = view, graph, src

    def access_view(self, session_id: str) -> AccessView | None:
        return self.view

    def graph(self, session_id: str) -> GraphService | None:
        return self.g

    def source(self, session_id: str) -> DiskTextSource:
        return self.src


def _wire(root: str) -> None:
    src = DiskTextSource()
    view = AccessView(SID, os.path.normpath(root), Scope.over(os.path.normpath(root)))
    tools_read.install(backend=_Backend(view, GraphService(root, src), src), session_id=lambda: SID)


def test_code_open_refuses_secret_file(root: str) -> None:
    _wire(root)
    for view in ("auto", "body", "outline", "signature"):
        out = tools_read.code_open({"id": ".env", "view": view})
        assert isinstance(out, dict), out
        assert out["error"] == SECRET_DENIED_CODE and out["id"] == ".env"
        assert out["hint"] == SECRET_DENIED.format(what="code_open of '.env'")
        assert SENTINEL not in repr(out)
    rel = tools_read.code_rel({"id": ".env", "rel": "parent"})
    assert rel["error"] == SECRET_DENIED_CODE


def test_code_find_and_listing_never_carry_secret_text(root: str) -> None:
    _wire(root)
    found = tools_read.code_find({"name": ".env", "kind": "file"})
    assert SENTINEL not in found and ".env" not in found.split("\n", 1)[-1].replace("'.env'", "")
    listing = tools_read.code_open({"id": "."})
    assert isinstance(listing, str) and SENTINEL not in listing
    ok = tools_read.code_open({"id": "app.py::load", "view": "body"})
    assert isinstance(ok, str) and "return 1" in ok


def test_reader_never_serves_secret_text(root: str) -> None:
    src = DiskTextSource()
    reader = GraphReader(GraphService(root, src), src, root)  # no session, no readable filter
    out = reader.open(".env", "body")
    assert SENTINEL not in out


def test_stdio_server_refuses_secret_file(root: str) -> None:
    src = DiskTextSource()
    tools = GraphReadTools(GraphService(root, src), src)
    res = tools.code_open(".env", view="body")
    assert res.ok is False and SENTINEL not in res.text
    assert res.text == SECRET_DENIED.format(what="code_open of '.env'")
    assert "return 1" in tools.code_open("app.py::load").text

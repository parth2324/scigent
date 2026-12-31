"""GR9: the standalone stdio MCP server and its disk-backed text source (plan 04 sections 3.10, 7.12).

Acceptance (plan section 6, row GR9): ``tools/list`` and one ``code_open`` through an MCP client
(in memory and over a real stdio subprocess), ``--build-only`` stats, and the
``SCIGENT_GRAPH_TELEMETRY`` file. No model is involved anywhere.
"""

from __future__ import annotations

import importlib.util
import json
import os
import site
import subprocess
import sys
import time
from pathlib import Path

import pytest

from scigent.code_dev.graph import mcp_stdio
from scigent.code_dev.graph.disk_source import DiskTextSource
from scigent.code_dev.graph.mcp_stdio import TELEMETRY_ENV, GraphReadTools, Telemetry, build_stats, main, make_server
from scigent.code_dev.graph.service import GraphService
from scigent.workspace.buffer.types import FileSnapshot, Unbufferable

REPO = Path(__file__).resolve().parents[3]


def _site_with_pth() -> str | None:
    """The site-packages dir holding ``mcp`` when its ``.pth`` files were not processed.

    Some dev environments put site-packages on ``PYTHONPATH`` instead of a venv, so pywin32 (which
    ``mcp`` imports on Windows) is only reachable after ``site.addsitedir``."""
    spec = importlib.util.find_spec("mcp")
    if spec is None or spec.origin is None:
        return None
    sp = Path(spec.origin).parents[1]
    return str(sp) if (sp / "pywin32.pth").exists() else None


def _mcp_available() -> bool:
    try:
        import mcp  # noqa: F401
    except ImportError:
        sp = _site_with_pth()
        if sp is None:
            return False
        site.addsitedir(sp)
        try:
            import mcp  # noqa: F401
        except ImportError:
            return False
    return True


needs_mcp = pytest.mark.skipif(not _mcp_available(), reason="mcp SDK not importable")


def _root(p: Path) -> str:
    return str(p.resolve()).replace("\\", "/")


@pytest.fixture
def tools(mini_repo: Path) -> GraphReadTools:
    src = DiskTextSource()
    return GraphReadTools(GraphService(_root(mini_repo), src), src)


# --------------------------------------------------------------------------------------------
# DiskTextSource
# --------------------------------------------------------------------------------------------


def test_disk_source_matches_buffer_partition(mini_repo_path: Path, make_text_source) -> None:
    disk, fake = DiskTextSource(), make_text_source(mini_repo_path)
    for path in fake.paths():
        a, b = disk.snapshot(path), fake.snapshot(path)
        assert type(a) is type(b), path
        if isinstance(a, FileSnapshot):
            assert a.path == path and a.content == b.content
            assert [(r.id, r.kind, r.parent, r.start_line, r.end_line, r.text) for r in a.regions] == [
                (r.id, r.kind, r.parent, r.start_line, r.end_line, r.text) for r in b.regions
            ], path
        else:
            assert a.reason == b.reason, path


def test_disk_source_versions_follow_the_disk(tmp_path: Path) -> None:
    f = tmp_path / "m.py"
    f.write_text("def a():\n    return 1\n", encoding="utf-8")
    src = DiskTextSource()
    path = _root(f)
    v1 = src.version(path)
    snap = src.snapshot(path)
    assert isinstance(snap, FileSnapshot) and snap.file_version == v1 == snap.flushed_version
    assert src.version(path) == v1  # stable while the file is untouched
    f.write_text("def a():\n    return 22\n\ndef b():\n    pass\n", encoding="utf-8")
    os.utime(f, ns=(time.time_ns(), time.time_ns() + 10_000_000))
    v2 = src.version(path)
    assert v2 is not None and v2 > v1
    snap2 = src.snapshot(path)
    assert isinstance(snap2, FileSnapshot) and snap2.file_version == v2
    assert any(r.id.endswith("::b") for r in snap2.regions)
    f.unlink()
    assert src.version(path) is None
    assert src.snapshot(path) == Unbufferable(path, "missing")
    (tmp_path / "x.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00")
    assert isinstance(src.snapshot(_root(tmp_path / "x.png")), Unbufferable)


def test_graph_on_disk_equals_graph_on_fake_source(mini_repo_path: Path, make_text_source) -> None:
    root = _root(mini_repo_path)
    disk = GraphService(root, DiskTextSource()).build()
    fake = GraphService(root, make_text_source(mini_repo_path)).build()
    assert sorted(disk.files) == sorted(fake.files)
    assert {k: (n.kind, n.span, n.gen) for k, n in disk.nodes.items()} == {
        k: (n.kind, n.span, n.gen) for k, n in fake.nodes.items()
    }


def test_sweep_sees_a_disk_edit(mini_repo: Path) -> None:
    src = DiskTextSource()
    svc = GraphService(_root(mini_repo), src)
    svc.build()
    target = mini_repo / "minipkg" / "helpers.py"
    target.write_text(target.read_text(encoding="utf-8") + "\n\ndef brand_new():\n    return 0\n", encoding="utf-8")
    os.utime(target, ns=(time.time_ns(), time.time_ns() + 10_000_000))
    report = svc.sweep(force=True)
    assert "minipkg/helpers.py" in report.changed
    assert "minipkg/helpers.py::brand_new" in svc.snapshot().nodes


# --------------------------------------------------------------------------------------------
# Read tools
# --------------------------------------------------------------------------------------------


def test_code_open_symbol_is_exact_with_file_lines(tools: GraphReadTools, mini_repo: Path) -> None:
    r = tools.call("code_open", {"id": "minipkg/models.py::Base"})
    assert r.ok and r.node_ids == ("minipkg/models.py::Base",)
    head, sig, *rows = r.text.splitlines()
    assert head.startswith("minipkg/models.py::Base   class   L6-L11   gen=") and "scope: graph root ." in head
    assert sig == "class Base"
    src_lines = (mini_repo / "minipkg" / "models.py").read_text(encoding="utf-8").splitlines()
    assert rows[0] == f"{6:>4} | {src_lines[5]}"
    assert len(rows) == 6


def test_code_open_line_address_dir_file_and_cut(tools: GraphReadTools) -> None:
    r = tools.call("code_open", {"id": "minipkg/models.py:7"})
    assert r.ok and r.node_ids == ("minipkg/models.py::Base::__init__",)
    d = tools.call("code_open", {"id": "minipkg"})  # bare name retried as a directory
    assert d.ok and d.text.startswith("minipkg/   dir") and "├─ api.py" in d.text
    f = tools.call("code_open", {"id": "minipkg/models.py"})
    assert f.ok and "  ::Base   L6-L11   class Base" in f.text
    cut = tools.call("code_open", {"id": "minipkg/models.py::Derived", "max_lines": 3})
    assert "more lines; open a child id or pass max_lines" in cut.text
    assert "minipkg/models.py::Derived::make" in cut.text


def test_code_open_global_skips_wrapped_regions(tools: GraphReadTools) -> None:
    r = tools.call("code_open", {"id": "minipkg/models.py::@global"})
    assert r.ok
    assert "class Base:" not in r.text  # Base lives in its own region
    assert "from collections import OrderedDict" in r.text


def test_code_open_no_match_and_bad_args(tools: GraphReadTools) -> None:
    r = tools.call("code_open", {"id": "minipkg/modls.py::Bse"})
    assert not r.ok and r.text.startswith("no node with id minipkg/modls.py::Bse; nearest: minipkg/models.py::Base")
    assert not tools.call("code_open", {}).ok
    assert not tools.call("code_edit", {"id": "x"}).ok
    assert not tools.call("code_rel", {"id": "minipkg/models.py", "rel": "callers"}).ok  # Q12


def test_code_rel_containment_and_imports(tools: GraphReadTools) -> None:
    p = tools.call("code_rel", {"id": "minipkg/models.py::Base::describe", "rel": "parent"})
    assert p.ok and "minipkg/models.py::Base" in p.node_ids
    s = tools.call("code_rel", {"id": "minipkg/models.py::Base", "rel": "siblings"})
    assert "minipkg/models.py::Mixin" in s.node_ids and "minipkg/models.py::Base" not in s.node_ids[1:]
    i = tools.call("code_rel", {"id": "minipkg/api.py", "rel": "imports"})
    assert i.ok and "minipkg/core/__init__.py" in i.node_ids
    by = tools.call("code_rel", {"id": "minipkg/models.py", "rel": "imported_by", "depth": 2})
    assert by.text.startswith("imported_by of minipkg/models.py  (depth 2")
    assert "minipkg/__init__.py" in by.node_ids


def test_code_find_ranking_and_kinds(tools: GraphReadTools) -> None:
    r = tools.call("code_find", {"name": "run"})
    assert r.node_ids[0] == "minipkg/core/engine.py::Engine::run"
    q = tools.call("code_find", {"name": "Engine::run"})  # qualified suffix tier first
    assert q.node_ids[0] == "minipkg/core/engine.py::Engine::run"
    assert mcp_stdio._qualified_match("pkg/agent.py::Agent::run", "agent::Agent::run")
    assert not mcp_stdio._qualified_match("pkg/agent.py::Agent::run", "Other::run")
    f = tools.call("code_find", {"name": "engine", "kind": "file"})
    assert f.node_ids == ("minipkg/core/engine.py",)
    c = tools.call("code_find", {"name": "describe", "kind": "class"})
    assert c.node_ids == () and c.text.startswith('no node named "describe"')


def test_active_dir_spelling(mini_repo: Path) -> None:
    src = DiskTextSource()
    t = GraphReadTools(GraphService(_root(mini_repo), src), src, _root(mini_repo / "minipkg"))
    r = t.call("code_open", {"id": "models.py::Base"})
    assert r.ok and r.text.startswith("models.py::Base   class") and "scope: graph root .." in r.text


# --------------------------------------------------------------------------------------------
# Telemetry, manifests, --build-only
# --------------------------------------------------------------------------------------------


def test_telemetry_rows(tmp_path: Path, tools: GraphReadTools) -> None:
    out = tmp_path / "tele.jsonl"
    tele = Telemetry.from_env({TELEMETRY_ENV: str(out)})
    r = tools.call("code_open", {"id": "minipkg/models.py::Base"})
    tele.record("code_open", {"id": "minipkg/models.py::Base"}, r, 1.25)
    row = json.loads(out.read_text(encoding="utf-8").splitlines()[0])
    assert set(row) == {"ts", "tool", "args", "result_bytes", "node_ids", "paths", "latency_ms", "ok"}
    assert row["node_ids"] == ["minipkg/models.py::Base"] and row["paths"] == ["minipkg/models.py"]
    assert row["result_bytes"] == len(r.text.encode("utf-8"))
    Telemetry.from_env({}).record("code_open", {}, r, 1.0)  # off: no file, no error
    Telemetry(str(tmp_path / "missing_dir" / "t.jsonl")).record("code_open", {}, r, 1.0)  # never raises


def test_descriptions_come_from_manifests(tmp_path: Path) -> None:
    (tmp_path / "code_open.yaml").write_text(
        "name: code_open\nsemantic_description: >\n  Open a node.\n", encoding="utf-8"
    )
    specs = {s.name: s for s in mcp_stdio.tool_specs("read+find", tmp_path)}
    assert specs["code_open"].description == "Open a node."
    assert specs["code_find"].description == ""  # manifest not installed: no second authored copy
    assert [s.name for s in mcp_stdio.tool_specs("find-only", tmp_path)] == ["code_find"]
    assert [s.name for s in mcp_stdio.tool_specs("read", tmp_path)] == ["code_open", "code_rel"]


def test_build_only_prints_stats(mini_repo_path: Path, capsys) -> None:
    assert main(["--root", str(mini_repo_path), "--build-only"]) == 0
    stats = json.loads(capsys.readouterr().out)
    assert stats["files"] == 13 and stats["nodes"] > 50 and stats["import_edges"] > 0
    assert stats["partial"] is False and stats["build_ms"] >= 0
    svc = GraphService(_root(mini_repo_path), DiskTextSource())
    assert build_stats(svc)["nodes"] == stats["nodes"]
    assert main(["--root", str(mini_repo_path / "nope")]) == 2


# --------------------------------------------------------------------------------------------
# Through an MCP client
# --------------------------------------------------------------------------------------------


@needs_mcp
async def test_in_memory_client_lists_and_opens(tools: GraphReadTools, tmp_path: Path) -> None:
    from mcp.shared.memory import create_connected_server_and_client_session

    out = tmp_path / "tele.jsonl"
    server = make_server(tools, "read+find", telemetry=Telemetry(str(out)))
    async with create_connected_server_and_client_session(server) as client:
        listed = await client.list_tools()
        assert [t.name for t in listed.tools] == ["code_open", "code_rel", "code_find"]
        assert listed.tools[1].inputSchema["properties"]["rel"]["enum"] == list(mcp_stdio.RELS)
        res = await client.call_tool("code_open", {"id": "minipkg/models.py::Base"})
        assert res.content[0].text.startswith("minipkg/models.py::Base   class")
        bad = await client.call_tool("nope", {})
        assert bad.content[0].text.startswith("unknown tool")
    rows = [json.loads(x) for x in out.read_text(encoding="utf-8").splitlines()]
    assert [r["tool"] for r in rows] == ["code_open", "nope"] and rows[0]["ok"] and not rows[1]["ok"]


@needs_mcp
async def test_find_only_arm(tools: GraphReadTools) -> None:
    from mcp.shared.memory import create_connected_server_and_client_session

    async with create_connected_server_and_client_session(make_server(tools, "find-only")) as client:
        assert [t.name for t in (await client.list_tools()).tools] == ["code_find"]
        res = await client.call_tool("code_open", {"id": "minipkg/models.py"})
        assert res.content[0].text.startswith("unknown tool")


@pytest.mark.slow  # process start pays the scigent import chain (~20 s on a loaded machine)
@needs_mcp
async def test_stdio_subprocess_smoke(mini_repo_path: Path, tmp_path: Path) -> None:
    """Plan 04 test 12: launch the server as a process and talk to it with the MCP client."""
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    tele = tmp_path / "tele.jsonl"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ANTHROPIC", "CLAUDE"))}
    env[TELEMETRY_ENV] = str(tele)
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(REPO), env.get("PYTHONPATH", "")) if p)
    sp = _site_with_pth()
    prelude = f"import site; site.addsitedir({sp!r}); " if sp else ""
    code = (
        prelude
        + "import sys, runpy; sys.argv[0] = 'mcp_stdio'; runpy.run_module('scigent.code_dev.graph.mcp_stdio', run_name='__main__')"
    )
    params = StdioServerParameters(
        command=sys.executable, args=["-c", code, "--root", str(mini_repo_path)], env=env, cwd=str(tmp_path)
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
        await client.initialize()
        names = [t.name for t in (await client.list_tools()).tools]
        assert names == ["code_open", "code_rel", "code_find"]
        res = await client.call_tool("code_open", {"id": "minipkg/core/engine.py::Engine::run"})
        assert res.content[0].text.startswith("minipkg/core/engine.py::Engine::run   method")
    row = json.loads(tele.read_text(encoding="utf-8").splitlines()[0])
    assert row["tool"] == "code_open" and row["paths"] == ["minipkg/core/engine.py"]


@pytest.mark.slow
def test_module_runs_build_only_as_a_process(mini_repo_path: Path) -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(REPO), env.get("PYTHONPATH", "")) if p)
    proc = subprocess.run(
        [sys.executable, "-m", "scigent.code_dev.graph.mcp_stdio", "--root", str(mini_repo_path), "--build-only"],
        capture_output=True, text=True, timeout=120, env=env, check=False,
    )  # fmt: skip
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["files"] == 13

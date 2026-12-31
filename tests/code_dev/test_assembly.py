"""The code layer's runtime extension: the graph as the runtime index over the workspace's own tool wiring."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

from scigent.code_dev import assembly
from scigent.tools.code_dev import tools_read
from scigent.tools.workspace import bash_tool, edit_tools, file_tools
from scigent.workspace import access, integration, step_mode
from scigent.workspace.daemons.autoscale import DEFAULT_PARAMS
from scigent.workspace.runtime import _extensions, build_runtime


def test_install_graph_installs_the_graph_over_the_workspace_backend() -> None:
    try:
        workspace = integration.install_tools()
        backend = assembly.install_graph()
        assert _extensions.index_factory is assembly.graph_index
        assert backend.workspace is workspace and not tools_read.is_stubbed()
    finally:
        assembly.reset_graph()
        integration.reset_tools()
    assert _extensions.index_factory is None and tools_read.is_stubbed()


def test_the_contract_tools_are_wired_when_the_code_layer_fails(monkeypatch) -> None:
    from scigent.code_dev import integration as code_dev_integration

    def broken(_config=None):
        raise ImportError("code graph unavailable")

    monkeypatch.setattr(assembly, "install_graph", broken)
    state_db = SimpleNamespace(get_session=lambda _sid: None)
    try:
        integration.install(state_db)
        code_dev_integration.install()
        assert not any(mod.is_stubbed() for mod in (file_tools, edit_tools, bash_tool))
        assert tools_read.is_stubbed() and _extensions.index_factory is None
    finally:
        integration.reset_tools()
        access.reset_ports()


def test_the_runtime_clamps_the_bash_pool_at_mode_zero(monkeypatch) -> None:
    modes = {"root0": 0, "root3": 3}
    monkeypatch.setattr(step_mode, "mode_of", modes.get)
    rt = build_runtime(install_slots=False)
    try:
        pol = rt.daemon_registry._policy  # noqa: SLF001
        assert pol.override_max("bash", "root0") == 1
        assert pol.override_max("bash", "root3") is None
        assert pol.override_max("bash", "unknown") is None  # unconfigured mode: no step limits
        assert pol.override_max("reader", "root0") is None
        assert pol.effective(replace(DEFAULT_PARAMS["bash"], max=8), "bash", "root0").max == 1
    finally:
        rt.shutdown(flush_timeout_s=0.0)

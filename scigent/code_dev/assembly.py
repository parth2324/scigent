"""The code layer over the workspace: the code graph as the runtime index, and the graph tools.

:func:`install_graph` installs the graph (one ``graph.service.GraphService`` per owning root, built lazily
over the buffer) as the workspace runtime's index factory and wires the graph tools
(``scigent.tools.code_dev``) to a :class:`GraphBackend` over the installed workspace backend, which the
``contract_*`` tools share (:func:`scigent.workspace.integration.install_tools`).
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

from scigent.workspace import backend as workspace_backend
from scigent.workspace.active_dir import DirKey
from scigent.workspace.authority import AccessView
from scigent.workspace.backend import WorkspaceBackend
from scigent.workspace.buffer.registry import Registry
from scigent.workspace.buffer.types import FileSnapshot, Unbufferable

if TYPE_CHECKING:
    from scigent.code_dev.graph.service import GraphService
    from scigent.workspace.runtime import Runtime

__all__ = [
    "BufferTextSource",
    "GraphBackend",
    "graph_index",
    "install_graph",
    "reset_graph",
]


class BufferTextSource:
    """The graph's :class:`~scigent.code_dev.graph.model.TextSource` over the buffer registry:
    buffered text when resident (dirty edits included), disk otherwise."""

    def __init__(self, registry: Registry) -> None:
        self.registry = registry

    def snapshot(self, path: str) -> FileSnapshot | Unbufferable:
        got = self.registry.open(path)
        if isinstance(got, Unbufferable):
            return got
        return self.registry.snapshot(path)

    def version(self, path: str) -> int | None:
        buf = self.registry.store.get(path)
        return None if buf is None else buf.file_version


def _graph_root(runtime: Runtime, root: DirKey) -> str:
    """A display spelling of ``root`` (a normcased key): the real-path prefix of an attached session
    directory under it, else the key itself."""
    for ad in runtime.attached_dirs():
        real = ad.real
        if len(real) >= len(root) and os.path.normcase(real[: len(root)]) == root:
            return real[: len(root)]
    return root


def graph_index(runtime: Runtime, root: DirKey) -> GraphService:
    """The runtime index factory: one code graph over the runtime's buffer for ``root``."""
    from scigent.code_dev.graph.service import GraphService

    reg = runtime.buffer_registry
    if not isinstance(reg, Registry):
        raise RuntimeError("the workspace runtime has no buffer registry")
    return GraphService(_graph_root(runtime, root), BufferTextSource(reg), on_external=reg.notify_external)


class GraphBackend:
    """The graph tools' backend: the workspace backend's reach and index plus the buffer as the graph's text source."""

    def __init__(self, workspace: WorkspaceBackend) -> None:
        self.workspace = workspace

    def access_view(self, session_id: str) -> AccessView | None:
        return self.workspace.access_view(session_id)

    def graph(self, session_id: str) -> GraphService | None:
        return self.workspace.graph(session_id)  # type: ignore[return-value]

    def source(self, session_id: str) -> BufferTextSource:
        return BufferTextSource(self.workspace.buffer())


def install_graph(config: Any = None) -> GraphBackend:
    """Install the graph index and wire the graph tools over the installed workspace backend (wiring the
    ``contract_*`` tools first when nothing is installed). Cheap (nothing is built); idempotent."""
    from scigent.tools.code_dev import tools_read
    from scigent.workspace import integration
    from scigent.workspace.runtime import install_extensions

    install_extensions(index_factory=graph_index)
    workspace = workspace_backend.installed() or integration.install_tools(config)
    backend = GraphBackend(workspace)
    tools_read.install(backend=backend)
    return backend


def reset_graph() -> None:
    """Restore the graph tools' unwired stub and drop the graph index (tests)."""
    from scigent.tools.code_dev import tools_read
    from scigent.workspace.runtime import install_extensions

    install_extensions()
    tools_read.reset()

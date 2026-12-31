"""The code-dev pins import cleanly and name only the code-graph tools; the workspace tools have their own home."""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

from scigent.code_dev import interfaces as I
from scigent.workspace import interfaces as T

REPO = Path(__file__).resolve().parents[2]
PKG = REPO / "scigent" / "code_dev"


def test_package_imports_cleanly_in_a_fresh_interpreter() -> None:
    code = (
        "import sys; import scigent.code_dev, scigent.code_dev.interfaces; "
        "bad = [m for m in ('scigent.kernel', 'scigent.delegation', 'scigent.gateway', 'scigent.state', "
        "'scigent.platforms') if m in sys.modules]; print(bad)"
    )
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
    out = subprocess.run([sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True, timeout=60, env=env)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "[]", "code_dev pins must not pull in core packages"


def test_interfaces_and_init_import_nothing_from_scigent() -> None:
    for name in ("interfaces.py", "__init__.py"):
        tree = ast.parse((PKG / name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert node.module and not node.module.startswith("scigent"), node.module
            elif isinstance(node, ast.Import):
                assert not any(a.name.startswith("scigent") for a in node.names)


def test_graph_tool_names() -> None:
    assert I.GRAPH_READ_TOOLS == {"code_open", "code_rel", "code_find"}
    assert I.GRAPH_TOOLS == I.GRAPH_READ_TOOLS | {"code_refactor"}
    upper = {v for k, v in vars(I).items() if k.isupper() and isinstance(v, str)}
    assert upper == I.GRAPH_TOOLS


def test_workspace_tool_names_partition_the_surface() -> None:
    assert T.READ_TOOLS == {"contract_read", "contract_search", "contract_list_dir"}
    assert T.WRITE_TOOLS == {
        "contract_write_file", "contract_create", "contract_edit", "contract_replace", "contract_insert", "contract_delete",
    }  # fmt: skip
    assert T.SHELL_TOOLS == {"contract_bash"}
    groups = (T.READ_TOOLS, T.WRITE_TOOLS, T.SHELL_TOOLS)
    assert sum(len(g) for g in groups) == len(T.WORKSPACE_TOOLS)
    assert not T.WORKSPACE_TOOLS & I.GRAPH_TOOLS

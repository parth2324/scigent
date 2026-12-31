"""The workspace layer and its contract tools never import the code-dev layer, not even lazily."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SCIGENT = Path(__file__).resolve().parents[2] / "scigent"


@pytest.mark.parametrize("package", ["workspace", "tools/workspace"])
def test_imports_nothing_from_code_dev(package: str) -> None:
    root = SCIGENT / package
    offenders = []
    for path in sorted(root.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module, *(f"{node.module}.{a.name}" for a in node.names)]
            elif isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            else:
                continue
            if any(n == "scigent.code_dev" or n.startswith("scigent.code_dev.") for n in names):
                offenders.append(f"{path.relative_to(root)}:{node.lineno}")
    assert not offenders, offenders

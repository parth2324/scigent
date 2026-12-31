"""Code-dev pins: the code-graph tool names (the workspace tools and codes live in :mod:`scigent.workspace`)."""

from __future__ import annotations

CODE_OPEN = "code_open"
CODE_REL = "code_rel"
CODE_FIND = "code_find"
CODE_REFACTOR = "code_refactor"

GRAPH_READ_TOOLS: frozenset[str] = frozenset({CODE_OPEN, CODE_REL, CODE_FIND})
GRAPH_TOOLS: frozenset[str] = GRAPH_READ_TOOLS | {CODE_REFACTOR}

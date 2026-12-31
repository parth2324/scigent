"""GR3: golden renders, caps, no-match / renamed messages and ``scope:`` headers (plan 04 3.7)."""

from __future__ import annotations

import pytest

from scigent.code_dev.graph import render as r
from scigent.code_dev.graph.model import Kind, Node
from scigent.code_dev.graph.render import Caps, DirEntry, FindHit, RelHit, Speller

ROOT = "/home/dev/repo"
AT_ROOT = Speller(ROOT, ROOT, windows=False)
AT_PKG = Speller(ROOT + "/pkg", ROOT, windows=False)
AT_SUB = Speller(ROOT + "/pkg/sub", ROOT, windows=False)

RUN = Node(
    id="pkg/agent.py::Agent::run",
    kind=Kind.METHOD,
    name="run",
    region="pkg/agent.py::Agent::run",
    span=(12, 15),
    sig="async def run(self, prompt: str) -> Result",
    doc1="Run one turn.",
    gen="3fa9c2e1",
)
RUN_TEXT = (
    "    async def run(self, prompt: str) -> Result:\n"
    '        """Run one turn."""\n'
    "        out = await self._step(prompt)\n"
    "        return out\n"
)
FILE = Node(id="pkg/agent.py", kind=Kind.FILE, name="agent.py", region=None, span=(1, 20), gen="0badc0de")


def _sym(sym: str, kind: Kind, span: tuple[int, int], sig: str = "", doc1: str = "") -> Node:
    cid = "pkg/agent.py::" + sym
    return Node(id=cid, kind=kind, name=sym.rpartition("::")[2], region=cid, span=span, sig=sig, doc1=doc1)


# ---------------------------------------------------------------------------------------------
# Golden renders
# ---------------------------------------------------------------------------------------------


def test_body_golden_relative_to_active_dir() -> None:
    out = r.render_body(RUN, RUN_TEXT, AT_PKG, state=r.UNFLUSHED)
    assert out == (
        "agent.py::Agent::run   method   L12-L15   gen=3fa9c2e1   (buffered, unflushed)   scope: graph root ..\n"
        "async def run(self, prompt: str) -> Result\n"
        "  12 |     async def run(self, prompt: str) -> Result:\n"
        '  13 |         """Run one turn."""\n'
        "  14 |         out = await self._step(prompt)\n"
        "  15 |         return out"
    )


def test_body_spelled_with_dotdot_from_sibling_dir() -> None:
    out = r.render_body(RUN, RUN_TEXT, AT_SUB)
    assert out.splitlines()[0] == (
        "../agent.py::Agent::run   method   L12-L15   gen=3fa9c2e1   scope: graph root ../.."
    )


def test_outline_golden_with_short_global() -> None:
    children = [
        _sym("@global", Kind.GLOBAL, (1, 3)),
        _sym("Agent", Kind.CLASS, (5, 20), "class Agent(Base)", "The agent."),
        _sym("Agent::@shell", Kind.SHELL, (5, 7)),
        _sym("Agent::run", Kind.METHOD, (12, 15), "async def run(self, prompt: str) -> Result", "Run one turn."),
    ]
    out = r.render_outline(FILE, children, AT_ROOT, global_text="import os\n\nX = 1\n")
    assert out == (
        "pkg/agent.py   file   L1-L20   gen=0badc0de   scope: graph root .\n"
        "  ::@global   L1-L3\n"
        "  ::Agent   L5-L20   class Agent(Base)   # The agent.\n"
        "  ::Agent::@shell   L5-L7\n"
        "    ::Agent::run   L12-L15   async def run(self, prompt: str) -> Result   # Run one turn.\n"
        "@global body:\n"
        "   1 | import os\n"
        "   2 | \n"
        "   3 | X = 1"
    )


def test_outline_omits_long_global() -> None:
    long_global = "x = 1\n" * 61
    out = r.render_outline(FILE, [], AT_ROOT, global_text=long_global)
    assert "@global body:" not in out
    assert "@global body:" in r.render_outline(FILE, [], AT_ROOT, global_text="x = 1\n" * 60)


def test_dir_tree_golden_dirs_first_then_files_with_symbols() -> None:
    entries = [
        DirEntry("pkg/util.py", ("pkg/util.py::read", "pkg/util.py::write")),
        DirEntry("pkg/sub/"),
        DirEntry("pkg/agent.py", ("pkg/agent.py::Agent",)),
    ]
    out = r.render_dir_tree("pkg/", entries, AT_ROOT)
    assert out == (
        "pkg/   dir   scope: graph root .\n├─ sub/\n├─ agent.py\n│  └─ ::Agent\n└─ util.py\n   ├─ ::read\n   └─ ::write"
    )


def test_rel_golden_grouped_by_file_sorted() -> None:
    hits = [
        RelHit("pkg/z.py", lines=(3,)),
        RelHit("pkg/host.py::SessionHost::replay"),
        RelHit("ext:numpy.linalg"),
        RelHit("pkg/host.py::SessionHost::_drive", lines=(311,)),
        RelHit("pkg/host.py", lines=(1, 4)),
    ]
    out = r.render_rel("importers", "pkg/agent.py", hits, AT_PKG)
    assert out == (
        "importers of agent.py  (depth 1, scope: graph root .., 5 results)\n"
        "├─ host.py  L1,L4\n"
        "│  ├─ ::SessionHost::_drive  L311\n"
        "│  └─ ::SessionHost::replay\n"
        "├─ z.py  L3\n"
        "└─ ext:numpy.linalg"
    )


def test_rel_depth_two_nests_children_and_empty_answer() -> None:
    hits = [RelHit("pkg/a.py", children=(RelHit("pkg/c.py"), RelHit("pkg/b.py")))]
    out = r.render_rel("imports", "pkg/m.py", hits, AT_ROOT, depth=2)
    assert out.splitlines()[1:] == ["└─ pkg/a.py", "   ├─ pkg/b.py", "   └─ pkg/c.py"]
    empty = r.render_rel("children", "pkg/m.py", [], AT_ROOT)
    assert empty.splitlines() == ["children of pkg/m.py  (depth 1, scope: graph root ., 0 results)", "(none)"]


def test_find_golden() -> None:
    hits = [
        FindHit("pkg/agent.py::Agent::run", "method", "async def run(self, prompt: str) -> Result"),
        FindHit("pkg/sub/runner.py::run", "function"),
    ]
    out = r.render_find("run", hits, AT_PKG)
    assert out == (
        'matches for "run"  (kind any, 2 results)   scope: graph root ..\n'
        "  agent.py::Agent::run   method   async def run(self, prompt: str) -> Result\n"
        "  sub/runner.py::run   function"
    )
    assert r.render_find("nope", [], AT_PKG, kind="class") == (
        'no node named "nope" (kind class); try a shorter name or contract_search'
    )


# ---------------------------------------------------------------------------------------------
# Caps
# ---------------------------------------------------------------------------------------------


def test_body_cut_names_remaining_lines_and_child_ids() -> None:
    text = "".join(f"line {i}\n" for i in range(10))
    kids = [f"pkg/agent.py::Agent::m{i}" for i in range(25)]
    out = r.render_body(RUN, text, AT_ROOT, max_lines=3, child_ids=kids).splitlines()
    assert out[2:5] == ["  12 | line 0", "  13 | line 1", "  14 | line 2"]
    assert out[5] == "… 7 more lines; open a child id or pass max_lines"
    assert out[6] == "children:"
    assert out[7] == "  pkg/agent.py::Agent::m0"
    assert len([x for x in out if x.startswith("  pkg/")]) == 20
    assert out[-1] == "  +5 more"


def test_body_default_cap_is_400_lines() -> None:
    text = "x\n" * 450
    out = r.render_body(RUN, text, AT_ROOT, first_line=1).splitlines()
    numbered = [x for x in out if " | " in x]
    assert len(numbered) == 400
    assert out[-1] == "… 50 more lines; open a child id or pass max_lines"


def test_body_never_silently_elided_under_limit() -> None:
    out = r.render_body(RUN, "a\nb\n", AT_ROOT, max_lines=2)
    assert "more lines" not in out


def test_rel_pages_at_40_entries_with_footer() -> None:
    hits = [RelHit(f"pkg/f{i:02d}.py") for i in range(95)]
    p0 = r.render_rel("importers", "pkg/m.py", hits, AT_ROOT).splitlines()
    assert len(p0) == 1 + 40 + 1
    assert p0[-1] == "+55 more (page=1)"
    p1 = r.render_rel("importers", "pkg/m.py", hits, AT_ROOT, page=1).splitlines()
    assert p1[1] == "├─ pkg/f40.py" and p1[-1] == "+15 more (page=2)"
    p2 = r.render_rel("importers", "pkg/m.py", hits, AT_ROOT, page=2).splitlines()
    assert len(p2) == 1 + 15 and p2[-1] == "└─ pkg/f94.py"
    past = r.render_rel("importers", "pkg/m.py", hits, AT_ROOT, page=3).splitlines()
    assert past[-1] == "page 3 is past the end (95 entries)"


def test_rel_pages_never_split_a_file_group() -> None:
    hits = [RelHit(f"pkg/a{g}.py::f{i}") for g in range(3) for i in range(15)]  # 3 groups of 16 rows
    p0 = r.render_rel("children", "pkg/", hits, AT_ROOT).splitlines()
    assert p0[1] == "├─ pkg/a0.py" and "└─ pkg/a1.py" in p0
    assert p0[-1] == "+16 more (page=1)"
    assert all(not row.startswith("├─ pkg/a2") for row in p0)


def test_oversized_group_is_trimmed_to_the_page() -> None:
    hits = [RelHit(f"pkg/a.py::f{i:02d}") for i in range(60)]
    out = r.render_rel("children", "pkg/a.py", hits, AT_ROOT).splitlines()
    assert len(out) == 1 + 40 + 1
    assert out[-1] == "+21 more"


def test_find_pages_at_20() -> None:
    hits = [FindHit(f"pkg/m.py::f{i:02d}", "function") for i in range(45)]
    p0 = r.render_find("f", hits, AT_ROOT).splitlines()
    assert len(p0) == 1 + 20 + 1 and p0[-1] == "+25 more (page=1)"
    p2 = r.render_find("f", hits, AT_ROOT, page=2).splitlines()
    assert len(p2) == 1 + 5 and "more" not in p2[-1]


def test_char_cap_cuts_whole_lines_only() -> None:
    caps = Caps(max_chars=1_000)
    text = "".join(f"value_{i} = {'x' * 40}\n" for i in range(200))
    out = r.render_body(RUN, text, AT_ROOT, max_lines=500, caps=caps)
    assert len(out) <= caps.max_chars
    lines = out.splitlines()
    assert lines[-1].startswith("… output capped at 1000 chars (")
    for row in lines[2:-1]:
        assert row.endswith("x" * 40)  # no row cut mid-way


def test_finish_under_cap_is_identity() -> None:
    assert r.finish(["a", "b"]) == "a\nb"


# ---------------------------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------------------------


def test_no_match_lists_up_to_five_nearest_by_prefix_then_distance() -> None:
    cands = [
        "pkg/agent.py::Agent::run",
        "pkg/agent.py::Agent::runner",
        "pkg/agent.py::Agent::rub",
        "pkg/agent.py::Agent::stop",
        "pkg/agent.py::Agent",
        "pkg/agent.py::@global",
        "pkg/other.py::run",
    ]
    out = r.render_no_match("agent.py::Agent::runs", cands, AT_PKG, canon="pkg/agent.py::Agent::runs")
    assert out == (
        "no node with id agent.py::Agent::runs; nearest: agent.py::Agent::run, agent.py::Agent::runner, "
        "agent.py::Agent::rub, agent.py::Agent::stop, agent.py::Agent"
    )


def test_nearest_is_deterministic_and_bounded() -> None:
    cands = [f"pkg/m.py::f{i}" for i in range(50)]
    a = r.nearest("pkg/m.py::f7x", cands)
    b = r.nearest("pkg/m.py::f7x", list(reversed(cands)))
    assert a == b and len(a) == 5 and a[0] == "pkg/m.py::f7"
    assert r.nearest("x", []) == []


def test_no_match_with_no_candidates_names_scope() -> None:
    out = r.render_no_match("ghost.py", [], AT_ROOT)
    assert out == "no node with id ghost.py; nothing similar in scope: graph root ."


def test_renamed_message() -> None:
    old, new = "pkg/agent.py::Agent::run", "pkg/agent.py::Agent::execute"
    assert r.render_renamed(old, new, AT_PKG) == "id agent.py::Agent::run was renamed to agent.py::Agent::execute"
    assert r.render_renamed(old, new, AT_ROOT, gen="12ab34cd").endswith("at gen 12ab34cd")


def test_partial_marker() -> None:
    assert r.render_partial(3, 10) == "partial: building (3/10 files)"


# ---------------------------------------------------------------------------------------------
# scope: headers
# ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("speller", "label"),
    [
        (AT_ROOT, "."),
        (AT_PKG, ".."),
        (AT_SUB, "../.."),
        (Speller("/elsewhere/x", ROOT, windows=False), "../../home/dev/repo"),
    ],
)
def test_scope_line_spells_root_from_active_dir(speller: Speller, label: str) -> None:
    assert r.scope_line(speller) == f"scope: graph root {label}"


def test_detached_node_header_says_this_file_only() -> None:
    node = Node(id="/home/dev/other/x.py", kind=Kind.FILE, name="x.py", region=None, flags=frozenset({"detached"}))
    head = r.render_header(node, AT_ROOT)
    assert head == "../other/x.py   file   scope: this file only; outside graph root ."
    out = r.render_rel("importers", node.id, [], AT_ROOT, detached=True)
    assert "scope: this file only; outside graph root ." in out.splitlines()[0]


def test_every_answer_carries_scope() -> None:
    answers = [
        r.render_body(RUN, RUN_TEXT, AT_ROOT),
        r.render_outline(FILE, [], AT_ROOT),
        r.render_dir_tree("./", [], AT_ROOT),
        r.render_rel("parent", RUN.id, [RelHit("pkg/agent.py::Agent")], AT_ROOT),
        r.render_find("run", [FindHit(RUN.id, "method")], AT_ROOT),
    ]
    for out in answers:
        assert "scope: " in out.splitlines()[0]


def test_windows_speller_backslash_root() -> None:
    sp = Speller("C:\\Repo\\pkg", "c:\\repo", windows=True)
    assert sp("pkg/agent.py::Agent::run") == "agent.py::Agent::run"
    assert r.scope_line(sp) == "scope: graph root .."


def test_unrenderable_id_falls_back_to_raw_text() -> None:
    assert AT_ROOT("not a valid::id##") == "not a valid::id##"

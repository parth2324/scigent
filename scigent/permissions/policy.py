"""Tool category x autonomy mode -> ``allow`` / ``ask`` / ``deny`` (throttling plan D.2 step 2).

The table only applies to a call the governance gate already allowed (a gate deny is final), so
``allow`` here means "no objection". ``ask`` is the only way a call reaches the broker: the gate's
verdict carries it as ``GateDecision.ask`` (review G5: ``ask`` only on ``GateDecision``).

An UNCONFIGURED mode (``None``: nothing chosen on the session's chain, nor a default) keeps today's
behaviour - every category allows - except a model question (``AskUserQuestion``), which is by nature
an ask. Step-by-step (0) allows no children at all (decision Q5).

Code-dev tools (``scigent.code_dev.interfaces`` names; owner decisions Q1/Q5) map onto their own rows:
``code_read`` (buffered reads, graph reads, ``change_directory``) allows in every mode; ``code_write``
(buffered edits) allows in every mode because a write inside the session's active directory is
pre-approved (Q1) - the boundary is ``code_dev.authority`` and the mode-0 per-turn caps are the step
budget, both of which raise ``write_outside`` / ``code_write`` asks themselves; ``write_outside`` and
``access_outside`` are user-only asks (exclusive access contracts); the code-dev ``bash`` is ``shell``
exactly like the builtin ``Bash`` (read-only commands classify as ``read``).
"""

from __future__ import annotations

import re
import shlex
from typing import Any, Final, Literal, TypeAlias

from scigent.code_dev import interfaces as _code_dev

Category: TypeAlias = Literal[
    "read",
    "write",
    "shell",
    "network",
    "spawn",
    "question",
    "other",
    "code_read",
    "code_write",
    "write_outside",
    "access_outside",
]
Verdict: TypeAlias = Literal["allow", "ask", "deny"]

MCP_PREFIX: Final = "mcp__scigent_tools__"

_READ: Final = frozenset({"Read", "Glob", "Grep", "LS", "NotebookRead", "TodoWrite", "BashOutput", "ToolSearch"})
_WRITE: Final = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit"})
_SHELL: Final = frozenset({"Bash", "PowerShell", "KillShell", "KillBash", "run_python", "run_script"})
_NETWORK: Final = frozenset({"WebFetch", "WebSearch", "web_search"})
_SPAWN: Final = frozenset({"Agent", "Task", "delegate_task", "delegate_parallel", "resume_delegation"})
_QUESTION: Final = frozenset({"AskUserQuestion"})
#: ``code_refactor`` lives with its implementation (``code_dev.graph.tools_edit.CODE_REFACTOR``; a test
#: pins the two equal) rather than in the interfaces pin.
_CODE_REFACTOR: Final = "code_refactor"
_CODE_READ: Final = _code_dev.READ_TOOLS | _code_dev.WORKSPACE_TOOLS
_CODE_WRITE: Final = _code_dev.WRITE_TOOLS | {_CODE_REFACTOR}
_CODE_SHELL: Final = _code_dev.SHELL_TOOLS

#: ``TABLE[category]`` = the verdict for modes 0, 1, 2, 3.
TABLE: Final[dict[str, tuple[Verdict, Verdict, Verdict, Verdict]]] = {
    "read": ("allow", "allow", "allow", "allow"),
    "write": ("ask", "ask", "allow", "allow"),
    "shell": ("ask", "ask", "allow", "allow"),
    "network": ("ask", "ask", "allow", "allow"),
    "spawn": ("deny", "ask", "allow", "allow"),
    "question": ("ask", "ask", "ask", "ask"),
    "other": ("allow", "allow", "allow", "allow"),
    "code_read": ("allow", "allow", "allow", "allow"),
    "code_write": ("allow", "allow", "allow", "allow"),
    "write_outside": ("ask", "ask", "ask", "ask"),
    "access_outside": ("ask", "ask", "ask", "ask"),
}

# A conservative read-only shell classifier: a pipeline of bare-named, known read-only programs, with no
# redirection, substitution, grouping, sequencing, background or variable expansion (POSIX shells and
# PowerShell alike), and none of the flags that make an allowlisted program write a file or run another
# program. Anything it cannot prove read-only is "shell" (when unsure, it is NOT read).
_READ_ONLY_PROGRAMS: Final = frozenset(
    {
        "ls", "dir", "cat", "head", "tail", "wc", "grep", "rg", "pwd", "echo", "which", "where", "file",
        "stat", "du", "df", "tree", "sort", "uniq", "cut", "more", "type", "realpath", "basename",
        "dirname", "whoami", "date", "diff", "cmp", "md5sum", "sha256sum", "find",
    }
)  # fmt: skip
_GIT_READ_ONLY: Final = frozenset(
    {"status", "log", "diff", "show", "branch", "rev-parse", "ls-files", "blame", "describe", "remote"}
)
_GIT_BRANCH_FLAGS: Final = frozenset({"-a", "-v", "-vv", "-r", "--all", "--remotes", "--show-current"})
_GIT_REMOTE_FLAGS: Final = frozenset({"-v", "--verbose"})
#: git options that write a file (``--output``) or run a configured external program.
_GIT_UNSAFE_OPTS: Final = ("--output", "--ext-diff", "--textconv")
_FIND_WRITERS: Final = frozenset(
    {"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprint0", "-fprintf", "-fls"}
)
#: Per program: long options (exact or ``--opt=...``) and short option letters (also inside a cluster such
#: as ``-uo``) that write a file or execute a program.
_UNSAFE_LONG: Final[dict[str, tuple[str, ...]]] = {
    "rg": ("--pre",),
    "sort": ("--output", "--compress-program"),
    "tree": ("--output",),
    "date": ("--set",),
    "file": ("--compile",),
}
_UNSAFE_SHORT: Final[dict[str, str]] = {"sort": "o", "tree": "o", "date": "s", "file": "C"}
#: ``$`` covers ``$(``, ``${``, ``$var`` and PowerShell ``$(...)``; ``(``/``)`` cover PowerShell grouping
#: and ``@(...)``; ``{``/``}`` cover script blocks; ``%`` is ``ForEach-Object``. Non-ASCII is refused
#: too (PowerShell reads typographic dashes and quotes as syntax).
_UNSAFE_SHELL: Final = re.compile(r"[<>;&`$(){}%\r\n]|[^\x00-\x7f]")


def _base(tool_name: str) -> str:
    name = str(tool_name or "")
    return name[len(MCP_PREFIX) :] if name.startswith(MCP_PREFIX) else name


def _matches_long(arg: str, options: tuple[str, ...]) -> bool:
    """``--opt``, ``--opt=...``, a longer spelling, or a GNU-style unambiguous abbreviation (``--out``)."""
    name = arg.split("=", 1)[0]
    return len(name) > 2 and any(name.startswith(opt) or opt.startswith(name) for opt in options)


def _has_unsafe_option(program: str, args: list[str]) -> bool:
    longs = _UNSAFE_LONG.get(program, ())
    shorts = _UNSAFE_SHORT.get(program, "")
    for arg in args:
        if arg == "--":
            break
        if arg.startswith("--"):
            if _matches_long(arg, longs):
                return True
        elif arg.startswith("-") and len(arg) > 1 and any(ch in arg[1:] for ch in shorts):
            return True
        elif program == "sort" and arg.lower().startswith("/o"):  # Windows sort.exe /O FILE
            return True
    return False


def _git_read_only(args: list[str]) -> bool:
    if not args or args[0] not in _GIT_READ_ONLY:
        return False
    sub, rest = args[0], args[1:]
    if any(a.startswith("--") and _matches_long(a, _GIT_UNSAFE_OPTS) for a in rest):
        return False
    if sub == "branch":  # positional arguments create, rename or delete branches
        return all(a in _GIT_BRANCH_FLAGS for a in rest)
    if sub == "remote":  # ``remote add/remove/set-url ...`` change the config
        return all(a in _GIT_REMOTE_FLAGS for a in rest) or (bool(rest) and rest[0] == "get-url")
    return True


def is_read_only_command(command: str) -> bool:
    """True only for a pipeline of known read-only programs (``git`` limited to read sub-commands)."""
    if not isinstance(command, str) or not command.strip() or _UNSAFE_SHELL.search(command):
        return False
    for segment in command.split("|"):
        try:
            words = shlex.split(segment, posix=True)
        except ValueError:
            return False
        if not words:
            return False
        if "/" in words[0] or "\\" in words[0]:
            return False  # a path (``./cat``) runs whatever file is there, not the known program
        program = words[0].lower()
        args = words[1:]
        if program == "git":
            if not _git_read_only(args):
                return False
            continue
        if program not in _READ_ONLY_PROGRAMS:
            return False
        if program == "find" and any(w in _FIND_WRITERS for w in args):
            return False
        if program == "uniq" and len([a for a in args if not a.startswith("-")]) > 1:
            return False  # ``uniq IN OUT`` writes OUT
        if _has_unsafe_option(program, args):
            return False
    return True


def classify(tool_name: str, args: dict[str, Any] | None = None) -> Category:
    """The policy category of one tool call."""
    name = _base(tool_name)
    if name in _READ:
        return "read"
    if name in _WRITE:
        return "write"
    if name in _QUESTION:
        return "question"
    if name in _SPAWN:
        return "spawn"
    if name in _NETWORK:
        return "network"
    if name in _CODE_READ:
        return "code_read"
    if name in _CODE_WRITE:
        return "code_write"
    if name in _SHELL or name in _CODE_SHELL:
        command = (args or {}).get("command")
        if (name in {"Bash", "PowerShell"} or name in _CODE_SHELL) and isinstance(command, str):
            if is_read_only_command(command):
                return "read"
        return "shell"
    return "other"


def verdict_for(category: str, mode: int | None) -> Verdict:
    """The table cell; an unconfigured mode allows everything except a question."""
    if mode is None:
        return "ask" if category == "question" else "allow"
    row = TABLE.get(category, TABLE["other"])
    if isinstance(mode, bool) or not isinstance(mode, int) or not 0 <= mode <= 3:
        return row[0]  # an invalid mode is treated as the most restrictive
    return row[mode]


def mode_verdict(tool_name: str, args: dict[str, Any] | None, mode: int | None) -> Verdict:
    return verdict_for(classify(tool_name, args), mode)

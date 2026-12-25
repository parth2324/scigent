"""FUSE scope guard (SOFT-3290) — keep Bash and ``run_python`` off the ``/dbfs`` FUSE mount.

``/dbfs`` is a FUSE mount over cloud object storage. A ``/``-rooted or ``/dbfs``-enumerating
filesystem walk can wedge such a mount into unkillable **D-state for every process on the host**:
recovery is an operator remount, and ``timeout`` does not rescue it because D-state ignores every
signal. In the upstream deployment specialists issued exactly these shapes through the agent's own
tools (``find / -name "*.gmt*"``, repeated ``ls`` of the mount root, ``os.listdir`` of it) and every
one was waved through as ``layer0:allow`` before this guard existed.

``/Volumes`` is deliberately NOT protected: on macOS it is where ordinary disks are mounted, and
refusing to look there would block legitimate local work.

SOFT-2991 scoped the agent's file-read tools (``Glob``/``Grep``/``Read``). Bash command strings and
``run_python`` bodies never pass through a file-read tool, so this module closes the same door for them. It is consumed at
Layer 0a of :class:`scigent.kernel.gates.ToolGate`.

INVARIANT — DO NOT "IMPROVE" THIS AWAY
--------------------------------------
**This guard decides by STRING ANALYSIS ONLY.** It must never ``stat``/``opendir``/``realpath``/glob
any path it is judging — above all under ``/dbfs``. The natural implementation instinct ("check
whether the path exists / is a directory before deciding") is exactly the bug: on a sick mount that
probe never returns, and the guard becomes one more permanent D-state process, wedging the resource
it exists to protect. Only ``posixpath`` string functions and ``re``/``ast`` appear below; there is
deliberately no ``os.stat``, no ``os.path.exists``, no ``glob``, no ``pathlib``. Pinned by
``tests/test_fuse_scope_guard.py::test_guard_never_touches_the_filesystem`` (a filesystem tripwire,
mutation-checked against an ``os.path.exists`` substitution) and by the static source check beside
it.

What is refused, and what deliberately is not
---------------------------------------------
* **DENY — walks that can reach the mount.** ``find``/``bfs``/``fd``/``du``/``tree``/``rg``/``ag``/
  ``ack``/``ncdu``/``tar``/``zip``, ``grep -r``, ``ls -R``, and the bulk copiers with a recursion
  flag (``cp -r``/``rsync -a``/``chmod -R``), rooted at ``/`` or anywhere at-or-under a mount, at any
  depth. A recursion letter counts anywhere in its cluster: ``grep -rn`` is the commonest spelling of
  the hazard, and an end-anchored match let it through.
* **DENY — bare-mount enumeration.** ``ls``/``stat`` of ``/dbfs`` or ``/`` itself, and
  any shell glob whose first active metacharacter makes its parent a mount root or ``/``
  (``/dbfs/data*`` and ``/dbf*`` both readdir a protected root *before the command runs* — the
  shell expands them, not the command). Brace lists are judged the same way and by the same two
  predicates, per alternative and wherever the ``/`` sits: ``ls /{dbfs,tmp}``,
  ``ls {/dbfs,/tmp}``, and the brace-then-glob composition ``{/dbfs,/tmp}/data*`` are one class.
* **DENY — ``cd``/``pushd`` into a mount or to ``/``**, which moves the working directory onto the
  walk path and makes every later relative command invisible to string analysis.
* **DENY — a hazardous command inside a function body**, in both spellings
  (``function f { … }`` and the POSIX ``f() { … }``). A definition is executable shell syntax, not an
  opaque declaration, and the POSIX form is what POSIX-trained output produces.
* **ALLOW — one readdir of a NAMED subdirectory** (``ls /dbfs/main/vision/``, and the same
  I/O spelled ``find … -maxdepth 1`` or ``tree -L 1``): this is the legitimate probe shape the
  specialists actually need, and refusing it drives them to variants. Only the mount root is refused.
* **ALLOW — single-file reads of a named path** (``cat``/``head``/``zcat``/``pandas.read_csv`` of a
  specific file). Enumeration is what wedges the mount, not a lookup.
* **ALLOW — patterns that merely mention the mount** (``grep '/dbfs' notes.txt``): the walk is
  what matters, not the string. False positives get guards worked around.

Unlike the operator-side ``fuse-scope-guard.sh`` — whose prior art this mirrors — there is no "ask"
tier here: Layer 0 has exactly two outcomes, so the hook's ASK class (``/``-rooted searches) denies.

Known, accepted limits of string analysis (defense in depth for these lives in the persona prompts,
not in more cleverness here):

* **Indirection.** Variables (``D=/dbfs/x; ls $D``), data-driven paths
  (``cat list.txt | xargs du``), and the *result* of a substitution (``ls $(echo /dbfs)``) are
  invisible. A substitution no longer detaches the command from its remaining operands — the outer
  word and its paths are still judged — but what the substitution *evaluates to* cannot be known.
* **Script files on disk** (``bash foo.sh``) are never opened, and **heredoc bodies are dropped**
  rather than scanned. Dropping is the deliberate trade: scanning them refused a specialist writing
  a report that merely *quotes* ``find /``, which is text this repo's own persona prompts contain.
* **Deliberate conservatism.** ``rg``/``du`` pointed at a single named file under a mount are still
  refused, because "file or directory?" is exactly the question this guard may not ask the
  filesystem, and a name-shaped heuristic would happily walk a directory called ``data.h5ad``. The
  refusal names ``cat``/``grep``/``wc`` as the substitutes.
* **Walkers this module does not name**, in any library or binary.

The ``run_python`` half is **best-effort by design** (SOFT-3290: "the Bash gate is the load-bearing
one") — it recognises the common enumeration APIs (positional or keyword path, f-string or plain),
the shell-out functions, and ``python -c`` bodies handed to Bash.
"""

from __future__ import annotations

import ast
import posixpath
import re
import warnings

from scigent.kernel.policy_types import ALLOW, Decision, deny

#: Mount roots this guard protects: FUSE mounts over cloud object storage.
#: ``read_tools._OBJECT_STORE_PREFIXES`` names the same set for the file-tool half.
MOUNT_ROOTS: tuple[str, ...] = ("/dbfs",)

FUSE_SCOPE_REFUSAL = (
    "Error: FILESYSTEM SCOPE REFUSED — {hit}. /dbfs is a FUSE mount over cloud object storage: "
    "enumerating it, or walking a tree that can reach it, can wedge the mount into "
    "unkillable D-state for every process on this host (recovery is an operator remount; a timeout "
    "does NOT rescue it, because D-state ignores every signal). Do not retry this shape from Bash, "
    "run_python, or a search tool. Instead: scope filesystem searches to the checkout, /tmp, "
    "or your session artifact_dir; read ONE named file under a mount "
    "directly (cat / open / pandas of a specific path is allowed, as is listing one named "
    "subdirectory such as /dbfs/<dir>/<subdir>/, including find/tree with an explicit "
    "-maxdepth 1); for a single known file use cat/grep/wc rather than rg or du, which are treated "
    "as walks; and pass full paths instead of cd-ing into a mount."
)

# --------------------------------------------------------------------------------------
# Path predicates — pure string operations, never the filesystem
# --------------------------------------------------------------------------------------


def _norm(path: str) -> str:
    """Normalize a path *spelling* (``//dbfs``, ``/./dbfs/`` → ``/dbfs``). String-only."""
    collapsed = re.sub(r"^/+", "/", path)
    if not collapsed.startswith("/"):
        return collapsed
    return posixpath.normpath(collapsed)


def _is_mount_path(path: str) -> bool:
    """Whether ``path`` is a mount root or anything beneath one."""
    q = _norm(path)
    return any(q == root or q.startswith(f"{root}/") for root in MOUNT_ROOTS)


def _is_mount_root(path: str) -> bool:
    """Whether ``path`` IS a mount root — the readdir that lists everything on the mount."""
    return _norm(path) in MOUNT_ROOTS


def _is_fs_root(path: str) -> bool:
    """Whether ``path`` is ``/`` — the one ancestor from which any walk reaches every mount."""
    return _norm(path) == "/"


_GLOB_CHARS = ("*", "?", "[")
_ACTIVE_SHELL_METACHARS = frozenset("*?[{}")
_ShellToken = tuple[str, bool, frozenset[int]]


def _glob_head(token: str) -> str:
    """The literal directory prefix a glob token expands from (``/dbfs/*/x`` → ``/dbfs/``)."""
    return re.split(r"[*?\[]", token)[0]


def _has_glob(token: str) -> bool:
    return any(ch in token for ch in _GLOB_CHARS)


def _active_glob_parent(token: str, active_metachars: frozenset[int]) -> str | None:
    """Directory read by the first active shell glob in ``token`` (pure string analysis)."""
    positions = [index for index in active_metachars if token[index] in _GLOB_CHARS]
    if not positions:
        return None
    literal_head = token[: min(positions)]
    if literal_head.endswith("/"):
        return literal_head.rstrip("/") or "/"
    return posixpath.dirname(literal_head) or "."


def _brace_alternatives(token: str, active_metachars: frozenset[int]) -> list[tuple[str, frozenset[int]]]:
    """Every word a simple active comma-list brace emits, each with its surviving active positions.

    Brace expansion precedes both globbing and command execution, so each alternative has to be
    judged as the WORD the shell will hand on — which means the active-metacharacter positions must
    be re-mapped onto that word, not carried over from the unexpanded token. The alternative slides
    up to just after the prefix and the suffix follows it; the braces themselves and the discarded
    alternatives are gone, so their positions drop out. Only the ordinary comma-list form is
    modelled (``{1..5}`` has no comma and is skipped); nested or data-driven expansion remains among
    the documented string-analysis limits.
    """
    words: list[tuple[str, frozenset[int]]] = []
    openings = sorted(index for index in active_metachars if token[index] == "{")
    closings = sorted(index for index in active_metachars if token[index] == "}")
    for opening in openings:
        closing = next((index for index in closings if index > opening), None)
        if closing is None:
            continue
        body = token[opening + 1 : closing]
        if "," not in body:
            continue
        prefix, suffix = token[:opening], token[closing + 1 :]
        start = opening + 1  # where the current alternative begins in the ORIGINAL token
        for alternative in body.split(","):
            expanded = f"{prefix}{alternative}{suffix}"
            active = (
                {index for index in active_metachars if index < opening}
                | {opening + (index - start) for index in active_metachars if start <= index < start + len(alternative)}
                | {opening + len(alternative) + (index - closing - 1) for index in active_metachars if index > closing}
            )
            words.append((expanded, frozenset(active)))
            start += len(alternative) + 1
    return words


def _brace_expansion_hit(token: str, active_metachars: frozenset[int]) -> tuple[str, str] | None:
    """The ``(expanded word, protected root it reads)`` for the first hazardous brace alternative.

    This runs on EVERY token, not only absolute ones: the mount literal can sit INSIDE the braces
    (``ls {/dbfs,/tmp}``), where the word does not begin with ``/`` at all, and gating the check
    on a leading ``/`` was what let that one-character variant of ``ls /{dbfs,tmp}`` through.
    Each alternative then faces the same two predicates the pre-scan applies to a plain word — the
    word IS a protected root, or its first still-active glob readdirs one — because refusing only
    expansions whose whole result is a protected root left the composition ``{/dbfs,/tmp}/data*``
    (which expands to ``/dbfs/data*``, a mount-root readdir) invisible.
    """
    for expanded, active in _brace_alternatives(token, active_metachars):
        if _is_mount_root(expanded) or _is_fs_root(expanded):
            return expanded, expanded
        parent = _active_glob_parent(expanded, active)
        if parent is not None and (_is_mount_root(parent) or _is_fs_root(parent)):
            return expanded, parent
    return None


def _decode_ansi_c_literal(text: str, start: int) -> tuple[str, int]:
    """Decode one shell ``$'…'`` literal starting just after the opening quote.

    This is intentionally a string decoder, not a shell invocation. It covers Bash's common named,
    octal, hexadecimal, and Unicode escapes; unknown escapes retain their backslash so the analyzer
    does not invent a protected path that the shell would not produce.
    """
    decoded: list[str] = []
    i, n = start, len(text)
    named = {
        "a": "\a",
        "b": "\b",
        "e": "\x1b",
        "E": "\x1b",
        "f": "\f",
        "n": "\n",
        "r": "\r",
        "t": "\t",
        "v": "\v",
        "\\": "\\",
        "'": "'",
        '"': '"',
    }
    while i < n:
        ch = text[i]
        if ch == "'":
            return "".join(decoded), i + 1
        if ch != "\\" or i + 1 >= n:
            decoded.append(ch)
            i += 1
            continue
        nxt = text[i + 1]
        if nxt in named:
            decoded.append(named[nxt])
            i += 2
            continue
        if nxt == "\n":
            i += 2
            continue
        if nxt in "01234567":
            end = i + 2
            while end < min(i + 5, n) and text[end] in "01234567":
                end += 1
            decoded.append(chr(int(text[i + 1 : end], 8)))
            i = end
            continue
        width = 2 if nxt == "x" else 4 if nxt == "u" else 8 if nxt == "U" else 0
        if width:
            digits = text[i + 2 : i + 2 + width]
            if digits and len(digits) == width and all(c in "0123456789abcdefABCDEF" for c in digits):
                try:
                    decoded.append(chr(int(digits, 16)))
                except ValueError:
                    decoded.append(f"\\{nxt}{digits}")
                i += 2 + width
                continue
        decoded.extend(("\\", nxt))
        i += 2
    return "".join(decoded), n


# --------------------------------------------------------------------------------------
# Shell vocabulary
# --------------------------------------------------------------------------------------

#: Commands that ALWAYS descend a tree. ``ag``/``ack``/``ucg``/``pt``/``ncdu`` earn their place the
#: same way ``rg`` does: ``ag foo /dbfs`` is byte-for-byte the shape of ``rg foo /dbfs``, and a
#: vocabulary that holds one but not the other refuses a walk based on which binary the model reached
#: for. ``tar``/``zip`` are here because archiving a directory IS a full recursive readdir of it.
_ALWAYS_RECURSIVE = {
    "find",
    "bfs",
    "fd",
    "fdfind",
    "du",
    "tree",
    "rg",
    "ripgrep",
    "ag",
    "ack",
    "ack-grep",
    "ucg",
    "pt",
    "ncdu",
    "tar",
    "zip",
}
_GREP_FAMILY = {"grep", "egrep", "fgrep", "rg", "ripgrep", "ag", "ack", "ack-grep", "ucg", "pt"}
#: Commands that readdir/stat a directory operand without descending.
_LISTERS = {"ls", "dir", "vdir", "stat", "wc", "find", "bfs", "fd", "fdfind", "du", "tree", "ncdu"}
#: Tools whose FIRST non-flag operand is a pattern, not a path.
_PATTERN_FIRST = {"rg", "ripgrep", "grep", "egrep", "fgrep", "fd", "fdfind", "ag", "ack", "ack-grep", "ucg", "pt"}
#: Bulk copiers/permission-setters: one recursion flag away from a full readdir of a mount subtree.
#: ``cp -r /dbfs/x /tmp`` ("copy the dataset locally so I can work on it") is the most natural
#: thing a data specialist does and generates exactly the traffic ``du -sh /dbfs/x`` does.
_RECURSIVE_WITH_FLAG = {"cp", "rsync", "scp", "chmod", "chown", "chgrp", "rclone"}
_FIND_FAMILY = {"find", "bfs"}
_SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
_PYTHON = {"python", "python3", "python2", "ipython", "pypy", "pypy3"}

#: Shell keywords / operators that never name a command.
_KEYWORDS = {
    "if",
    "then",
    "elif",
    "else",
    "fi",
    "do",
    "done",
    "while",
    "until",
    "for",
    "in",
    "select",
    "function",
    "{",
    "}",
    "!",
    "--",
    "",
    "&&",
    "||",
    "|",
}

#: Wrappers stripped before the command word is read. ``timeout`` is in here because it does NOT
#: mitigate the hazard: ``timeout 5 ls /dbfs`` wedges permanently, D-state ignoring the signal.
#: The value maps each wrapper to its VALUE-taking flags, so a flag argument is never read as a path.
_WRAPPERS: dict[str, set[str]] = {
    "timeout": {"-s", "-k", "--signal", "--kill-after"},
    "env": {"-u", "-C", "-S", "--unset", "--chdir", "--split-string"},
    "nice": {"-n", "--adjustment"},
    "ionice": {"-c", "-n", "-p"},
    "stdbuf": {"-i", "-o", "-e"},
    "sudo": {"-u", "-g", "-p", "-C", "-U", "--user", "--group", "--prompt"},
    "doas": {"-u"},
    "xargs": {
        "-I",
        "-n",
        "-P",
        "-d",
        "-a",
        "-s",
        "-E",
        "-e",
        "-L",
        "--max-args",
        "--max-procs",
        "--delimiter",
        "--arg-file",
        "--max-chars",
        "--replace",
        "--max-lines",
    },
    "nohup": set(),
    "setsid": set(),
    "command": set(),
    "time": set(),
    "exec": set(),
    "builtin": set(),
}

#: Per-tool flags that consume the NEXT token, so ``grep -e /dbfs/x file`` never reads the
#: pattern as a path and ``find -newer /etc/hosts`` never reads the reference file as a search root.
_TOOL_VALUED: dict[str, set[str]] = {
    "grep": {
        "-e",
        "-f",
        "-m",
        "-A",
        "-B",
        "-C",
        "-d",
        "-D",
        "--include",
        "--exclude",
        "--exclude-dir",
        "--regexp",
        "--file",
        "--binary-files",
        "--devices",
        "--directories",
        "--label",
    },
    "rg": {
        "-e",
        "-f",
        "-g",
        "-t",
        "-T",
        "-m",
        "-A",
        "-B",
        "-C",
        "-M",
        "-j",
        "-E",
        "--glob",
        "--iglob",
        "--type",
        "--type-not",
        "--max-count",
        "--max-depth",
        "--regexp",
        "--file",
        "--sort",
        "--threads",
        "--encoding",
        "--color",
        "--context",
        "--max-filesize",
    },
    "fd": {
        "-e",
        "-E",
        "-t",
        "-d",
        "-j",
        "-x",
        "-X",
        "--max-depth",
        "--min-depth",
        "--exact-depth",
        "--exclude",
        "--extension",
        "--type",
        "--threads",
        "--max-results",
        "--size",
        "--maxdepth",
        "--mindepth",
        "--format",
    },
    "du": {
        "-d",
        "-t",
        "-B",
        "-X",
        "--max-depth",
        "--exclude",
        "--threshold",
        "--block-size",
        "--exclude-from",
        "--files0-from",
    },
    "ls": {
        "-w",
        "-I",
        "-T",
        "--width",
        "--ignore",
        "--tabsize",
        "--block-size",
        "--time-style",
        "--format",
        "--hide",
        "--quoting-style",
    },
    "tree": {"-L", "-P", "-I", "-o", "--filelimit", "--charset", "--timefmt", "--sort"},
    "wc": {"--files0-from"},
    "stat": {"-c", "--format", "--printf"},
    # `tar -czf out.tgz /dbfs/x`: -f's value is the ARCHIVE, never a walk root. The cluster form
    # (`-czf`) is handled in _split_operands, which is why only the bare spellings appear here.
    "tar": {"-f", "--file", "-C", "--directory", "-X", "--exclude-from", "-b", "--blocking-factor"},
    "zip": {"-x", "-i", "-t", "-tt", "-n", "-b"},
    "rsync": {"-e", "--exclude", "--include", "--filter", "--files-from", "--rsh", "--bwlimit"},
    "cp": {"--backup", "-S", "--suffix", "-t", "--target-directory"},
    "chmod": {"--reference"},
    "chown": {"--reference"},
}
# `--color`/`--colour` are DELIBERATELY absent above. Unlike every other entry they take an OPTIONAL
# argument, so treating them as value-taking made `ls --color /dbfs` swallow the mount path as the
# flag's value and return ALLOW — a one-token bypass of the load-bearing gate. The `--color=auto`
# spelling still parses, via the `=` branch in _split_operands. `rg` keeps its `--color` (mandatory
# value there); note `--context` is listed for rg and takes a value in every spelling.
_TOOL_VALUED["egrep"] = _TOOL_VALUED["fgrep"] = _TOOL_VALUED["grep"]
_TOOL_VALUED["ripgrep"] = _TOOL_VALUED["rg"]
_TOOL_VALUED["fdfind"] = _TOOL_VALUED["fd"]

#: ``fd`` flags whose VALUE is a search root.
_FD_PATH_FLAGS = {"--search-path", "--base-directory"}

#: ``find``/``bfs`` predicates taking no value. Anything else ``-flagged`` is assumed to consume the
#: next token, so a predicate argument is never mistaken for a search root.
_FIND_VALUELESS = {
    "-print",
    "-print0",
    "-delete",
    "-ls",
    "-depth",
    "-d",
    "-xdev",
    "-mount",
    "-follow",
    "-noleaf",
    "-daystart",
    "-prune",
    "-not",
    "-a",
    "-o",
    "-and",
    "-or",
    "-L",
    "-H",
    "-P",
    "-E",
    "-X",
    "-x",
    "-s",
    "-empty",
    "-nouser",
    "-nogroup",
    "-readable",
    "-writable",
    "-executable",
}

_MAX_DEPTH = 4  # recursion budget for `bash -c` / $(...) nesting

_REDIRECT = "\x00REDIR"  # sentinel token: the following token is a redirect target, not an operand
_SUBST = "\x00SUBST"  # sentinel token: a command substitution's opaque result, standing in place
_FUNCDEF = "\x00FUNCDEF"  # sentinel token: the preceding word was a POSIX `f()` definition header
#: Sentinels are analyzer bookkeeping, never words the shell would expand or execute.
_SENTINELS = frozenset({_REDIRECT, _SUBST, _FUNCDEF})


# --------------------------------------------------------------------------------------
# Lexer — quote-aware, produces command segments of (token, was_quoted)
# --------------------------------------------------------------------------------------


def _lex(text: str) -> list[list[_ShellToken]]:
    """Split a shell string into quote-aware command tokens.

    Quote awareness is the reason this is a lexer and not a regex: a quoted ``|`` inside
    ``rg 'foo|bar' /dbfs/x`` would otherwise split the command ahead of its path operand and hide
    the walk, while ``mount | grep /dbfs`` would be read as one command and hard-denied.

    A command substitution (``$(...)``, backticks, ``<(...)``, a ``(...)`` subshell) opens a NESTED
    SCOPE rather than terminating the enclosing command. That distinction is load-bearing, and the
    first cut got it wrong: treating the substitution as a segment terminator re-attached everything
    after it to the INNER command word, so ``find $(pwd) /dbfs -name x`` lexed as ``find`` and
    then ``pwd /dbfs -name x`` — the mount path judged against ``pwd``, which is in no vocabulary,
    and the walk allowed. The inner text still becomes its own segment; the outer command keeps its
    word and its remaining operands, with the substitution standing in as one opaque token.

    Heredoc BODIES are dropped (the delimiter line is found and skipped). They are inert data as far
    as this guard can tell, and scanning them produced false positives on exactly the text this
    branch ships: a persona prompt written to a file with ``cat > notes.md <<'EOF'`` quotes
    ``find /`` and ``ls /dbfs`` as the things NOT to do. The accepted cost is the matching false
    negative (``python <<EOF`` … ``EOF``), already listed among the module's known limits.

    Each token is ``(text, fully_quoted, active_metachar_positions)``. The per-character metadata is
    load-bearing for partially quoted words: in ``/Vol"umes"/*`` the mount spelling is partly quoted
    but the ``*`` is still active, while in ``/dbfs/"*"`` it is not.
    """
    segments: list[list[_ShellToken]] = []
    current: list[_ShellToken] = []
    # Each entry is (outer tokens, outer quote state, closing delimiter) for one open substitution.
    stack: list[tuple[list[_ShellToken], str, str]] = []
    heredocs: list[str] = []
    buf: list[str] = []
    quoted = False
    unquoted = False
    active_metachars: set[int] = set()
    started = False  # distinguishes an empty token ('' / "") from no token at all
    state = "N"  # N normal, S single-quoted, D double-quoted
    i, n = 0, len(text)

    def end_token() -> None:
        nonlocal quoted, unquoted, started
        if started or buf:
            current.append(("".join(buf), quoted and not unquoted, frozenset(active_metachars)))
        buf.clear()
        active_metachars.clear()
        quoted = False
        unquoted = False
        started = False

    def end_segment() -> None:
        end_token()
        if current:
            segments.append(list(current))
        current.clear()

    def open_scope(closer: str) -> None:
        nonlocal state
        end_token()
        stack.append((list(current), state, closer))
        current.clear()
        state = "N"

    def close_scope() -> None:
        nonlocal state
        end_segment()  # the substitution's own text is a command in its own right
        outer, outer_state, _ = stack.pop()
        current.extend(outer)
        current.append((_SUBST, False, frozenset()))  # opaque stand-in keeps operand positions honest
        state = outer_state

    while i < n:
        ch = text[i]
        if state == "S":
            if ch == "'":
                state = "N"
            else:
                buf.append(ch)
            i += 1
            continue
        if state == "D":
            if ch == '"':
                state = "N"
                i += 1
                continue
            if ch == "\\" and i + 1 < n and text[i + 1] in '"\\$`':
                buf.append(text[i + 1])
                i += 2
                continue
            if text[i : i + 2] == "$(":
                open_scope(")")  # a live substitution inside a double-quoted string
                i += 2
                continue
            if ch == "`":
                open_scope("`")
                i += 1
                continue
            buf.append(ch)
            i += 1
            continue
        # --- normal state; two-character forms first
        if text[i : i + 2] == "<<":
            j = i + 2
            if j < n and text[j] == "-":
                j += 1
            if j < n and text[j] == "<":  # `<<<` here-string: a redirect, not a heredoc
                end_token()
                current.append((_REDIRECT, False, frozenset()))
                i = j + 1
                continue
            while j < n and text[j] in " \t":
                j += 1
            k = j
            if k < n and text[k] in "'\"":
                closing = text[k]
                k += 1
                start = k
                while k < n and text[k] != closing:
                    k += 1
                delimiter = text[start:k]
                k += 1
            else:
                while k < n and not text[k].isspace() and text[k] not in ";&|<>()`":
                    k += 1
                delimiter = text[j:k]
            if delimiter:
                heredocs.append(delimiter)
            end_token()
            i = k
            continue
        if text[i : i + 2] in ("$(", "<(", ">("):
            open_scope(")")
            i += 2
            continue
        if text[i : i + 2] == "$'":
            literal, i = _decode_ansi_c_literal(text, i + 2)
            buf.extend(literal)
            quoted = True
            started = True
            continue
        if ch == "'":
            state = "S"
            quoted = True
            started = True
            i += 1
            continue
        if ch == '"':
            state = "D"
            quoted = True
            started = True
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            buf.append(text[i + 1])
            unquoted = True
            started = True
            i += 2
            continue
        if ch == "`":
            if stack and stack[-1][2] == "`":
                close_scope()
            else:
                open_scope("`")
            i += 1
            continue
        if ch == "(":
            # `f() { … }` / `g () { … }` — a POSIX function DEFINITION, not a substitution. Empty
            # parens are the discriminator: a live substitution is spelled `$(`/`` ` ``/`<(`, all
            # handled above, and `word ( )` is not a command anywhere else in the grammar. Opening a
            # scope here is what hid the body — `f()` lexed to the word `f` plus an empty
            # substitution, leaving the segment headed by unknown command `f` with the body's
            # `ls /dbfs` demoted to its operands. A header sentinel keeps the name in command
            # position for the analyzer to skip, so the first BODY command is the one judged.
            close = i + 1
            while close < n and text[close] in " \t":
                close += 1
            pending = bool(buf) or started
            name = "".join(buf) if pending else current[0][0] if len(current) == 1 else ""
            if close < n and text[close] == ")" and name and name not in _SENTINELS and (not current or not pending):
                end_token()
                current.append((_FUNCDEF, False, frozenset()))
                i = close + 1
                continue
            open_scope(")")
            i += 1
            continue
        if ch == ")":
            if stack and stack[-1][2] == ")":
                close_scope()
            else:
                end_token()
            i += 1
            continue
        if ch == "\n" and heredocs:
            end_segment()
            i += 1
            while heredocs and i <= n:  # consume each pending body up to its delimiter line
                delimiter = heredocs.pop(0)
                while i < n:
                    newline = text.find("\n", i)
                    line = text[i:newline] if newline != -1 else text[i:]
                    nxt = (newline + 1) if newline != -1 else n
                    i = nxt
                    if line.strip("\t ") == delimiter:
                        break
            continue
        if ch in ";&|\n":
            end_segment()
            i += 1
            while i < n and text[i] in ";&|\n":
                i += 1
            continue
        if ch in "<>":
            # `2>/dev/null`: a pure-digit token before the operator is a file descriptor
            if started and buf and all(c.isdigit() for c in buf):
                buf.clear()
                active_metachars.clear()
                quoted = False
                unquoted = False
                started = False
            else:
                end_token()
            while i < n and text[i] in "<>":
                i += 1
            if i < n and text[i] == "&":
                i += 1
                while i < n and text[i].isdigit():
                    i += 1
                continue  # `>&1`: no target token follows
            current.append((_REDIRECT, False, frozenset()))
            continue
        if ch in " \t\r":
            end_token()
            i += 1
            continue
        if ch in _ACTIVE_SHELL_METACHARS:
            active_metachars.add(len(buf))
        buf.append(ch)
        unquoted = True
        started = True
        i += 1
    end_segment()
    while stack:  # unterminated substitution: still analyse whatever the outer scopes held
        outer, _outer_state, _closer = stack.pop()
        if outer:
            segments.append(outer)
    return segments


def _strip_redirect_targets(tokens: list[_ShellToken]) -> list[_ShellToken]:
    """Drop redirect sentinels and the token each one consumes.

    ``> /dbfs/out.txt`` is a write sink, not a walk — one file create, the allowed class.
    """
    kept: list[_ShellToken] = []
    skip = False
    for token, was_quoted, active_metachars in tokens:
        if skip:
            skip = False
            continue
        if token == _REDIRECT:
            skip = True
            continue
        kept.append((token, was_quoted, active_metachars))
    return kept


# --------------------------------------------------------------------------------------
# Operand extraction
# --------------------------------------------------------------------------------------


def _split_operands(cmd: str, rest: list[_ShellToken]) -> tuple[list[str], list[str], list[str]]:
    """Return ``(positional operands, flag-supplied paths, flag tokens)``.

    The three-way split is load-bearing for ``fd``: ``--search-path`` supplies a search root, but the
    pattern-first rule drops the first POSITIONAL operand. Folding the two together would let
    ``fd --search-path /dbfs/scigent gmt`` lose its mount path to the pattern rule.
    """
    flags = [t for t, q, _active in rest if not q and t.startswith("-") and t != "-"]
    operands: list[str] = []
    flag_paths: list[str] = []

    if cmd in _FIND_FAMILY:
        i = 0
        while i < len(rest):
            token, was_quoted, _active = rest[i]
            if not was_quoted and token in ("(", ")", "!", ","):
                i += 1
                continue
            if not was_quoted and token.startswith("-") and token != "-":
                if token in _FIND_VALUELESS or "=" in token or re.fullmatch(r"-O[0-3]", token):
                    i += 1
                elif i + 1 < len(rest) and (_is_mount_path(rest[i + 1][0]) or _is_fs_root(rest[i + 1][0])):
                    # Unknown find options are not allowed to erase a protected absolute operand.
                    # It may be a predicate value rather than a search root, but conservatively
                    # retaining it is safer than treating an unfamiliar grammar as proof of scope.
                    operands.append(rest[i + 1][0])
                    i += 2
                else:
                    i += 2
                continue
            operands.append(token)
            i += 1
        return operands, flag_paths, flags

    valued = _TOOL_VALUED.get(cmd, set())
    i = 0
    end_of_flags = False
    while i < len(rest):
        token, was_quoted, _active = rest[i]
        if not end_of_flags and not was_quoted and token == "--":
            end_of_flags = True
            i += 1
            continue
        if not end_of_flags and not was_quoted and token.startswith("-") and token != "-":
            flag = token.split("=", 1)[0]
            # `tar -czf out.tgz /dbfs/x`: the archive rides in a CLUSTER ending in f, so the
            # exact-token table cannot see it. Consume the value when the cluster carries `f`, which
            # also correctly drops the archive being READ in `tar -xzf /dbfs/a/b.tgz -C /tmp`.
            if cmd in ("tar", "zip") and re.match(r"^-[A-Za-z]*f$", token):
                i += 2
                continue
            if cmd in ("fd", "fdfind") and flag in _FD_PATH_FLAGS:
                if "=" in token:
                    flag_paths.append(token.split("=", 1)[1])
                elif i + 1 < len(rest):
                    flag_paths.append(rest[i + 1][0])
                    i += 1
            elif cmd in _GREP_FAMILY and re.match(r"^-[ef].+", token):
                # GNU grep-family attached short values: `-ePATTERN` / `-fPATTERNS`.
                pass
            elif flag in valued and "=" not in token:
                i += 2
                continue
            i += 1
            continue
        operands.append(token)
        i += 1
    return operands, flag_paths, flags


#: Depth-limit flags whose value makes a "recursive" tool touch at most one directory level.
_DEPTH_FLAGS = {
    "find": ("-maxdepth",),
    "bfs": ("-maxdepth", "-depth"),
    "fd": ("--max-depth", "--maxdepth", "-d", "--exact-depth"),
    "fdfind": ("--max-depth", "--maxdepth", "-d", "--exact-depth"),
    "rg": ("--max-depth", "--maxdepth"),
    "ripgrep": ("--max-depth", "--maxdepth"),
    "tree": ("-L",),
}


def _shallow_depth(cmd: str, rest: list[_ShellToken]) -> bool:
    """Whether an explicit depth limit caps this walk at one directory level (string parse only)."""
    names = _DEPTH_FLAGS.get(cmd)
    if not names:
        return False
    for position, (token, was_quoted, _active) in enumerate(rest):
        if was_quoted:
            continue
        name, _, inline = token.partition("=")
        if name not in names:
            continue
        value = inline if inline else (rest[position + 1][0] if position + 1 < len(rest) else "")
        if value.isdigit() and int(value) <= 1:
            return True
    return False


def _option_value(rest: list[_ShellToken], names: set[str]) -> list[str]:
    """Return constant values supplied to the named options, inline or in the next token."""
    values: list[str] = []
    for position, (token, was_quoted, _active) in enumerate(rest):
        if was_quoted:
            continue
        name, separator, inline = token.partition("=")
        if name not in names:
            attached_name = next(
                (
                    candidate
                    for candidate in names
                    if candidate.startswith("-")
                    and not candidate.startswith("--")
                    and token.startswith(candidate)
                    and token != candidate
                ),
                None,
            )
            if attached_name is not None:
                values.append(token[len(attached_name) :])
            continue
        if separator:
            values.append(inline)
        elif position + 1 < len(rest):
            values.append(rest[position + 1][0])
    return values


def _protected_cwd_option(cmd: str, rest: list[_ShellToken]) -> str | None:
    """Protected cwd established by a known cwd-changing option, if any."""
    names = {"-C", "--chdir"} if cmd == "env" else {"-C", "--directory"} if cmd == "tar" else set()
    for path in _option_value(rest, names):
        if _is_mount_path(path) or _is_fs_root(path):
            return path
    return None


def _grep_has_explicit_pattern(flags: list[str]) -> bool:
    return any(
        flag.split("=", 1)[0] in ("-e", "-f", "--regexp", "--file", "--files", "--type-list")
        or re.match(r"^-[ef].+", flag)
        for flag in flags
    )


# --------------------------------------------------------------------------------------
# The shell analyzer
# --------------------------------------------------------------------------------------


def _analyze_shell(text: str, depth: int) -> str | None:
    """Return a deny reason for the first hazardous segment in ``text``, else ``None``."""
    if depth > _MAX_DEPTH:
        return f"shell analysis nesting limit ({_MAX_DEPTH}) exceeded"
    for segment in _lex(text):
        hit = _analyze_segment(segment, depth)
        if hit:
            return hit
    return None


def _analyze_segment(segment: list[_ShellToken], depth: int) -> str | None:
    if not segment:
        return None
    snippet = " ".join(token for token, _quoted, _active in segment if token not in (_REDIRECT, _FUNCDEF))[:120]

    # Shell expansion happens before redirects are opened or the command runs. Scan the ORIGINAL
    # segment so `cat < /dbfs/*` cannot lose the path with the redirect target, and use the first
    # active metacharacter's parent rather than the literal prefix itself: `/dbfs/data*` reads
    # `/dbfs`, whereas `/dbfs/catalog/*` reads only the named catalog directory.
    for index, (token, _was_quoted, active_metachars) in enumerate(segment):
        if token in _SENTINELS:
            continue
        if index and token.startswith("/"):
            parent = _active_glob_parent(token, active_metachars)
            if parent is not None and (_is_mount_root(parent) or _is_fs_root(parent)):
                return f"shell glob `{token}` expands by reading the protected root `{parent}`: {snippet}"
        # Deliberately NOT gated on a leading `/` or on operand position: `{/dbfs,/tmp}` puts the
        # mount literal inside the braces, so the word starts with `{`, and the whole word can be the
        # brace (`{/dbfs,/tmp}/data*` as a command). Brace expansion runs before either.
        brace = _brace_expansion_hit(token, active_metachars)
        if brace is not None:
            expanded, root = brace
            return f"shell brace `{token}` expands to `{expanded}`, which reads the protected root `{root}`: {snippet}"

    tokens = _strip_redirect_targets(segment)
    if not tokens:
        return None

    index = 0
    total = len(tokens)
    while index < total:
        token, was_quoted, _active = tokens[index]
        if not was_quoted and token == "function":
            # `function f { command; }` — the body is executable shell syntax, not an opaque
            # declaration. Skip the declaration header so the first body command is judged.
            index += 2
            if index < total and tokens[index][0] == "{":
                index += 1
            continue
        if not was_quoted and index + 1 < total and tokens[index + 1][0] == _FUNCDEF:
            # `f() { command; }` — the POSIX spelling of the same declaration, and the one
            # POSIX-trained output actually produces. Skip the header exactly as the `function`
            # branch does; the lexer has already marked it, since at token level a definition and a
            # command substitution are otherwise identical.
            index += 2
            if index < total and tokens[index][0] == "{":
                index += 1
            continue
        if not was_quoted and (token in _KEYWORDS or re.match(r"^[A-Za-z_][A-Za-z_0-9]*=", token)):
            index += 1
            continue
        base = token.rsplit("/", 1)[-1] if not was_quoted else token

        if base in _SHELLS and not was_quoted:
            # `bash -c '<command>'` / `timeout N bash -c '<command>'` — both shapes appeared live.
            for j in range(index + 1, total):
                inner, inner_quoted, _inner_active = tokens[j]
                if not inner_quoted and re.match(r"^-[a-zA-Z]*c$", inner):
                    k = j + 1
                    while k < total and tokens[k][0] == "--":
                        k += 1
                    if k >= total:
                        return None
                    # JOIN the remainder rather than reading tokens[k] alone. Quoted at a shell
                    # (`bash -c 'ls /dbfs'`) the command is one token and the join is a no-op; but
                    # `subprocess.run(['bash','-c','ls /dbfs'])` reaches here as an argv already
                    # flattened to `bash -c ls /dbfs`, where reading one token sees only `ls`.
                    # Trailing tokens are $0/$@ positional params — harmless to include.
                    return _analyze_shell(" ".join(t for t, _q, _a in tokens[k:]), depth + 1)
            return None

        if base == "eval" and not was_quoted:
            return _analyze_shell(" ".join(t for t, _q, _a in tokens[index + 1 :]), depth + 1)

        if base in _WRAPPERS and not was_quoted:
            index += 1
            while index < total:
                token, was_quoted, _active = tokens[index]
                flag = token.split("=", 1)[0]
                env_cwd_flag = (
                    flag
                    if flag in {"-C", "--chdir"}
                    else "-C"
                    if base == "env" and token.startswith("-C") and token != "-C"
                    else None
                )
                if not was_quoted and base == "env" and env_cwd_flag is not None:
                    if "=" in token:
                        path = token.split("=", 1)[1]
                    elif token.startswith("-C") and token != "-C":
                        path = token[2:]
                    else:
                        path = tokens[index + 1][0] if index + 1 < total else ""
                    if _is_mount_path(path) or _is_fs_root(path):
                        return f"`env {env_cwd_flag}` changes cwd to protected path `{path}`: {snippet}"
                    index += 1 if "=" in token or token != env_cwd_flag else 2
                elif not was_quoted and token.startswith("-") and "=" not in token and flag in _WRAPPERS[base]:
                    index += 2
                elif not was_quoted and (
                    token.startswith("-")
                    or re.match(r"^[A-Za-z_][A-Za-z_0-9]*=", token)
                    or re.match(r"^[0-9]+(\.[0-9]+)?[smhd]?$", token)  # timeout's duration
                ):
                    index += 1
                else:
                    break
            continue
        break

    if index >= total:
        return None

    command_token, command_quoted, _command_active = tokens[index]
    cmd = command_token.rsplit("/", 1)[-1] if not command_quoted else command_token
    rest = tokens[index + 1 :]

    # `cd`/`pushd` into a mount — or to `/` — makes every later pathless command touch what string
    # analysis can no longer see. `cd /` matters as much as `cd /dbfs`: after it, a bare
    # `find . -name x` is a full root walk that reads as a scoped relative search.
    if cmd in ("cd", "pushd") and not command_quoted:
        for token, was_quoted, _active in rest:
            if was_quoted or not token.startswith("-"):
                if _is_mount_path(token) or _is_fs_root(token):
                    return f"`{cmd} {token}` moves the working directory onto the walk path: {snippet}"
                break
        return None

    # `python -c '<code>'` is a run_python body wearing a shell costume.
    if cmd in _PYTHON and not command_quoted:
        for j, (token, was_quoted, _active) in enumerate(rest):
            if not was_quoted and token == "-c" and j + 1 < len(rest):
                return _analyze_python(rest[j + 1][0], depth + 1)
        return None

    protected_cwd = _protected_cwd_option(cmd, rest)
    if protected_cwd is not None:
        return f"`{cmd}` changes cwd to protected path `{protected_cwd}`: {snippet}"

    if (
        cmd not in _LISTERS
        and cmd not in _GREP_FAMILY
        and cmd not in _ALWAYS_RECURSIVE
        and cmd not in _RECURSIVE_WITH_FLAG
    ):
        return None

    operands, flag_paths, flags = _split_operands(cmd, rest)
    if any(f in ("--version", "--help", "-V") for f in flags):
        return None
    # grep/rg/fd: the first non-flag operand is the PATTERN. `grep '/dbfs' notes.txt` searches a
    # local file for that text; the walk is what matters, not the string. `--files` (and its
    # siblings) take NO pattern, so dropping an operand there would discard the search root itself —
    # `rg --files /dbfs` is exactly how an agent hunts for a data file.
    if cmd in _PATTERN_FIRST and operands and not _grep_has_explicit_pattern(flags):
        operands = operands[1:]
    operands = operands + flag_paths

    # A flag cluster counts when the recursion letter appears ANYWHERE in it, not only last:
    # `grep -rn pattern /` is the most common spelling of the exact hazard this guard exists to stop,
    # and an end-anchored match let it through. Digits are in the class for `ls -1R`. `R` stays
    # case-sensitive for `ls` so `ls -r` (reverse sort) is not mistaken for a recursive walk.
    _cluster = r"^-[A-Za-z0-9]*%s[A-Za-z0-9]*$"
    grep_directory_recursion = any(value == "recurse" for value in _option_value(rest, {"-d", "--directories"})) or any(
        not quoted and re.fullmatch(r"-drecurse", token) for token, quoted, _active in rest
    )
    recursive = (
        cmd in _ALWAYS_RECURSIVE
        or (
            cmd in _GREP_FAMILY
            and (
                grep_directory_recursion
                or any(re.match(_cluster % "[rR]", f) or f in ("--recursive", "--dereference-recursive") for f in flags)
            )
        )
        or (cmd == "ls" and any(re.match(_cluster % "R", f) or f == "--recursive" for f in flags))
        or (
            cmd in _RECURSIVE_WITH_FLAG
            and any(re.match(_cluster % "[rRa]", f) or f in ("--recursive", "--archive") for f in flags)
        )
    )
    # A depth-capped walk of a NAMED subdirectory is the allowed `ls` shape spelled with a different
    # tool (`find /dbfs/main/vision -maxdepth 1 -name '*.csv'`) — same I/O, one readdir. The
    # mount root and `/` still deny below, via the lister rule, so `find / -maxdepth 1` is unaffected.
    if recursive and _shallow_depth(cmd, rest):
        recursive = False

    for operand in operands:
        if not operand.startswith("/"):
            continue
        if recursive and _is_mount_path(operand):
            return f"`{cmd}` walks the FUSE mount at `{operand}`: {snippet}"
        if recursive and _is_fs_root(operand):
            return f"`{cmd}` is rooted at `/`, so it descends into the FUSE mount: {snippet}"
        if cmd in _LISTERS and (_is_mount_root(operand) or _is_fs_root(operand)):
            return f"`{cmd} {operand}` enumerates the mount root: {snippet}"
    return None


# --------------------------------------------------------------------------------------
# The Python analyzer (best-effort — the Bash gate is the load-bearing one)
# --------------------------------------------------------------------------------------

#: Enumeration APIs, matched on the LAST dotted component so every import spelling is covered
#: (``os.walk`` / ``from os import walk`` / ``Path(p).walk``).
_PY_RECURSIVE = {"walk", "fwalk", "rglob", "copytree", "rmtree", "move"}
_PY_SINGLE_LEVEL = {"listdir", "scandir", "iterdir"}
_PY_GLOB = {"glob", "iglob"}
#: Functions that hand a command string to a shell — the same walk through a different door.
_PY_SHELL_OUT = {
    "run",
    "call",
    "check_call",
    "check_output",
    "Popen",
    "system",
    "popen",
    "getoutput",
    "getstatusoutput",
}
#: Stand-in for an f-string's interpolated slot — never a path separator, so it cannot fabricate
#: a mount prefix that the source did not literally contain.
_PY_PLACEHOLDER = "\x00FSTR"

#: Receivers that turn a constant into a filesystem path object.
_PY_PATH_CTORS = {"Path", "PurePath", "PosixPath"}


def _const_str(node: ast.AST | None) -> str | None:
    """The string a node denotes, with an f-string folded to its literal skeleton.

    ``JoinedStr`` matters far more than it looks: a model writes ``f'/dbfs'`` reflexively even
    with nothing to interpolate, so without this fold the verdict on ``os.listdir(f'/dbfs')`` and
    ``os.listdir('/dbfs')`` differed on a stylistic coin flip. Each interpolated slot becomes a
    placeholder, so ``f'/dbfs/{catalog}'`` keeps the literal prefix that decides the verdict.
    """
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.JoinedStr):
        parts = []
        for piece in node.values:
            if isinstance(piece, ast.Constant) and isinstance(piece.value, str):
                parts.append(piece.value)
            else:
                parts.append(_PY_PLACEHOLDER)
        return "".join(parts)
    return None


def _last_attr(func: ast.AST) -> str | None:
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def _receiver_path(func: ast.AST) -> str | None:
    """The constant path a bound call was made on: ``Path('/dbfs').iterdir()`` → ``/dbfs``."""
    if not isinstance(func, ast.Attribute):
        return None
    value = func.value
    if isinstance(value, ast.Call) and _last_attr(value.func) in _PY_PATH_CTORS and value.args:
        return _const_str(value.args[0])
    return None


#: Keyword names the enumeration APIs give their path argument. ``os.walk(top='/')`` is as much a
#: root walk as ``os.walk('/')``, and reading positionals only made the keyword spelling invisible.
_PY_PATH_KEYWORDS = ("path", "top", "pathname", "root_dir", "dirname", "src", "name")


def _first_arg(call: ast.Call) -> str | None:
    if call.args:
        return _const_str(call.args[0])
    for keyword in call.keywords:
        if keyword.arg in _PY_PATH_KEYWORDS:
            return _const_str(keyword.value)
    return None


def _keyword_str(call: ast.Call, name: str) -> str | None:
    for keyword in call.keywords:
        if keyword.arg == name:
            return _const_str(keyword.value)
    return None


def _command_node(call: ast.Call) -> ast.AST | None:
    """The positional command payload or its standard ``args=`` keyword spelling."""
    if call.args:
        return call.args[0]
    return next((keyword.value for keyword in call.keywords if keyword.arg == "args"), None)


def _constant_argv(node: ast.AST | None) -> list[str] | None:
    if not isinstance(node, (ast.List, ast.Tuple)):
        return None
    parts = [_const_str(element) for element in node.elts]
    if not parts or any(part is None for part in parts):
        return None
    return [part for part in parts if part is not None]


def _analyze_shell_out(call: ast.Call, depth: int) -> str | None:
    """Analyze a constant string or argv shell-out without flattening argv element boundaries."""
    payload = _command_node(call)
    literal = _const_str(payload)
    if literal is not None:
        return _analyze_shell(literal, depth + 1)

    argv = _constant_argv(payload)
    if not argv:
        return None
    executable = argv[0].rsplit("/", 1)[-1]
    if executable in _PYTHON and "-c" in argv:
        position = argv.index("-c")
        return _analyze_python(argv[position + 1], depth + 1) if position + 1 < len(argv) else None
    if executable in _SHELLS:
        for position, option in enumerate(argv[1:], start=1):
            if re.fullmatch(r"-[A-Za-z]*c", option):
                return _analyze_shell(argv[position + 1], depth + 1) if position + 1 < len(argv) else None
    # An argv list bypasses shell expansion. Preserve each element as one inactive, unquoted token
    # so option grammar and protected path operands are still judged without fabricating glob I/O.
    return _analyze_segment([(part, False, frozenset()) for part in argv], depth + 1)


def _keyword_true(call: ast.Call, name: str) -> bool:
    for keyword in call.keywords:
        if keyword.arg == name and isinstance(keyword.value, ast.Constant):
            return bool(keyword.value.value)
    return False


def _judge_enumeration(name: str, path: str, *, recursive: bool) -> str | None:
    """The Python half of the same rule the shell half applies."""
    if recursive and (_is_mount_path(path) or _is_fs_root(path)):
        return f"`{name}` walks the FUSE mount at `{path}`"
    if _is_mount_root(path) or _is_fs_root(path):
        return f"`{name}('{path}')` enumerates the mount root"
    return None


def _analyze_python(code: str, depth: int = 0) -> str | None:
    """Return a deny reason for a Python body, else ``None``. Never raises."""
    try:
        # The warnings filter is not cosmetic. ``ast.parse`` emits SyntaxWarning for ordinary
        # model-authored code (an invalid escape such as `'\\d'`), and under `-W error` /
        # PYTHONWARNINGS=error that warning is raised — which the except below would swallow,
        # silently degrading the whole AST half to the blunt text scan. It also keeps the gate from
        # printing warnings to stderr on every analysed body.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(code)
    except Exception:  # noqa: BLE001 — SyntaxError, ValueError (null bytes), RecursionError, …
        return _analyze_python_text(code, depth)

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _last_attr(node.func)
        if name is None:
            continue

        if name in _PY_SHELL_OUT:
            hit = _analyze_shell_out(node, depth)
            if hit:
                return f"`{name}(...)` shells out to a refused command — {hit}"
            continue

        receiver = _receiver_path(node.func)
        if name in _PY_RECURSIVE or name in _PY_SINGLE_LEVEL:
            path = receiver if receiver is not None else _first_arg(node)
            if path is None:
                continue
            hit = _judge_enumeration(name, path, recursive=name in _PY_RECURSIVE)
            if hit:
                return hit
            continue

        if name in _PY_GLOB:
            pattern = _const_str(node.args[0]) if node.args else _keyword_str(node, "pathname")
            if pattern is None:
                continue
            root_dir = _keyword_str(node, "root_dir")
            base = receiver if receiver is not None else root_dir
            path = posixpath.join(base, pattern) if base is not None else pattern
            recursive = "**" in pattern or _keyword_true(node, "recursive")
            head = _glob_head(path)
            hit = _judge_enumeration(name, head.rstrip("/") or "/", recursive=recursive)
            if hit:
                return hit
    return None


#: Fallback for a body that does not parse. Deliberately blunt: an enumeration API name immediately
#: applied to a quoted literal path. A body that fails ``ast.parse`` still executes nothing, but the
#: sandbox is persistent and the model routinely retries a fixed-up version of the same line.
_TEXT_ENUMERATION = re.compile(
    r"\b(?P<name>walk|fwalk|rglob|listdir|scandir|iterdir|glob|iglob|copytree|rmtree)\s*\(\s*"
    r"(?P<quote>['\"])(?P<path>[^'\"]*)(?P=quote)"
)
_TEXT_SHELL_OUT = re.compile(
    r"\b(?P<name>system|popen|run|call|check_call|check_output|Popen|getoutput)\s*\(\s*"
    r"(?P<quote>['\"])(?P<command>[^'\"]*)(?P=quote)"
)


def _analyze_python_text(code: str, depth: int = 0) -> str | None:
    for match in _TEXT_ENUMERATION.finditer(code):
        name = match.group("name")
        path = match.group("path")
        recursive = name in _PY_RECURSIVE or "**" in path
        hit = _judge_enumeration(name, _glob_head(path).rstrip("/") or path, recursive=recursive)
        if hit:
            return hit
    for match in _TEXT_SHELL_OUT.finditer(code):
        hit = _analyze_shell(match.group("command"), depth + 1)
        if hit:
            return f"`{match.group('name')}(...)` shells out to a refused command — {hit}"
    return None


# --------------------------------------------------------------------------------------
# Public API — the two gate entry points
# --------------------------------------------------------------------------------------


def evaluate_bash_scope(command: str) -> Decision:
    """Judge a ``Bash`` command string. Deny on mount enumeration / rooted walks, else ``ALLOW``.

    Fails OPEN on an internal error, matching the house rule for every other Layer-0 policy: a guard
    bug must not break Bash for the whole fleet. The hazard it covers is real but occasional; a
    crash-closed guard is an outage.
    """
    if not isinstance(command, str) or not command.strip():
        return ALLOW
    try:
        hit = _analyze_shell(command, 0)
    except Exception:  # noqa: BLE001 — fail open, house style
        return ALLOW
    return deny(FUSE_SCOPE_REFUSAL.format(hit=hit)) if hit else ALLOW


def evaluate_python_scope(code: str) -> Decision:
    """Judge a ``run_python`` body. Best-effort AST + text analysis; fails OPEN like its sibling."""
    if not isinstance(code, str) or not code.strip():
        return ALLOW
    try:
        hit = _analyze_python(code)
    except Exception:  # noqa: BLE001 — fail open, house style
        return ALLOW
    return deny(FUSE_SCOPE_REFUSAL.format(hit=hit)) if hit else ALLOW

"""Persistent Python sandbox bio tools — execution and session memory.

Provides a module-level PythonSandbox instance that persists variables
across tool calls within a session, plus structured session memory updates.

PythonSandbox and SessionMemory are self-contained copies derived from
autods.execution.cas_sandbox and autods.interactive.memory so that this
module has no external dependencies.
"""

from __future__ import annotations

import gc
import io
import logging
import os
import signal
import sys
import threading
import traceback
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: ``() -> (writable roots, readable roots)`` of the session's reach, read at every ``open``.
ReachRoots = Callable[[], tuple[Sequence[str], Sequence[str]]]

from scigent.bio_tools import _unavailable
from scigent.bio_tools.wrap import bio_tool
from scigent.config import ScigentConfig

# ---------------------------------------------------------------------------
# PythonSandbox (self-contained — no autods dependency)
# ---------------------------------------------------------------------------

_MAX_OUTPUT_CHARS = 10_000
_MAX_FIGURE_ADVISORY_COLLISION_LINES = 50
_LOG = logging.getLogger(__name__)

# Timeout bounds (SOFT-2102). The @bio_tool layer does no arg validation, so the LLM can pass any
# value. We normalize once (before choosing an execution path) so the SIGALRM and thread-join paths
# agree. The lower bound removes the divergent ``timeout<=0`` behavior; the upper bound caps how long
# a run can hold the per-sandbox lock (see ``PythonSandbox.run``). DEFAULT == MAX is deliberate today
# (a caller can only shorten the budget, not extend it past the default); they stay separate knobs so
# a future default below the cap needs no code change. NOTE: on the api-provider dispatch the kernel
# applies its OWN per-tool bound (``config.tool_dispatch_timeout_s``, default 300 s — SOFT-2795), and
# that bound is SMALLER than this cap. So a run that waits on the per-sandbox lock — or simply runs
# longer than 300 s, which this cap explicitly permits — is abandoned host-side and its result
# discarded even though the sandbox itself would have honoured it. SOFT-2795 did not change what the
# model sees here (the hard-coded 300 it replaced already reaped the model's view); it changed only
# that the host thread now genuinely returns there instead of blocking anyway. An acceptable spurious
# timeout under contention, strictly better than the pre-fix namespace corruption; heavy work belongs
# in a run_script subprocess, not a long sandbox run. Reconciling the two bounds is SOFT-2820.
_MIN_TIMEOUT_S = 1
_DEFAULT_TIMEOUT_S = 600
_MAX_TIMEOUT_S = 600


def _normalize_timeout(timeout: Any) -> int:
    """Coerce ``timeout`` to a positive int within ``[_MIN_TIMEOUT_S, _MAX_TIMEOUT_S]``.

    Robust to the malformed values an unvalidated tool arg can carry: numeric strings and floats
    coerce; anything uncoercible (``None``, ``"abc"``, ``[]``) or non-finite (``inf`` →
    ``OverflowError``, ``nan`` → ``ValueError``) falls back to the default rather than raising out
    of the tool.
    """
    try:
        seconds = int(float(timeout))
    except (TypeError, ValueError, OverflowError):
        seconds = _DEFAULT_TIMEOUT_S
    return max(_MIN_TIMEOUT_S, min(seconds, _MAX_TIMEOUT_S))


def _truncate(text: str) -> str:
    if len(text) > _MAX_OUTPUT_CHARS:
        return text[:_MAX_OUTPUT_CHARS] + "\n... (truncated)"
    return text


@dataclass
class SandboxResult:
    """Result of a single code execution in the sandbox."""

    stdout: str = ""
    stderr: str = ""
    figures: list[str] = field(default_factory=list)
    error: str | None = None
    success: bool = True
    figures_uncaptured: int = 0  # count of figures dropped for lack of an artifact dir — surfaced by run_python
    figure_advisories: list[str] = field(default_factory=list)


class _SandboxTimeout(Exception):
    """Raised ONLY by the sandbox's own timeout machinery (SIGALRM / thread-join), never by user
    code. Keeping it distinct from ``TimeoutError`` lets ``run()`` discard state on a real timeout
    while a user-raised ``TimeoutError`` is treated as an ordinary user error (partial state commits).
    """


def _alarm_handler(signum: int, frame: Any) -> None:
    raise _SandboxTimeout("Code execution exceeded timeout")


# ---------------------------------------------------------------------------
# Sandbox hardening — ported from a vetted upstream sandbox fork. exec() is never fully safe, but these
# guards raise the bar: block obvious system-access module imports and jail file
# *writes* to the artifact dir + /tmp. The agent runs in a controlled
# Docker env; this is defense-in-depth, not an airtight jail.
#
# Containment limits (documented intentionally — defense-in-depth, NOT guarantees):
#   - ``os.system``/``os.popen`` remain reachable via the allowed ``os`` import.
#   - The import block (``_make_safe_import``) only intercepts ``__import__``; ``importlib``
#     bypasses it. The write jail (``_make_safe_open``) only guards the builtin ``open()`` bound
#     into the namespace — ``os.open``/``Path.write_text``/``numpy.save``/library writes bypass it.
#   - The timeout cannot KILL a runaway thread or interrupt a C-extension call (numpy/scanpy) that
#     never yields to the interpreter. On the production (threaded) path a timed-out run's thread
#     keeps running; ``run()`` isolates the persistent namespace from it by exec'ing against a copy
#     and discarding that copy on timeout, so name *bindings* can't be corrupted — but a zombie
#     thread can still mutate a pre-existing object in place, poison the shared ``__builtins__``
#     table (recover via ``clear()``), write files under the artifact dir, or emit late
#     matplotlib/stdout that a subsequent run mis-attributes. Close the hard cases at the
#     OS/container layer. SOFT-2124 hardened the containment triage (lazy/race-free singleton,
#     seed-hiding, figure-loss signal, write-jail limits pinned); the real isolation boundary
#     (subprocess/OS-sandbox) that closes these zombie/import/write gaps is tracked in SOFT-2173.
# ---------------------------------------------------------------------------

_BLOCKED_MODULES = frozenset({"subprocess", "shutil", "socket", "http.server", "smtplib", "ctypes", "multiprocessing"})


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _make_safe_import(real_import: Any) -> Any:
    """Wrap ``__import__`` to block system-access modules inside the sandbox."""

    def _safe_import(name: str, *args: Any, **kwargs: Any) -> Any:
        base = name.split(".")[0]
        if name in _BLOCKED_MODULES or base in _BLOCKED_MODULES:
            raise ImportError(
                f"Import of {name!r} is blocked in the SCIGENT sandbox for safety. "
                f"Use a dedicated bio_tool (or run_script) for operations needing system access."
            )
        return real_import(name, *args, **kwargs)

    return _safe_import


def _make_safe_open(write_roots: list[Path], read_roots: list[Path], reach: ReachRoots | None = None) -> Any:
    """Restrict sandbox file I/O: reads under read_roots, writes under write_roots, plus the session's reach."""
    from scigent.kernel.fs_policy import is_protected_write_path
    from scigent.kernel.secret_paths import is_secret_path

    real_open = open
    write_roots = [r.resolve() for r in write_roots]
    read_roots = [r.resolve() for r in read_roots] + write_roots

    def _safe_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if isinstance(file, int):  # stdout/stderr fds used by internal libs
            return real_open(file, mode, *args, **kwargs)
        path = Path(file).expanduser()
        resolved = path.resolve() if path.is_absolute() else (Path.cwd() / path).resolve()
        writes = any(flag in mode for flag in ("w", "a", "x", "+"))
        if is_secret_path(resolved):
            raise PermissionError(f"Sandbox access to a secret path is refused: {resolved}")
        writable, readable = reach() if reach is not None else ((), ())
        extra = [Path(r).resolve() for r in (writable if writes else (*readable, *writable))]
        roots = [*(write_roots if writes else read_roots), *extra]
        if not any(_is_within(resolved, root) for root in roots):
            kind = "writes" if writes else "reads"
            raise PermissionError(
                f"Sandbox file {kind} are restricted to {[str(r) for r in roots]}; refused {resolved}"
            )
        if writes:
            if is_protected_write_path(resolved):
                raise PermissionError(f"Sandbox writes to a protected path are refused: {resolved}")
            resolved.parent.mkdir(parents=True, exist_ok=True)
        return real_open(resolved, mode, *args, **kwargs)

    return _safe_open


class PythonSandbox:
    """Persistent Python execution sandbox.

    Variables set in one ``run()`` call are available in subsequent calls.
    Call ``clear()`` between sessions to reset state.
    """

    def __init__(
        self, artifact_dir: str | None = None, reach: ReachRoots | None = None, *, child: bool = False
    ) -> None:
        self._namespace: dict = {}
        self._artifact_dir = artifact_dir
        self._reach = reach
        self._child = child
        self._call_count = 0
        self._lock = threading.Lock()  # serializes run()/clear(): the copy-in -> exec -> commit section
        self._seed_namespace()

    def _seed_vars(self) -> dict[str, object]:
        """The framework-seeded namespace vars (path helpers the LLM writes outputs against), or an
        empty mapping when no artifact dir is set. Single source of truth for ``_seed_namespace``
        (which writes them into the namespace) and ``get_variables`` (which hides them while unchanged)."""
        if not self._artifact_dir:
            return {}
        return {"ARTIFACT_DIR": self._artifact_dir, "OUTPUT_DIR": Path(self._artifact_dir)}

    def _seed_namespace(self) -> None:
        """(Re)seed the persistent namespace with safe builtins + artifact paths."""
        self._namespace.update(self._seed_vars())
        write_roots, read_roots = self._child_roots() if self._child else self._fixed_roots()
        import builtins as _builtins

        safe_builtins = dict(vars(_builtins))
        safe_builtins["__import__"] = _make_safe_import(_builtins.__import__)
        safe_builtins["open"] = _make_safe_open(write_roots, read_roots, self._reach)
        self._namespace["__builtins__"] = safe_builtins

    def _child_roots(self) -> tuple[list[Path], list[Path]]:
        """A delegated child's fixed roots: only its own private artifact dir; its reach adds the rest."""
        own = [Path(self._artifact_dir)] if self._artifact_dir else []
        return own, []

    def _fixed_roots(self) -> tuple[list[Path], list[Path]]:
        """A root session's fixed ``(write, read)`` roots, before its reach is added."""
        # Jail writes to the artifact dir + /tmp; allow reads from cwd, artifact,
        # /tmp, the SCIGENT home dir, and (when set) the datasets and staged datasets dirs.
        tmp = Path("/tmp")
        write_roots = [Path(self._artifact_dir)] if self._artifact_dir else [Path.cwd()]
        write_roots.append(tmp)
        # Read from the durable artifacts root (session artifacts/reports — possibly a
        # persistent mount) AND the local runtime home, honoring SCIGENT_ARTIFACTS_ROOT /
        # SCIGENT_HOME instead of a hardcoded ~/.scigent.
        cfg = ScigentConfig.from_env()
        read_roots = [Path.cwd(), tmp, cfg.artifacts_root, cfg.scigent_home]
        datasets = os.environ.get("SCIGENT_DATASETS_DIR", "").strip()
        if datasets:
            read_roots.append(Path(datasets))
        # Also read staged datasets from the personal volume when configured. Read
        # SCIGENT_DATASETS_STAGING_DIR directly (no catalog import) to keep the sandbox
        # independent of the catalog module.
        staging = os.environ.get("SCIGENT_DATASETS_STAGING_DIR")
        if staging:
            read_roots.append(Path(staging))
        return write_roots, read_roots

    def run(self, code: str, timeout: int = _DEFAULT_TIMEOUT_S) -> SandboxResult:
        timeout = _normalize_timeout(timeout)
        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        result = SandboxResult()

        # Serialize sandbox runs against each other and against clear(). run_python is dispatched
        # CONCURRENTLY in production — the kernel fans a tool batch onto a ThreadPoolExecutor and the
        # CC worker issues parallel to_thread calls — so without this the copy-in/commit below would
        # be last-writer-wins (concurrent runs erase each other's vars). The lock makes copy-in/commit
        # atomic. It does NOT contain the process-global cwd/stdout swaps: a *different* tool
        # dispatched in the same batch never takes this lock and can observe the chdir'd cwd / swapped
        # stdout during the exec window (a pre-existing process-global footgun, tracked in SOFT-2124).
        # A timed-out daemon thread runs on lock-free after join() returns (it never holds the lock),
        # so it cannot deadlock a later run.
        with self._lock:
            original_cwd = os.getcwd()
            if self._artifact_dir:
                os.makedirs(self._artifact_dir, exist_ok=True)
                os.chdir(self._artifact_dir)

            old_stdout, old_stderr = sys.stdout, sys.stderr
            sys.stdout, sys.stderr = stdout_buf, stderr_buf

            # Exec against a COPY of the namespace. The thread-join timeout cannot kill a runaway
            # thread (see _exec_with_timeout), so on timeout we DISCARD the copy: the still-running
            # thread mutates the throwaway dict, never the persistent namespace a later
            # run/get_variables reads.
            exec_ns = dict(self._namespace)
            discard = False  # only a real sandbox timeout discards; the runaway thread is still alive
            try:
                self._exec_with_timeout(code, exec_ns, timeout)
            except _SandboxTimeout as e:
                discard = True
                result.success = False
                result.error = str(e)
            except (Exception, SystemExit):
                # Every other exit — a user exception, a user-raised TimeoutError, or a user
                # sys.exit() — is a USER error: surface a traceback and commit partial state.
                result.success = False
                result.error = traceback.format_exc()
            finally:
                # Single commit site: a clean finish OR a user error (the exec thread has terminated)
                # commits, preserving partial state up to a user error as before; only a timeout skips.
                if not discard:
                    self._namespace = exec_ns
                sys.stdout, sys.stderr = old_stdout, old_stderr
                os.chdir(original_cwd)

            result.stdout = _truncate(stdout_buf.getvalue())
            result.stderr = _truncate(stderr_buf.getvalue())
            result.figures, result.figures_uncaptured, result.figure_advisories = self._capture_figures()
            self._call_count += 1
        return result

    def get_variables(self) -> dict[str, str]:
        # Value-aware hiding of the framework seeds: skip ARTIFACT_DIR/OUTPUT_DIR only while they
        # still hold their seeded value; a user who reassigns the name is shown their own variable.
        seeded = self._seed_vars()
        variables: dict[str, str] = {}
        for name, obj in self._namespace.items():
            if name.startswith("_"):
                continue
            if name in seeded:
                try:
                    if bool(obj == seeded[name]):
                        continue
                except Exception:
                    # A raising/non-bool ``__eq__`` (numpy ndarray, pandas DataFrame — ``obj == seed``
                    # yields a non-bool and ``bool(...)`` raises "ambiguous truth value"): it's the
                    # user's own var, not the seeded path. Fall through and list it (don't break the
                    # whole enumeration).
                    pass
            try:
                desc = type(obj).__name__
                if hasattr(obj, "shape"):
                    desc += f" shape={obj.shape}"
                elif hasattr(obj, "__len__"):
                    desc += f" len={len(obj)}"
                variables[name] = desc
            except Exception:
                variables[name] = type(obj).__name__
        return variables

    def clear(self) -> None:
        with self._lock:
            # Rebind (not .clear()) so a concurrent lock-free get_variables iterating the old
            # dict is unaffected; the reseed re-installs the safe builtins wiped by the reset.
            self._namespace = {}
            self._call_count = 0
            self._seed_namespace()
            gc.collect()

    @staticmethod
    def _exec_with_timeout(code: str, namespace: dict, timeout: int) -> None:
        if threading.current_thread() is threading.main_thread():
            old_handler = signal.signal(signal.SIGALRM, _alarm_handler)
            signal.alarm(timeout)
            try:
                exec(code, namespace)  # noqa: S102
            finally:
                signal.alarm(0)
                signal.signal(signal.SIGALRM, old_handler)
        else:
            exc_holder: list[BaseException | None] = [None]

            def _target() -> None:
                try:
                    exec(code, namespace)  # noqa: S102
                except (Exception, SystemExit) as e:
                    # Capture SystemExit too (user sys.exit()/exit()/quit()): otherwise the daemon
                    # thread dies and threading SILENTLY ignores SystemExit, so the run would look
                    # like a clean empty success. KeyboardInterrupt is left to propagate (operator signal).
                    exc_holder[0] = e

            thread = threading.Thread(target=_target, daemon=True)
            thread.start()
            thread.join(timeout)
            if thread.is_alive():
                raise _SandboxTimeout(f"Code execution exceeded {timeout}s timeout (thread still running)")
            if exc_holder[0] is not None:
                raise exc_holder[0]

    def _capture_figures(self) -> tuple[list[str], int, list[str]]:
        """Save open figures and return paths, uncaptured count, and quality advisory lines.

        Fast-path guard (SOFT-2124): if the user code never imported ``matplotlib.pyplot`` there can be
        no figures, so return BEFORE importing it — importing pyplot here would load a heavy backend onto
        EVERY run_python call (``artifact_dir`` is None on the host path in production, so this runs even
        for non-plotting code). When figures exist but no artifact dir is configured, close them (so they
        do not accumulate across runs) and report the count so run_python can signal the loss."""
        if "matplotlib.pyplot" not in sys.modules:
            return [], 0, []
        try:
            import matplotlib.pyplot as plt
        except ImportError:
            return [], 0, []

        fig_nums = plt.get_fignums()
        if not fig_nums:
            return [], 0, []
        if not self._artifact_dir:
            # Can't save without an artifact dir. Close so figures do not accumulate across runs, and
            # report the count so the model is told the plots were dropped instead of vanishing silently.
            plt.close("all")
            return [], len(fig_nums), []

        paths: list[str] = []
        advisory_lines: list[str] = []
        try:
            for i, num in enumerate(fig_nums):
                fig = plt.figure(num)
                path = os.path.join(self._artifact_dir, f"figure_{self._call_count}_{i}.png")
                try:
                    fig.savefig(path, dpi=300, bbox_inches="tight")
                except Exception:
                    continue
                paths.append(path)
                try:
                    from scigent.plotting import inspect_figure_layout

                    inspection = inspect_figure_layout(fig)
                    refusal_by_pair = {
                        (collision.left.artist_id, collision.right.artist_id): collision
                        for collision in inspection.refusal_collisions
                    }
                    advisory_by_pair = {
                        (collision.left.artist_id, collision.right.artist_id): collision
                        for collision in inspection.advisory_collisions
                        if (collision.left.artist_id, collision.right.artist_id) not in refusal_by_pair
                    }
                    # Refusal-class pairs (axes_title/suptitle) are what the export path refuses on, and
                    # they sort AFTER annotation/legend ids, so a single merged cap silences them first on
                    # a noisy figure. Emit them first, outside the advisory cap — but under a cap of their
                    # own: title artists are 3 * len(figure.axes) + 1, so their intersecting pairs are
                    # quadratic in panel count and exempting them outright would reopen the unbounded
                    # sandbox-text hole the cap exists to close.
                    sorted_refusal_pairs = sorted(refusal_by_pair)
                    sorted_advisory_pairs = sorted(advisory_by_pair)
                    shown: list[Any] = [
                        refusal_by_pair[pair] for pair in sorted_refusal_pairs[:_MAX_FIGURE_ADVISORY_COLLISION_LINES]
                    ]
                    shown += [
                        advisory_by_pair[pair] for pair in sorted_advisory_pairs[:_MAX_FIGURE_ADVISORY_COLLISION_LINES]
                    ]
                    figure_advisory_lines: list[str] = [
                        f"{path}: {collision.collision_class}: "
                        f"{collision.left.artist_id} intersects {collision.right.artist_id}"
                        for collision in shown
                    ]
                    for label, collision_count in (
                        ("refusal-lines-truncated", len(sorted_refusal_pairs)),
                        ("advisory-lines-truncated", len(sorted_advisory_pairs)),
                    ):
                        if collision_count <= _MAX_FIGURE_ADVISORY_COLLISION_LINES:
                            continue
                        figure_advisory_lines.append(
                            f"{path}: {label}: showing "
                            f"{_MAX_FIGURE_ADVISORY_COLLISION_LINES} of {collision_count} collisions"
                        )
                        _LOG.info(
                            "figure quality advisory lines truncated",
                            extra={
                                "path": path,
                                "label": label,
                                "shown": _MAX_FIGURE_ADVISORY_COLLISION_LINES,
                                "total": collision_count,
                            },
                        )
                    if inspection.advisory_scan_status == "skipped_enrollment_limit":
                        figure_advisory_lines.append(
                            f"{path}: advisory-scan-skipped: {inspection.enrolled_artist_count} "
                            f"enrolled artists exceeds limit {inspection.enrollment_limit}"
                        )
                    advisory_lines.extend(figure_advisory_lines)
                except Exception:  # noqa: BLE001 - quality evidence is deliberately fail-open
                    _LOG.exception("figure advisory inspection failed", extra={"path": path})
        finally:
            plt.close("all")
        return paths, 0, advisory_lines


# ---------------------------------------------------------------------------
# SessionMemory + update_memory_tool (self-contained — no autods dependency)
# ---------------------------------------------------------------------------

_MEMORY_TEMPLATE = """\
# Research Session Memory

## Research Goal
[Not yet defined]

## Active Hypothesis
[No hypothesis yet]

## Verified Facts
[No verified facts yet]

## Key Decisions
[No decisions recorded yet]

## Experiment History
[No experiments run yet]

## Conversation Insights
[No conversation insights yet]
"""

_MEMORY_SECTIONS = [
    "Research Goal",
    "Active Hypothesis",
    "Verified Facts",
    "Key Decisions",
    "Experiment History",
    "Conversation Insights",
]


def _parse_memory(text: str) -> tuple[str, dict[str, str]]:
    """Parse a memory.md into ``(preamble, {section: content})``.

    The six known ``## <section>`` headers are located IN CANONICAL ORDER, each at
    or after the previous one's line. Any ``## …`` line that is not the next
    expected header — including a line that equals a *later* section's header
    recorded inside an earlier section's body — is kept as ordinary content, so a
    multi-line entry never splits or duplicates a section. A section whose header is
    absent is treated as empty.
    """
    lines = text.split("\n")
    positions: dict[str, int] = {}
    cursor = 0
    for name in _MEMORY_SECTIONS:
        header = f"## {name}"
        for i in range(cursor, len(lines)):
            if lines[i].strip() == header:
                positions[name] = i
                cursor = i + 1
                break
    if not positions:
        return text.strip(), {}
    ordered = sorted(positions.items(), key=lambda kv: kv[1])
    preamble = "\n".join(lines[: ordered[0][1]]).strip()
    sections: dict[str, str] = {}
    for j, (name, idx) in enumerate(ordered):
        end = ordered[j + 1][1] if j + 1 < len(ordered) else len(lines)
        sections[name] = "\n".join(lines[idx + 1 : end]).strip()
    return preamble, sections


def _serialize_memory(preamble: str, sections: dict[str, str]) -> str:
    """Render ``(preamble, sections)`` back to memory.md — always all six sections, in order."""
    parts = [preamble.strip() or "# Research Session Memory"]
    for name in _MEMORY_SECTIONS:
        content = sections.get(name, "").strip() or _SECTION_PLACEHOLDERS[name]
        parts.append(f"## {name}\n{content}")
    return "\n\n".join(parts) + "\n"


# Placeholder text per section, derived from the template (single source of truth).
_SECTION_PLACEHOLDERS: dict[str, str] = _parse_memory(_MEMORY_TEMPLATE)[1]


class SessionMemory:
    """Persistent structured memory for a SCIGENT interactive session.

    Backed by an in-memory ``(preamble, {section: content})`` model parsed from and
    serialized to ``<artifact_dir>/memory.md``. Section content is stored verbatim;
    a fresh instance is read from disk on every tool call.
    """

    def __init__(self, artifact_dir: str) -> None:
        if not artifact_dir or not str(artifact_dir).strip():
            raise ValueError("artifact_dir is required and must be a non-empty directory path")
        self._path = Path(artifact_dir) / "memory.md"
        existed = self._path.exists()
        source = self._path.read_text() if existed else _MEMORY_TEMPLATE
        self._preamble, self._sections = _parse_memory(source)
        if not existed:
            self.save()

    def read(self) -> str:
        return _serialize_memory(self._preamble, self._sections)

    def get_section(self, section: str) -> str:
        return self._sections.get(section, "")

    def save(self) -> None:
        # No swallow: a failed write must surface to the caller, never report success.
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(self.read())

    def update_section(self, section: str, content: str) -> None:
        self._sections[section] = content.strip()

    def append_to_section(self, section: str, line: str) -> None:
        existing = self._sections.get(section, "").strip()
        if existing == _SECTION_PLACEHOLDERS.get(section, ""):
            existing = ""  # clear only the template placeholder, never real content
        self._sections[section] = f"{existing}\n{line}".strip() if existing else line.strip()


def _update_memory_tool(
    section: str,
    content: str,
    artifact_dir: str,
    mode: str = "append",
) -> str | dict:
    """``str`` on success, ``_unavailable(...)`` dict on any precondition/write
    failure (SOFT-2592 Finding 1: these three branches were bare failure strings,
    invisible to ``wrap.payload_ok`` (any non-dict is success) -- a telemetry
    defect, since a caller reads a real failure as ``ok: True``. CORRECTED per a
    round-2 adversarial review: NOT a cache-poisoning defect -- all three carried
    an ``Error:``-prefixed line, which ``mcp_server.is_error_payload`` already
    caught (it explicitly names ``update_memory`` in its own docstring), so none
    of the three was ever cached as a false success. Mitigation, not absolution:
    the telemetry misreport is still the exact defect class this epic's other nine
    PRs converted."""
    if section not in _MEMORY_SECTIONS:
        return _unavailable("update_memory", f"Unknown section '{section}'. Valid: {_MEMORY_SECTIONS}")
    if not artifact_dir or not str(artifact_dir).strip():
        return _unavailable("update_memory", "artifact_dir is required and must be a non-empty directory path")
    try:
        mem = SessionMemory(artifact_dir=artifact_dir)
        if mode == "replace":
            mem.update_section(section, content)
        else:
            mem.append_to_section(section, content)
        mem.save()
    except OSError as exc:
        return _unavailable("update_memory", f"failed to write session memory: {exc}")
    return f"Memory updated: {section} ({mode})"


# Per-session sandbox cache — lazily constructed on first use (SOFT-2124 / SOFT-2643).
#
# One ``PythonSandbox`` per session_id, keyed in ``_sandboxes``. Each session gets its own
# persistent namespace + artifact_dir; sessions don't step on each other's ``x = 1`` or write to
# each other's files. Sessions still SHARE process-global state (``cwd``, ``sys.stdout``,
# ``sys.modules``) — real isolation there needs subprocess-per-session, tracked in SOFT-2173.
# Cache eviction is also SOFT-2173's job; today the dict grows with unique session ids.

_sandboxes: dict[str, PythonSandbox] = {}
_sandbox_lock = threading.Lock()  # guards dict access (distinct from each PythonSandbox._lock)


def _get_sandbox() -> PythonSandbox:
    """Return the current session's sandbox, constructing it on first use.

    Reads ``active_session_id`` from the ContextVar (bound by ``ScigentAgent.run_conversation`` at
    the top of each turn and propagated through the tool executor via ``copy_context``); raises
    if unset (dispatch-layer bug or a test missing ``active_session_scope``).

    Double-checked locking: ``run_python`` is dispatched CONCURRENTLY (``asyncio.to_thread`` over
    the tool ``ThreadPoolExecutor``), so an unguarded check-then-set would let two first-callers
    each build a sandbox for the same session — the loser's namespace then orphaned when the
    winner overwrites the dict entry (SOFT-2102's last-writer-wins hole, reopened at
    construction). The lock makes the first build atomic; the ``in`` check keeps the steady state
    lock-free after the entry exists."""
    from scigent.artifacts import resolve_artifact_dir
    from scigent.kernel.session_context import get_active_session_id

    sid = get_active_session_id()
    if not sid:
        raise RuntimeError(
            "run_python sandbox requested without an active session id — "
            "dispatch bug or test missing active_session_scope."
        )
    if sid in _sandboxes:
        return _sandboxes[sid]
    # SOFT-2643: compute the leaf OUTSIDE the lock — ``resolve_artifact_dir`` calls
    # ``get_session_owner`` which is a DB round-trip. Session A's first construction must not
    # serialize session B's first construction on that I/O. Two concurrent first-callers for the
    # same session may both compute a leaf (idempotent, same value); the lock still ensures only
    # one ``PythonSandbox`` lands in the dict.
    leaf = str(resolve_artifact_dir(session_id=sid))
    child = _is_child(sid)
    with _sandbox_lock:
        if sid not in _sandboxes:
            _sandboxes[sid] = PythonSandbox(artifact_dir=leaf, reach=_session_reach(sid), child=child)
        return _sandboxes[sid]


def _is_child(session_id: str) -> bool:
    """Whether ``session_id`` is a delegated child; an unreadable lineage counts as one (fail closed)."""
    from scigent.permissions.access import resolver

    try:
        return resolver().is_child(session_id)
    except Exception:  # noqa: BLE001
        _LOG.warning("run_python: lineage of %s unavailable", session_id, exc_info=True)
        return True


def _session_reach(session_id: str) -> ReachRoots:
    """The session's writable and readable roots (``permissions/access.py``), read per ``open``."""

    def roots() -> tuple[Sequence[str], Sequence[str]]:
        from scigent.permissions.access import resolver

        try:
            res = resolver()
            return res.writable_roots(session_id), res.readable_roots(session_id)
        except Exception:  # noqa: BLE001 - an unreadable reach grants nothing extra
            _LOG.warning("run_python: reach of %s unavailable", session_id, exc_info=True)
            return (), ()

    return roots


def reset_sandbox_for_tests() -> None:
    """Drop every cached sandbox so the next ``_get_sandbox()`` rebuilds fresh (test-only)."""
    with _sandbox_lock:
        _sandboxes.clear()


# ---------------------------------------------------------------------------
# Bio tool functions
# ---------------------------------------------------------------------------


@bio_tool()
def run_python(code: str, timeout: int = _DEFAULT_TIMEOUT_S) -> str:
    """Execute Python code in the persistent sandbox namespace."""
    result = _get_sandbox().run(code, timeout=timeout)
    # Order: stdout, then the failure reason, then stderr (warnings / tqdm / scanpy noise), then
    # figures — so the actionable traceback precedes verbose library stderr. stderr was previously
    # captured then dropped; surface it now (SOFT-2102 F3).
    parts: list[str] = []
    if result.stdout:
        parts.append(result.stdout)
    if result.error:
        parts.append(f"ERROR:\n{result.error}")
    if result.stderr:
        parts.append(f"STDERR:\n{result.stderr}")
    if result.figures:
        parts.append(f"Figures saved: {', '.join(result.figures)}")
    if result.figure_advisories:
        parts.append("Figure quality advisories:\n" + "\n".join(result.figure_advisories))
    if result.figures_uncaptured:
        parts.append(
            f"{result.figures_uncaptured} figure(s) generated but not saved: no artifact directory configured."
        )
    return "\n".join(parts)


@bio_tool()
def get_variables() -> str:
    """Return a description of all current sandbox namespace variables."""
    variables = _get_sandbox().get_variables()
    if not variables:
        return "No variables in namespace."
    lines = [f"  {n}: {d}" for n, d in sorted(variables.items())]
    return "Current namespace variables:\n" + "\n".join(lines)


@bio_tool()
def clear_state() -> str:
    """Reset the sandbox namespace, freeing all stored variables."""
    _get_sandbox().clear()
    return "Sandbox state cleared."


@bio_tool()
def update_memory(section: str, content: str, artifact_dir: str, mode: str = "append") -> str | dict:
    """Update a section of the session memory.md file."""
    return _update_memory_tool(
        section=section,
        content=content,
        artifact_dir=artifact_dir,
        mode=mode,
    )

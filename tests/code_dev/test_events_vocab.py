"""K0: the code-dev event vocabulary is the single home of every ``code_dev.*`` event name."""

from __future__ import annotations

import ast
import inspect
import re
from pathlib import Path

import pytest

from scigent.code_dev import events as E

REPO = Path(__file__).resolve().parents[2]
SCIGENT = REPO / "scigent"
# An event name is a bare dotted identifier; log messages such as "code_dev.buffer: ..." are not.
_EVENT_SHAPE = re.compile(r"code_dev(\.[a-z0-9_]+)+")

PLAN_3_10_EVENTS = {
    "code_dev.attach",
    "code_dev.detach",
    "code_dev.daemon.scale",
    "code_dev.flush",
    "code_dev.flush_failed",
    "code_dev.barrier_wait",
    "code_dev.lock_conflict",
    "code_dev.anchor_reject",
    "code_dev.authority_deny",
    "code_dev.shutdown",
    "code_dev.unclean_shutdown",
}


def test_vocabulary_matches_plan() -> None:
    assert E.ALL_EVENTS == PLAN_3_10_EVENTS
    constants = {
        v for k, v in vars(E).items() if k.isupper() and k != "PREFIX" and isinstance(v, str) and v.startswith(E.PREFIX)
    }
    assert constants == E.ALL_EVENTS


def test_one_helper_per_event() -> None:
    helpers = {n: f for n, f in vars(E).items() if n.startswith("emit_") and callable(f)}
    emitted = set()
    for fn in helpers.values():
        src = inspect.getsource(fn)
        tree = ast.parse(src)
        names = {
            n.args[0].id
            for n in ast.walk(tree)
            if isinstance(n, ast.Call)
            and getattr(n.func, "id", "") == "_emit"
            and n.args
            and isinstance(n.args[0], ast.Name)
        }
        assert len(names) == 1, fn.__name__
        emitted |= {getattr(E, x) for x in names}
    assert emitted == E.ALL_EVENTS
    assert len(helpers) == len(E.ALL_EVENTS)


def _string_literals(path: Path) -> list[tuple[int, str]]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (SyntaxError, UnicodeDecodeError):
        return []
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and _EVENT_SHAPE.fullmatch(node.value):
            out.append((node.lineno, node.value))
    return out


def test_every_code_dev_event_literal_is_in_the_vocabulary() -> None:
    """Structural: any ``"code_dev.<x>"`` literal under scigent/ must be a vocabulary event.

    Dotted module paths (``scigent.code_dev.graph``) do not start with the prefix and are not
    matched; a literal that names a ``code_dev`` subpackage relative to nothing is not expected."""
    offenders = []
    for path in SCIGENT.rglob("*.py"):
        if path == SCIGENT / "code_dev" / "events.py":
            continue
        for lineno, value in _string_literals(path):
            if value not in E.ALL_EVENTS:
                offenders.append(f"{path.relative_to(REPO)}:{lineno}: {value!r}")
    assert not offenders, "undeclared code_dev events:\n" + "\n".join(offenders)


def test_helpers_forward_ids_and_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, dict]] = []
    import scigent.telemetry.events as T

    monkeypatch.setattr(T, "emit", lambda event, **f: seen.append((event, f)))
    E.emit_attach(session_id="s", root="/r", refcount=2)
    E.emit_daemon_scale(root="/r", kind="writer", from_n=0, to_n=1, rate=2.5)
    E.emit_flush(root="/r", regions=3, bytes_=120, ms=1.5)
    E.emit_unclean_shutdown()
    assert seen[0] == (E.ATTACH, {"session_id": "s", "root": "/r", "refcount": 2})
    assert seen[1][0] == E.DAEMON_SCALE and seen[1][1]["from"] == 0 and seen[1][1]["to"] == 1
    assert seen[2] == (E.FLUSH, {"root": "/r", "regions": 3, "bytes": 120, "ms": 1.5})
    assert seen[3] == (E.UNCLEAN_SHUTDOWN, {})


def test_helpers_never_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    import scigent.telemetry.events as T

    def boom(event, **f):  # type: ignore[no-untyped-def]
        raise RuntimeError("sink down")

    monkeypatch.setattr(T, "emit", boom)
    E.emit_shutdown(flushed=1, failed=0, abandoned=0)
    E._emit("code_dev.not_a_thing")  # unknown names are dropped, not raised

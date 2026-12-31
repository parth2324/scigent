"""K0: the ``workspace.*`` telemetry vocabulary is the single home of its event names."""

from __future__ import annotations

import ast
import inspect
import re
from pathlib import Path
from types import ModuleType

import pytest

from scigent.workspace import events as workspace_events

REPO = Path(__file__).resolve().parents[2]
SCIGENT = REPO / "scigent"

PLAN_EVENTS = {
    workspace_events: {
        "workspace.attach",
        "workspace.detach",
        "workspace.daemon.scale",
        "workspace.flush",
        "workspace.flush_failed",
        "workspace.barrier_wait",
        "workspace.lock_conflict",
        "workspace.anchor_reject",
        "workspace.shutdown",
        "workspace.unclean_shutdown",
        "workspace.authority_deny",
    },
}
VOCABULARIES = list(PLAN_EVENTS)


def _ids(mod: ModuleType) -> str:
    return mod.PREFIX.rstrip(".")


@pytest.mark.parametrize("vocab", VOCABULARIES, ids=_ids)
def test_vocabulary_matches_plan(vocab: ModuleType) -> None:
    assert vocab.ALL_EVENTS == PLAN_EVENTS[vocab]
    constants = {
        v
        for k, v in vars(vocab).items()
        if k.isupper() and k != "PREFIX" and isinstance(v, str) and v.startswith(vocab.PREFIX)
    }
    assert constants == vocab.ALL_EVENTS


@pytest.mark.parametrize("vocab", VOCABULARIES, ids=_ids)
def test_one_helper_per_event(vocab: ModuleType) -> None:
    helpers = {n: f for n, f in vars(vocab).items() if n.startswith("emit_") and callable(f)}
    emitted = set()
    for fn in helpers.values():
        tree = ast.parse(inspect.getsource(fn))
        names = {
            n.args[0].id
            for n in ast.walk(tree)
            if isinstance(n, ast.Call)
            and getattr(n.func, "id", "") == "_emit"
            and n.args
            and isinstance(n.args[0], ast.Name)
        }
        assert len(names) == 1, fn.__name__
        emitted |= {getattr(vocab, x) for x in names}
    assert emitted == vocab.ALL_EVENTS
    assert len(helpers) == len(vocab.ALL_EVENTS)


def _string_literals(path: Path, shape: re.Pattern[str]) -> list[tuple[int, str]]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (SyntaxError, UnicodeDecodeError):
        return []
    return [
        (node.lineno, node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and shape.fullmatch(node.value)
    ]


@pytest.mark.parametrize("vocab", VOCABULARIES, ids=_ids)
def test_every_event_literal_is_in_its_vocabulary(vocab: ModuleType) -> None:
    """Structural: any ``"<prefix><x>"`` dotted-identifier literal under scigent/ is a vocabulary event.

    Dotted module paths (``scigent.workspace.buffer``) do not start with the prefix, and log messages
    such as ``"workspace.buffer: ..."`` are not bare identifiers, so neither is matched."""
    shape = re.compile(re.escape(vocab.PREFIX.rstrip(".")) + r"(\.[a-z0-9_]+)+")
    home = Path(vocab.__file__).resolve()
    offenders = [
        f"{path.relative_to(REPO)}:{lineno}: {value!r}"
        for path in SCIGENT.rglob("*.py")
        if path.resolve() != home
        for lineno, value in _string_literals(path, shape)
        if value not in vocab.ALL_EVENTS
    ]
    assert not offenders, f"undeclared {vocab.PREFIX}* events:\n" + "\n".join(offenders)


def test_helpers_forward_ids_and_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, dict]] = []
    import scigent.telemetry.events as T

    monkeypatch.setattr(T, "emit", lambda event, **f: seen.append((event, f)))
    E = workspace_events
    E.emit_attach(session_id="s", root="/r", refcount=2)
    E.emit_daemon_scale(root="/r", kind="writer", from_n=0, to_n=1, rate=2.5)
    E.emit_flush(root="/r", regions=3, bytes_=120, ms=1.5)
    E.emit_unclean_shutdown()
    E.emit_authority_deny(session_id="s", op="write", reason="PROTECTED_PATH")
    assert seen[0] == (E.ATTACH, {"session_id": "s", "root": "/r", "refcount": 2})
    assert seen[1][0] == E.DAEMON_SCALE and seen[1][1]["from"] == 0 and seen[1][1]["to"] == 1
    assert seen[2] == (E.FLUSH, {"root": "/r", "regions": 3, "bytes": 120, "ms": 1.5})
    assert seen[3] == (E.UNCLEAN_SHUTDOWN, {})
    assert seen[4] == (E.AUTHORITY_DENY, {"session_id": "s", "op": "write", "reason": "PROTECTED_PATH"})


@pytest.mark.parametrize("vocab", VOCABULARIES, ids=_ids)
def test_helpers_never_raise(vocab: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    import scigent.telemetry.events as T

    def boom(event, **f):  # type: ignore[no-untyped-def]
        raise RuntimeError("sink down")

    monkeypatch.setattr(T, "emit", boom)
    for event in vocab.ALL_EVENTS:
        vocab._emit(event)
    vocab._emit(vocab.PREFIX + "not_a_thing")  # unknown names are dropped, not raised

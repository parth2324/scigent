"""The step-by-step (mode 0) per-turn budget and bash pool cap, for every session (plan 01 3.7; Q5)."""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from scigent.runtime import autonomy
from scigent.workspace import step_mode
from scigent.workspace.active_dir import Refusal
from scigent.workspace.errors import STEP_MODE_LIMIT, WORKSPACE_ERROR_CODES
from scigent.workspace.step_mode import STEP_LIMITS, StepBudget, StepLimits, normalize_mode, pool_cap, step_limits


def _budget(mode: int | None = 0, **cfg) -> StepBudget:
    return StepBudget(mode_source=lambda _sid: mode, config=SimpleNamespace(**cfg) if cfg else None)


# -- policy table ---------------------------------------------------------------------------------


def test_defaults_match_decisions():
    assert STEP_LIMITS == StepLimits(files=3, writes=20, bash_pool=1)
    assert step_limits(0) is STEP_LIMITS


@pytest.mark.parametrize("mode", [1, 2, 3, None, 4, -1, True, "0", 0.0])
def test_no_limits_outside_mode_zero(mode):
    assert step_limits(mode) is None


def test_normalize_mode():
    assert [normalize_mode(m) for m in (0, 1, 2, 3)] == [0, 1, 2, 3]
    assert normalize_mode(False) is None
    assert normalize_mode(9) is None


def test_config_overrides_object_and_mapping():
    lim = step_limits(0, SimpleNamespace(step_files=5, step_writes=None))
    assert (lim.files, lim.writes, lim.bash_pool) == (5, 20, 1)
    lim = step_limits(0, {"step_writes": 2, "step_bash_pool": 2})
    assert (lim.files, lim.writes, lim.bash_pool) == (3, 2, 2)
    assert step_limits(0, SimpleNamespace()) is STEP_LIMITS


@pytest.mark.parametrize("bad", [0, -1, True, "3", 2.5])
def test_invalid_config_override_raises(bad):
    with pytest.raises(ValueError):
        step_limits(0, {"step_files": bad})


def test_refusal_codes_are_pinned():
    assert STEP_MODE_LIMIT in WORKSPACE_ERROR_CODES
    assert Refusal(STEP_MODE_LIMIT, {"limit": "files"}).limit == "files"
    assert Refusal(STEP_MODE_LIMIT).limit is None


# -- caps -----------------------------------------------------------------------------------------


def test_files_cap_distinct_files():
    b = _budget()
    for key in ("a", "b", "c"):
        assert b.charge("s", "t1", key) is None
    assert b.charge("s", "t1", "a") is None  # same file again: a write, not a new file
    ref = b.charge("s", "t1", "d")
    assert ref is not None and ref.code == STEP_MODE_LIMIT
    assert ref.detail["limit"] == "files"
    assert ref.detail["max"] == 3 and ref.detail["used"] == 3 and ref.detail["requested_new"] == 1
    usage = b.usage("s")
    assert usage.writes == 4 and usage.files == frozenset({"a", "b", "c"})  # refusal consumed nothing


def test_writes_cap():
    b = _budget()
    for _ in range(20):
        assert b.charge("s", "t1", "a") is None
    ref = b.charge("s", "t1", "a")
    assert ref.code == STEP_MODE_LIMIT and ref.detail["limit"] == "writes"
    assert ref.detail == {"limit": "writes", "mode": 0, "max": 20, "used": 20}
    assert b.usage("s").writes == 20


def test_writes_cap_checked_before_files():
    b = _budget(step_writes=1)
    assert b.charge("s", "t", "a") is None
    assert b.charge("s", "t", "b").detail["limit"] == "writes"


def test_config_caps_apply():
    b = _budget(step_files=1, step_writes=2)
    assert b.charge("s", "t", "a") is None
    assert b.charge("s", "t", "b").detail["limit"] == "files"
    assert b.charge("s", "t", "a") is None
    assert b.charge("s", "t", "a").detail["limit"] == "writes"


# -- per-turn reset -------------------------------------------------------------------------------


def test_per_turn_reset():
    b = _budget()
    for key in ("a", "b", "c"):
        assert b.charge("s", 1, key) is None
    assert b.charge("s", 1, "d") is not None
    assert b.charge("s", 2, "d") is None  # new turn: fresh budget
    assert b.usage("s").turn_id == 2 and b.usage("s").files == frozenset({"d"})


def test_late_charge_for_ended_turn_is_refused_and_does_not_reset():
    b = _budget()
    assert b.charge("s", "t1", "a") is None
    assert b.charge("s", "t2", "b") is None
    ref = b.charge("s", "t1", "c")
    assert ref.code == STEP_MODE_LIMIT and ref.detail["limit"] == "turn_ended"
    assert b.usage("s").turn_id == "t2" and b.usage("s").files == frozenset({"b"})


def test_sessions_are_independent():
    b = _budget()
    for key in ("a", "b", "c"):
        assert b.charge("s1", "t", key) is None
    assert b.charge("s2", "t", "d") is None
    assert b.charge("s1", "t", "d") is not None


def test_forget():
    b = _budget()
    b.charge("s", "t", "a")
    b.forget("s")
    assert b.usage("s") is None
    b.forget("never-seen")  # no error


# -- modes 1-3 no-op and mode source ---------------------------------------------------------------


@pytest.mark.parametrize("mode", [1, 2, 3, None])
def test_modes_one_to_three_are_noop(mode):
    b = _budget(mode)
    for i in range(50):
        assert b.charge("s", "t", f"f{i}") is None
    assert b.usage("s") is None  # nothing counted


def test_explicit_mode_overrides_source():
    b = _budget(3)
    for key in ("a", "b", "c"):
        assert b.charge("s", "t", key, mode=0) is None
    assert b.charge("s", "t", "d", mode=0) is not None
    assert b.charge("s", "t", "d") is None  # source says mode 3


def test_default_source_is_the_configured_autonomy_mode(tmp_path, monkeypatch):
    autonomy.install_store(autonomy.ModeStore(tmp_path / "settings" / autonomy.STORE_FILE))
    try:
        b = StepBudget()
        for i in range(10):
            assert b.charge("s", "t", f"f{i}") is None  # nothing configured: no limits
        autonomy.store().set_session("s", 0)
        monkeypatch.setattr(autonomy, "state_db_ancestors", lambda sid: [sid])
        assert step_mode.mode_of("s") == 0
    finally:
        autonomy.install_store(None)
    monkeypatch.setattr(step_mode, "mode_of", lambda sid: 0)
    b2 = StepBudget()
    for key in ("a", "b", "c"):
        assert b2.charge("s", "t", key) is None
    assert b2.charge("s", "t", "d").code == STEP_MODE_LIMIT


def test_failing_mode_source_applies_no_limits():
    def boom(_sid):
        raise RuntimeError("db down")

    b = StepBudget(mode_source=boom)
    for i in range(10):
        assert b.charge("s", "t", f"f{i}") is None


def test_mode_switch_to_zero_mid_turn_counts_from_then():
    mode = {"v": 3}
    b = StepBudget(mode_source=lambda _sid: mode["v"])
    for i in range(10):
        assert b.charge("s", "t", f"x{i}") is None
    mode["v"] = 0
    for key in ("a", "b", "c"):
        assert b.charge("s", "t", key) is None
    assert b.charge("s", "t", "d") is not None


# -- batches (code_refactor) -----------------------------------------------------------------------


def test_charge_batch_counts_one_write_and_every_new_file():
    b = _budget()
    assert b.charge("s", "t", "a") is None
    assert b.charge_batch("s", "t", ["a", "b", "c", "b"]) is None
    u = b.usage("s")
    assert u.writes == 2 and u.files == frozenset({"a", "b", "c"})


def test_charge_batch_all_or_nothing():
    b = _budget()
    assert b.charge("s", "t", "a") is None
    ref = b.charge_batch("s", "t", ["b", "c", "d"])
    assert ref.detail["limit"] == "files" and ref.detail["requested_new"] == 3
    assert b.usage("s").files == frozenset({"a"}) and b.usage("s").writes == 1


def test_check_batch_previews_without_charging():
    b = _budget()
    assert b.check_batch("s", "t", ["a", "b"]) is None
    assert b.usage("s") is None
    assert b.check_batch("s", "t", ["a", "b", "c", "d"]).detail["limit"] == "files"
    b.charge("s", "t1", "a")
    assert b.check_batch("s", "t2", ["b", "c", "d"]) is None  # previews a fresh turn...
    assert b.usage("s").turn_id == "t1"  # ...without starting it
    assert b.check_batch("s", "t9", ["x"], mode=3) is None


# -- argument validation and threads ---------------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [("", "t", "a"), (None, "t", "a"), ("s", None, "a"), ("s", "t", ""), ("s", "t", None)],
)
def test_invalid_arguments_raise(args):
    with pytest.raises(ValueError):
        _budget().charge(*args)


def test_empty_batch_raises():
    with pytest.raises(ValueError):
        _budget().charge_batch("s", "t", [])


def test_concurrent_charges_never_exceed_caps():
    b = _budget(step_files=3, step_writes=20)
    accepted = []
    lock = threading.Lock()

    def worker(i: int) -> None:
        for j in range(10):
            if b.charge("s", "t", f"f{(i + j) % 5}") is None:
                with lock:
                    accepted.append(1)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    u = b.usage("s")
    assert len(accepted) == u.writes <= 20
    assert len(u.files) <= 3


def test_pool_cap_clamps_only_bash_in_step_mode(monkeypatch):
    cap = pool_cap({"step_bash_pool": 2})
    monkeypatch.setattr(step_mode, "mode_of", lambda sid: 0)
    assert (cap("bash", "root"), cap("reader", "root")) == (2, None)
    monkeypatch.setattr(step_mode, "mode_of", lambda sid: 3)
    assert cap("bash", "root") is None

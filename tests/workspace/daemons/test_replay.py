"""DV7: the devd replay simulator (plan 03 3.7) reproduces the chosen constants from its fixture."""

from __future__ import annotations

import importlib.util
import json
import random
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from scigent.workspace.daemons.autoscale import DEFAULT_PARAMS, AutoscaleParams

_REPO = Path(__file__).resolve().parents[3]
_FIXTURES = Path(__file__).resolve().parent / "fixtures"
TRACE_SMALL = _FIXTURES / "trace_small.jsonl"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses resolve annotations through sys.modules
    spec.loader.exec_module(module)
    return module


replay = _load("daemon_replay", _REPO / "scripts" / "daemon_replay.py")
make_trace = _load("devd_make_trace_small", _FIXTURES / "make_trace_small.py")


def _trace(*lines: object, **meta: object):
    rows = [json.dumps({"type": "meta", "version": 1, **meta})] if meta else []
    rows += [json.dumps(x) for x in lines]
    return replay.parse_trace(rows)


def _req(t: float, kind: str = "bash", service_s: float = 1.0, group: str = "g") -> dict[str, object]:
    return {"type": "request", "t": t, "kind": kind, "group": group, "service_s": service_s}


@pytest.fixture(scope="module")
def small():
    return replay.load_trace(TRACE_SMALL)


@pytest.fixture(scope="module")
def tuned(small):
    return {kind: replay.tune(small, kind) for kind in small.kinds()}


# --------------------------------------------------------------------------------------------
# Acceptance: the fixture reproduces the chosen constants
# --------------------------------------------------------------------------------------------


def test_fixture_covers_every_kind_and_pins_chosen(small) -> None:
    assert small.kinds() == ("reader", "writer", "bash")
    for kind in small.kinds():
        assert small.chosen(kind) is not None


@pytest.mark.parametrize("kind", ["reader", "writer", "bash"])
def test_grid_search_reproduces_chosen_constants(small, tuned, kind) -> None:
    res = tuned[kind]
    assert res.evaluated == len(replay.candidates(replay.base_params(small, kind), replay.DEFAULT_GRID[kind]))
    assert res.best.tuned() == small.chosen(kind)
    # The best candidate is strictly better than the incumbent on this trace or is the incumbent.
    assert res.best.cost <= res.incumbent.cost


@pytest.mark.parametrize("kind", ["reader", "writer", "bash"])
def test_calibration_reproduces_shipped_b(small, kind) -> None:
    """Plan 03 3.7 step 4: b = S_median / rho gives the b values DEFAULT_PARAMS ships."""
    assert replay.calibrate_b(small, kind) == pytest.approx(DEFAULT_PARAMS[kind].b, rel=1e-9)


def test_fixture_matches_its_generator(small) -> None:
    """The checked-in fixture is exactly what make_trace_small.py writes (provenance)."""
    rows = make_trace.build()
    regenerated = replay.parse_trace(json.dumps(r) for r in rows)
    assert regenerated.requests == small.requests
    assert dict(regenerated.meta) == dict(small.meta)


def test_cli_check_passes_on_fixture(capsys) -> None:
    assert replay.main([str(TRACE_SMALL), "--kind", "writer", "--check", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["writer"]["matches_chosen"] is True
    assert out["writer"]["calibrated_b"] == pytest.approx(0.03)
    assert out["writer"]["best"]["params"] == make_trace.CHOSEN["writer"]


def test_cli_check_fails_without_or_against_chosen(tmp_path, capsys) -> None:
    trace = tmp_path / "t.jsonl"
    trace.write_text(json.dumps(_req(0.0, "writer", 0.02)) + "\n", encoding="utf-8")
    assert replay.main([str(trace), "--check"]) == 1
    wrong = {"a": 9.0, "b": 9.0, "window_s": 9.0, "down_hold_s": 9.0}
    trace.write_text(
        json.dumps({"type": "meta", "version": 1, "chosen": {"writer": wrong}})
        + "\n"
        + json.dumps(_req(0.0, "writer", 0.02))
        + "\n",
        encoding="utf-8",
    )
    assert replay.main([str(trace), "--check"]) == 1
    assert "check failed for: writer" in capsys.readouterr().err
    assert replay.main([str(trace)]) == 0  # without --check it only reports


# --------------------------------------------------------------------------------------------
# Determinism
# --------------------------------------------------------------------------------------------


def test_simulate_is_deterministic_and_order_independent(small) -> None:
    lines = TRACE_SMALL.read_text(encoding="utf-8").splitlines()
    head, body = lines[:1], lines[1:]
    random.Random(3).shuffle(body)
    shuffled = replay.parse_trace(head + body)
    params = replay.base_params(small, "writer")
    a = replay.simulate(small, "writer", params)
    assert replay.simulate(small, "writer", params) == a
    assert replay.simulate(shuffled, "writer", params) == a


def test_tune_ranking_is_stable(small, tuned) -> None:
    again = replay.tune(small, "reader")
    assert [r.tuned() for r in again.ranking] == [r.tuned() for r in tuned["reader"].ranking]


# --------------------------------------------------------------------------------------------
# Simulator mechanics on hand-built traces
# --------------------------------------------------------------------------------------------


def test_tick_only_first_request_waits_for_tick_plus_spawn() -> None:
    trace = _trace(_req(0.1), tick_s=0.25, spawn_s={"bash": 0.15})
    res = replay.simulate(trace, "bash", replay.base_params(trace, "bash"))
    # Arrival at 0.1, next tick 0.25 spawns a shell, ready at 0.40.
    assert res.requests == 1
    assert res.max_wait_s == pytest.approx(0.30)


def test_decide_on_submit_spawns_at_arrival() -> None:
    trace = _trace(_req(0.1), tick_s=0.25, spawn_s={"bash": 0.15}, decide_on_submit=True)
    res = replay.simulate(trace, "bash", replay.base_params(trace, "bash"))
    assert res.max_wait_s == pytest.approx(0.15)


def test_cost_is_p95_plus_worker_seconds_and_tail_is_charged() -> None:
    trace = _trace(_req(0.0, "reader", 0.01))
    p = replay.base_params(trace, "reader")
    res = replay.simulate(trace, "reader", p)
    assert res.cost == pytest.approx(res.p95_wait_s + replay.COST_PER_WORKER_S["reader"] * res.worker_seconds)
    # One request, rate term ceil(1 + 0.01 * 0.5) = 2 workers until the pool winds down; the idle
    # tail (down_hold, idle_ttl) is charged, so the replay never stops at the last completion.
    assert res.peak_workers == 2
    assert res.worker_seconds > 2 * p.down_hold_s
    assert res.worker_seconds <= 2 * (p.idle_ttl_s + 1.0)


def test_cost_override_from_meta() -> None:
    trace = _trace(_req(0.0, "reader", 0.01), cost_per_worker_s={"reader": 0.0})
    res = replay.simulate(trace, "reader", replay.base_params(trace, "reader"))
    assert res.cost == res.p95_wait_s


def test_writer_outstanding_flush_floor_serves_without_rate_term() -> None:
    trace = _trace(_req(0.0, "writer", 0.02))
    p = replace(replay.base_params(trace, "writer"), a=0.0, b=0.0)
    res = replay.simulate(trace, "writer", p)
    assert res.requests == 1
    assert res.max_wait_s == pytest.approx(0.0)  # floor of one worker at the first tick (t=0)


def test_reader_without_rate_term_relies_on_congestion() -> None:
    trace = _trace(_req(0.0, "reader", 0.005))
    p = replace(replay.base_params(trace, "reader"), a=0.0, b=0.0)
    res = replay.simulate(trace, "reader", p)
    assert res.requests == 1
    # Served at the first tick whose queue age reaches congestion_wait_s (0.05 s): t = 0.25.
    assert res.max_wait_s == pytest.approx(0.25)


def test_busy_worker_is_never_retired_and_backlog_queues() -> None:
    # One shell (max 1) busy for 100 s; a second call queues behind it until it finishes.
    trace = _trace(_req(0.0, service_s=100.0), _req(1.0, service_s=1.0), cores=1)
    p = replay.base_params(trace, "bash")
    assert p.max == 1
    res = replay.simulate(trace, "bash", p)
    assert res.requests == 2
    assert res.max_wait_s == pytest.approx(99.0)
    assert res.peak_workers == 1


def test_groups_are_separate_pools() -> None:
    one = _trace(_req(0.0, service_s=5.0, group="a"), _req(0.0, service_s=5.0, group="a"), cores=1)
    two = _trace(_req(0.0, service_s=5.0, group="a"), _req(0.0, service_s=5.0, group="b"), cores=1)
    p = replay.base_params(one, "bash")
    assert replay.simulate(one, "bash", p).max_wait_s == pytest.approx(5.0)
    res = replay.simulate(two, "bash", p)
    assert res.max_wait_s == pytest.approx(0.0)
    assert res.peak_workers == 2


def test_empty_kind_costs_nothing_and_tie_keeps_incumbent() -> None:
    trace = _trace(_req(0.0, "reader", 0.01))
    res = replay.tune(trace, "bash", {"a": (0.0, 1.0), "b": (1.0, 2.5, 4.0)})
    assert res.best.cost == 0.0
    assert res.best.tuned() == {f: getattr(DEFAULT_PARAMS["bash"], f) for f in replay.TUNED_FIELDS}


def test_tie_prefers_fewest_changed_constants() -> None:
    # b does not change anything for a single reader request (ceil(1 + b * 0.5) = 2 for all b), so
    # every b ties; the incumbent's b must win over the smallest.
    trace = _trace(_req(0.0, "reader", 0.01))
    res = replay.tune(trace, "reader", {"b": (0.001, 0.01, 0.05)})
    assert len({round(r.cost, 9) for r in res.ranking}) == 1
    assert res.best.params.b == DEFAULT_PARAMS["reader"].b


def test_ram_policy_and_cores_set_max() -> None:
    trace = _trace(_req(0.0), cores=2, ram_policy="NO_FANOUT")
    assert replay.base_params(trace, "bash").max == 1
    trace = _trace(_req(0.0), cores=2)
    assert replay.base_params(trace, "bash").max == 2


def test_zero_max_is_refused() -> None:
    trace = _trace(_req(0.0))
    p = replay.base_params(trace, "bash")
    zero = AutoscaleParams(**{**{f: getattr(p, f) for f in p.__dataclass_fields__}, "max": 0, "min": 0})
    with pytest.raises(ValueError, match="max"):
        replay.simulate(trace, "bash", zero)


def test_p95_nearest_rank() -> None:
    assert replay.p95([]) == 0.0
    assert replay.p95([3.0]) == 3.0
    assert replay.p95([float(i) for i in range(1, 21)]) == 19.0
    assert replay.p95([float(i) for i in range(1, 101)]) == 95.0


def test_grid_rejects_untuned_fields(small) -> None:
    with pytest.raises(ValueError, match="untuned"):
        replay.candidates(replay.base_params(small, "bash"), {"max": (1, 2)})


# --------------------------------------------------------------------------------------------
# Trace parsing
# --------------------------------------------------------------------------------------------


def test_parse_skips_comments_blank_and_unknown_types() -> None:
    trace = replay.parse_trace(
        ["# recorded by devd", "", json.dumps({"type": "gauge", "n": 3}), json.dumps(_req(1.0, group="x"))]
    )
    assert len(trace.requests) == 1
    assert trace.requests[0].group == "x"
    default_group = replay.parse_trace([json.dumps({"type": "request", "t": 0, "kind": "bash", "service_s": 1})])
    assert default_group.requests[0].group == "default"


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ("{not json", "invalid JSON"),
        ("[1, 2]", "expected an object"),
        (json.dumps({"type": "meta", "version": 2}), "unsupported trace version"),
        (json.dumps(_req(0.0, "shell")), "unknown kind"),
        (json.dumps({"type": "request", "kind": "bash", "t": 0}), "numeric t and service_s"),
        (json.dumps(_req(0.0, service_s=-1.0)), "service_s"),
        (json.dumps({"type": "request", "kind": "bash", "t": "nan", "service_s": 1}), "finite"),
    ],
)
def test_parse_rejects_malformed(line: str, message: str) -> None:
    with pytest.raises(replay.TraceError, match=message):
        replay.parse_trace([line])


def test_fixture_is_lf_only() -> None:
    assert b"\r\n" not in TRACE_SMALL.read_bytes()

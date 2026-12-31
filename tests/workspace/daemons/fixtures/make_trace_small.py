"""Regenerate ``trace_small.jsonl``, the devd replay fixture (DV7). Synthetic and seeded.

    python tests/workspace/daemons/fixtures/make_trace_small.py tests/workspace/daemons/fixtures/trace_small.jsonl

Workload (no real session data): bash in two groups (one agent 0-60 s; five agents 40-110 s; a 45 s
test run at 130 s with two agents still calling behind it), reader lookup bursts and writer flush
bursts. Service times are scaled so their low medians are exactly 2.0 s (bash), 7 ms (reader) and
21 ms (writer), which ``calibrate_b`` turns into the shipped ``b`` values 2.5, 0.01 and 0.03.

``CHOSEN`` is what ``scripts/daemon_replay.py`` selects on this trace with its default grid. After a
deliberate change to the simulator, ``decide`` or the grid, re-run the replay and update it here and
in the fixture together.
"""

from __future__ import annotations

import json
import math
import random
import sys

SEED = 11
CHOSEN = {
    "reader": {"a": 1.0, "b": 0.01, "window_s": 1.0, "down_hold_s": 30.0},
    "writer": {"a": 1.0, "b": 0.03, "window_s": 1.0, "down_hold_s": 30.0},
    "bash": {"a": 1.0, "b": 2.5, "window_s": 20.0, "down_hold_s": 30.0},
}
MEDIANS = {"bash": 2.0, "reader": 0.007, "writer": 0.021}


def build(seed: int = SEED) -> list[dict[str, object]]:
    rng = random.Random(seed)
    recs: list[dict[str, object]] = []

    def req(t: float, kind: str, group: str, service: float) -> None:
        recs.append({"type": "request", "t": round(t, 3), "kind": kind, "group": group, "service_s": service})

    for group, (t0, t1, agents) in {"g1": (0, 60, 1), "g2": (40, 110, 5)}.items():
        for _ in range(agents):
            t = t0 + rng.uniform(0, 4)
            while t < t1:
                req(t, "bash", group, rng.lognormvariate(math.log(2.0), 0.5))
                t += rng.uniform(2, 6)
    req(130, "bash", "g1", 45.0)
    for a in range(2):
        t = 131 + a
        while t < 170:
            req(t, "bash", "g1", rng.lognormvariate(math.log(2.0), 0.5))
            t += rng.uniform(4, 9)
    for _ in range(12):
        tb = rng.uniform(0, 170)
        group = rng.choice(["g1", "g2"])
        for i in range(rng.randint(5, 40)):
            req(tb + i * rng.uniform(0.002, 0.03), "reader", group, rng.lognormvariate(math.log(0.007), 0.4))
    for _ in range(14):
        tb = rng.uniform(0, 170)
        group = rng.choice(["g1", "g2"])
        for i in range(rng.randint(1, 10)):
            req(tb + i * rng.uniform(0.01, 0.2), "writer", group, rng.lognormvariate(math.log(0.021), 0.5))

    for kind, target in MEDIANS.items():
        rows = [r for r in recs if r["kind"] == kind]
        services = sorted(float(r["service_s"]) for r in rows)  # type: ignore[arg-type]
        median = services[(len(services) - 1) // 2]
        for r in rows:
            r["service_s"] = round(float(r["service_s"]) * target / median, 5)  # type: ignore[arg-type]
    recs.sort(key=lambda r: (r["t"], r["kind"], r["group"]))  # type: ignore[arg-type,return-value]
    meta: dict[str, object] = {
        "type": "meta",
        "version": 1,
        "name": "trace_small",
        "source": f"synthetic (tests/workspace/daemons/fixtures/make_trace_small.py, seed {seed}); no real session data",
        "tick_s": 0.25,
        "duration_s": 200,
        "cores": 8,
        "ram_policy": "HIGH_FANOUT",
        "spawn_s": {"bash": 0.15, "reader": 0.0, "writer": 0.0},
        "chosen": CHOSEN,
    }
    return [meta, *recs]


def main(argv: list[str]) -> int:
    out = argv[1] if len(argv) > 1 else "trace_small.jsonl"
    rows = build()
    with open(out, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(rows[0]) + "\n")
        for row in rows[1:]:
            fh.write(json.dumps(row, separators=(",", ":")) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

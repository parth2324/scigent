"""BUF8 buffer micro-benchmarks (plan 02 section 6; acceptance is CI-informational).

Gates from the plan: commit < 1 ms p50 for an edit in a 50-line region, flush < 5 ms p50 for a
2k-line file, idle barrier < 50 us. Not collected by pytest (no ``test_`` prefix); run it as a
script, or call :func:`run` (``test_registry_e2e`` runs a tiny pass to keep it working)::

    python tests/workspace/buffer/bench_buffer.py [--iterations N] [--json]

Numbers vary with the machine and background load; nothing here fails a build.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import tempfile
import time
from pathlib import Path

from scigent.workspace.buffer.registry import Registry
from scigent.workspace.buffer.types import Edit, TextAnchor, region_id
from scigent.workspace.interfaces import Owner

GATES_MS = {"commit_p50_ms": 1.0, "flush_p50_ms": 5.0, "idle_barrier_p50_ms": 0.05}
OWNER = Owner("bench", None, 1.0)
FUNCS = 40
BODY = 49  # + the def line = 50-line regions; 40 of them = 2000 lines


def make_source(funcs: int = FUNCS, body: int = BODY) -> str:
    out: list[str] = []
    for i in range(funcs):
        out.append(f"def f{i}(x):\n")
        out.extend(f"    v{k} = x + {k}  # line {k}\n" for k in range(body - 1))
        out.append("    return x\n")
    return "".join(out)


def _p50(xs: list[float]) -> float:
    return statistics.median(xs) if xs else float("nan")


def _p90(xs: list[float]) -> float:
    if len(xs) < 2:
        return xs[0] if xs else float("nan")
    return statistics.quantiles(xs, n=10)[-1]


def _no_dispatch(_fn: object) -> None:
    return None  # flushes are driven by hand below, so they never contend with commits


def bench_commit_and_flush(root: Path, iterations: int) -> dict[str, float]:
    path = root / "bench_mod.py"
    path.write_text(make_source(), encoding="utf-8", newline="\n")
    reg = Registry(dispatch=_no_dispatch)
    try:
        p = str(path)
        reg.open(p)
        rid = region_id(p, f"f{FUNCS // 2}")
        commit: list[float] = []
        flush: list[float] = []
        cur = "return x"
        for i in range(iterations):
            new = f"return x + {i}"
            t0 = time.perf_counter()
            r = reg.apply(Edit(rid, TextAnchor(cur), new), OWNER)
            t1 = time.perf_counter()
            if not r.ok:
                raise RuntimeError(f"bench edit failed: {r.code} {dict(r.detail)}")
            cur = new
            out = reg.flush_file(p)
            t2 = time.perf_counter()
            if out.status != "ok":
                raise RuntimeError(f"bench flush failed: {out}")
            commit.append((t1 - t0) * 1000)
            flush.append((t2 - t1) * 1000)
        lines = reg.snapshot(p).content.count("\n")
    finally:
        reg.close(drain_s=0.1)
    return {
        "file_lines": float(lines),
        "commit_p50_ms": _p50(commit),
        "commit_p90_ms": _p90(commit),
        "flush_p50_ms": _p50(flush),
        "flush_p90_ms": _p90(flush),
    }


def bench_ack_and_barrier(root: Path, iterations: int) -> dict[str, float]:
    path = root / "bench_ack.py"
    path.write_text(make_source(4), encoding="utf-8", newline="\n")
    reg = Registry()
    try:
        p = str(path)
        rid = region_id(p, "f1")
        ack: list[float] = []
        cur = "return x"
        for i in range(max(1, iterations // 4)):
            new = f"return x * {i + 2}"
            t0 = time.perf_counter()
            r = reg.apply_acked(Edit(rid, TextAnchor(cur), new), OWNER, timeout_s=10)
            ack.append((time.perf_counter() - t0) * 1000)
            if not r.ok:
                raise RuntimeError(f"bench acked edit failed: {r.code}")
            cur = new
        reg.ledger.drain(5.0)
        barrier = reg.make_barrier()

        async def fences(n: int) -> list[float]:
            out: list[float] = []
            for _ in range(n):
                t0 = time.perf_counter()
                res = await barrier.fence("Bash")
                out.append((time.perf_counter() - t0) * 1000)
                if not res.ok:
                    raise RuntimeError(f"idle fence not ok: {res}")
            return out

        idle = asyncio.run(fences(max(100, iterations * 10)))
    finally:
        reg.close(drain_s=1.0)
    return {"ack_p50_ms": _p50(ack), "ack_p90_ms": _p90(ack), "idle_barrier_p50_ms": _p50(idle)}


def run(iterations: int = 200, root: Path | None = None) -> dict[str, float | bool]:
    """Run every benchmark; returns medians (ms) plus ``<gate>_met`` booleans (informational)."""
    with tempfile.TemporaryDirectory(prefix="bench_buffer_") as tmp:
        base = root or Path(tmp)
        res: dict[str, float | bool] = {}
        res.update(bench_commit_and_flush(base, iterations))
        res.update(bench_ack_and_barrier(base, iterations))
    for key, gate in GATES_MS.items():
        res[f"{key}_met"] = float(res[key]) < gate
    return res


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--iterations", type=int, default=200)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    res = run(args.iterations)
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        for k, v in res.items():
            print(f"{k:24s} {v:.4f}" if isinstance(v, float) else f"{k:24s} {v}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
